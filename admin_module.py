import os
import csv
import io
import re
import asyncio
import datetime
import json
import openpyxl
import urllib.request
import urllib.parse
from zoneinfo import ZoneInfo
from nicegui import ui, app, run
from picks_module import get_current_nfl_week, get_week_label, get_logo_url
from enrollment_helper import ET_ZONE, get_open_registration_pools
from tiebreaker_helper import (
    CURRENT_SEASON,
    ALL_BRACKET_STATUSES,
    get_available_seasons,
    get_historical_required_picks,
    is_actively_picking,
    is_podium_loser,
    recalculate_pool_brackets,
    get_pool_settings_map,
)
from background_cron_reminders import (
    send_smtp_email,
    send_ntfy_push,
    resolve_week_default_info,
    resolve_week_default_teams,
    get_required_picks,
)

def is_admin_user(supabase, user) -> bool:
    if not user:
        return False
    try:
        res = supabase.table("users").select("is_admin").eq("id", str(user.id)).execute().data or []
        first = next(iter(res), {})
        return bool(first.get("is_admin", False))
    except Exception:
        return False

def purge_future_picks_for_eliminated(supabase, user_id: str, game_type: str, after_week: int):
    """Removes any pre-entered picks in weeks strictly after the elimination week for CURRENT_SEASON."""
    supabase.table("user_picks").delete().eq("user_id", str(user_id)).eq("season", CURRENT_SEASON).eq("game_type", game_type).gt("week", after_week).execute()

ESPN_TEAM_MAP = {
    "WSH": "WAS",
    "JAC": "JAX",
}

NFLVERSE_TEAM_MAP = {
    "LA": "LAR",
    "WSH": "WAS",
    "JAC": "JAX",
}

def sync_week_schedule_from_nflverse(supabase, target_week: int) -> str:
    """Fetches official 2026 NFL schedule & flex times for target_week from nflverse public data."""
    gh_host = ".".join(["raw", "githubusercontent", "com"])
    url = f"https://{gh_host}/nflverse/nfldata/master/data/games.csv"

    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        csv_text = resp.read().decode("utf-8-sig")

    reader = csv.DictReader(io.StringIO(csv_text))
    week_games = []
    for row in reader:
        if str(row.get("season") or "").strip() != "2026":
            continue
        if str(row.get("week") or "").strip() != str(target_week):
            continue
        raw_away = (row.get("away_team") or "").upper().strip()
        raw_home = (row.get("home_team") or "").upper().strip()
        away_abbr = NFLVERSE_TEAM_MAP.get(raw_away, raw_away)
        home_abbr = NFLVERSE_TEAM_MAP.get(raw_home, raw_home)
        if not away_abbr or not home_abbr:
            continue

        gday = (row.get("gameday") or "").strip()
        gtime = (row.get("gametime") or "").strip()
        new_ko_et = None
        if gday and gtime:
            # nflverse gametime is already in US/Eastern (HH:MM)
            hh_mm = gtime[:5]
            new_ko_et = f"{gday} {hh_mm}:00"

        week_games.append({"away": away_abbr, "home": home_abbr, "kickoff_time": new_ko_et})

    if not week_games:
        return f"Schedule Sync ({get_week_label(target_week)}): No 2026 games published yet for this week."

    existing_rows = supabase.table("nfl_schedule").select("*").eq("week", target_week).execute().data or []
    existing_by_pair = {}
    tbd_placeholders = []
    for r in existing_rows:
        aw = (r.get("away_team") or "").upper().strip()
        hm = (r.get("home_team") or "").upper().strip()
        if aw.startswith("TBD") and hm.startswith("TBD"):
            tbd_placeholders.append(r)
        else:
            existing_by_pair[(aw, hm)] = r

    updated_cnt, inserted_cnt = 0, 0
    for g in week_games:
        pair = (g["away"], g["home"])
        match_row = existing_by_pair.get(pair)
        if match_row:
            if str(match_row.get("kickoff_time") or "") != str(g["kickoff_time"] or ""):
                supabase.table("nfl_schedule").update({"kickoff_time": g["kickoff_time"]}).eq("id", match_row["id"]).execute()
                updated_cnt += 1
        elif tbd_placeholders:
            placeholder_row = tbd_placeholders.pop(0)
            supabase.table("nfl_schedule").update({
                "away_team": g["away"],
                "home_team": g["home"],
                "kickoff_time": g["kickoff_time"],
            }).eq("id", placeholder_row["id"]).execute()
            updated_cnt += 1
        else:
            supabase.table("nfl_schedule").insert({
                "week": target_week,
                "away_team": g["away"],
                "home_team": g["home"],
                "kickoff_time": g["kickoff_time"],
            }).execute()
            inserted_cnt += 1

    return f"Schedule Sync ({get_week_label(target_week)}): {updated_cnt} game(s) updated, {inserted_cnt} new game(s) added."

def execute_manual_deadline_lock(supabase, target_week: int, admin_name: str = "Admin") -> str:
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    dl_actor = f"{admin_name}_dead"

    confirmed_picks = (
        supabase.table("user_picks")
        .select("id")
        .eq("season", CURRENT_SEASON)
        .eq("week", target_week)
        .eq("pick_state", "Confirmed")
        .execute()
        .data or []
    )
    for p in confirmed_picks:
        supabase.table("user_picks").update({
            "pick_state": "Finalized",
            "modified_by": dl_actor,
            "modified": now_iso,
        }).eq("id", p["id"]).execute()

    raw_regs = (
        supabase.table("tournament_registrations")
        .select("id, user_id, game_type, is_enrolled, bracket_status")
        .eq("season", CURRENT_SEASON)
        .eq("is_enrolled", True)
        .execute()
        .data or []
    )
    regs = [r for r in raw_regs if is_actively_picking(r.get("bracket_status"))]
    all_picks = (
        supabase.table("user_picks")
        .select("id, user_id, game_type, week, team_picked, pick_state")
        .eq("season", CURRENT_SEASON)
        .execute()
        .data or []
    )
    matches = (
        supabase.table("nfl_schedule")
        .select("id")
        .eq("season", CURRENT_SEASON)
        .eq("week", target_week)
        .execute()
        .data or []
    )
    required_count = get_required_picks(target_week, len(matches))

    default_teams, _ = resolve_week_default_teams(supabase, target_week, required_count)
    for idx_sl, tm in enumerate(default_teams, start=1):
        supabase.table("default_picks").upsert(
            {
                "week": target_week,
                "slot": idx_sl,
                "team": tm,
                "created_at": now_iso,
            },
            on_conflict="week,slot",
        ).execute()

    auto_byes, auto_defaults, no_picks = 0, 0, 0
    for r in regs:
        uid, gtype = str(r["user_id"]), r["game_type"]
        user_pool_picks = [p for p in all_picks if str(p["user_id"]) == uid and p["game_type"] == gtype]
        current_week_picks = [p for p in user_pool_picks if p["week"] == target_week]
        missing_slots = required_count - len(current_week_picks)
        if missing_slots <= 0:
            continue

        already_picked_wk = {
            (p.get("team_picked") or "").replace("_SO", "").upper().strip()
            for p in current_week_picks
        }
        bye_used = any((p.get("team_picked") or "").upper().strip() == "BYE" for p in user_pool_picks)

        for _ in range(missing_slots):
            if not bye_used:
                new_row = {
                    "user_id": uid, "season": CURRENT_SEASON, "game_type": gtype, "week": target_week,
                    "team_picked": "BYE", "pick_state": "Finalized",
                    "submitted_by": dl_actor, "submitted_at": now_iso,
                    "modified_by": dl_actor, "modified": now_iso,
                }
                supabase.table("user_picks").insert(new_row).execute()
                user_pool_picks.append(new_row)
                all_picks.append(new_row)
                already_picked_wk.add("BYE")
                bye_used = True
                auto_byes += 1
                continue

            next_default = next((t for t in default_teams if t not in already_picked_wk), None)
            if next_default:
                new_row = {
                    "user_id": uid, "season": CURRENT_SEASON, "game_type": gtype, "week": target_week,
                    "team_picked": next_default, "pick_state": "Finalized",
                    "submitted_by": dl_actor, "submitted_at": now_iso,
                    "modified_by": dl_actor, "modified": now_iso,
                }
                supabase.table("user_picks").insert(new_row).execute()
                user_pool_picks.append(new_row)
                all_picks.append(new_row)
                already_picked_wk.add(next_default)
                auto_defaults += 1
            else:
                new_row = {
                    "user_id": uid, "season": CURRENT_SEASON, "game_type": gtype, "week": target_week,
                    "team_picked": "NO_PICK", "pick_state": "Incorrect",
                    "submitted_by": dl_actor, "submitted_at": now_iso,
                    "modified_by": dl_actor, "modified": now_iso,
                }
                supabase.table("user_picks").insert(new_row).execute()
                user_pool_picks.append(new_row)
                all_picks.append(new_row)
                no_picks += 1

    for r in regs:
        uid, gtype = str(r["user_id"]), r["game_type"]
        losses = sum(1 for p in all_picks if str(p["user_id"]) == uid and p["game_type"] == gtype and p.get("pick_state") == "Incorrect")
        new_status = ("Eliminated" if losses >= 1 else "Loser Bracket") if gtype == "2nd_Chance" else (
            "Loser Bracket" if losses == 0 else ("Winner Bracket" if losses == 1 else "Eliminated")
        )
        if new_status != r.get("bracket_status"):
            supabase.table("tournament_registrations").update({"bracket_status": new_status}).eq("id", r["id"]).execute()

    defaults_label = ", ".join(default_teams) if default_teams else "None"
    return (
        f"Week {target_week} lock complete: {len(confirmed_picks)} finalized, "
        f"{auto_byes} auto-BYEs, {auto_defaults} default picks ({defaults_label}), {no_picks} NO_PICK losses."
    )

def execute_manual_reminders(supabase, target_week: int, admin_only_uid: str | None = None) -> str:
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    app_url = os.environ.get("APP_URL", "https://nfl-loser-pool-production.up.railway.app")
    if not os.environ.get("RESEND_API_KEY") and (not smtp_user or not smtp_pass):
        raise RuntimeError("Missing SMTP_USER or SMTP_PASS in Railway environment variables.")

    users = supabase.table("users").select("id, username, email, alert_personal_topic, alert_email, alert_sms, is_admin").execute().data or []
    user_map = {str(u["id"]): u for u in users}
    default_team, is_saved = resolve_week_default_info(supabase, target_week)
    status_note = f"Explicitly saved for Week {target_week}" if is_saved else f"Inherited from prior week (not yet saved for Week {target_week})"

    admin_sent = 0
    for adm in [u for u in users if u.get("is_admin") and (not admin_only_uid or str(u["id"]) == admin_only_uid)]:
        adm_name = adm.get("username") or "Admin"
        if adm.get("alert_email") and adm.get("email"):
            send_smtp_email(
                smtp_user, smtp_pass, adm["email"],
                f"Admin Check: Week {target_week} Default Pick is {default_team}",
                f"Hey {adm_name},\n\nPlease verify the Week {target_week} auto-pick default team before Sunday at NOON ET.\n\n"
                f"Current Default Team: {default_team} ({status_note})\n\nUpdate or confirm in Admin: \n\n{app_url}/admin\n",
            )
            admin_sent += 1
        if adm.get("alert_sms"):
            adm_topic = (adm.get("alert_personal_topic") or "").strip() or f"nflloserpool-{str(adm['id'])[:8]}"
            send_ntfy_push(adm_topic, f"Admin Check: Week {target_week} Default = {default_team}",
                           f"Verify Week {target_week} default team ({default_team} - {status_note}) before Sunday at NOON ET.", f"{app_url}/admin")
            admin_sent += 1

    regs = supabase.table("tournament_registrations").select("user_id, game_type").eq("is_enrolled", True).neq("bracket_status", "Eliminated").execute().data or []
    week_picks = supabase.table("user_picks").select("user_id, game_type").eq("week", target_week).execute().data or []
    matches = supabase.table("nfl_schedule").select("id").eq("week", target_week).execute().data or []
    required_count = get_required_picks(target_week, len(matches))

    missing_by_user = {}
    for r in regs:
        uid = str(r["user_id"])
        if admin_only_uid and uid != admin_only_uid:
            continue
        gtype = r["game_type"]
        if sum(1 for p in week_picks if str(p["user_id"]) == uid and p["game_type"] == gtype) < required_count:
            missing_by_user.setdefault(uid, []).append(gtype.replace("_", " "))

    sent_emails, sent_pushes = 0, 0
    for uid, missing_pools in missing_by_user.items():
        u = user_map.get(uid)
        if not u:
            continue
        uname = u.get("username") or "Player"
        pools_label = " & ".join(missing_pools)
        if u.get("alert_email") and u.get("email"):
            send_smtp_email(
                smtp_user, smtp_pass, u["email"],
                f"NFL Loser Pool Reminder: Week {target_week} Pick Needed ({pools_label})",
                f"Hey {uname},\n\nYou still need to submit your Week {target_week} pick(s) for the {pools_label} Pool.\n\n"
                f"You have until Sunday at NOON ET (or by kickoff of an earlier game) to avoid being given your BYE (if available) or the highest favored/ranked team that still has yet to play this week which is {default_team}.\n\n"
                f"Submit your pick now: \n\n{app_url}\n",
            )
            sent_emails += 1
        if u.get("alert_sms"):
            personal_topic = (u.get("alert_personal_topic") or "").strip() or f"nflloserpool-{uid[:8]}"
            send_ntfy_push(personal_topic, f"NFL Loser Pool: Week {target_week} Pick Needed",
                           f"Hey {uname}, submit your {pools_label} Pool pick before Sunday at NOON ET to avoid being given your BYE (if available) or the highest favored/ranked team that still has yet to play this week.", app_url)
            sent_pushes += 1

    scope = "Test (Admin Only)" if admin_only_uid else "All Missing Players"
    return f"Week {target_week} reminders ({scope}): {admin_sent} admin alerts, {sent_emails} player emails, {sent_pushes} push alerts sent."

