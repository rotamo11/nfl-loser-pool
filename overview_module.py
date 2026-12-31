import os
import asyncio
from nicegui import ui, app, run
from picks_module import get_current_nfl_week, get_week_label, get_logo_url
from tiebreaker_helper import (
    CURRENT_SEASON,
    BRACKET_DISPLAY_ORDER,
    get_available_seasons,
    is_actively_picking,
    is_podium_loser,
    get_pool_settings_map,
    compute_reg_payout,
    fmt_money,
)

def get_week_col_header(w: int, season: int = CURRENT_SEASON) -> str:
    if season <= 2020:
        if w <= 17:
            return f"Wk {w}"
        return {18: "Wild Card", 19: "Divisional", 20: "Conference", 21: "Super Bowl"}.get(w, f"Wk {w}")
    if w <= 18:
        return f"Wk {w}"
    return {19: "Wild Card", 20: "Divisional", 21: "Conference", 22: "Super Bowl"}.get(w, f"Wk {w}")

def get_week_full_label(w: int, season: int = CURRENT_SEASON) -> str:
    if season <= 2020:
        if w <= 17:
            return f"Week {w}"
        return {18: "Wild Card", 19: "Divisional", 20: "Conference", 21: "Super Bowl"}.get(w, f"Week {w}")
    if w <= 18:
        return f"Week {w}"
    return {19: "Wild Card", 20: "Divisional", 21: "Conference", 22: "Super Bowl"}.get(w, f"Week {w}")

