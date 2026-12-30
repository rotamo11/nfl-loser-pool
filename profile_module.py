from nicegui import ui, app
from tiebreaker_helper import (
    CURRENT_SEASON,
    is_podium_loser,
    get_pool_settings_map,
    compute_reg_payout,
    compute_elimination_week,
    fmt_money,
)

def render_profile_view(supabase, user):
    user_id = str(user.id)
    personal_topic = f"nflloserpool-{user_id[:8]}"

    res = supabase.table("users").select("*").eq("id", user_id).execute().data
    profile = res[0] if (isinstance(res, list) and len(res) > 0) else {}

    all_user_regs = (
        supabase.table("tournament_registrations")
        .select("*")
        .eq("user_id", user_id)
        .eq("is_enrolled", True)
        .execute()
        .data or []
    )
    all_user_picks = (
        supabase.table("user_picks")
        .select("id, season, game_type, week, team_picked, pick_state")
        .eq("user_id", user_id)
        .execute()
        .data or []
    )
    settings_2026 = get_pool_settings_map(supabase, CURRENT_SEASON)

    ui.label("Profile & Notification Settings").classes("text-xl font-black")
    ui.label(f"Account Email: {user.email}").classes("text-xs opacity-70 mb-4")

    # --- TOP SECTION: APPEARANCE / THEME PREFERENCE ---
    is_dark = app.storage.user.get("dark_mode", False)
    with ui.card().classes("w-full p-4 mb-4 border border-slate-300 dark:border-slate-700 shadow-none"):
        with ui.row().classes("w-full items-center justify-between gap-2"):
            with ui.column().classes("gap-0"):
                ui.label("Appearance & Display Theme").classes("text-base font-extrabold")
                ui.label("Switch between Light and Dark mode for content cards.").classes("text-xs opacity-75")

            def on_theme_toggle(e):
                app.storage.user["dark_mode"] = e.value
                try:
                    supabase.table("users").update({"dark_mode": e.value}).eq("id", user_id).execute()
                except Exception:
                    pass
                ui.navigate.reload()

            ui.switch("Dark Mode", value=is_dark, on_change=on_theme_toggle).classes("font-bold")

    with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 gap-6 mb-4"):

        # --- LEFT COLUMN: IDENTITY & ALERT SETTINGS ---
        with ui.card().classes("w-full p-4 border border-slate-300 dark:border-slate-700 shadow-none"):
            ui.label("League Identity & Deadline Alerts").classes("text-base font-extrabold mb-3")

            username_in = ui.input(
                "Display Username (Shown on Brackets)",
                value=profile.get("username") or ""
            ).classes("w-full mb-2")

            with ui.row().classes("w-full gap-2 no-wrap mb-2"):
                first_in = ui.input("First Name", value=profile.get("first_name") or "").classes("flex-1")
                last_in = ui.input("Last Name", value=profile.get("last_name") or "").classes("flex-1")

            phone_in = ui.input(
                "Cell Phone (Optional)",
                value=profile.get("cell_phone") or "",
                placeholder="e.g. 207-555-1212",
            ).classes("w-full")
            ui.label("Optional — only used as a backup to text you if needed.").classes("text-xs opacity-70 mb-2")

            ui.label("Automated Reminder Channels:").classes("text-xs font-bold opacity-80 mt-1")
            email_chk = ui.checkbox(
                "Send Thursday Noon & Sunday 9 AM ET Email Reminders",
                value=bool(profile.get("alert_email", True))
            )
            push_chk = ui.checkbox(
                "Enable Thursday Noon & Sunday 9 AM ET ntfy.sh Push Alerts",
                value=bool(profile.get("alert_sms", False))
            )

            with ui.row().classes("w-full items-center gap-2 no-wrap mb-1"):
                ui.input(
                    "Your Personal ntfy.sh Push Topic",
                    value=personal_topic
                ).props("readonly").classes("flex-1")
                ui.button(
                    icon="content_copy",
                    on_click=lambda: (ui.clipboard.write(personal_topic), ui.notify("Topic copied to clipboard!", type="info"))
                ).props("flat round dense").tooltip("Copy personal topic")

            ui.label(
                f"Free Mobile Push: Install the ntfy app on iOS/Android and subscribe to '{personal_topic}' which is your personal topic for alerts."
            ).classes("text-[11px] opacity-75 mb-3")

            def save_profile_settings():
                clean_user = username_in.value.strip()
                if not clean_user:
                    ui.notify("Username cannot be empty.", type="negative")
                    return
                try:
                    supabase.table("users").update({
                        "username": clean_user,
                        "first_name": first_in.value.strip(),
                        "last_name": last_in.value.strip(),
                        "cell_phone": phone_in.value.strip(),
                        "alert_email": email_chk.value,
                        "alert_sms": push_chk.value,
                    }).eq("id", user_id).execute()
                    ui.notify("Profile & notification settings saved!", type="positive")
                except Exception as e:
                    ui.notify(f"Error saving profile: {str(e)}", type="negative")

            ui.button("Save Profile & Alerts", on_click=save_profile_settings, color="primary").classes("w-full mt-4 font-bold")

        # --- RIGHT COLUMN: ACCOUNT SECURITY & PASSWORD ---
        with ui.card().classes("w-full p-4 border border-slate-300 dark:border-slate-700 shadow-none self-start"):
            ui.label("Account Security & Password").classes("text-base font-extrabold mb-3")
            ui.label("Update your login password below. Passwords must be at least 6 characters long.").classes("text-xs opacity-75 mb-3")

            new_pwd = ui.input(
                "New Password",
                password=True,
                password_toggle_button=True
            ).classes("w-full mb-2")

            confirm_pwd = ui.input(
                "Confirm New Password",
                password=True,
                password_toggle_button=True
            ).classes("w-full mb-3")

            def update_password():
                p1 = new_pwd.value.strip()
                p2 = confirm_pwd.value.strip()

                if len(p1) < 6:
                    ui.notify("Password must be at least 6 characters.", type="negative")
                    return
                if p1 != p2:
                    ui.notify("Passwords do not match.", type="negative")
                    return

                try:
                    supabase.auth.admin.update_user_by_id(user_id, {"password": p1})
                    supabase.table("users").update({"first_login_complete": True}).eq("id", user_id).execute()
                    new_pwd.value = ""
                    confirm_pwd.value = ""
                    ui.notify("Password updated successfully!", type="positive")
                except Exception as e:
                    ui.notify(f"Password update failed: {str(e)}", type="negative")

            ui.button("Update Password", on_click=update_password, color="secondary").classes("w-full mt-2 font-bold")

    # --- HISTORICAL STATS SECTION (FULL WIDTH) ---
    picks_by_season_pool: dict[tuple[int, str], list[dict]] = {}
    for p in all_user_picks:
        s_val = int(p.get("season") or CURRENT_SEASON)
        picks_by_season_pool.setdefault((s_val, p["game_type"]), []).append(p)

    history_rows = []
    elim_weeks_all = []
    total_money_won = 0.0

    sorted_regs = sorted(
        all_user_regs,
        key=lambda r: (-int(r.get("season") or CURRENT_SEASON), 0 if r.get("game_type") == "Main" else 1),
    )

    for r in sorted_regs:
        s_yr = int(r.get("season") or CURRENT_SEASON)
        gtype = r["game_type"]
        pool_lbl = "2nd Chance" if gtype == "2nd_Chance" else "Main"
        st = r.get("bracket_status") or "Loser Bracket"
        s_picks = picks_by_season_pool.get((s_yr, gtype), [])
        elim_wk = compute_elimination_week(gtype, s_picks)
        cfg_for_yr = get_pool_settings_map(supabase, s_yr).get(gtype, settings_2026.get(gtype, {}))
        won_amt = compute_reg_payout(r, cfg_for_yr)
        total_money_won += won_amt

        if is_podium_loser(st):
            outcome_txt = f"🏆 {st}" + (f" ({fmt_money(won_amt)})" if won_amt > 0 else "")
            is_podium = True
        elif st in ("Eliminated", "Eliminated This Week", "Status Pending"):
            if elim_wk:
                outcome_txt = f"Eliminated — Week {elim_wk}"
                elim_weeks_all.append(elim_wk)
            else:
                outcome_txt = st
            is_podium = False
        else:
            outcome_txt = f"Active ({st})"
            is_podium = False

        history_rows.append({
            "season": s_yr,
            "pool_label": pool_lbl,
            "game_type": gtype,
            "outcome": outcome_txt,
            "is_podium": is_podium,
        })

    first_season = min((h["season"] for h in history_rows), default=CURRENT_SEASON)
    avg_elim_str = f"Week {round(sum(elim_weeks_all) / len(elim_weeks_all), 1)}" if elim_weeks_all else "N/A"
    cur_season_entries = [h for h in history_rows if h["season"] == CURRENT_SEASON]
    prev_season_entries = [h for h in history_rows if h["season"] == CURRENT_SEASON - 1]

    cur_summary = " | ".join(f"{h['pool_label']}: {h['outcome']}" for h in cur_season_entries) or "Not Enrolled"
    prev_summary = " | ".join(f"{h['pool_label']}: {h['outcome']}" for h in prev_season_entries) or "Did Not Play"

    with ui.card().classes("w-full p-4 mb-4 border border-slate-300 dark:border-slate-700 shadow-none"):
        ui.label("Career & Historical Pool Stats").classes("text-base font-extrabold mb-3")

        with ui.grid().classes("w-full grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 mb-4"):
            for stat_lbl, stat_val, accent_cls in [
                (f"Current Season ({CURRENT_SEASON})", cur_summary, "border-blue-500/40"),
                (f"Previous Season ({CURRENT_SEASON - 1})", prev_summary, "border-amber-500/40"),
                ("First Season Joined", str(first_season), "border-slate-300 dark:border-slate-700"),
                ("Average Week Eliminated", avg_elim_str, "border-slate-300 dark:border-slate-700"),
                ("Total Money Won", fmt_money(total_money_won), "border-emerald-500/40"),
            ]:
                with ui.card().classes(f"w-full p-3 border {accent_cls} shadow-none"):
                    ui.label(stat_lbl).classes("text-[11px] font-bold uppercase opacity-70")
                    ui.label(stat_val).classes("text-sm font-black mt-0.5")

        ui.label("Season-by-Season History").classes("text-sm font-extrabold mb-2")
        if not history_rows:
            ui.label("No pool history recorded yet.").classes("text-xs opacity-70 italic")
        else:
            with ui.column().classes("w-full gap-1.5"):
                for h in history_rows:
                    row_cls = (
                        "bg-emerald-500/10 border-emerald-500/40"
                        if h["is_podium"]
                        else "border-slate-200 dark:border-slate-800"
                    )
                    with ui.row().classes(f"w-full items-center justify-between px-3 py-2 rounded-lg border {row_cls} gap-2"):
                        with ui.row().classes("items-center gap-2"):
                            ui.label(str(h["season"])).classes("text-sm font-black w-12")
                            ui.badge(
                                h["pool_label"],
                                color="amber-8" if h["game_type"] == "2nd_Chance" else "primary",
                            ).classes("text-[10px] font-bold")
                        ui.label(h["outcome"]).classes("text-xs md:text-sm font-extrabold text-right")

    # --- BOTTOM SECTION: COMMISH CONTACT & LOGOUT (FULL WIDTH) ---
    with ui.card().classes("w-full p-4 border border-slate-300 dark:border-slate-700 shadow-none"):
        with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
            with ui.row().classes("items-center gap-1 text-xs md:text-sm"):
                ui.label("Questions? Email the Commish:").classes("opacity-80 font-semibold")
                ui.link("nfl.loser.pool@gmail.com", "mailto:nfl.loser.pool@gmail.com", new_tab=True).classes(
                    "font-bold text-blue-600 dark:text-blue-400 underline"
                )

            def handle_logout():
                saved_theme = app.storage.user.get("dark_mode", False)
                app.storage.user.clear()
                app.storage.user["dark_mode"] = saved_theme
                ui.run_javascript("window.location.href = '/'")

            ui.button("Logout", icon="logout", on_click=handle_logout, color="red").props("outline").classes("font-bold px-5")