def get_pool_config(supabase, gtype: str) -> dict:
    cfg_map = get_pool_settings_map(supabase) or {}
    return cfg_map.get(gtype, {})

async def render_admin_view(supabase, user, on_badge_change=None):
    is_masquerading = bool(app.storage.user.get("masquerade_uid"))
    if is_masquerading or not (app.storage.user.get("is_admin_cached") or is_admin_user(supabase, user)):
        ui.label("🔒 Access Denied: Admin Privileges Required.").classes("text-red-500 font-bold text-lg")
        return

    current_week = get_current_nfl_week()
    ui.label("Admin Control Console").classes("text-xl font-black")

    users_data, all_regs_data, picks_data, sched_data, pending_data = await asyncio.gather(
        run.io_bound(lambda: supabase.table("users").select("*").execute().data or []),
        run.io_bound(lambda: supabase.table("tournament_registrations").select("*").execute().data or []),
        run.io_bound(lambda: supabase.table("user_picks").select("*").eq("season", CURRENT_SEASON).execute().data or []),
        run.io_bound(lambda: supabase.table("nfl_schedule").select("*").eq("season", CURRENT_SEASON).execute().data or []),
        run.io_bound(lambda: supabase.table("enrollment_requests").select("id").eq("status", "Pending").execute().data or []),
    )
    regs_data = [r for r in all_regs_data if int(r.get("season") or CURRENT_SEASON) == CURRENT_SEASON]
    cache = {"users": users_data, "regs": regs_data, "all_regs": all_regs_data, "picks": picks_data, "sched": sched_data}
    refresh_hooks = {}
    init_pending_cnt = len(pending_data)

    jump_tab = app.storage.user.pop("admin_target_tab", None)
    jump_search = app.storage.user.pop("admin_user_search", "")
    jump_pool = app.storage.user.pop("admin_user_pool", None)

    with ui.tabs().classes("w-full mb-3") as admin_tabs:
        t_results = ui.tab("Results")
        t_deadline = ui.tab("Deadline Tools")
        t_csv = ui.tab("CSV Import")
        with ui.tab("Registrations") as t_reg:
            reg_tab_badge = ui.badge(str(init_pending_cnt), color="red").classes(
                f"ml-1.5 text-[10px] font-black {'hidden' if init_pending_cnt == 0 else ''}"
            )
        t_setup = ui.tab("Pool Setup")
        t_users = ui.tab("User Management")

    initial_tab = t_users if jump_tab == "users" else t_results
    with ui.tab_panels(admin_tabs, value=initial_tab).classes("w-full bg-transparent"):
        with ui.tab_panel(t_results).classes("px-0"):
            week_opts = {w: f"{get_week_label(w)} (current)" if w == current_week else get_week_label(w) for w in range(1, 23)}
            with ui.row().classes("w-full items-center justify-between gap-2 mb-3 flex-wrap"):
                sel_week = ui.select(week_opts, value=current_week, label="Select Week (Wed-Tue)").props("dense outlined").classes("w-52")

                async def run_espn_sync():
                    w_target = sel_week.value
                    sync_btn.props("loading")
                    notif = ui.notification(f"Syncing {get_week_label(w_target)} schedule...", spinner=True, timeout=None, type="info")
                    try:
                        summary_msg = await run.io_bound(sync_week_schedule_from_nflverse, supabase, w_target)
                        cache["sched"] = await run.io_bound(lambda: supabase.table("nfl_schedule").select("*").execute().data or [])
                        notif.message, notif.spinner, notif.type, notif.timeout = summary_msg, False, "positive", 5.0
                        results_panel.refresh()
                    except Exception as err:
                        notif.message, notif.spinner, notif.type, notif.timeout = f"Schedule sync failed: {err}", False, "negative", 8.0
                    finally:
                        sync_btn.props(remove="loading")

                sync_btn = ui.button("Sync Schedule", icon="sync", on_click=run_espn_sync, color="secondary").props("outline").classes("font-bold")

            @ui.refreshable
            def results_panel():
                w_num = sel_week.value
                enr_regs = [r for r in cache["regs"] if r.get("is_enrolled")]
                wk_picks = [p for p in cache["picks"] if p["week"] == w_num]

                def calc_pool_stats(pool_slug: str):
                    p_regs = [r for r in enr_regs if r.get("game_type") == pool_slug]
                    wrong_wk = sum(1 for p in wk_picks if p.get("game_type") == pool_slug and p.get("pick_state") == "Incorrect")
                    elim_statuses = {"Eliminated", "Eliminated This Week", "Status Pending"}
                    losers_det_wk, elim_this_wk = 0, 0
                    thresh = 1 if pool_slug == "2nd_Chance" else 2
                    for r in p_regs:
                        st = r.get("bracket_status") or "Loser Bracket"
                        uid = str(r["user_id"])
                        u_all = [p for p in cache["picks"] if str(p["user_id"]) == uid and p.get("game_type") == pool_slug]
                        u_losses_up_to = [p for p in u_all if p.get("pick_state") == "Incorrect" and p["week"] <= w_num]
                        u_losses_before = [p for p in u_losses_up_to if p["week"] < w_num]
                        if is_podium_loser(st):
                            last_wk = max((p["week"] for p in u_all), default=0)
                            if (len(u_losses_before) < thresh and len(u_losses_up_to) >= thresh) or last_wk == w_num:
                                losers_det_wk += 1
                        elif st in elim_statuses:
                            if len(u_losses_before) < thresh and len(u_losses_up_to) >= thresh:
                                elim_this_wk += 1

                    loser_cnt = sum(1 for r in p_regs if r.get("bracket_status") == "Loser Bracket")
                    winner_cnt = sum(1 for r in p_regs if r.get("bracket_status") == "Winner Bracket")
                    losers_det_cnt = sum(1 for r in p_regs if is_podium_loser(r.get("bracket_status")))
                    elim_cnt = sum(1 for r in p_regs if r.get("bracket_status") in elim_statuses)
                    return wrong_wk, losers_det_wk, elim_this_wk, loser_cnt, winner_cnt, losers_det_cnt, elim_cnt

                m_wrong, m_ld_wk, m_elim_wk, m_l, m_w, m_ld, m_e = calc_pool_stats("Main")
                sc_wrong, sc_ld_wk, sc_elim_wk, sc_l, _, sc_ld, sc_e = calc_pool_stats("2nd_Chance")

                def get_pool_summary_suffix(pool_slug: str) -> str:
                    enr_uids = {str(r["user_id"]) for r in enr_regs if r.get("game_type") == pool_slug}
                    p_wk = [p for p in wk_picks if p.get("game_type") == pool_slug and str(p.get("user_id")) in enr_uids]
                    if not p_wk:
                        return "In Progress"
                    all_scored = all(
                        p.get("pick_state") in ["Correct", "Incorrect"]
                        or (p.get("team_picked") or "").upper().strip() == "BYE"
                        for p in p_wk
                    )
                    return "Results" if all_scored else "In Progress"

                m_suffix = get_pool_summary_suffix("Main")
                sc_suffix = get_pool_summary_suffix("2nd_Chance")

                wk_title = get_week_label(w_num)
                with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 gap-3 mb-4"):
                    with ui.card().classes("p-3.5 text-white shadow-none").style("background-color: #1d3d70;"):
                        ui.label(f"{wk_title} Summary - Main Pool - {m_suffix}").classes("font-black text-sm md:text-base mb-1")
                        ui.label(f"Wrong Picks This Week: {m_wrong}").classes("text-xs font-bold")
                        ui.label(f"Losers Determined This Week: {m_ld_wk}").classes("text-xs font-bold")
                        ui.label(f"Players Eliminated This Week: {m_elim_wk}").classes("text-xs font-bold mb-1")
                        ui.label(f"Loser Bracket: {m_l}  |  Winner Bracket: {m_w}  |  Losers Determined: {m_ld}  |  Eliminated: {m_e}").classes("text-xs font-extrabold opacity-90")

                    with ui.card().classes("p-3.5 text-white shadow-none").style("background-color: #974706;"):
                        ui.label(f"{wk_title} Summary - 2nd Chance Pool - {sc_suffix}").classes("font-black text-sm md:text-base mb-1")
                        ui.label(f"Wrong Picks This Week: {sc_wrong}").classes("text-xs font-bold")
                        ui.label(f"Losers Determined This Week: {sc_ld_wk}").classes("text-xs font-bold")
                        ui.label(f"Players Eliminated This Week: {sc_elim_wk}").classes("text-xs font-bold mb-1")
                        ui.label(f"Loser Bracket: {sc_l}  |  Losers Determined: {sc_ld}  |  Eliminated: {sc_e}").classes("text-xs font-extrabold opacity-90")

                ui.label("Select the LOSER of each matchup (or tie) and select SO if it was a shutout.").classes("text-xs font-semibold opacity-75 mb-3")
                matches = [m for m in cache["sched"] if m["week"] == w_num]
                matches = sorted(matches, key=lambda m: (0, str(m["kickoff_time"]), m["id"]) if m.get("kickoff_time") else (1, "", m["id"]))

                if not matches:
                    ui.label("No games found for this week.").classes("text-sm opacity-70")
                    return

                controls = {}
                for m in matches:
                    mid = m["id"]
                    away, home = m["away_team"].upper(), m["home_team"].upper()
                    db_loser = m.get("winner") or "PENDING"
                    db_so = bool(m.get("is_shutout", False))
                    init_val = db_loser if db_loser in ["PENDING", away, home, "TIE"] else "PENDING"

                    time_label = "TBD"
                    edit_seed = ""
                    if kickoff_raw := m.get("kickoff_time"):
                        dt_naive = datetime.datetime.fromisoformat(str(kickoff_raw).replace(" ", "T")[:19])
                        dt_et = dt_naive.replace(tzinfo=ET_ZONE)
                        time_label = dt_et.strftime("%a %-m/%-d/%y %-I:%M %p ET")
                        edit_seed = dt_et.strftime("%Y-%m-%d %H:%M")

                    state_holder = {"value": init_val}
                    with ui.card().classes("w-full p-2.5 mb-2 border border-slate-300 dark:border-slate-700 shadow-none"):
                        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                            with ui.row().classes("items-center gap-2.5 flex-wrap"):
                                with ui.label(time_label).classes(
                                    "text-xs font-semibold opacity-80 hover:opacity-100 hover:underline cursor-pointer w-40 shrink-0"
                                ).tooltip("Click to edit kickoff time (ET)"):
                                    with ui.menu().props("anchor='bottom left' self='top left'") as ko_menu:
                                        with ui.column().classes("p-3 gap-2 w-60"):
                                            ui.label(f"Edit Kickoff ({away} @ {home})").classes("text-xs font-extrabold")
                                            ko_in = ui.input(
                                                "YYYY-MM-DD HH:MM (ET) or TBD",
                                                value=edit_seed or "TBD",
                                            ).props("dense outlined").classes("w-full text-xs")

                                            def save_kickoff_time(match_id=mid, match_obj=m, inp=ko_in, menu_ref=ko_menu):
                                                raw_val = (inp.value or "").strip()
                                                try:
                                                    if not raw_val or raw_val.upper() == "TBD":
                                                        new_iso = None
                                                    else:
                                                        parsed_et = datetime.datetime.strptime(raw_val, "%Y-%m-%d %H:%M")
                                                        new_iso = parsed_et.strftime("%Y-%m-%d %H:%M:%S")

                                                    supabase.table("nfl_schedule").update({"kickoff_time": new_iso}).eq("id", match_id).execute()
                                                    match_obj["kickoff_time"] = new_iso
                                                    menu_ref.close()
                                                    ui.notify(f"Updated {away} @ {home} kickoff time!", type="positive")
                                                    results_panel.refresh()
                                                except ValueError:
                                                    ui.notify("Use format YYYY-MM-DD HH:MM (24-hr ET) or TBD.", type="negative")

                                            ko_in.on("keydown.enter", save_kickoff_time)
                                            with ui.row().classes("w-full justify-end gap-1.5"):
                                                ui.button("Cancel", on_click=ko_menu.close).props("flat dense size=xs")
                                                ui.button("Save", on_click=save_kickoff_time, color="primary").props("dense size=xs").classes("font-bold")

                                opt_buttons = {}

                                def make_selector(choice_val, btns_dict, holder):
                                    def select_opt():
                                        holder["value"] = choice_val
                                        for k, b in btns_dict.items():
                                            if k == choice_val:
                                                b.classes(remove="opacity-60 border-slate-300 dark:border-slate-700", add="bg-blue-600 text-white border-blue-500 shadow-sm")
                                            else:
                                                b.classes(remove="bg-blue-600 text-white border-blue-500 shadow-sm", add="opacity-60 border-slate-300 dark:border-slate-700")
                                    return select_opt

                                result_choices = ["PENDING", away, home] if w_num >= 19 else ["PENDING", away, home, "TIE"]
                                for idx_opt, opt_val in enumerate(result_choices):
                                    if idx_opt == 2:
                                        ui.label("@").classes("text-xs font-black text-slate-400")
                                    is_active = (opt_val == init_val)
                                    base_cls = "px-2.5 py-1 rounded-md border text-xs font-extrabold cursor-pointer transition-all " + (
                                        "bg-blue-600 text-white border-blue-500 shadow-sm" if is_active else "opacity-60 border-slate-300 dark:border-slate-700"
                                    )
                                    with ui.row().classes(f"items-center gap-1.5 no-wrap {base_cls}") as opt_box:
                                        if opt_val in [away, home]:
                                            if logo_u := get_logo_url(opt_val):
                                                ui.html(f'<img src="{logo_u}" class="w-5 h-3.5 object-contain shrink-0" />')
                                        ui.label(opt_val).classes("leading-none")
                                    opt_buttons[opt_val] = opt_box
                                    opt_box.on("click", make_selector(opt_val, opt_buttons, state_holder))

                            with ui.row().classes("items-center gap-2 shrink-0"):
                                chk = None
                                if w_num < 19:
                                    chk = ui.checkbox("🎯 SO", value=db_so).props("dense").classes("text-xs font-bold")
                                sb_inp = None
                                if w_num == 22:
                                    sb_inp = ui.number(
                                        "SB Total Pts",
                                        value=m.get("sb_actual_points"),
                                        min=0,
                                        max=200,
                                        precision=0,
                                    ).props("dense outlined").classes("w-28 text-xs")
                            controls[mid] = {"away": away, "home": home, "state": state_holder, "chk": chk, "sb_inp": sb_inp}

                def run_db_scoring_batch(week_num, snapshot, admin_name="Admin"):
                    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    res_actor = f"{admin_name}_res"
                    losers_set, winners_set, shutouts_set, ties_set, pending_teams = set(), set(), set(), set(), set()

                    for mid, item in snapshot.items():
                        res_val, so_val, sb_val = item["res_val"], item["so_val"], item.get("sb_pts")
                        if res_val == "PENDING":
                            supabase.table("nfl_schedule").update({
                                "winner": None,
                                "is_shutout": False,
                                "sb_actual_points": sb_val,
                            }).eq("id", mid).execute()
                            pending_teams.update([item["away"], item["home"]])
                        else:
                            supabase.table("nfl_schedule").update({
                                "winner": res_val,
                                "is_shutout": so_val,
                                "sb_actual_points": sb_val,
                            }).eq("id", mid).execute()
                            if res_val == "TIE":
                                ties_set.update([item["away"], item["home"]])
                            elif res_val in [item["away"], item["home"]]:
                                losers_set.add(res_val)
                                opp = item["home"] if res_val == item["away"] else item["away"]
                                winners_set.add(opp)
                                if so_val:
                                    shutouts_set.add(res_val)

                    week_picks = supabase.table("user_picks").select("*").eq("season", CURRENT_SEASON).eq("week", week_num).execute().data or []
                    correct_ids, incorrect_ids, finalized_ids = [], [], []
                    so_updates, strip_so_updates = [], []

                    for p in week_picks:
                        raw_t = (p.get("team_picked") or "").upper().strip()
                        base_t = raw_t.replace("_SO", "")
                        cur_state = p.get("pick_state")
                        pid = p["id"]

                        if base_t == "BYE":
                            if cur_state in ["Finalized", "Correct", "Incorrect"] and cur_state != "Correct":
                                correct_ids.append(pid)
                        elif base_t in pending_teams:
                            if raw_t.endswith("_SO"):
                                strip_so_updates.append((pid, base_t))
                            elif cur_state in ["Correct", "Incorrect"]:
                                finalized_ids.append(pid)
                        elif base_t in losers_set:
                            final_t = f"{base_t}_SO" if base_t in shutouts_set else base_t
                            if final_t != raw_t:
                                so_updates.append((pid, final_t))
                            elif cur_state != "Correct":
                                correct_ids.append(pid)
                        elif base_t in winners_set or base_t in ties_set:
                            if raw_t.endswith("_SO"):
                                supabase.table("user_picks").update({
                                    "pick_state": "Incorrect",
                                    "team_picked": base_t,
                                    "modified_by": res_actor,
                                    "modified": now_iso,
                                }).eq("id", pid).execute()
                            elif cur_state != "Incorrect":
                                incorrect_ids.append(pid)

                    if correct_ids:
                        supabase.table("user_picks").update({
                            "pick_state": "Correct",
                            "modified_by": res_actor,
                            "modified": now_iso,
                        }).in_("id", correct_ids).execute()
                    if incorrect_ids:
                        supabase.table("user_picks").update({
                            "pick_state": "Incorrect",
                            "modified_by": res_actor,
                            "modified": now_iso,
                        }).in_("id", incorrect_ids).execute()
                    if finalized_ids:
                        supabase.table("user_picks").update({
                            "pick_state": "Finalized",
                            "modified_by": res_actor,
                            "modified": now_iso,
                        }).in_("id", finalized_ids).execute()
                    for pid, final_t in so_updates:
                        supabase.table("user_picks").update({
                            "pick_state": "Correct",
                            "team_picked": final_t,
                            "modified_by": res_actor,
                            "modified": now_iso,
                        }).eq("id", pid).execute()
                    for pid, base_t in strip_so_updates:
                        supabase.table("user_picks").update({
                            "pick_state": "Finalized",
                            "team_picked": base_t,
                            "modified_by": res_actor,
                            "modified": now_iso,
                        }).eq("id", pid).execute()

                    all_regs = supabase.table("tournament_registrations").select("*").eq("season", CURRENT_SEASON).eq("is_enrolled", True).execute().data or []
                    all_picks = supabase.table("user_picks").select("*").eq("season", CURRENT_SEASON).execute().data or []
                    week_sched = supabase.table("nfl_schedule").select("*").eq("season", CURRENT_SEASON).eq("week", week_num).execute().data or []

                    recalculate_pool_brackets(supabase, "Main", week_num, all_regs, all_picks, week_sched, purge_future_picks_for_eliminated)
                    recalculate_pool_brackets(supabase, "2nd_Chance", week_num, all_regs, all_picks, week_sched, purge_future_picks_for_eliminated)

                    cache["sched"] = supabase.table("nfl_schedule").select("*").eq("season", CURRENT_SEASON).execute().data or []
                    cache["picks"] = supabase.table("user_picks").select("*").eq("season", CURRENT_SEASON).execute().data or []
                    cache["all_regs"] = supabase.table("tournament_registrations").select("*").execute().data or []
                    cache["regs"] = [r for r in cache["all_regs"] if int(r.get("season") or CURRENT_SEASON) == CURRENT_SEASON]

                async def process_dual_pool_scores():
                    save_btn.props("loading")
                    notif = ui.notification(f"Saving Week {w_num} results & recalculating brackets...", spinner=True, timeout=None, type="info")
                    try:
                        admin_row = next((u for u in cache["users"] if str(u["id"]) == str(user.id)), {})
                        adm_email = (admin_row.get("email") or getattr(user, "email", "") or "admin@user").strip().lower()
                        snapshot = {
                            mid: {
                                "away": it["away"],
                                "home": it["home"],
                                "res_val": it["state"]["value"],
                                "so_val": bool(it["chk"].value) if it.get("chk") else False,
                                "sb_pts": int(it["sb_inp"].value) if (it.get("sb_inp") and it["sb_inp"].value is not None) else None,
                            }
                            for mid, it in controls.items()
                        }
                        await run.io_bound(run_db_scoring_batch, w_num, snapshot, adm_email)
                        notif.message, notif.spinner, notif.type, notif.timeout = f"Week {w_num} scored & brackets updated!", False, "positive", 4.0
                        results_panel.refresh()
                    except Exception as err:
                        notif.message, notif.spinner, notif.type, notif.timeout = f"Error: {err}", False, "negative", 8.0
                    finally:
                        save_btn.props(remove="loading")

                save_btn = ui.button("Save & Process Both Pools", on_click=process_dual_pool_scores, color="primary").classes("w-full mt-3 font-bold")

            sel_week.on_value_change(lambda: results_panel.refresh())
            results_panel()
        with ui.tab_panel(t_deadline).classes("px-0"):
            ui.label("Weekly Auto-Pick Default Teams (Ordered: 1 = Highest Favored)").classes("text-base font-extrabold mb-1")
            def_week_opts = {w: get_week_label(w) for w in range(1, 23)}
            def_week_sel = ui.select(def_week_opts, value=current_week, label="Select Week (Wed-Tue)").classes("w-48 mb-2")
            slot_selects: dict[int, ui.select] = {}
            active_defaults_holder: dict[str, list[str]] = {"teams": []}

            @ui.refreshable
            def default_pick_status():
                w_num = def_week_sel.value
                wk_matches = sorted(
                    [m for m in cache["sched"] if m["week"] == w_num],
                    key=lambda m: (0, str(m["kickoff_time"]), m["id"]) if m.get("kickoff_time") else (1, "", m["id"]),
                )
                req_cnt = get_required_picks(w_num, len(wk_matches))
                all_defs = (
                    supabase.table("default_picks")
                    .select("week, slot, team")
                    .order("week", desc=False)
                    .order("slot", desc=False)
                    .execute()
                    .data or []
                )
                cur_map = {
                    int(d.get("slot") or 1): d["team"].upper().strip()
                    for d in all_defs
                    if int(d["week"]) == w_num and d.get("team")
                }
                prior_weeks = sorted({int(d["week"]) for d in all_defs if int(d["week"]) < w_num}, reverse=True)
                prior_map: dict[int, dict[int, str]] = {}
                for d in all_defs:
                    wk_d = int(d["week"])
                    if wk_d < w_num and d.get("team"):
                        prior_map.setdefault(wk_d, {})[int(d.get("slot") or 1)] = d["team"].upper().strip()

                teams_set = {
                    t.upper()
                    for m in wk_matches
                    for t in (m.get("away_team"), m.get("home_team"))
                    if t and not t.upper().startswith("TBD")
                } or {"SEA"}

                slot_selects.clear()
                resolved_list: list[str] = []
                with ui.row().classes("w-full items-center gap-3 mb-2 flex-wrap"):
                    for sl in range(1, req_cnt + 1):
                        if w_num >= 19 and sl <= len(wk_matches):
                            m_ref = wk_matches[sl - 1]
                            pair_opts = [
                                t.upper()
                                for t in (m_ref.get("away_team"), m_ref.get("home_team"))
                                if t and not t.upper().startswith("TBD")
                            ]
                            opts = sorted(set(pair_opts)) if pair_opts else sorted(teams_set)
                            lbl = f"Default Team {sl} ({m_ref['away_team']} @ {m_ref['home_team']})"
                        else:
                            opts = sorted(teams_set)
                            lbl = f"Default Team {sl}"

                        init_val = cur_map.get(sl)
                        if not init_val:
                            for pw in prior_weeks:
                                cand = prior_map.get(pw, {}).get(sl) or prior_map.get(pw, {}).get(1)
                                if cand and cand not in resolved_list:
                                    init_val = cand
                                    break
                        if not init_val:
                            init_val = next((t for t in opts if t not in resolved_list), opts[0])
                        if init_val not in opts:
                            opts = sorted(set(opts) | {init_val})

                        slot_selects[sl] = ui.select(opts, value=init_val, label=lbl).classes("w-56")
                        resolved_list.append(init_val)

                    def save_default_teams():
                        chosen_vals = [(slot_selects[s].value or "").strip().upper() for s in sorted(slot_selects)]
                        if len(set(chosen_vals)) < len(chosen_vals):
                            ui.notify("Each Default Team slot must be a distinct team.", type="negative")
                            return
                        now_str = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        for s_idx, tm_val in enumerate(chosen_vals, start=1):
                            supabase.table("default_picks").upsert(
                                {"week": w_num, "slot": s_idx, "team": tm_val, "created_at": now_str},
                                on_conflict="week,slot",
                            ).execute()
                        ui.notify(f"Saved Week {w_num} defaults: {', '.join(chosen_vals)}", type="positive")
                        default_pick_status.refresh()
                        missing_picks_preview.refresh()

                    ui.button("Save Week Defaults", on_click=save_default_teams, color="primary").classes("font-bold")

                active_defaults_holder["teams"] = resolved_list
                if len(cur_map) >= req_cnt:
                    summary = ", ".join(f"{s}: {cur_map[s]}" for s in range(1, req_cnt + 1))
                    ui.label(f"Explicitly saved for Week {w_num} — {summary}").classes("text-xs font-bold text-emerald-600 dark:text-emerald-400 mb-2")
                else:
                    ui.label(f"Not all {req_cnt} default slot(s) saved yet for Week {w_num} (active fallback: {', '.join(resolved_list)}).").classes(
                        "text-xs font-bold text-amber-600 dark:text-amber-400 mb-2"
                    )

            default_pick_status()
            ui.separator().classes("my-5")

            with ui.card().classes("w-full p-4 border border-amber-500/40 shadow-none"):
                ui.label("Manual Deadline Lock & Reminder Triggers").classes("text-base font-extrabold mb-2")

                def open_lock_confirm():
                    w_target = def_week_sel.value
                    with ui.dialog() as lock_dlg, ui.card().classes("p-5 max-w-md"):
                        ui.label(f"Run Deadline Lock for {get_week_label(w_target)}?").classes("text-lg font-black")
                        with ui.row().classes("w-full justify-end gap-2 mt-3"):
                            ui.button("Cancel", on_click=lock_dlg.close).props("flat")

                            async def confirm_run_lock():
                                lock_dlg.close()
                                lock_btn.props("loading")
                                notif = ui.notification(f"Running lock for {get_week_label(w_target)}...", spinner=True, timeout=None, type="info")
                                try:
                                    admin_row = next((u for u in cache["users"] if str(u["id"]) == str(user.id)), {})
                                    adm_email = (admin_row.get("email") or getattr(user, "email", "") or "admin@user").strip().lower()
                                    msg = await run.io_bound(execute_manual_deadline_lock, supabase, w_target, adm_email)
                                    cache["picks"] = await run.io_bound(lambda: supabase.table("user_picks").select("*").execute().data or [])
                                    cache["regs"] = await run.io_bound(lambda: supabase.table("tournament_registrations").select("*").execute().data or [])
                                    notif.message, notif.spinner, notif.type, notif.timeout = msg, False, "positive", 6.0
                                    default_pick_status.refresh()
                                    missing_picks_preview.refresh()
                                except Exception as err:
                                    notif.message, notif.spinner, notif.type, notif.timeout = f"Lock failed: {err}", False, "negative", 8.0
                                finally:
                                    lock_btn.props(remove="loading")

                            ui.button("Confirm & Lock Week", on_click=confirm_run_lock, color="amber-8").classes("font-bold text-white")
                    lock_dlg.open()

                def get_missing_email_list() -> list[str]:
                    w_target = def_week_sel.value
                    active_regs = [r for r in cache["regs"] if r.get("is_enrolled") and is_actively_picking(r.get("bracket_status"))]
                    wk_matches = [m for m in cache["sched"] if m["week"] == w_target]
                    req_count = 1 if w_target <= 14 else (2 if w_target <= 18 else max(1, len(wk_matches)))
                    user_email_map = {str(u["id"]): (u.get("email") or "").strip().lower() for u in cache["users"] if u.get("email")}

                    missing_emails = set()
                    for r in active_regs:
                        uid = str(r["user_id"])
                        gtype = r["game_type"]
                        wk_cnt = sum(1 for p in cache["picks"] if str(p["user_id"]) == uid and p["game_type"] == gtype and p["week"] == w_target)
                        if wk_cnt < req_count and user_email_map.get(uid):
                            missing_emails.add(user_email_map[uid])
                    return sorted(missing_emails)

                def copy_missing_emails():
                    w_target = def_week_sel.value
                    emails = get_missing_email_list()
                    if not emails:
                        ui.notify(f"No missing picks for {get_week_label(w_target)}!", type="positive")
                        return
                    ui.clipboard.write(", ".join(emails))
                    ui.notify(f"Copied {len(emails)} missing player email(s) to clipboard!", type="positive", timeout=6000)

                def copy_reminder_body():
                    w_target = def_week_sel.value
                    week_label = get_week_label(w_target)
                    active_defaults = active_defaults_holder["teams"]
                    default_str = ", ".join(active_defaults) if active_defaults else "NONE SET"
                    pick_word = "picks" if len(active_defaults) > 1 or w_target >= 15 else "pick"
                    app_url = os.environ.get("APP_URL", "https://railway.app").rstrip("/")

                    body_txt = (
                        f"You still need to submit your {week_label} {pick_word} for the Loser Pool.\n\n"
                        f"You have until Sunday at NOON ET (or by kickoff of an earlier game) to avoid being given your BYE (if available) "
                        f"or the highest favored/ranked team(s) that still have yet to play this week: {default_str}.\n\n"
                        f"Submit your {pick_word} now: \n\n{app_url}\n"
                    )
                    ui.clipboard.write(body_txt)
                    ui.notify(f"Copied {week_label} reminder body to clipboard!", type="positive", timeout=5000)

                with ui.row().classes("items-center gap-3 flex-wrap"):
                    lock_btn = ui.button("Run Deadline Lock Now", icon="lock_clock", on_click=open_lock_confirm, color="amber-8").classes("font-bold text-white")
                    ui.button("Copy Missing Player Emails", icon="content_copy", on_click=copy_missing_emails, color="primary").classes("font-bold")
                    ui.button("Copy Reminder Message", icon="content_copy", on_click=copy_reminder_body, color="primary").classes("font-bold")

            ui.separator().classes("my-5")

            @ui.refreshable
            def missing_picks_preview():
                w_target = def_week_sel.value
                user_name_map = {
                    str(u["id"]): f"{u.get('username') or 'Unknown'} ({u.get('first_name') or ''} {u.get('last_name') or ''})".strip()
                    for u in cache["users"]
                }
                active_regs = [r for r in cache["regs"] if r.get("is_enrolled") and is_actively_picking(r.get("bracket_status"))]
                wk_matches = [m for m in cache["sched"] if m["week"] == w_target]
                req_count = get_required_picks(w_target, len(wk_matches))
                active_defaults = active_defaults_holder["teams"]

                def get_pool_missing(pool_name: str):
                    missing_list = []
                    for r in [x for x in active_regs if x.get("game_type") == pool_name]:
                        uid = str(r["user_id"])
                        u_picks = [p for p in cache["picks"] if str(p["user_id"]) == uid and p["game_type"] == pool_name]
                        u_wk_picks = [p for p in u_picks if p["week"] == w_target]
                        missing_slots = req_count - len(u_wk_picks)
                        if missing_slots <= 0:
                            continue

                        already_wk = {
                            (p.get("team_picked") or "").replace("_SO", "").upper().strip()
                            for p in u_wk_picks
                        }
                        bye_used = any((p.get("team_picked") or "").upper().strip() == "BYE" for p in u_picks)

                        planned = []
                        used_bye_in_preview = False
                        for _ in range(missing_slots):
                            if not bye_used:
                                planned.append("BYE")
                                already_wk.add("BYE")
                                bye_used = True
                                used_bye_in_preview = True
                                continue
                            nxt = next((t for t in active_defaults if t not in already_wk), None)
                            if nxt:
                                planned.append(f"Default ({nxt})")
                                already_wk.add(nxt)
                            else:
                                planned.append("NO_PICK")

                        missing_list.append({
                            "name": user_name_map.get(uid, uid),
                            "outcome": " + ".join(planned),
                            "is_bye": used_bye_in_preview,
                        })
                    return sorted(missing_list, key=lambda x: x["name"].lower())

                main_missing, sc_missing = get_pool_missing("Main"), get_pool_missing("2nd_Chance")
                ui.label(f"Missing Picks & Auto-Assign Preview ({get_week_label(w_target)})").classes("text-base font-extrabold mb-2")

                with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 gap-4"):
                    for title, items, accent in [("Main Pool", main_missing, "border-blue-500/40"), ("2nd Chance Pool", sc_missing, "border-amber-500/40")]:
                        with ui.card().classes(f"w-full p-3 border {accent} shadow-none"):
                            with ui.row().classes("w-full items-center justify-between mb-2 pb-1 border-b border-slate-200 dark:border-slate-700"):
                                ui.label(title).classes("text-sm font-extrabold")
                                ui.badge(f"{len(items)} Missing", color="primary" if items else "positive").classes("text-xs font-bold")
                            if not items:
                                ui.label("All active players have submitted picks!").classes("text-xs opacity-70 italic py-1")
                            else:
                                with ui.column().classes("w-full gap-1.5"):
                                    for entry in items:
                                        with ui.row().classes("w-full items-center justify-between gap-2 text-xs"):
                                            ui.label(entry["name"]).classes("font-semibold truncate")
                                            ui.badge(entry["outcome"], color="green" if entry["is_bye"] else "amber-8").classes("text-[10px] font-bold shrink-0")

            def_week_sel.on_value_change(lambda: (default_pick_status.refresh(), missing_picks_preview.refresh()))
            missing_picks_preview()

        # ================================================================
        # TAB 3: CSV IMPORT (PICKS, NFL SCHEDULE, & PLAYERS)
        # ================================================================
        with ui.tab_panel(t_csv).classes("px-0"):
            async def read_csv_upload(e) -> str:
                raw_bytes = b""
                if hasattr(e, "content") and e.content is not None:
                    e.content.seek(0)
                    data = e.content.read()
                    raw_bytes = await data if hasattr(data, "__await__") else data
                elif hasattr(e, "file") and e.file is not None:
                    data = e.file.read()
                    raw_bytes = await data if hasattr(data, "__await__") else data
                if not raw_bytes:
                    raise ValueError("Uploaded file arrived empty (0 bytes).")
                return raw_bytes.decode("utf-8-sig")

            with ui.grid().classes("w-full grid-cols-1 md:grid-cols-3 gap-4 items-stretch"):
                with ui.card().classes("w-full h-full flex flex-col justify-between p-4 border border-slate-300 dark:border-slate-700 shadow-none"):
                    ui.label("Upload Picks CSV").classes("text-base font-extrabold mb-1")
                    ui.label("Columns: season (opt), game_type, email, week, team_picked, pick_state, bracket_status (opt), money_won (opt)").classes("text-xs opacity-75 mb-3")
                    picks_lbl = ui.label("Ready").classes("text-xs font-bold text-blue-600 dark:text-blue-400 mt-2")

                    async def on_picks_csv(e):
                        picks_lbl.text = "Processing..."
                        try:
                            text = await read_csv_upload(e)
                            admin_row = next((u for u in cache["users"] if str(u["id"]) == str(user.id)), {})
                            adm_email = (admin_row.get("email") or getattr(user, "email", "") or "admin@user").strip().lower()
                            csv_actor = f"{adm_email} (CSV Upload)"

                            def run_imp():
                                reader = csv.DictReader(io.StringIO(text))
                                reader.fieldnames = [h.strip().lower() for h in (reader.fieldnames or [])]
                                email_map = {u["email"].strip().lower(): str(u["id"]) for u in cache["users"] if u.get("email")}
                                reg_status_map = {
                                    (str(r["user_id"]), int(r.get("season") or CURRENT_SEASON), r["game_type"]): r
                                    for r in cache["all_regs"]
                                }
                                games_per_wk = {}
                                for s in cache["sched"]:
                                    games_per_wk[int(s["week"])] = games_per_wk.get(int(s["week"]), 0) + 1

                                all_db_picks = supabase.table("user_picks").select("user_id, season, game_type, week, team_picked").limit(10000).execute().data or []
                                existing_keys = set()
                                slot_counts = {}
                                for p in all_db_picks:
                                    k_uid = str(p["user_id"])
                                    k_s = int(p.get("season") or CURRENT_SEASON)
                                    k_gt = p["game_type"]
                                    k_wk = int(p["week"])
                                    k_tm = (p["team_picked"] or "").strip().upper()
                                    existing_keys.add((k_uid, k_s, k_gt, k_wk, k_tm))
                                    slot_counts[(k_uid, k_s, k_gt, k_wk)] = slot_counts.get((k_uid, k_s, k_gt, k_wk), 0) + 1

                                email_norm = {
                                    "jack_wood@yahoo.com": "jackwood1@gmail.com",
                                    "jesse.beckwith@consolidated.com": "jesse.beckwith@fidium.com",
                                    "murph5lax@hotmail.com": "murph5puck@gmail.com",
                                    "lynchworksconstruction@gmail.com": "jlynch43073@gmail.com",
                                    "amatos@olympiasports.net": "matos.adam@yahoo.com",
                                }
                                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                                ins, rejected = [], []
                                for row_idx, row in enumerate(reader, start=2):
                                    raw_em_in = (row.get("email") or "").strip().lower()
                                    raw_em = email_norm.get(raw_em_in, raw_em_in)
                                    uid = email_map.get(raw_em)
                                    raw_s = (row.get("season") or "").strip()
                                    wk_season = int(raw_s) if raw_s else CURRENT_SEASON
                                    gtype = "2nd_Chance" if (row.get("game_type") or "").strip().lower() in ["2nd_chance", "2nd chance", "2ndchance"] else "Main"
                                    wk = int(str(row["week"]).strip())
                                    tm = str(row["team_picked"]).strip().upper()
                                    st = (row.get("pick_state") or "Finalized").strip()
                                    opt_b_status = (row.get("bracket_status") or "").strip()
                                    raw_money = (row.get("money_won") or "").replace("$", "").replace(",", "").strip()
                                    opt_payout = float(raw_money) if raw_money else None

                                    if not uid and raw_em and "@" in raw_em and wk_season < CURRENT_SEASON:
                                        # Auto-create user account for historical alumni who didn't play in CURRENT_SEASON
                                        std_pwd = f"Loser{datetime.datetime.now().year}!"
                                        try:
                                            auth_res = supabase.auth.admin.create_user({
                                                "email": raw_em,
                                                "password": std_pwd,
                                                "email_confirm": True,
                                            })
                                            uid = str(auth_res.user.id)
                                        except Exception:
                                            all_auth = supabase.auth.admin.list_users()
                                            matched = next((au for au in all_auth if (getattr(au, "email", "") or "").lower() == raw_em), None)
                                            if matched:
                                                uid = str(matched.id)

                                        if uid:
                                            email_prefix = next(iter(raw_em.split("@")), "Player")
                                            opt_uname = (row.get("username") or "").strip() or email_prefix
                                            opt_fn = (row.get("first_name") or "").strip()
                                            opt_ln = (row.get("last_name") or "").strip()
                                            supabase.table("users").upsert({
                                                "id": uid,
                                                "email": raw_em,
                                                "username": opt_uname,
                                                "first_name": opt_fn,
                                                "last_name": opt_ln,
                                                "alert_personal_topic": f"nflloserpool-{uid[:8]}",
                                                "alert_email": True,
                                                "alert_sms": False,
                                                "is_admin": False,
                                                "first_login_complete": False,
                                            }).execute()
                                            email_map[raw_em] = uid

                                    if not uid:
                                        rejected.append(f"Row {row_idx} ({raw_em or 'no email'} - {wk_season} Wk {wk} {tm}): Email not found.")
                                        continue

                                    reg_row = reg_status_map.get((uid, wk_season, gtype))
                                    if wk_season < CURRENT_SEASON:
                                        # Auto-create or update historical registration row
                                        if not reg_row:
                                            new_reg_payload = {
                                                "user_id": uid,
                                                "season": wk_season,
                                                "game_type": gtype,
                                                "is_enrolled": True,
                                                "is_paid": True,
                                                "bracket_status": opt_b_status if opt_b_status in ALL_BRACKET_STATUSES else "Eliminated",
                                                "payout_won": opt_payout,
                                            }
                                            ins_reg = supabase.table("tournament_registrations").insert(new_reg_payload).execute().data or []
                                            reg_row = next(iter(ins_reg), new_reg_payload)
                                            reg_status_map[(uid, wk_season, gtype)] = reg_row
                                        elif opt_b_status in ALL_BRACKET_STATUSES or opt_payout is not None:
                                            upd_reg = {}
                                            if opt_b_status in ALL_BRACKET_STATUSES:
                                                upd_reg["bracket_status"] = opt_b_status
                                            if opt_payout is not None:
                                                upd_reg["payout_won"] = opt_payout
                                            if upd_reg and reg_row.get("id"):
                                                supabase.table("tournament_registrations").update(upd_reg).eq("id", reg_row["id"]).execute()
                                                reg_row.update(upd_reg)
                                    else:
                                        if not reg_row or not reg_row.get("is_enrolled"):
                                            rejected.append(f"Row {row_idx} ({raw_em} - {gtype} Wk {wk} {tm}): Player is not enrolled in {gtype}.")
                                            continue
                                        if reg_row.get("bracket_status") == "Eliminated":
                                            rejected.append(f"Row {row_idx} ({raw_em} - {gtype} Wk {wk} {tm}): Player is already Eliminated in {gtype}.")
                                            continue

                                    if (uid, wk_season, gtype, wk, tm) in existing_keys:
                                        rejected.append(f"Row {row_idx} ({raw_em} - {wk_season} {gtype} Wk {wk} {tm}): Duplicate pick already exists.")
                                        continue

                                    req_cnt = get_historical_required_picks(wk_season, wk, games_per_wk.get(wk, 1))
                                    cur_cnt = slot_counts.get((uid, wk_season, gtype, wk), 0)
                                    if cur_cnt >= req_cnt:
                                        rejected.append(f"Row {row_idx} ({raw_em} - {wk_season} {gtype} Wk {wk} {tm}): Already has {cur_cnt}/{req_cnt} required pick(s).")
                                        continue

                                    existing_keys.add((uid, wk_season, gtype, wk, tm))
                                    slot_counts[(uid, wk_season, gtype, wk)] = cur_cnt + 1
                                    ins.append({
                                        "user_id": uid,
                                        "season": wk_season,
                                        "game_type": gtype,
                                        "week": wk,
                                        "team_picked": tm,
                                        "pick_state": st,
                                        "submitted_by": csv_actor,
                                        "submitted_at": now_iso,
                                        "modified_by": csv_actor,
                                        "modified": now_iso,
                                    })
                                if ins:
                                    supabase.table("user_picks").upsert(
                                        ins,
                                        on_conflict="user_id,season,game_type,week,team_picked",
                                        ignore_duplicates=True,
                                    ).execute()
                                cache["users"] = supabase.table("users").select("*").execute().data or []
                                cache["all_regs"] = supabase.table("tournament_registrations").select("*").execute().data or []
                                cache["regs"] = [r for r in cache["all_regs"] if int(r.get("season") or CURRENT_SEASON) == CURRENT_SEASON]
                                cache["picks"] = supabase.table("user_picks").select("*").eq("season", CURRENT_SEASON).execute().data or []
                                return f"Imported {len(ins)} picks ({len(rejected)} rejected).", rejected

                            summary_txt, rejected_list = await run.io_bound(run_imp)
                            picks_lbl.text = summary_txt
                            if rejected_list:
                                with ui.dialog() as rej_dlg, ui.card().classes("w-full max-w-lg p-5"):
                                    ui.label(f"CSV Upload: {len(rejected_list)} Pick(s) Rejected").classes("text-base font-black text-red-600 mb-2")
                                    with ui.scroll_area().classes("w-full max-h-64 border border-slate-200 dark:border-slate-700 rounded p-2.5"):
                                        for item in rejected_list:
                                            ui.label(f"• {item}").classes("text-xs mb-1")
                                    with ui.row().classes("w-full justify-end mt-3"):
                                        ui.button("Close", on_click=rej_dlg.close, color="primary").props("dense")
                                rej_dlg.open()
                        except Exception as err:
                            picks_lbl.text = f"Error: {err}"

                    ui.upload(on_upload=on_picks_csv, auto_upload=True).props("accept=.csv").classes("w-full")
                with ui.card().classes("w-full h-full flex flex-col justify-between p-4 border border-slate-300 dark:border-slate-700 shadow-none"):
                    ui.label("Import NFL Schedule").classes("text-base font-extrabold mb-1")
                    ui.label("Columns: week, away_team, home_team, kickoff_time").classes("text-xs opacity-75 mb-3")
                    sched_lbl = ui.label("Ready").classes("text-xs font-bold text-blue-600 dark:text-blue-400 mt-2")

                    async def on_sched_csv(e):
                        sched_lbl.text = "Processing..."
                        try:
                            text = await read_csv_upload(e)
                            def run_imp():
                                reader = csv.DictReader(io.StringIO(text))
                                reader.fieldnames = [h.strip().lower() for h in (reader.fieldnames or [])]
                                rows = []
                                for row in reader:
                                    wk = int(str(row["week"]).strip())
                                    aw = str(row["away_team"]).strip().upper()
                                    hm = str(row["home_team"]).strip().upper()
                                    ko = (row.get("kickoff_time") or "").strip() or None
                                    supabase.table("nfl_schedule").delete().eq("week", wk).eq("away_team", aw).eq("home_team", hm).execute()
                                    rows.append({"week": wk, "away_team": aw, "home_team": hm, "kickoff_time": ko})
                                if rows:
                                    supabase.table("nfl_schedule").insert(rows).execute()
                                cache["sched"] = supabase.table("nfl_schedule").select("*").execute().data or []
                                return f"Imported {len(rows)} matchups."
                            sched_lbl.text = await run.io_bound(run_imp)
                        except Exception as err:
                            sched_lbl.text = f"Error: {err}"

                    ui.upload(on_upload=on_sched_csv, auto_upload=True).props("accept=.csv").classes("w-full")

                with ui.card().classes("w-full h-full flex flex-col justify-between p-4 border border-slate-300 dark:border-slate-700 shadow-none"):
                    ui.label("Import Players").classes("text-base font-extrabold mb-1")
                    ui.label("Columns: username, first_name, last_name, email, cell_phone, is_admin, main_enrolled, main_paid, second_enrolled, second_paid, notes, temporary_password").classes("text-[11px] opacity-75 mb-3")
                    ply_lbl = ui.label("Ready").classes("text-xs font-bold text-blue-600 dark:text-blue-400 mt-2")

                    async def on_players_csv(e):
                        ply_lbl.text = "Processing..."
                        try:
                            text = await read_csv_upload(e)
                            def parse_bool(val) -> bool:
                                return str(val or "").strip().lower() in ["1", "true", "yes", "y", "x"]

                            def run_imp():
                                reader = csv.DictReader(io.StringIO(text))
                                reader.fieldnames = [h.strip().lower() for h in (reader.fieldnames or [])]
                                existing_by_email = {u["email"].strip().lower(): str(u["id"]) for u in cache["users"] if u.get("email")}
                                created, updated = 0, 0
                                for row in reader:
                                    em = (row.get("email") or "").strip().lower()
                                    if not em:
                                        continue
                                    uid = existing_by_email.get(em)

                                    is_brand_new = not bool(uid)
                                    if is_brand_new:
                                        pwd = (row.get("temporary_password") or "").strip() or f"Loser{datetime.datetime.now().year}!"
                                        auth_res = supabase.auth.admin.create_user({"email": em, "password": pwd, "email_confirm": True})
                                        uid = str(auth_res.user.id)
                                        created += 1
                                    else:
                                        updated += 1

                                    email_prefix = next(iter(em.split("@")), "Player")
                                    user_payload = {
                                        "id": uid,
                                        "email": em,
                                        "username": (row.get("username") or email_prefix).strip(),
                                        "first_name": (row.get("first_name") or "").strip(),
                                        "last_name": (row.get("last_name") or "").strip(),
                                        "cell_phone": (row.get("cell_phone") or "").strip(),
                                        "alert_personal_topic": f"nflloserpool-{uid[:8]}",
                                        "is_admin": parse_bool(row.get("is_admin")),
                                        "notes": (row.get("notes") or "").strip(),
                                    }
                                    if is_brand_new:
                                        user_payload["first_login_complete"] = False

                                    supabase.table("users").upsert(user_payload).execute()

                                    for gtype, enr_col, paid_col in [("Main", "main_enrolled", "main_paid"), ("2nd_Chance", "second_enrolled", "second_paid")]:
                                        is_enr, is_pd = parse_bool(row.get(enr_col)), parse_bool(row.get(paid_col))
                                        ex_reg = supabase.table("tournament_registrations").select("id").eq("user_id", uid).eq("game_type", gtype).execute().data or []
                                        if ex_reg:
                                            supabase.table("tournament_registrations").update({"is_enrolled": is_enr, "is_paid": is_pd}).eq("id", next(iter(ex_reg))["id"]).execute()
                                        else:
                                            supabase.table("tournament_registrations").insert({"user_id": uid, "game_type": gtype, "is_enrolled": is_enr, "is_paid": is_pd, "bracket_status": "Loser Bracket"}).execute()

                                cache["users"] = supabase.table("users").select("*").execute().data or []
                                cache["regs"] = supabase.table("tournament_registrations").select("*").execute().data or []
                                return f"Created {created}, updated {updated} players."
                            ply_lbl.text = await run.io_bound(run_imp)
                        except Exception as err:
                            ply_lbl.text = f"Error: {err}"

                    ui.upload(on_upload=on_players_csv, auto_upload=True).props("accept=.csv").classes("w-full")

            with ui.card().classes("w-full p-4 mt-4 border border-amber-500/40 shadow-none"):
                ui.label("Convert Historical Excel (.xlsx) to Picks CSV").classes("text-base font-extrabold mb-1")
                ui.label("Upload your old Excel workbook (red cells = Incorrect, green cells = Correct) to automatically generate and download a ready-to-verify Picks CSV.").classes("text-xs opacity-75 mb-3")
                with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                    conv_season_in = ui.number("Season Year", value=2025, min=2009, max=2030, precision=0).props("dense outlined").classes("w-36")
                    conv_lbl = ui.label("Ready").classes("text-xs font-bold text-amber-600 dark:text-amber-400")

                async def on_xlsx_convert(e):
                    conv_lbl.text = "Converting workbook..."
                    try:
                        raw_bytes = b""
                        if hasattr(e, "content") and e.content is not None:
                            e.content.seek(0)
                            data = e.content.read()
                            raw_bytes = await data if hasattr(data, "__await__") else data
                        elif hasattr(e, "file") and e.file is not None:
                            data = e.file.read()
                            raw_bytes = await data if hasattr(data, "__await__") else data
                        if not raw_bytes:
                            raise ValueError("Uploaded .xlsx arrived empty.")

                        target_yr = int(conv_season_in.value or 2025)

                        def build_csv_from_xlsx():
                            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
                            team_norm = {"TAM": "TB", "WSH": "WAS", "JAC": "JAX", "LA": "LAR"}
                            email_norm = {
                                "jack_wood@yahoo.com": "jackwood1@gmail.com",
                                "jesse.beckwith@consolidated.com": "jesse.beckwith@fidium.com",
                                "murph5lax@hotmail.com": "murph5puck@gmail.com",
                                "lynchworksconstruction@gmail.com": "jlynch43073@gmail.com",
                                "amatos@olympiasports.net": "matos.adam@yahoo.com",
                            }

                            def is_red_rgb(color_obj) -> bool:
                                if not color_obj:
                                    return False
                                rgb = str(getattr(color_obj, "rgb", "") or "").upper()
                                if len(rgb) >= 6 and all(ch in "0123456789ABCDEF" for ch in rgb[-6:]):
                                    r_v, g_v, b_v = int(rgb[-6:-4], 16), int(rgb[-4:-2], 16), int(rgb[-2:], 16)
                                    return r_v > 165 and g_v < 130 and b_v < 130
                                return False

                            def is_incorrect_cell(cell) -> bool:
                                fill = cell.fill
                                if fill and fill.fill_type and is_red_rgb(fill.start_color):
                                    return True
                                font = cell.font
                                if font and is_red_rgb(font.color):
                                    return True
                                return False

                            def build_sheet_col_map(ws) -> dict[int, int]:
                                """Reads the Player / Email / Wk 1..SB header row dynamically for any historical season layout."""
                                playoff_map_18 = {"WC": 19, "WILD CARD": 19, "DIV": 20, "DIVISIONAL": 20, "CONF": 21, "CONFERENCE": 21, "SB": 22, "SUPER BOWL": 22}
                                playoff_map_17 = {"WC": 18, "WILD CARD": 18, "DIV": 19, "DIVISIONAL": 19, "CONF": 20, "CONFERENCE": 20, "SB": 21, "SUPER BOWL": 21}
                                p_map = playoff_map_17 if target_yr <= 2020 else playoff_map_18

                                for r_i in range(1, min(60, ws.max_row + 1)):
                                    c1 = str(ws.cell(r_i, 1).value or "").strip().lower()
                                    c2 = str(ws.cell(r_i, 2).value or "").strip().lower()
                                    if c1 == "player" and c2 == "email":
                                        col_map: dict[int, int] = {}
                                        last_wk: int | None = None
                                        for c_i in range(5, ws.max_column + 1):
                                            hdr = str(ws.cell(r_i, c_i).value or "").strip().upper()
                                            if hdr.startswith("WK"):
                                                num_m = re.search(r"(\d+)", hdr)
                                                if num_m:
                                                    last_wk = int(num_m.group(1))
                                                    col_map[c_i] = last_wk
                                            elif hdr in p_map:
                                                last_wk = p_map[hdr]
                                                col_map[c_i] = last_wk
                                            elif not hdr and last_wk is not None:
                                                # Inherit preceding week across merged/multi-pick columns
                                                col_map[c_i] = last_wk
                                        if col_map:
                                            return col_map

                                # Fallback if header row wasn't matched
                                return {5 + i: 1 + i for i in range(18)}

                            def parse_podium_note(row_vals: list) -> tuple[str, str]:
                                joined = " ".join(str(v or "") for v in row_vals)
                                money_m = re.search(r"\$([0-9]+(?:\.[0-9]+)?)", joined)
                                money_str = money_m.group(1) if money_m else ""
                                for label in [
                                    "1st, 2nd, & 3rd Place Loser",
                                    "1st & 2nd Place Loser",
                                    "2nd & 3rd Place Loser",
                                    "1st Place Loser",
                                    "2nd Place Loser",
                                    "3rd Place Loser",
                                ]:
                                    if label.lower() in joined.lower():
                                        return label, money_str
                                return "Eliminated", money_str

                            out_rows = []
                            for idx_ws, game_type in [(0, "Main"), (1, "2nd_Chance")]:
                                if idx_ws >= len(wb.worksheets):
                                    continue
                                ws = wb.worksheets[idx_ws]
                                col_to_week = build_sheet_col_map(ws)
                                for r_idx in range(1, ws.max_row + 1):
                                    raw_email = str(ws.cell(r_idx, 2).value or "").strip().lower()
                                    email = email_norm.get(raw_email, raw_email)
                                    if "@" not in email:
                                        continue
                                    row_vals = [ws.cell(r_idx, c).value for c in range(1, ws.max_column + 1)]
                                    b_status, money_won = parse_podium_note(row_vals)

                                    for col_idx, wk_num in col_to_week.items():
                                        cell = ws.cell(r_idx, col_idx)
                                        raw_pick = str(cell.value or "").strip().upper()
                                        if not raw_pick or raw_pick in ("-", "—") or "PLACE" in raw_pick or "$" in raw_pick or len(raw_pick) > 6:
                                            continue
                                        is_so = "*" in raw_pick
                                        clean_tm = raw_pick.replace("*", "").strip()
                                        clean_tm = team_norm.get(clean_tm, clean_tm)
                                        if is_so:
                                            clean_tm = f"{clean_tm}_SO"

                                        pick_state = "Incorrect" if is_incorrect_cell(cell) else "Correct"
                                        out_rows.append([target_yr, game_type, email, wk_num, clean_tm, pick_state, b_status, money_won])

                            buf = io.StringIO()
                            writer = csv.writer(buf)
                            writer.writerow(["season", "game_type", "email", "week", "team_picked", "pick_state", "bracket_status", "money_won"])
                            writer.writerows(out_rows)
                            return buf.getvalue(), len(out_rows)

                        csv_out, total_cnt = await run.io_bound(build_csv_from_xlsx)
                        fname = f"{target_yr}_historical_picks.csv"
                        ui.download(csv_out.encode("utf-8"), filename=fname)
                        conv_lbl.text = f"Converted {total_cnt} rows -> downloaded {fname}!"
                    except Exception as err:
                        conv_lbl.text = f"Convert error: {err}"

                ui.upload(on_upload=on_xlsx_convert, auto_upload=True).props("accept=.xlsx").classes("w-full mt-2")

        # ================================================================
        # TAB 4: REGISTRATIONS (PENDING REQUESTS TOP, WINDOWS BELOW)
        # ================================================================
        with ui.tab_panel(t_reg).classes("px-0"):
            def handle_approve_click(req_obj: dict):
                try:
                    clean_em = (req_obj.get("email") or "").strip().lower()
                    email_prefix = next(iter(clean_em.split("@")), "Player")
                    clean_un = (req_obj.get("username") or email_prefix).strip()
                    target_uid = req_obj.get("user_id")

                    if not target_uid:
                        existing_u = supabase.table("users").select("id").eq("email", clean_em).execute().data or []
                        first_u = next(iter(existing_u), {})
                        if first_u:
                            target_uid = str(first_u["id"])
                        else:
                            temp_pwd = f"Loser{datetime.datetime.now().year}!"
                            try:
                                auth_res = supabase.auth.admin.create_user({"email": clean_em, "password": temp_pwd, "email_confirm": True})
                                target_uid = str(auth_res.user.id)
                            except Exception:
                                all_auth = supabase.auth.admin.list_users()
                                matched = next((au for au in all_auth if (getattr(au, "email", "") or "").lower() == clean_em), None)
                                if not matched:
                                    raise
                                target_uid = str(matched.id)
                                supabase.auth.admin.update_user_by_id(target_uid, {"password": temp_pwd, "email_confirm": True})

                            supabase.table("users").upsert({
                                "id": target_uid,
                                "email": clean_em,
                                "username": clean_un,
                                "first_name": (req_obj.get("first_name") or "").strip(),
                                "last_name": (req_obj.get("last_name") or "").strip(),
                                "cell_phone": (req_obj.get("cell_phone") or "").strip(),
                                "alert_personal_topic": f"nflloserpool-{target_uid[:8]}",
                                "alert_email": True,
                                "alert_sms": False,
                                "is_admin": False,
                                "first_login_complete": False,
                            }).execute()

                    existing_reg = supabase.table("tournament_registrations").select("id").eq("user_id", target_uid).eq("game_type", req_obj["game_type"]).execute().data or []
                    if existing_reg:
                        supabase.table("tournament_registrations").update({"is_enrolled": True, "bracket_status": "Loser Bracket"}).eq("id", next(iter(existing_reg))["id"]).execute()
                    else:
                        supabase.table("tournament_registrations").insert({"user_id": target_uid, "game_type": req_obj["game_type"], "is_enrolled": True, "is_paid": False, "bracket_status": "Loser Bracket"}).execute()

                    supabase.table("enrollment_requests").update({"status": "Approved", "user_id": target_uid}).eq("id", req_obj["id"]).execute()
                    cache["users"] = supabase.table("users").select("*").execute().data or []
                    cache["regs"] = supabase.table("tournament_registrations").select("*").execute().data or []

                    ui.notify(f"Approved {clean_un}! Copy their welcome info in User Management.", type="positive", timeout=6000)
                    pending_requests_panel.refresh()
                    if "roster" in refresh_hooks:
                        refresh_hooks["roster"]()
                except Exception as err:
                    ui.notify(f"Approval error: {err}", type="negative", timeout=10000)

            def handle_decline_click(req_obj: dict):
                try:
                    supabase.table("enrollment_requests").update({"status": "Declined"}).eq("id", req_obj["id"]).execute()
                    ui.notify(f"Declined {req_obj.get('username') or 'Player'}.", type="info")
                    pending_requests_panel.refresh()
                except Exception as err:
                    ui.notify(f"Decline error: {err}", type="negative", timeout=10000)
            @ui.refreshable
            def pending_requests_panel():
                reqs = supabase.table("enrollment_requests").select("*").eq("status", "Pending").order("created_at", desc=False).execute().data or []
                cnt = len(reqs)
                reg_tab_badge.text = str(cnt)
                reg_tab_badge.classes(remove="hidden") if cnt > 0 else reg_tab_badge.classes(add="hidden")
                ui.label(f"Pending Join Requests ({cnt})").classes("text-base font-extrabold mb-2")

                if not reqs:
                    ui.label("No pending join requests right now.").classes("text-xs opacity-70 italic mb-2")
                    return

                email_to_uid = {
                    (u.get("email") or "").strip().lower(): str(u["id"])
                    for u in cache["users"] if u.get("email")
                }
                enrolled_pairs = {
                    (str(r["user_id"]), r["game_type"])
                    for r in cache["regs"] if r.get("is_enrolled")
                }

                for rq in reqs:
                    gtype = rq["game_type"]
                    uname = rq.get("username") or "Player"
                    email = (rq.get("email") or "").strip().lower()
                    full_nm = f"{rq.get('first_name') or ''} {rq.get('last_name') or ''}".strip()
                    matched_uid = str(rq["user_id"]) if rq.get("user_id") else email_to_uid.get(email)
                    is_new_acct = not bool(matched_uid)
                    is_duplicate_enrolled = bool(matched_uid and (matched_uid, gtype) in enrolled_pairs)

                    card_border = "border-red-500/50" if is_duplicate_enrolled else "border-blue-500/40"
                    with ui.card().classes(f"w-full p-3 mb-2 border {card_border} shadow-none"):
                        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                            with ui.column().classes("gap-0.5"):
                                with ui.row().classes("items-center gap-2 flex-wrap"):
                                    ui.label(uname).classes("text-sm font-extrabold")
                                    ui.badge(gtype.replace("_", " "), color="amber-8" if gtype == "2nd_Chance" else "primary").classes("text-[10px] font-bold")
                                    if is_duplicate_enrolled:
                                        ui.badge("ALREADY ENROLLED (DUPLICATE)", color="red").classes("text-[10px] font-bold")
                                    elif is_new_acct:
                                        ui.badge("NEW ACCOUNT", color="purple").classes("text-[10px] font-bold")
                                ui.label(f"{email}  •  {full_nm or 'No name'}  •  {rq.get('cell_phone') or 'No phone'}").classes("text-xs opacity-80")

                            with ui.row().classes("items-center gap-2"):
                                ui.button(
                                    "Approve",
                                    on_click=lambda _e, r=rq: handle_approve_click(r),
                                    color="positive" if not is_duplicate_enrolled else "grey-5",
                                ).props(f"{'disable' if is_duplicate_enrolled else ''} size=sm").classes("font-bold")
                                ui.button("Decline", on_click=lambda _e, r=rq: handle_decline_click(r), color="red").props("outline size=sm")

            pending_requests_panel()
            ui.separator().classes("my-4")
            ui.label("Self-Enrollment Registration Windows (Eastern Time)").classes("text-base font-extrabold mb-1")
            ui.label("Controls when the Request to Join button appears on the Login screen and un-enrolled Picks tabs.").classes("text-xs opacity-75 mb-3")

            win_rows = supabase.table("registration_windows").select("*").execute().data or []
            win_map = {r["game_type"]: r for r in win_rows}

            with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 gap-4"):
                for gtype, label_title, default_open, default_close in [
                    ("Main", "Main Pool (Default: 6 Wks Pre-Season)", "2026-07-29 00:00", "2026-09-13 12:00"),
                    ("2nd_Chance", "2nd Chance Pool (Default: 2 Wks Pre-Start)", "2026-09-30 00:00", "2026-10-19 12:00"),
                ]:
                    existing_w = win_map.get(gtype)
                    open_str, close_str = default_open, default_close
                    if existing_w:
                        try:
                            o_dt = datetime.datetime.fromisoformat(str(existing_w["opens_at"]).replace("Z", "+00:00")).astimezone(ET_ZONE)
                            c_dt = datetime.datetime.fromisoformat(str(existing_w["closes_at"]).replace("Z", "+00:00")).astimezone(ET_ZONE)
                            open_str, close_str = o_dt.strftime("%Y-%m-%d %H:%M"), c_dt.strftime("%Y-%m-%d %H:%M")
                        except Exception:
                            pass

                    with ui.card().classes("w-full p-3 border border-slate-300 dark:border-slate-700 shadow-none"):
                        ui.label(label_title).classes("text-sm font-extrabold mb-2")
                        op_in = ui.input("Opens At (YYYY-MM-DD HH:MM ET)", value=open_str).classes("w-full mb-2")
                        cl_in = ui.input("Closes At (YYYY-MM-DD HH:MM ET)", value=close_str).classes("w-full mb-2")

                        def save_window(gt=gtype, o_box=op_in, c_box=cl_in):
                            try:
                                o_et = datetime.datetime.strptime(o_box.value.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=ET_ZONE)
                                c_et = datetime.datetime.strptime(c_box.value.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=ET_ZONE)
                                admin_row = next((u for u in cache["users"] if str(u["id"]) == str(user.id)), {})
                                adm_email = (admin_row.get("email") or getattr(user, "email", "") or "admin@user").strip().lower()
                                supabase.table("registration_windows").upsert({
                                    "game_type": gt,
                                    "opens_at": o_et.astimezone(datetime.timezone.utc).isoformat(),
                                    "closes_at": c_et.astimezone(datetime.timezone.utc).isoformat(),
                                    "modified_by": f"{adm_email} (Admin)",
                                }).execute()
                                ui.notify(f"Saved {gt.replace('_', ' ')} registration window!", type="positive")
                                if "roster" in refresh_hooks:
                                    refresh_hooks["roster"]()
                            except Exception as err:
                                ui.notify(f"Invalid date format (use YYYY-MM-DD HH:MM): {err}", type="negative")

                        ui.button("Save Window", on_click=save_window, color="primary").props("size=sm").classes("font-bold")
        # ================================================================
        # TAB 5: POOL SETUP (PURSES, PAYOUTS & NEXT-YEAR SIDE CHALLENGES)
        # ================================================================
        with ui.tab_panel(t_setup).classes("px-0"):
            ui.label("Pool Purse, Payouts & Header Configuration").classes("text-base font-extrabold mb-1")
            ui.label("These settings drive the top banner across all pages and calculate per-player payout amounts on podium brackets.").classes("text-xs opacity-75 mb-3")

            admin_row = next((u for u in cache["users"] if str(u["id"]) == str(user.id)), {})
            adm_email = (admin_row.get("email") or getattr(user, "email", "") or "admin@user").strip().lower()

            with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 gap-4 mb-6"):
                for gtype, title_lbl, accent in [
                    ("Main", "Main Pool Settings", "border-blue-500/40"),
                    ("2nd_Chance", "2nd Chance Pool Settings", "border-amber-500/40"),
                ]:
                    cfg = get_pool_config(supabase, gtype)
                    with ui.card().classes(f"w-full p-4 border {accent} shadow-none"):
                        ui.label(title_lbl).classes("text-sm font-extrabold mb-2")
                        with ui.grid().classes("w-full grid-cols-2 gap-2 mb-2"):
                            entry_in = ui.number("Entry Fee ($)", value=float(cfg.get("entry_fee") or 25), precision=2).props("dense outlined")
                            purse_in = ui.number("Total Purse ($)", value=float(cfg.get("total_purse") or (650 if gtype == "2nd_Chance" else 1850)), precision=2).props("dense outlined")
                            p1_in = ui.number("1st Place ($)", value=float(cfg.get("first_place_payout") or 0), precision=2).props("dense outlined")
                            p2_in = ui.number("2nd Place ($)", value=float(cfg.get("second_place_payout") or 0), precision=2).props("dense outlined")
                            p3_in = ui.number("3rd Place ($)", value=float(cfg.get("third_place_payout") or 0), precision=2).props("dense outlined")
                            admin_fee_in = ui.number("Admin/Hosting Fee ($/entry)", value=float(cfg.get("admin_fee_per_player") or 0), precision=2).props("dense outlined")
                        side_en_chk = ui.checkbox("Enable Weekly Side Challenges (Next Year — Admin Preview Only)", value=bool(cfg.get("enable_weekly_challenges", False))).classes("text-xs font-bold mb-1")
                        side_per_in = ui.number("Weekly Challenge Base ($/entry/wk)", value=float(cfg.get("weekly_challenge_per_player") or 0), precision=2).props("dense outlined").classes("w-56 mb-2")
                        prev_in = ui.input("Last Year's Losers Banner Line", value=cfg.get("last_year_losers") or "").props("dense outlined").classes("w-full mb-3")

                        def save_pool_setup(
                            gt=gtype,
                            e_box=entry_in,
                            pu_box=purse_in,
                            f1_box=p1_in,
                            f2_box=p2_in,
                            f3_box=p3_in,
                            af_box=admin_fee_in,
                            sc_chk=side_en_chk,
                            sc_box=side_per_in,
                            pr_box=prev_in,
                        ):
                            supabase.table("pool_settings").upsert({
                                "game_type": gt,
                                "entry_fee": float(e_box.value or 0),
                                "total_purse": float(pu_box.value or 0),
                                "first_place_payout": float(f1_box.value or 0),
                                "second_place_payout": float(f2_box.value or 0),
                                "third_place_payout": float(f3_box.value or 0),
                                "admin_fee_per_player": float(af_box.value or 0),
                                "enable_weekly_challenges": bool(sc_chk.value),
                                "weekly_challenge_per_player": float(sc_box.value or 0),
                                "last_year_losers": (pr_box.value or "").strip(),
                                "modified_by": f"{adm_email} (Admin)",
                            }).execute()
                            ui.notify(f"Saved {gt.replace('_', ' ')} pool settings!", type="positive")

                        ui.button("Save Pool Settings", on_click=save_pool_setup, color="primary").props("dense").classes("font-bold")

            ui.separator().classes("my-4")
            ui.label("Weekly Side Challenges Framework (Admin Setup — Hidden from Players)").classes("text-base font-extrabold mb-1")
            ui.label("Configure weekly regular-season side challenges (Weeks 1–18), carryover pools, and challenge winners for next year.").classes("text-xs opacity-75 mb-3")

            with ui.row().classes("w-full items-center gap-3 mb-3 flex-wrap"):
                ch_pool_sel = ui.select(["Main", "2nd_Chance"], value="Main", label="Pool").props("dense outlined").classes("w-40")
                ch_week_sel = ui.select({w: f"Week {w}" for w in range(1, 19)}, value=1, label="Regular Season Week").props("dense outlined").classes("w-44")

            @ui.refreshable
            def side_challenge_editor():
                try:
                    gt = ch_pool_sel.value
                    wk = int(ch_week_sel.value)
                    enr_cnt = sum(1 for r in cache["regs"] if r.get("game_type") == gt and r.get("is_enrolled"))
                    cfg = get_pool_config(supabase, gt)
                    base_per = float(cfg.get("side_challenge_per_entry") or 1.0)
                    default_pot = round(enr_cnt * base_per, 2)

                    try:
                        existing_rows = (
                            supabase.table("weekly_challenges")
                            .select("*")
                            .eq("game_type", gt)
                            .eq("week", wk)
                            .execute()
                            .data or []
                        )
                    except Exception:
                        existing_rows = []
                    row_data = next(iter(existing_rows), {})
                    prompt_in = ui.textarea(
                        "Challenge Prompt / Tiebreaker Rule",
                        value=row_data.get("prompt") or "",
                    ).props(
                        'outlined rows=2 placeholder="e.g., Pick a team that loses by exactly 3 points (Week 18: lowest total points without going under)."'
                    ).classes("w-full mb-2")

                    with ui.row().classes("w-full items-center gap-3 flex-wrap mb-2"):
                        pot_in = ui.number("Week Pot ($)", value=float(row_data.get("pot_amount") if row_data.get("pot_amount") is not None else default_pot), precision=2).props("dense outlined").classes("w-40")
                        carry_in = ui.number("Carryover From Prior Wk ($)", value=float(row_data.get("carryover_in") or 0), precision=2).props("dense outlined").classes("w-48")
                        rolled_chk = ui.checkbox("No Winner — Roll Pot to Next Week", value=bool(row_data.get("rolled_over", False))).classes("text-xs font-bold")

                    user_opts = {"__NONE__": "— None / Unresolved —"} | {
                        str(u["id"]): f"{u.get('username') or 'Player'} ({u.get('email') or ''})"
                        for u in sorted(cache["users"], key=lambda x: (x.get("username") or "").lower())
                    }
                    cur_win_uid = str(row_data.get("winner_user_id") or "")
                    init_win_val = cur_win_uid if cur_win_uid in user_opts else "__NONE__"
                    win_sel = ui.select(user_opts, value=init_win_val, label="Challenge Winner (Optional)").props("dense outlined").classes("w-full max-w-md mb-3")

                    def save_weekly_challenge():
                        chosen_win = win_sel.value if (win_sel.value and win_sel.value != "__NONE__") else None
                        supabase.table("weekly_challenges").upsert(
                            {
                                "game_type": gt,
                                "week": wk,
                                "prompt": (prompt_in.value or "").strip(),
                                "pot_amount": float(pot_in.value or 0),
                                "carryover_in": float(carry_in.value or 0),
                                "rolled_over": bool(rolled_chk.value),
                                "winner_user_id": chosen_win,
                                "modified_by": f"{adm_email} (Admin)",
                            },
                            on_conflict="game_type,week",
                        ).execute()
                        ui.notify(f"Saved {gt.replace('_', ' ')} Week {wk} challenge!", type="positive")

                    ui.button("Save Weekly Challenge", on_click=save_weekly_challenge, color="primary").props("dense").classes("font-bold")
                except Exception as err:
                    ui.label(f"Side Challenge Editor Error: {err}").classes("text-xs font-bold text-red-500")

            ch_pool_sel.on_value_change(lambda: side_challenge_editor.refresh())
            ch_week_sel.on_value_change(lambda: side_challenge_editor.refresh())
            side_challenge_editor()

        # ================================================================
        # TAB 6: USER MANAGEMENT (WITH INLINE MASQUERADE BUTTON)
        # ================================================================
        with ui.tab_panel(t_users).classes("px-0"):
            init_pool = jump_pool if jump_pool in ["Main", "2nd_Chance"] else "Main"
            avail_seasons = sorted({CURRENT_SEASON} | {int(r.get("season") or CURRENT_SEASON) for r in cache["all_regs"]}, reverse=True)
            season_filter_opts = {s: f"{s} (current)" if s == CURRENT_SEASON else str(s) for s in avail_seasons}
            with ui.row().classes("w-full items-center gap-3 mb-3 flex-wrap"):
                season_filter = ui.select(season_filter_opts, value=CURRENT_SEASON, label="Season").classes("w-40")
                pool_filter = ui.select(["Main", "2nd_Chance"], value=init_pool, label="Pool").classes("w-36")
                enroll_filter = ui.select(["All", "Enrolled", "Not Enrolled"], value="All", label="Enrollment").classes("w-36")
                paid_filter = ui.select(["All", "Paid", "Not Paid"], value="All", label="Payment").classes("w-36")
                bracket_filter = ui.select(["All"] + ALL_BRACKET_STATUSES, value="All", label="Bracket Status").classes("w-52")
                search_input = ui.input(label="Search Name / Username / Email / ID / Notes", value=jump_search, placeholder="Type to filter...").props("clearable").classes("flex-1 min-w-[200px]")

            def on_pool_change():
                if pool_filter.value == "2nd_Chance":
                    bracket_filter.options = ["All"] + [s for s in ALL_BRACKET_STATUSES if s != "Winner Bracket"]
                    if bracket_filter.value == "Winner Bracket":
                        bracket_filter.value = "All"
                else:
                    bracket_filter.options = ["All"] + ALL_BRACKET_STATUSES
                bracket_filter.update()
                roster_list.refresh()

            season_filter.on_value_change(lambda: roster_list.refresh())
            pool_filter.on_value_change(on_pool_change)
            enroll_filter.on_value_change(lambda: roster_list.refresh())
            paid_filter.on_value_change(lambda: roster_list.refresh())
            bracket_filter.on_value_change(lambda: roster_list.refresh())
            search_input.on_value_change(lambda: roster_list.refresh())

            @ui.refreshable
            def roster_list():
                sel_season = int(season_filter.value or CURRENT_SEASON)
                users = sorted(cache["users"], key=lambda u: (u.get("username") or "").lower())
                reg_by_uid = {
                    str(r["user_id"]): r
                    for r in cache["all_regs"]
                    if r.get("game_type") == pool_filter.value and int(r.get("season") or CURRENT_SEASON) == sel_season
                }
                base_statuses = list(ALL_BRACKET_STATUSES) if ALL_BRACKET_STATUSES else ["Loser Bracket", "Winner Bracket", "Eliminated"]
                status_opts = [s for s in base_statuses if s != "Winner Bracket"] if pool_filter.value == "2nd_Chance" else base_statuses
                if "Loser Bracket" not in status_opts:
                    status_opts.insert(0, "Loser Bracket")
                query_txt = (search_input.value or "").strip().lower()

                filtered_users = []
                for u in users:
                    r = reg_by_uid.get(str(u["id"]))
                    is_enr = bool(r.get("is_enrolled")) if r else False
                    is_pd = bool(r.get("is_paid")) if r else False
                    b_stat = (r.get("bracket_status") or "Loser Bracket") if r else "Not Enrolled"

                    if (enroll_filter.value == "Enrolled" and not is_enr) or (enroll_filter.value == "Not Enrolled" and is_enr):
                        continue
                    if (paid_filter.value == "Paid" and not is_pd) or (paid_filter.value == "Not Paid" and is_pd):
                        continue
                    if bracket_filter.value != "All" and (not r or b_stat != bracket_filter.value):
                        continue
                    if query_txt and query_txt not in " ".join([str(u.get("id") or ""), u.get("username") or "", u.get("first_name") or "", u.get("last_name") or "", u.get("email") or "", u.get("notes") or ""]).lower():
                        continue
                    filtered_users.append(u)

                ui.label(f"Showing {len(filtered_users)} of {len(users)} users").classes("text-xs font-bold opacity-70 mb-2")

                def open_user_editor(u_row: dict):
                    uid = str(u_row["id"])
                    personal_topic = (u_row.get("alert_personal_topic") or "").strip() or f"nflloserpool-{uid[:8]}"
                    with ui.dialog() as dlg, ui.card().classes("w-full max-w-lg p-5"):
                        ui.label(f"Edit User: {u_row.get('username') or 'Player'}").classes("text-lg font-black")
                        ui.label(f"User ID: {uid}").classes("text-[11px] font-mono opacity-60 mb-3 select-all")

                        with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 gap-2"):
                            ed_user = ui.input("Username", value=u_row.get("username") or "").classes("w-full")
                            ed_email = ui.input("Email", value=u_row.get("email") or "").classes("w-full")
                            ed_first = ui.input("First Name", value=u_row.get("first_name") or "").classes("w-full")
                            ed_last = ui.input("Last Name", value=u_row.get("last_name") or "").classes("w-full")
                            ed_phone = ui.input("Cell Phone", value=u_row.get("cell_phone") or "").classes("w-full")
                            ui.input("ntfy.sh Topic (Read-Only)", value=personal_topic).props("readonly").classes("w-full")
                        def copy_player_welcome(reset_pwd: bool = False):
                            app_url = os.environ.get("APP_URL", "https://nfl-loser-pool-production.up.railway.app").rstrip("/")
                            cur_uname = ed_user.value.strip() or "Player"
                            cur_email = ed_email.value.strip().lower()
                            std_temp = f"Loser{datetime.datetime.now().year}!"

                            if reset_pwd:
                                supabase.auth.admin.update_user_by_id(uid, {"password": std_temp})
                                supabase.table("users").update({"first_login_complete": False}).eq("id", uid).execute()
                                msg_txt = (
                                    f"Hey {cur_uname},\n\n"
                                    f"Your NFL Loser Pool password has been reset!\n\n"
                                    f"Login Link: {app_url}\n"
                                    f"Email: {cur_email}\n"
                                    f"Temporary Password: {std_temp}\n\n"
                                    f"Please log in and update your password on the Profile page whenever you're ready."
                                )
                                ui.clipboard.write(msg_txt)
                                ui.notify(f"Password reset to {std_temp} & message copied!", type="positive", timeout=6000)
                            else:
                                msg_txt = (
                                    f"Hey {cur_uname},\n\n"
                                    f"Welcome to the NFL Loser Pool!\n\n"
                                    f"Login Link: {app_url}\n"
                                    f"Email: {cur_email}\n"
                                    f"Temporary Password: {std_temp}\n\n"
                                    f"Please log in and update your password on the Profile page whenever you're ready."
                                )
                                ui.clipboard.write(msg_txt)
                                ui.notify("Welcome message with temp password copied!", type="positive")

                        with ui.row().classes("w-full items-center gap-2 mt-3 flex-wrap"):
                            ui.button("Copy Welcome Message", icon="content_copy", on_click=lambda: copy_player_welcome(False), color="secondary").props("outline size=sm").classes("font-bold")
                            ui.button("Reset Password & Copy", icon="lock_reset", on_click=lambda: copy_player_welcome(True), color="amber-8").props("outline size=sm").classes("font-bold")

                        with ui.row().classes("w-full gap-4 mt-2"):
                            ed_a_email = ui.checkbox("Alert Email", value=bool(u_row.get("alert_email", True)))
                            ed_a_sms = ui.checkbox("Alert Push (ntfy)", value=bool(u_row.get("alert_sms", False)))
                            ed_admin = ui.checkbox("Is Admin", value=bool(u_row.get("is_admin", False)))

                        ed_notes = ui.textarea("Commissioner Notes", value=u_row.get("notes") or "").classes("w-full mt-2").props("rows=2")

                        with ui.row().classes("w-full justify-between items-center mt-4 pt-3 border-t border-slate-200 dark:border-slate-700"):
                            def confirm_delete_user():
                                with ui.dialog() as del_dlg, ui.card().classes("p-4"):
                                    ui.label(f"Permanently delete {u_row.get('username')}?").classes("font-bold text-red-600")
                                    with ui.row().classes("w-full justify-end gap-2 mt-3"):
                                        ui.button("Cancel", on_click=del_dlg.close).props("flat")

                                        def execute_delete():
                                            supabase.table("user_picks").delete().eq("user_id", uid).execute()
                                            supabase.table("tournament_registrations").delete().eq("user_id", uid).execute()
                                            supabase.table("users").delete().eq("id", uid).execute()
                                            cache["users"] = [x for x in cache["users"] if str(x["id"]) != uid]
                                            del_dlg.close()
                                            dlg.close()
                                            ui.notify("User deleted.", type="warning")
                                            roster_list.refresh()

                                        ui.button("Confirm Delete", on_click=execute_delete, color="red")
                                del_dlg.open()

                            ui.button("Delete User", on_click=confirm_delete_user, color="red").props("outline size=sm")

                            with ui.row().classes("gap-2"):
                                ui.button("Cancel", on_click=dlg.close).props("flat")

                                def save_user_edits():
                                    updates = {
                                        "username": ed_user.value.strip(),
                                        "email": ed_email.value.strip(),
                                        "first_name": ed_first.value.strip(),
                                        "last_name": ed_last.value.strip(),
                                        "cell_phone": ed_phone.value.strip(),
                                        "alert_email": ed_a_email.value,
                                        "alert_sms": ed_a_sms.value,
                                        "is_admin": ed_admin.value,
                                        "notes": ed_notes.value.strip(),
                                    }
                                    supabase.table("users").update(updates).eq("id", uid).execute()
                                    u_row.update(updates)
                                    dlg.close()
                                    ui.notify("User updated!", type="positive")
                                    roster_list.refresh()

                                ui.button("Save Changes", on_click=save_user_edits, color="primary")
                    dlg.open()

                open_pools = get_open_registration_pools(supabase)
                selected_pool = pool_filter.value
                is_pool_open = selected_pool in open_pools

                for u in filtered_users:
                    uid = str(u["id"])
                    uname = u.get("username") or "Unknown"
                    r = reg_by_uid.get(uid)
                    is_enrolled_now = bool(r and r.get("is_enrolled"))

                    with ui.card().classes("w-full p-2.5 mb-2 border border-slate-200 dark:border-slate-700 shadow-none"):
                        with ui.row().classes("w-full items-start justify-between gap-2 flex-wrap"):
                            with ui.column().classes("gap-0.5 flex-1 min-w-[200px]"):
                                with ui.row().classes("items-center gap-2 flex-wrap"):
                                    ui.label(uname).classes("text-sm font-extrabold")
                                    if u.get("is_admin"):
                                        ui.badge("ADMIN", color="purple").classes("text-[10px] font-bold")
                                    if uid != str(user.id):
                                        def start_masquerade(target_id=uid, target_name=uname):
                                            app.storage.user["masquerade_uid"] = target_id
                                            app.storage.user["masquerade_name"] = target_name
                                            app.storage.user["active_route"] = "/"
                                            ui.run_javascript("window.location.href = '/'")

                                        ui.button("Masquerade", on_click=start_masquerade).props("dense outline size=xs color=purple")
                                    ui.button("Edit / Delete", on_click=lambda u_obj=u: open_user_editor(u_obj)).props("dense outline size=xs color=primary")

                                ui.label(f"{u.get('email') or 'No email'}").classes("text-xs opacity-80 truncate")
                                ui.label(f"{uid}").classes("text-[10px] font-mono opacity-60 truncate select-all")
                                if u.get("notes"):
                                    ui.label(f"{u['notes']}").classes("text-xs text-amber-700 dark:text-amber-300 italic mt-0.5")

                            if is_enrolled_now:
                                with ui.row().classes("items-center gap-1.5 flex-wrap shrink-0"):
                                    ui.checkbox(
                                        "Enrolled",
                                        value=True,
                                        on_change=lambda e, rid=r["id"], reg_obj=r: (
                                            supabase.table("tournament_registrations").update({"is_enrolled": e.value}).eq("id", rid).execute(),
                                            reg_obj.update({"is_enrolled": e.value}),
                                            roster_list.refresh(),
                                        ),
                                    ).props("dense size=xs").classes("text-xs")
                                    ui.checkbox(
                                        "Paid",
                                        value=bool(r.get("is_paid")),
                                        on_change=lambda e, rid=r["id"], reg_obj=r: (
                                            supabase.table("tournament_registrations").update({"is_paid": e.value}).eq("id", rid).execute(),
                                            reg_obj.update({"is_paid": e.value}),
                                            roster_list.refresh(),
                                        ),
                                    ).props("dense size=xs").classes("text-xs")
                                    cur_st = r.get("bracket_status") if r.get("bracket_status") in status_opts else "Loser Bracket"

                                    def on_manual_status_change(e, rid=r["id"], reg_obj=r, target_uid=uid, target_pool=selected_pool):
                                        supabase.table("tournament_registrations").update({"bracket_status": e.value}).eq("id", rid).execute()
                                        reg_obj.update({"bracket_status": e.value})
                                        if not is_actively_picking(e.value):
                                            purge_future_picks_for_eliminated(supabase, target_uid, target_pool, current_week)
                                            cache["picks"] = [
                                                p for p in cache["picks"]
                                                if not (str(p["user_id"]) == target_uid and p["game_type"] == target_pool and p["week"] > current_week)
                                            ]
                                        roster_list.refresh()

                                    ui.select(
                                        status_opts,
                                        value=cur_st,
                                        on_change=on_manual_status_change,
                                    ).props("dense outlined").classes("w-48 text-[11px]")
                            elif is_pool_open:
                                def enroll_player_now(target_uid=uid, target_name=uname, reg_row=r, gtype=selected_pool):
                                    if reg_row:
                                        updates = {"is_enrolled": True, "is_paid": False, "bracket_status": "Loser Bracket"}
                                        supabase.table("tournament_registrations").update(updates).eq("id", reg_row["id"]).execute()
                                        reg_row.update(updates)
                                    else:
                                        new_reg = {
                                            "user_id": target_uid,
                                            "game_type": gtype,
                                            "is_enrolled": True,
                                            "is_paid": False,
                                            "bracket_status": "Loser Bracket",
                                        }
                                        ins_res = supabase.table("tournament_registrations").insert(new_reg).execute().data or []
                                        cache["regs"].append(next(iter(ins_res), new_reg))
                                    ui.notify(f"Enrolled {target_name} in {gtype.replace('_', ' ')}!", type="positive")
                                    roster_list.refresh()

                                ui.button(
                                    "Enroll Player",
                                    icon="person_add",
                                    on_click=enroll_player_now,
                                    color="primary",
                                ).props("size=sm unelevated").classes("font-bold shrink-0")

            refresh_hooks["roster"] = roster_list.refresh
            roster_list()
