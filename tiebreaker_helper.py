from __future__ import annotations

BRACKET_DISPLAY_ORDER = [
    ("Loser Bracket", "positive"),
    ("Winner Bracket", "warning"),
    ("Tiebreaker for 1st & 2nd", "purple"),
    ("Tiebreaker for 1st, 2nd, & 3rd", "purple"),
    ("Tiebreaker for 2nd & 3rd", "purple"),
    ("Tiebreaker for 3rd", "purple"),
    ("1st Place Loser", "amber-8"),
    ("1st & 2nd Place Loser", "amber-8"),
    ("1st, 2nd, & 3rd Place Loser", "amber-8"),
    ("2nd Place Loser", "blue-grey-6"),
    ("2nd & 3rd Place Loser", "blue-grey-6"),
    ("3rd Place Loser", "brown-6"),
    ("Status Pending", "orange-8"),
    ("Eliminated This Week", "deep-orange-9"),
    ("Eliminated", "negative"),
]

ALL_BRACKET_STATUSES = [s for s, _ in BRACKET_DISPLAY_ORDER]

TIEBREAKER_STATUSES = {
    "Tiebreaker for 1st & 2nd",
    "Tiebreaker for 1st, 2nd, & 3rd",
    "Tiebreaker for 2nd & 3rd",
    "Tiebreaker for 3rd",
}

ACTIVE_PICKING_STATUSES = {
    "Loser Bracket",
    "Winner Bracket",
} | TIEBREAKER_STATUSES

PODIUM_SPOT_MAP = {
    "1st Place Loser": [1],
    "1st & 2nd Place Loser": [1, 2],
    "1st, 2nd, & 3rd Place Loser": [1, 2, 3],
    "2nd Place Loser": [2],
    "2nd & 3rd Place Loser": [2, 3],
    "3rd Place Loser": [3],
}

DEFAULT_POOL_SETTINGS = {
    "Main": {
        "game_type": "Main",
        "player_count": 74,
        "entry_fee": 25,
        "first_place_payout": 1110,
        "second_place_payout": 555,
        "third_place_payout": 185,
        "weekly_challenge_per_player": 0,
        "admin_fee_per_player": 0,
        "enable_weekly_challenges": False,
        "last_year_losers": "S. King ($765) • A. Conley ($382.50) • B. Kazmierski ($127.50)",
    },
    "2nd_Chance": {
        "game_type": "2nd_Chance",
        "player_count": 26,
        "entry_fee": 25,
        "first_place_payout": 390,
        "second_place_payout": 195,
        "third_place_payout": 65,
        "weekly_challenge_per_player": 0,
        "admin_fee_per_player": 0,
        "enable_weekly_challenges": False,
        "last_year_losers": "D. Bobrow ($300) • M. Ellis ($150) • D. Tashima ($50)",
    },
}

def fmt_money(val) -> str:
    num = float(val or 0)
    return f"${int(num)}" if num.is_integer() else f"${num:,.2f}"

CURRENT_SEASON = 2026

def get_historical_required_picks(season: int, week: int, games_in_week: int = 1) -> int:
    """Returns required picks per week by season:
    - <= 2018: 1 pick/week all season
    - 2019: 1 pick Wks 1-12, 2 picks Wk 13+
    - 2020: 1 pick Wks 1-11, 2 picks Wk 12+
    - 2021-2024: 1 pick Wks 1-14, 2 picks Wk 15+
    - >= 2025: 1 pick Wks 1-14, 2 picks Wks 15-18, all playoff games Wks 19+ (6/4/2/1)
    """
    if season <= 2018:
        return 1
    if season == 2019:
        return 2 if week >= 13 else 1
    if season == 2020:
        return 2 if week >= 12 else 1
    if 2021 <= season <= 2024:
        return 2 if week >= 15 else 1
    if week <= 14:
        return 1
    if week <= 18:
        return 2
    default_playoff = {19: 6, 20: 4, 21: 2, 22: 1}.get(week, 1)
    return max(1, games_in_week) if games_in_week > 1 else default_playoff

def get_available_seasons(supabase) -> list[int]:
    """Returns descending list of all seasons in registrations/picks/settings, always including CURRENT_SEASON."""
    seasons = {CURRENT_SEASON}
    for tbl in ("tournament_registrations", "user_picks", "pool_settings"):
        try:
            rows = supabase.table(tbl).select("season").execute().data or []
            for r in rows:
                if r.get("season") is not None:
                    seasons.add(int(r["season"]))
        except Exception:
            pass
    return sorted(seasons, reverse=True)

def get_pool_settings_map(supabase, season: int = CURRENT_SEASON) -> dict[str, dict]:
    res = {k: dict(v) for k, v in DEFAULT_POOL_SETTINGS.items()}
    try:
        rows = supabase.table("pool_settings").select("*").eq("season", season).execute().data or []
        for r in rows:
            gt = r.get("game_type")
            if gt in res:
                res[gt].update(r)
    except Exception:
        pass
    return res