async def render_overview_view(supabase, user, pool_slug: str):
    current_week = get_current_nfl_week()
    current_user_id = str(user.id)
    seasons_list = await run.io_bound(get_available_seasons, supabase)
    selected_season = CURRENT_SEASON

    users, regs, all_picks, settings_map, sched_rows = await asyncio.gather(
        run.io_bound(lambda: supabase.table("users").select("id, username, first_name, last_name").execute().data or []),
        run.io_bound(lambda: supabase.table("tournament_registrations").select("user_id, game_type, season, is_enrolled, bracket_status, payout_won").eq("game_type", pool_slug).eq("season", selected_season).eq("is_enrolled", True).execute().data or []),
        run.io_bound(lambda: supabase.table("user_picks").select("user_id, week, season, team_picked, pick_state").eq("game_type", pool_slug).eq("season", selected_season).execute().data or []),
        run.io_bound(lambda: get_pool_settings_map(supabase, selected_season)),
        run.io_bound(lambda: supabase.table("nfl_schedule").select("id, week").eq("season", selected_season).execute().data or []),
    )
    pool_cfg = settings_map.get(pool_slug, {})
    season_state = {
        "season": selected_season,
        "regs": regs,
        "picks": all_picks,
        "pool_cfg": pool_cfg,
        "sched": sched_rows,
    }

    user_map = {}
    for u in users:
        uid = str(u["id"])
        uname = (u.get("username") or "Unknown").strip()
        full_name = f"{u.get('first_name') or ''} {u.get('last_name') or ''}".strip()
        user_map[uid] = {"username": uname, "full_name": full_name}

    enrolled_uid_set = {str(r["user_id"]) for r in regs}
    is_viewer_enrolled = (current_user_id in enrolled_uid_set)

    picks_by_user = {}
    viewer_finalized_weeks = set()
    team_week_outcomes = {}
    weeks_with_picks = set()

    for p in all_picks:
        uid = str(p["user_id"])
        w = p["week"]
        state = p.get("pick_state")
        picks_by_user.setdefault(uid, {}).setdefault(w, []).append(p)
        weeks_with_picks.add(w)

        if state in ["Finalized", "Correct", "Incorrect"]:
            if uid == current_user_id:
                viewer_finalized_weeks.add(w)

        clean_t = p["team_picked"].replace("_SO", "").strip().upper()
        if state in ["Correct", "Incorrect"]:
            team_week_outcomes[(w, clean_t)] = state

    # A week is ONLY fully finalized when EVERY active player has finalized all required picks
    active_uid_set = {str(r["user_id"]) for r in regs if is_actively_picking(r.get("bracket_status"))}
    sched_rows = await run.io_bound(lambda: supabase.table("nfl_schedule").select("id, week").execute().data or [])
    games_per_week = {}
    for s in sched_rows:
        games_per_week[s["week"]] = games_per_week.get(s["week"], 0) + 1

    fully_finalized_weeks = set()
    for w in weeks_with_picks:
        if not active_uid_set:
            continue
        req_cnt = 1 if w <= 14 else (2 if w <= 18 else max(1, games_per_week.get(w, 1)))
        everyone_done = True
        for act_uid in active_uid_set:
            fin_cnt = sum(
                1 for p in picks_by_user.get(act_uid, {}).get(w, [])
                if p.get("pick_state") in ["Finalized", "Correct", "Incorrect"]
            )
            if fin_cnt < req_cnt:
                everyone_done = False
                break
        if everyone_done:
            fully_finalized_weeks.add(w)

    start_week = 6 if pool_slug == "2nd_Chance" else 1
    end_week = max(start_week, current_week)  # TEMP TEST: to see all weeks when testing, change to: end_week = 22
    visible_weeks = list(range(start_week, end_week + 1))

    is_dark = app.storage.user.get("dark_mode", False)
    pool_label = "2nd Chance" if pool_slug == "2nd_Chance" else "Main"

    viewer_reg = next((r for r in regs if str(r["user_id"]) == current_user_id), None)
    viewer_status = viewer_reg.get("bracket_status", "Not Enrolled") if viewer_reg else "Not Enrolled"
    is_viewer_active = bool(viewer_reg and is_actively_picking(viewer_status))

    viewer_finalized_weeks = set()
    if is_viewer_active:
        for w in weeks_with_picks:
            req_cnt = 1 if w <= 14 else (2 if w <= 18 else max(1, games_per_week.get(w, 1)))
            my_fin_cnt = sum(
                1 for p in picks_by_user.get(current_user_id, {}).get(w, [])
                if p.get("pick_state") in ["Finalized", "Correct", "Incorrect"]
            )
            if my_fin_cnt >= req_cnt:
                viewer_finalized_weeks.add(w)

    active_total = sum(1 for r in regs if is_actively_picking(r.get("bracket_status")))

    ui.label(f"{pool_label} Pool - Standings").classes("text-xl font-black")

    with ui.row().classes("w-full items-center justify-between pb-2 mb-3 border-b border-gray-200 dark:border-slate-700"):
        ui.label(f"Status: {viewer_status}").classes("text-sm md:text-base font-extrabold")
        ui.badge(f"Remaining Active: {active_total} / {len(regs)}", color="primary").classes("text-xs font-bold px-2.5 py-1")
    is_masquerading = bool(app.storage.user.get("masquerade_uid"))
    is_adm = False if is_masquerading else bool(app.storage.user.get("is_admin_cached", False))

    season_opts = {s: f"{s} (current)" if s == CURRENT_SEASON else str(s) for s in seasons_list}
    week_opts = {
        w: f"{get_week_full_label(w)} (current)" if w == current_week else get_week_full_label(w)
        for w in visible_weeks
    }
    with ui.row().classes("w-full items-center justify-between gap-2 mb-3 flex-wrap"):
        with ui.row().classes("items-center gap-2 flex-wrap"):
            dist_week_select = ui.select(
                week_opts,
                value=end_week,
                label="Select Week (Wed-Tue)",
            ).props("dense outlined").classes("w-52")

            season_select = ui.select(
                season_opts,
                value=CURRENT_SEASON,
                label="Season",
            ).props("dense outlined").classes("w-40")

        if is_adm:
            def on_admin_reveal_toggle(e):
                app.storage.user["admin_reveal_override"] = bool(e.value)
                overview_body.refresh()

            ui.switch(
                "Admin: Reveal All Picks",
                value=bool(app.storage.user.get("admin_reveal_override", False)),
                on_change=on_admin_reveal_toggle,
            ).classes("text-xs font-bold")

    def on_season_change(e):
        new_s = int(e.value)
        season_state["season"] = new_s
        season_state["regs"] = (
            supabase.table("tournament_registrations")
            .select("user_id, game_type, season, is_enrolled, bracket_status, payout_won")
            .eq("game_type", pool_slug)
            .eq("season", new_s)
            .eq("is_enrolled", True)
            .execute()
            .data or []
        )
        season_state["picks"] = (
            supabase.table("user_picks")
            .select("user_id, week, season, team_picked, pick_state")
            .eq("game_type", pool_slug)
            .eq("season", new_s)
            .execute()
            .data or []
        )
        season_state["pool_cfg"] = get_pool_settings_map(supabase, new_s).get(pool_slug, {})
        season_state["sched"] = (
            supabase.table("nfl_schedule")
            .select("id, week")
            .eq("season", new_s)
            .execute()
            .data or []
        )
        max_hist_wk = max([int(p["week"]) for p in season_state["picks"]] + [start_week])
        new_end_wk = max(start_week, current_week) if new_s == CURRENT_SEASON else max(start_week, max_hist_wk)
        new_vis = list(range(start_week, new_end_wk + 1))
        dist_week_select.options = {
            w: f"{get_week_full_label(w, new_s)} (current)" if (new_s == CURRENT_SEASON and w == current_week) else get_week_full_label(w, new_s)
            for w in new_vis
        }
        dist_week_select.value = new_end_wk
        dist_week_select.update()
        overview_body.refresh()
        scroll_active_brackets_right()

    season_select.on_value_change(on_season_change)

    if not is_viewer_enrolled:
        ui.label(
            f"Note: You are viewing the {pool_label} Pool as a spectator. Current-week picks reveal once all picks for the week are finalized."
        ).classes("text-xs font-semibold text-amber-600 dark:text-amber-400 mb-2")

    ui.add_head_html("""
        <style>
            .dist-grid-dynamic {
                display: grid;
                grid-template-columns: repeat(min(var(--cols, 5), 5), minmax(0, 1fr));
                gap: 0.35rem;
                width: 100%;
            }
            @media (min-width: 640px) {
                .dist-grid-dynamic { grid-template-columns: repeat(min(var(--cols, 8), 8), minmax(0, 1fr)); }
            }
            @media (min-width: 1024px) {
                .dist-grid-dynamic { grid-template-columns: repeat(var(--cols, 15), minmax(0, 1fr)); }
            }
        </style>
    """)

    @ui.refreshable
    def overview_body():
        target_w = dist_week_select.value
        admin_override = bool(app.storage.user.get("admin_reveal_override", False))

        active_season = season_state["season"]
        is_past_season = (active_season < CURRENT_SEASON)
        regs = season_state["regs"]
        all_picks = season_state["picks"]
        pool_cfg = season_state["pool_cfg"]

        enrolled_uid_set = {str(r["user_id"]) for r in regs}
        picks_by_user = {}
        team_week_outcomes = {}
        for p in all_picks:
            uid = str(p["user_id"])
            w = int(p["week"])
            state = p.get("pick_state")
            picks_by_user.setdefault(uid, {}).setdefault(w, []).append(p)
            clean_t = p["team_picked"].replace("_SO", "").strip().upper()
            if state in ["Correct", "Incorrect"]:
                team_week_outcomes[(w, clean_t)] = state

        if is_past_season and pool_slug == "2nd_Chance" and not regs:
            with ui.card().classes("w-full p-5 mt-2 border border-amber-500/40 shadow-none text-center"):
                ui.label(f"No 2nd Chance Pool in {active_season}").classes("text-base font-extrabold text-amber-600 dark:text-amber-400 mb-1")
                ui.label(f"The 2nd Chance Pool was not offered during the {active_season} season. Switch to the Main pool above or select a different season.").classes("text-xs opacity-80")
            return

        if is_past_season:
            max_hist_wk = max([int(p["week"]) for p in all_picks] + [start_week])
            visible_weeks = list(range(start_week, max(start_week, max_hist_wk) + 1))
        else:
            visible_weeks = list(range(start_week, max(start_week, current_week) + 1))

        # --- POOL-SPECIFIC COLOR-BRANDED WEEKLY SUMMARY ---
        wk_title = get_week_full_label(target_w, active_season)
        wrong_wk = sum(
            1 for uid in enrolled_uid_set
            for p in picks_by_user.get(uid, {}).get(target_w, [])
            if p.get("pick_state") == "Incorrect"
        )

        elim_statuses = {"Eliminated", "Eliminated This Week", "Status Pending"}
        losers_det_wk = 0
        elim_this_wk = 0
        thresh = 1 if pool_slug == "2nd_Chance" else 2
        for r in regs:
            st = r.get("bracket_status") or "Loser Bracket"
            uid = str(r["user_id"])
            u_wk_map = picks_by_user.get(uid, {})
            losses_up_to = sum(
                1 for w_idx, p_list in u_wk_map.items() if w_idx <= target_w
                for p in p_list if p.get("pick_state") == "Incorrect"
            )
            losses_before = sum(
                1 for w_idx, p_list in u_wk_map.items() if w_idx < target_w
                for p in p_list if p.get("pick_state") == "Incorrect"
            )
            if is_podium_loser(st):
                last_active_wk = max(u_wk_map.keys(), default=0)
                if (losses_before < thresh and losses_up_to >= thresh) or last_active_wk == target_w:
                    losers_det_wk += 1
            elif st in elim_statuses:
                if losses_before < thresh and losses_up_to >= thresh:
                    elim_this_wk += 1

        loser_cnt = sum(1 for r in regs if r.get("bracket_status") == "Loser Bracket")
        winner_cnt = sum(1 for r in regs if r.get("bracket_status") == "Winner Bracket")
        losers_det_cnt = sum(1 for r in regs if is_podium_loser(r.get("bracket_status")))
        elim_cnt = sum(1 for r in regs if r.get("bracket_status") in elim_statuses)

        picked_teams_wk = {
            p["team_picked"].replace("_SO", "").strip().upper()
            for uid in enrolled_uid_set
            for p in picks_by_user.get(uid, {}).get(target_w, [])
            if p.get("pick_state") in ["Finalized", "Correct", "Incorrect"]
        }
        non_bye_picked = {t for t in picked_teams_wk if t != "BYE"}
        all_picked_scored = bool(picked_teams_wk) and all(
            team_week_outcomes.get((target_w, t)) in ["Correct", "Incorrect"]
            for t in non_bye_picked
        )
        summary_suffix = "Results" if all_picked_scored else "In Progress"

        brand_hex = "#974706" if pool_slug == "2nd_Chance" else "#1d3d70"
        with ui.card().classes("w-full p-3.5 mb-3 text-white shadow-none").style(f"background-color: {brand_hex};"):
            ui.label(f"{wk_title} Summary - {pool_label} Pool - {summary_suffix}").classes("font-black text-sm md:text-base mb-1")
            ui.label(f"Wrong Picks This Week: {wrong_wk}").classes("text-xs font-bold")
            ui.label(f"Losers Determined This Week: {losers_det_wk}").classes("text-xs font-bold")
            ui.label(f"Players Eliminated This Week: {elim_this_wk}").classes("text-xs font-bold mb-1")
            if pool_slug == "2nd_Chance":
                ui.label(f"Loser Bracket: {loser_cnt}  |  Losers Determined: {losers_det_cnt}  |  Eliminated: {elim_cnt}").classes("text-xs font-extrabold opacity-90")
            else:
                ui.label(f"Loser Bracket: {loser_cnt}  |  Winner Bracket: {winner_cnt}  |  Losers Determined: {losers_det_cnt}  |  Eliminated: {elim_cnt}").classes("text-xs font-extrabold opacity-90")
        
        dist_border = "border-amber-500/40" if pool_slug == "2nd_Chance" else "border-blue-500/40"
        with ui.card().classes(f"w-full p-3 mb-4 border {dist_border} shadow-none"):
            ui.label(f"{get_week_full_label(target_w, active_season)} Pick Distribution").classes("text-sm font-extrabold mb-1")

            week_passed = is_past_season or (target_w < current_week)
            viewer_locked = (target_w in viewer_finalized_weeks)
            all_locked = (target_w in fully_finalized_weeks)

            if not (week_passed or viewer_locked or all_locked or admin_override):
                ui.label(f"🔒 Lock in your {get_week_full_label(target_w)} pick on the Picks page (or wait for all picks to finalize) to unlock this week's distribution.").classes(
                    "text-xs font-semibold opacity-75 italic py-1"
                )
            else:
                week_team_counts = {}
                for uid in enrolled_uid_set:
                    for p in picks_by_user.get(uid, {}).get(target_w, []):
                        if p.get("pick_state") in ["Finalized", "Correct", "Incorrect"]:
                            clean_code = p["team_picked"].replace("_SO", "").strip().upper()
                            week_team_counts[clean_code] = week_team_counts.get(clean_code, 0) + 1

                if not week_team_counts:
                    ui.label(f"No finalized picks logged yet for {get_week_full_label(target_w)}.").classes("text-xs opacity-70 italic")
                else:
                    def dist_sort_key(pair):
                        team, cnt = pair
                        return (0 if team == "BYE" else 1, -cnt, team)

                    sorted_dist = sorted(week_team_counts.items(), key=dist_sort_key)
                    total_logged = sum(week_team_counts.values())
                    desktop_cols = min(len(sorted_dist), 15)

                    with ui.element("div").classes("dist-grid-dynamic mt-2").style(f"--cols: {desktop_cols};"):
                        for team_code, count in sorted_dist:
                            pct = round((count / total_logged) * 100)
                            outcome = team_week_outcomes.get((target_w, team_code))

                            if outcome == "Correct" or team_code == "BYE":
                                card_cls = "bg-emerald-500/20 text-emerald-300 border-emerald-500/40" if is_dark else "bg-emerald-500/20 text-emerald-800 border-emerald-500/40"
                            elif outcome == "Incorrect":
                                card_cls = "bg-red-500/20 text-red-300 border-red-500/40" if is_dark else "bg-red-500/20 text-red-800 border-red-500/40"
                            else:
                                card_cls = "bg-slate-800/60 border-slate-700" if is_dark else "bg-slate-50 border-slate-200"

                            with ui.column().classes(f"w-full items-center justify-center py-1.5 px-1 rounded-lg border {card_cls} gap-0.5 text-center"):
                                if url := get_logo_url(team_code):
                                    ui.html(f'<img src="{url}" class="w-6 h-4 object-contain p-0.5 shrink-0" />')
                                ui.label(team_code).classes("text-[11px] font-black leading-tight")
                                ui.label(f"{count}").classes("text-[11px] font-extrabold opacity-85 leading-none")
                                with ui.tooltip():
                                    ui.label(f"{team_code}: {count} pick{'s' if count != 1 else ''} ({pct}%)")
        def build_bracket_section(section_title: str, badge_color: str, players_list: list):
            if not players_list:
                return

            players_list = sorted(players_list, key=lambda x: x["username"].lower())
            with ui.row().classes("items-center gap-2 mt-4 mb-2"):
                ui.label(section_title).classes("text-base font-extrabold")
                ui.badge(f"{len(players_list)}", color=badge_color).classes("text-xs font-bold")

            sticky_bg = "bg-slate-900" if is_dark else "bg-white"
            border_cls = "border-slate-700" if is_dark else "border-gray-200"
            header_bg = "bg-slate-800/80 text-slate-200" if is_dark else "bg-gray-100 text-gray-800"

            week_col_widths = {}
            for w in visible_weeks:
                max_entries = max((len(picks_by_user.get(pl["uid"], {}).get(w, [])) for pl in players_list), default=1)
                if w >= 19:
                    if max_entries <= 1:
                        week_col_widths[w] = "w-24 shrink-0"
                    elif max_entries == 2:
                        week_col_widths[w] = "w-36 shrink-0"
                    elif max_entries <= 4:
                        week_col_widths[w] = "w-64 shrink-0"
                    else:
                        week_col_widths[w] = "w-96 shrink-0"
                elif max_entries >= 2:
                    week_col_widths[w] = "w-32 shrink-0"
                else:
                    week_col_widths[w] = "w-16 shrink-0"

            scroll_marker = "" if section_title.startswith("Eliminated (") else "active-bracket-scroll"
            with ui.element("div").classes(f"w-full overflow-x-auto border {border_cls} rounded-lg mb-4 {scroll_marker}"):
                with ui.column().classes("min-w-max gap-0"):
                    with ui.row().classes(f"items-center py-2 px-2 {header_bg} border-b {border_cls} text-xs font-extrabold no-wrap gap-1"):
                        ui.label("Player").classes(f"w-36 md:w-44 shrink-0 sticky left-0 z-20 {header_bg} px-2 py-0.5")
                        for w in visible_weeks:
                            ui.label(get_week_col_header(w, active_season)).classes(f"{week_col_widths[w]} text-center")

                    for pl in players_list:
                        uid = pl["uid"]
                        is_own_row = (uid == current_user_id)
                        user_week_map = picks_by_user.get(uid, {})
                        row_highlight = (
                            ("bg-blue-950/40" if is_dark else "bg-blue-50/70")
                            if is_own_row else ""
                        )

                        sticky_own_bg = ("bg-slate-800" if is_dark else "bg-blue-50") if is_own_row else sticky_bg
                        with ui.row().classes(f"items-center py-1.5 px-2 border-b {border_cls} {row_highlight} no-wrap gap-1"):
                            is_real_admin = bool(app.storage.user.get("is_admin_cached")) and not bool(app.storage.user.get("masquerade_uid"))
                            with ui.row().classes(
                                f"w-36 md:w-44 shrink-0 sticky left-0 z-20 {sticky_own_bg} px-2 py-0.5 items-center gap-1 cursor-pointer"
                            ) as player_cell:
                                name_cls = "font-black text-blue-500" if is_own_row else "font-bold"
                                ui.label(pl["username"]).classes(
                                    f"text-xs md:text-sm truncate {name_cls}" + (" hover:underline" if is_real_admin else "")
                                )
                                if pl["full_name"]:
                                    with ui.tooltip():
                                        ui.label(pl["full_name"])

                            if is_real_admin:
                                def open_in_user_mgmt(target_uid=pl["uid"], target_pool=pool_slug):
                                    app.storage.user["admin_target_tab"] = "users"
                                    app.storage.user["admin_user_search"] = target_uid
                                    app.storage.user["admin_user_pool"] = target_pool
                                    app.storage.user["active_route"] = "/admin"
                                    ui.run_javascript("window.location.href = '/admin'")

                                player_cell.on("click", open_in_user_mgmt)

                            for w in visible_weeks:
                                col_w = week_col_widths[w]
                                week_entries = user_week_map.get(w, [])
                                if not week_entries:
                                    ui.label("•").classes(f"{col_w} text-center font-bold text-sm {'text-slate-600' if is_dark else 'text-gray-400'}")
                                    continue

                                can_reveal = (
                                    is_past_season
                                    or (w < current_week)
                                    or is_own_row
                                    or (w in viewer_finalized_weeks)
                                    or (w in fully_finalized_weeks)
                                    or admin_override
                                )
                                if not can_reveal:
                                    hid_cls = "bg-slate-800 text-slate-400" if is_dark else "bg-gray-200/70 text-gray-500"
                                    with ui.element("div").classes(f"{col_w} flex justify-center"):
                                        ui.label("🔒 Hid").classes(f"px-1.5 py-0.5 rounded text-[10px] font-bold {hid_cls}")
                                else:
                                    with ui.row().classes(f"{col_w} items-center justify-center gap-1 no-wrap"):
                                        for entry in week_entries:
                                            raw_team = entry["team_picked"]
                                            state = entry["pick_state"]
                                            is_so = raw_team.endswith("_SO")
                                            clean_code = raw_team.replace("_SO", "").strip().upper()
                                            display_txt = f"{clean_code} 🎯" if is_so else clean_code

                                            if state == "Correct" or (clean_code == "BYE" and state == "Finalized"):
                                                pill_cls = "bg-emerald-500/20 text-emerald-300 border-emerald-500/40" if is_dark else "bg-emerald-500/20 text-emerald-800 border-emerald-500/40"
                                            elif state == "Incorrect":
                                                pill_cls = "bg-red-500/20 text-red-300 border-red-500/40" if is_dark else "bg-red-500/20 text-red-800 border-red-500/40"
                                            elif state == "Finalized":
                                                pill_cls = "bg-blue-500/20 text-blue-300 border-blue-500/40" if is_dark else "bg-blue-500/20 text-blue-800 border-blue-500/40"
                                            else:
                                                pill_cls = "bg-amber-500/20 text-amber-300 border-amber-500/40" if is_dark else "bg-amber-500/20 text-amber-800 border-amber-500/40"

                                            with ui.row().classes(f"px-1.5 py-0.5 rounded border text-[11px] font-extrabold items-center justify-center gap-1 no-wrap shrink-0 {pill_cls}"):
                                                if url := get_logo_url(clean_code):
                                                    ui.html(f'<img src="{url}" class="w-4 h-3 object-contain p-0.5 shrink-0" />')
                                                ui.label(display_txt).classes("leading-none")

        grouped_players: dict[str, list[dict]] = {}
        for r in regs:
            uid = str(r["user_id"])
            info = user_map.get(uid, {"username": "Unknown", "full_name": ""})
            status = r.get("bracket_status") or "Loser Bracket"
            if status == "Winner Bracket" and pool_slug == "2nd_Chance":
                status = "Eliminated"
            player_obj = {
                "uid": uid,
                "username": info["username"],
                "full_name": info["full_name"],
                "bracket_status": status,
                "payout_won": r.get("payout_won"),
            }
            grouped_players.setdefault(status, []).append(player_obj)

        for status_label, badge_clr in BRACKET_DISPLAY_ORDER:
            if status_label == "Winner Bracket" and pool_slug == "2nd_Chance":
                continue
            plist = grouped_players.get(status_label, [])
            if not plist:
                continue
            display_hdr = status_label
            if is_podium_loser(status_label):
                amt = compute_reg_payout(plist[0], pool_cfg)
                if amt > 0:
                    display_hdr = f"{status_label} - {fmt_money(amt)}"
            elif status_label == "Loser Bracket":
                display_hdr = "Loser Bracket (0 Wrong)"
            elif status_label == "Winner Bracket":
                display_hdr = "Winner Bracket (1 Wrong)"
            elif status_label == "Eliminated":
                display_hdr = "Eliminated (1+ Wrong)" if pool_slug == "2nd_Chance" else "Eliminated (2+ Wrong)"
            build_bracket_section(display_hdr, badge_clr, plist)

    def scroll_active_brackets_right():
        ui.run_javascript("""
            const scrollRight = () => {
                document.querySelectorAll('.active-bracket-scroll').forEach(el => {
                    el.scrollLeft = el.scrollWidth;
                });
            };
            requestAnimationFrame(scrollRight);
            setTimeout(scrollRight, 150);
            setTimeout(scrollRight, 400);
        """)

    dist_week_select.on_value_change(lambda: (overview_body.refresh(), scroll_active_brackets_right()))
    overview_body()
    scroll_active_brackets_right()
