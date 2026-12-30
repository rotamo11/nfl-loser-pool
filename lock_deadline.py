import os
import datetime
from zoneinfo import ZoneInfo
from supabase import create_client, Client
from background_cron_reminders import get_current_nfl_week, get_required_picks, resolve_week_default_teams
from tiebreaker_helper import CURRENT_SEASON, is_actively_picking, recalculate_pool_brackets

ET_ZONE = ZoneInfo("America/New_York")
SEASON_START_WEDNESDAY = datetime.datetime(2026, 9, 9, 0, 0, 0, tzinfo=ET_ZONE)

def get_current_nfl_week() -> int:
    now_et = datetime.datetime.now(ET_ZONE)
    if now_et < SEASON_START_WEDNESDAY:
        return 1
    return min(22, ((now_et - SEASON_START_WEDNESDAY).days // 7) + 1)

def get_required_picks(week: int, matches_count: int) -> int:
    if week <= 14:
        return 1
    if week <= 18:
        return 2
    return max(1, matches_count)

def run_deadline_lock_job():
    supabase_url = os.environ["SUPABASE_URL"]
    supabase_key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ["SUPABASE_KEY"]
    supabase: Client = create_client(supabase_url, supabase_key)

    current_week = get_current_nfl_week()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cron_actor = "System (Deadline Process)"

    # 1. Finalize all 'Confirmed' picks for the current week in CURRENT_SEASON
    confirmed_picks = (
        supabase.table("user_picks")
        .select("id")
        .eq("season", CURRENT_SEASON)
        .eq("week", current_week)
        .eq("pick_state", "Confirmed")
        .execute()
        .data or []
    )
    for p in confirmed_picks:
        supabase.table("user_picks").update({
            "pick_state": "Finalized",
            "modified_by": cron_actor,
            "modified": now_iso,
        }).eq("id", p["id"]).execute()

    # 2. Fetch active players, full pick history, schedule, and week default team for CURRENT_SEASON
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
        .eq("week", current_week)
        .execute()
        .data or []
    )
    required_count = get_required_picks(current_week, len(matches))
    default_teams, _ = resolve_week_default_teams(supabase, current_week, required_count)
    for idx_sl, tm in enumerate(default_teams, start=1):
        supabase.table("default_picks").upsert(
            {
                "week": current_week,
                "slot": idx_sl,
                "team": tm,
                "created_at": now_iso,
            },
            on_conflict="week,slot",
        ).execute()

    auto_byes, auto_defaults, no_picks = 0, 0, 0

    for r in regs:
        uid = str(r["user_id"])
        gtype = r["game_type"]

        user_pool_picks = [p for p in all_picks if str(p["user_id"]) == uid and p["game_type"] == gtype]
        current_week_picks = [p for p in user_pool_picks if p["week"] == current_week]
        missing_slots = required_count - len(current_week_picks)

        if missing_slots <= 0:
            continue

        already_picked_wk = {
            (p.get("team_picked") or "").replace("_SO", "").upper().strip()
            for p in current_week_picks
        }
        bye_already_used = any((p.get("team_picked") or "").upper().strip() == "BYE" for p in user_pool_picks)

        for _ in range(missing_slots):
            if not bye_already_used:
                new_row = {
                    "user_id": uid,
                    "season": CURRENT_SEASON,
                    "game_type": gtype,
                    "week": current_week,
                    "team_picked": "BYE",
                    "pick_state": "Finalized",
                    "submitted_by": cron_actor,
                    "submitted_at": now_iso,
                    "modified_by": cron_actor,
                    "modified": now_iso,
                }
                supabase.table("user_picks").insert(new_row).execute()
                user_pool_picks.append(new_row)
                all_picks.append(new_row)
                already_picked_wk.add("BYE")
                bye_already_used = True
                auto_byes += 1
                continue

            next_default = next((t for t in default_teams if t not in already_picked_wk), None)
            if next_default:
                new_row = {
                    "user_id": uid,
                    "season": CURRENT_SEASON,
                    "game_type": gtype,
                    "week": current_week,
                    "team_picked": next_default,
                    "pick_state": "Finalized",
                    "submitted_by": cron_actor,
                    "submitted_at": now_iso,
                    "modified_by": cron_actor,
                    "modified": now_iso,
                }
                supabase.table("user_picks").insert(new_row).execute()
                user_pool_picks.append(new_row)
                all_picks.append(new_row)
                already_picked_wk.add(next_default)
                auto_defaults += 1
            else:
                new_row = {
                    "user_id": uid,
                    "season": CURRENT_SEASON,
                    "game_type": gtype,
                    "week": current_week,
                    "team_picked": "NO_PICK",
                    "pick_state": "Incorrect",
                    "submitted_by": cron_actor,
                    "submitted_at": now_iso,
                    "modified_by": cron_actor,
                    "modified": now_iso,
                }
                supabase.table("user_picks").insert(new_row).execute()
                user_pool_picks.append(new_row)
                all_picks.append(new_row)
                no_picks += 1

    # 3. Roll prior week's 'Eliminated This Week' into 'Eliminated' and recalculate brackets
    from tiebreaker_helper import recalculate_pool_brackets
    from admin_module import purge_future_picks_for_eliminated

    week_sched = supabase.table("nfl_schedule").select("*").eq("season", CURRENT_SEASON).eq("week", current_week).execute().data or []
    recalculate_pool_brackets(supabase, "Main", current_week, raw_regs, all_picks, week_sched, purge_future_picks_for_eliminated)
    recalculate_pool_brackets(supabase, "2nd_Chance", current_week, raw_regs, all_picks, week_sched, purge_future_picks_for_eliminated)

    defaults_label = ", ".join(default_teams) if default_teams else "None"
    print(
        f"Week {current_week} lock complete: {len(confirmed_picks)} confirmed->finalized, "
        f"{auto_byes} auto-BYEs, {auto_defaults} default picks ({defaults_label}), {no_picks} NO_PICK losses."
    )

if __name__ == "__main__":
    run_deadline_lock_job()