def compute_reg_payout(reg_row: dict, pool_cfg: dict) -> float:
    """Uses explicit payout_won if stored on registration, otherwise calculates from current pool_cfg."""
    explicit = reg_row.get("payout_won")
    if explicit is not None and float(explicit) > 0:
        return float(explicit)
    return get_podium_payout_amount(reg_row.get("bracket_status") or "", pool_cfg)

def compute_elimination_week(pool_slug: str, season_picks: list[dict]) -> int | None:
    """Returns the exact week a player reached the elimination loss threshold (1 for 2nd Chance, 2 for Main), or None."""
    thresh = 1 if pool_slug == "2nd_Chance" else 2
    losses = 0
    for p in sorted(season_picks, key=lambda x: (int(x.get("week") or 0), int(x.get("id") or 0))):
        if p.get("pick_state") == "Incorrect":
            losses += 1
            if losses >= thresh:
                return int(p["week"])
    return None

def get_podium_payout_amount(status: str, pool_cfg: dict) -> float:
    spots = PODIUM_SPOT_MAP.get(status)
    if not spots:
        return 0.0
    spot_vals = {
        1: float(pool_cfg.get("first_place_payout") or 0),
        2: float(pool_cfg.get("second_place_payout") or 0),
        3: float(pool_cfg.get("third_place_payout") or 0),
    }
    return sum(spot_vals[s] for s in spots) / len(spots)

def get_podium_place_phrase(status: str) -> str:
    return {
        "1st Place Loser": "1st",
        "1st & 2nd Place Loser": "tied for 1st & 2nd",
        "1st, 2nd, & 3rd Place Loser": "tied for 1st, 2nd, & 3rd",
        "2nd Place Loser": "2nd",
        "2nd & 3rd Place Loser": "tied for 2nd & 3rd",
        "3rd Place Loser": "3rd",
    }.get(status, "")

def is_podium_loser(bracket_status: str | None) -> bool:
    return (bracket_status or "") in PODIUM_SPOT_MAP

def is_actively_picking(bracket_status: str | None) -> bool:
    return (bracket_status or "Loser Bracket") in ACTIVE_PICKING_STATUSES

def _sb_points_sort_key(sb_guess: int | None, sb_actual: int | None) -> tuple[int, int]:
    if sb_actual is None:
        return (0, 0)
    if sb_guess is None:
        return (2, 999999)
    if sb_guess <= sb_actual:
        return (0, sb_actual - sb_guess)
    return (1, sb_guess - sb_actual)

def _assign_podium_spots(
    candidates: list[dict],
    spots: list[int],
    is_super_bowl: bool,
    sb_actual: int | None,
    season_wrong: dict[str, int],
    used_bye: dict[str, bool],
    week_wrong: dict[str, int] | None = None,
) -> dict[str, str]:
    if not candidates:
        return {}
    if not spots:
        return {str(c["user_id"]): "Eliminated This Week" for c in candidates}

    def rank_key(reg_row: dict):
        uid = str(reg_row["user_id"])
        w_err = week_wrong.get(uid, 0) if week_wrong is not None else 0
        s_err = season_wrong.get(uid, 0)
        b_used = 1 if used_bye.get(uid, False) else 0
        sb_key = _sb_points_sort_key(reg_row.get("sb_total_points"), sb_actual) if is_super_bowl else (0, 0)
        return (w_err, s_err, b_used, sb_key)

    ordered = sorted(candidates, key=rank_key)
    tiers: list[list[dict]] = []
    for row in ordered:
        if not tiers or rank_key(row) != rank_key(tiers[-1][0]):
            tiers.append([row])
        else:
            tiers[-1].append(row)

    assignments: dict[str, str] = {}
    rem_spots = list(spots)

    for tier in tiers:
        if not rem_spots:
            for row in tier:
                assignments[str(row["user_id"])] = "Eliminated This Week"
            continue

        n = len(tier)
        if n == 1:
            top_spot = rem_spots.pop(0)
            label = {1: "1st Place Loser", 2: "2nd Place Loser", 3: "3rd Place Loser"}[top_spot]
            assignments[str(tier[0]["user_id"])] = label
        else:
            claimed = rem_spots[:n]
            rem_spots = rem_spots[n:]
            spot_set = set(claimed)
            if is_super_bowl:
                if spot_set == {1, 2, 3}:
                    lbl = "1st, 2nd, & 3rd Place Loser"
                elif spot_set == {1, 2}:
                    lbl = "1st & 2nd Place Loser"
                elif spot_set == {2, 3}:
                    lbl = "2nd & 3rd Place Loser"
                elif spot_set == {1}:
                    lbl = "1st Place Loser"
                elif spot_set == {2}:
                    lbl = "2nd Place Loser"
                else:
                    lbl = "3rd Place Loser"
            else:
                if spot_set == {1, 2, 3}:
                    lbl = "Tiebreaker for 1st, 2nd, & 3rd"
                elif spot_set == {1, 2}:
                    lbl = "Tiebreaker for 1st & 2nd"
                elif spot_set == {2, 3}:
                    lbl = "Tiebreaker for 2nd & 3rd"
                elif spot_set == {1}:
                    lbl = "Tiebreaker for 1st & 2nd"
                elif spot_set == {2}:
                    lbl = "Tiebreaker for 2nd & 3rd"
                else:
                    lbl = "Tiebreaker for 3rd"

            for row in tier:
                assignments[str(row["user_id"])] = lbl

    return assignments

def recalculate_pool_brackets(
    supabase,
    pool_slug: str,
    week_num: int,
    all_regs: list[dict],
    all_picks: list[dict],
    week_matches: list[dict],
    purge_fn,
):
    """Evaluates eliminations, Status Pending, Tiebreakers, and Podium Losers without rolling Eliminated This Week early."""
    pool_regs = [r for r in all_regs if r.get("is_enrolled") and r.get("game_type") == pool_slug]
    pool_picks = [p for p in all_picks if p.get("game_type") == pool_slug]
    loss_limit = 1 if pool_slug == "2nd_Chance" else 2

    all_games_scored = bool(week_matches) and all(bool(m.get("winner")) for m in week_matches)
    is_super_bowl = (week_num == 22)
    sb_actual = next((m.get("sb_actual_points") for m in week_matches if m.get("sb_actual_points") is not None), None)

    season_wrong: dict[str, int] = {}
    week_wrong: dict[str, int] = {}
    used_bye: dict[str, bool] = {}

    for p in pool_picks:
        uid = str(p["user_id"])
        if p.get("pick_state") == "Incorrect":
            season_wrong[uid] = season_wrong.get(uid, 0) + 1
            if int(p.get("week") or 0) == week_num:
                week_wrong[uid] = week_wrong.get(uid, 0) + 1
        if (p.get("team_picked") or "").upper().strip() == "BYE":
            used_bye[uid] = True

    updates_by_id: dict[int, str] = {}

    # Evaluate active main/winner bracket players against loss threshold
    for r in pool_regs:
        cur_st = r.get("bracket_status") or "Loser Bracket"
        if cur_st not in ("Loser Bracket", "Winner Bracket", "Status Pending"):
            continue
        uid = str(r["user_id"])
        losses = season_wrong.get(uid, 0)
        if losses >= loss_limit:
            updates_by_id[r["id"]] = "Status Pending"
        elif pool_slug == "Main":
            updates_by_id[r["id"]] = "Loser Bracket" if losses == 0 else "Winner Bracket"
        else:
            updates_by_id[r["id"]] = "Loser Bracket"

    # Once all games in the week are scored, resolve Tiebreakers & Status Pending
    if all_games_scored:
        tb_spot_map = {
            "Tiebreaker for 1st & 2nd": [1, 2],
            "Tiebreaker for 1st, 2nd, & 3rd": [1, 2, 3],
            "Tiebreaker for 2nd & 3rd": [2, 3],
            "Tiebreaker for 3rd": [3],
        }
        for tb_label, tb_spots in tb_spot_map.items():
            tb_group = [
                r for r in pool_regs
                if updates_by_id.get(r["id"], r.get("bracket_status")) == tb_label
            ]
            if tb_group:
                res_map = _assign_podium_spots(
                    tb_group, tb_spots, is_super_bowl, sb_actual, season_wrong, used_bye, week_wrong=week_wrong
                )
                for r in tb_group:
                    updates_by_id[r["id"]] = res_map[str(r["user_id"])]

        claimed_spots: set[int] = set()
        surviving: list[dict] = []
        pending_list: list[dict] = []

        for r in pool_regs:
            st = updates_by_id.get(r["id"], r.get("bracket_status") or "Loser Bracket")
            if st in PODIUM_SPOT_MAP:
                claimed_spots.update(PODIUM_SPOT_MAP[st])
            elif st in ("Loser Bracket", "Winner Bracket"):
                surviving.append(r)
            elif st == "Status Pending":
                pending_list.append(r)

        open_spots = [s for s in (1, 2, 3) if s not in claimed_spots]

        if len(surviving) == 1 and open_spots and open_spots[0] == 1:
            sole_survivor = surviving.pop(0)
            updates_by_id[sole_survivor["id"]] = "1st Place Loser"
            open_spots.pop(0)

        if len(surviving) >= len(open_spots):
            for r in pending_list:
                updates_by_id[r["id"]] = "Eliminated This Week"
        else:
            spots_for_pending = open_spots[len(surviving):]
            res_map = _assign_podium_spots(
                pending_list, spots_for_pending, is_super_bowl, sb_actual, season_wrong, used_bye
            )
            for r in pending_list:
                updates_by_id[r["id"]] = res_map[str(r["user_id"])]

    for r in pool_regs:
        new_st = updates_by_id.get(r["id"])
        if new_st and new_st != r.get("bracket_status"):
            supabase.table("tournament_registrations").update({"bracket_status": new_st}).eq("id", r["id"]).execute()
            r["bracket_status"] = new_st
        final_st = r.get("bracket_status") or "Loser Bracket"
        if final_st in ("Eliminated", "Eliminated This Week"):
            purge_fn(supabase, str(r["user_id"]), pool_slug, week_num)
