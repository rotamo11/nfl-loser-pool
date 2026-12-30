import asyncio
import datetime
from zoneinfo import ZoneInfo
import background_cron_reminders
import lock_deadline
import os
import time
from types import SimpleNamespace
from nicegui import ui, app, run
from supabase import create_client, Client
from picks_module import render_picks_view
from overview_module import render_overview_view
from chat_module import render_chat_view
from rules_module import render_rules_view
from profile_module import render_profile_view
from admin_module import render_admin_view, is_admin_user
from enrollment_helper import get_open_registration_pools, notify_admins_of_join_request
from tiebreaker_helper import CURRENT_SEASON, is_actively_picking, is_podium_loser, get_pool_settings_map, fmt_money

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY", "")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY") or SUPABASE_SERVICE_KEY

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
supabase_auth: Client = create_client(SUPABASE_URL, SUPABASE_ANON_KEY)

app.add_static_files("/static", "static")

AUTH_CACHE_TTL = 900  # Cache auth & admin status for 15 minutes per session
ET_ZONE = ZoneInfo("America/New_York")

def claim_cron_slot(job_key: str) -> bool:
    """Atomically claims a unique job_key in Supabase so a slot never runs twice."""
    try:
        supabase.table("cron_execution_log").insert({"job_key": job_key}).execute()
        return True
    except Exception:
        return False

def auto_finalize_started_games():
    """Upgrades Confirmed picks to Finalized once their specific game has kicked off."""
    now_et = datetime.datetime.now(ET_ZONE)
    current_week = background_cron_reminders.get_current_nfl_week()

    matches = supabase.table("nfl_schedule").select("away_team, home_team, kickoff_time").eq("season", CURRENT_SEASON).eq("week", current_week).execute().data or []
    started_teams = set()
    for m in matches:
        ko_raw = m.get("kickoff_time")
        if not ko_raw:
            continue
        dt_et = datetime.datetime.fromisoformat(str(ko_raw).strip().replace(" ", "T")[:19]).replace(tzinfo=ET_ZONE)
        if now_et >= dt_et:
            if m.get("away_team"):
                started_teams.add(m["away_team"].upper().strip())
            if m.get("home_team"):
                started_teams.add(m["home_team"].upper().strip())

    if not started_teams:
        return

    conf_rows = (
        supabase.table("user_picks")
        .select("id, team_picked")
        .eq("season", CURRENT_SEASON)
        .eq("week", current_week)
        .eq("pick_state", "Confirmed")
        .execute()
        .data or []
    )
    lock_ids = [
        p["id"] for p in conf_rows
        if (p.get("team_picked") or "").replace("_SO", "").upper().strip() in started_teams
    ]
    if lock_ids:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        supabase.table("user_picks").update({
            "pick_state": "Finalized",
            "modified_by": "System (Kickoff Lock)",
            "modified": now_iso,
        }).in_("id", lock_ids).execute()
        print(f"[Scheduler] Kickoff lock finalized {len(lock_ids)} Confirmed pick(s) for Week {current_week}.")

async def railway_scheduler_loop():
    """Checks every 15 seconds for started early games, Thu/Sun reminders, and Sun Noon lock."""
    while True:
        try:
            now_et = datetime.datetime.now(ET_ZONE)
            date_tag = now_et.strftime("%Y-%m-%d")

            await run.io_bound(auto_finalize_started_games)

            # 0. Wednesday 12:00 AM ET -> Roll prior week's 'Eliminated This Week' into 'Eliminated'
            if now_et.weekday() == 2 and now_et.hour == 0 and now_et.minute < 5:
                if await run.io_bound(claim_cron_slot, f"rollover_elim_wed_{date_tag}"):
                    print(f"[Scheduler] Rolling 'Eliminated This Week' -> 'Eliminated' for new week ({date_tag})...")
                    await run.io_bound(
                        lambda: supabase.table("tournament_registrations")
                        .update({"bracket_status": "Eliminated"})
                        .eq("bracket_status", "Eliminated This Week")
                        .execute()
                    )

            # 1. Thursday 12:00 PM ET -> Missing Pick & Default Team Reminders
            if now_et.weekday() == 3 and now_et.hour == 12 and now_et.minute < 5:
                if await run.io_bound(claim_cron_slot, f"reminders_thu_{date_tag}"):
                    print(f"[Scheduler] Running Thursday 12:00 PM ET reminders ({date_tag})...")
                    await run.io_bound(background_cron_reminders.main)

            # 2. Sunday 9:00 AM ET -> Missing Pick & Default Team Reminders
            if now_et.weekday() == 6 and now_et.hour == 9 and now_et.minute < 5:
                if await run.io_bound(claim_cron_slot, f"reminders_sun_{date_tag}"):
                    print(f"[Scheduler] Running Sunday 9:00 AM ET reminders ({date_tag})...")
                    await run.io_bound(background_cron_reminders.main)

            # 3. Sunday 12:00 PM ET -> Weekly Deadline Lock & Auto-Assign
            if now_et.weekday() == 6 and now_et.hour == 12 and now_et.minute < 5:
                if await run.io_bound(claim_cron_slot, f"deadline_lock_sun_{date_tag}"):
                    print(f"[Scheduler] Running Sunday 12:00 PM ET deadline lock ({date_tag})...")
                    await run.io_bound(lock_deadline.run_deadline_lock_job)

        except Exception as err:
            print(f"[Scheduler Error] {err}")

        await asyncio.sleep(15)

app.on_startup(lambda: asyncio.create_task(railway_scheduler_loop()))

def get_authenticated_user():
    """Returns the active user (or masqueraded user), caching session checks for fast navigation."""
    now = time.time()
    cached_uid = app.storage.user.get("user_id")
    cached_email = app.storage.user.get("user_email")
    last_verified = app.storage.user.get("auth_verified_at", 0)

    real_user = None
    if cached_uid and cached_email and (now - last_verified) < AUTH_CACHE_TTL:
        real_user = SimpleNamespace(id=cached_uid, email=cached_email)
    else:
        refresh_token = app.storage.user.get("refresh_token")
        if not refresh_token:
            return None
        try:
            res = supabase_auth.auth.refresh_session(refresh_token)
            if res and res.session and res.user:
                app.storage.user["refresh_token"] = res.session.refresh_token
                app.storage.user["user_id"] = str(res.user.id)
                app.storage.user["user_email"] = res.user.email or ""
                app.storage.user["auth_verified_at"] = now

                if "dark_mode" not in app.storage.user or "first_login_complete" not in app.storage.user:
                    u_row = supabase.table("users").select("dark_mode, first_login_complete").eq("id", str(res.user.id)).execute().data or []
                    first_row = next(iter(u_row), {})
                    if first_row:
                        app.storage.user["dark_mode"] = bool(first_row.get("dark_mode", False))
                        app.storage.user["first_login_complete"] = bool(first_row.get("first_login_complete", False))

                real_user = res.user
        except Exception:
            saved_theme = app.storage.user.get("dark_mode", False)
            app.storage.user.clear()
            app.storage.user["dark_mode"] = saved_theme
            return None

    if not real_user:
        return None

    # Developer Masquerade Support
    masq_uid = app.storage.user.get("masquerade_uid")
    if masq_uid and str(masq_uid) != str(real_user.id):
        if get_cached_admin_status(real_user):
            return SimpleNamespace(id=masq_uid, email=f"masquerade:{masq_uid}")
        app.storage.user.pop("masquerade_uid", None)
        app.storage.user.pop("masquerade_name", None)

    return real_user

def get_cached_admin_status(user) -> bool:
    if not user:
        return False
    now = time.time()
    cached_val = app.storage.user.get("is_admin_cached")
    cached_at = app.storage.user.get("is_admin_cached_at", 0)
    if cached_val is not None and (now - cached_at) < AUTH_CACHE_TTL:
        return bool(cached_val)

    flag = is_admin_user(supabase, user)
    app.storage.user["is_admin_cached"] = flag
    app.storage.user["is_admin_cached_at"] = now
    return flag

def get_unread_chat_count(user) -> int:
    if not user:
        return 0
    try:
        u_rows = supabase.table("users").select("last_read_chat_at").eq("id", str(user.id)).execute().data or []
        first_row = next(iter(u_rows), {})
        last_read = first_row.get("last_read_chat_at")
        q = supabase.table("pool_chat").select("id", count="exact").neq("user_id", str(user.id))
        if last_read:
            q = q.gt("created_at", last_read)
        res = q.execute()
        return res.count or 0
    except Exception:
        return 0
def get_pending_join_count() -> int:
    try:
        res = supabase.table("enrollment_requests").select("id", count="exact").eq("status", "Pending").execute()
        return res.count or 0
    except Exception:
        return 0

def get_login_landing_defaults(uid: str) -> tuple[str, str]:
    """Returns (preferred_pool, preferred_route) based on podium/active/eliminated pool status."""
    try:
        regs = (
            supabase.table("tournament_registrations")
            .select("game_type, is_enrolled, bracket_status")
            .eq("user_id", str(uid))
            .eq("season", CURRENT_SEASON)
            .execute()
            .data or []
        )
        enrolled = [r for r in regs if r.get("is_enrolled")]
        by_pool = {r["game_type"]: r for r in enrolled}
        main_reg = by_pool.get("Main")
        sc_reg = by_pool.get("2nd_Chance")

        main_st = main_reg.get("bracket_status") if main_reg else None
        sc_st = sc_reg.get("bracket_status") if sc_reg else None

        main_podium = bool(main_reg and is_podium_loser(main_st))
        sc_podium = bool(sc_reg and is_podium_loser(sc_st))

        if main_podium and sc_podium:
            return "Main", "/"
        if main_podium:
            return "Main", "/"
        if sc_podium:
            return "2nd_Chance", "/"

        main_elim = bool(main_reg and not is_actively_picking(main_st))
        sc_active = bool(sc_reg and is_actively_picking(sc_st))

        if main_elim and sc_active:
            return "2nd_Chance", "/"

        if enrolled and all(not is_actively_picking(r.get("bracket_status")) for r in enrolled):
            return "Main", "/standings"
    except Exception:
        pass
    return "Main", "/"

def render_login_box():
    ui.label("Player Login").classes("text-2xl font-bold mb-2")
    email_input = ui.input("Email Address").classes("w-full")
    pass_input = ui.input("Password", password=True, password_toggle_button=True).classes("w-full")

    def attempt_login():
        try:
            res = supabase_auth.auth.sign_in_with_password({
                "email": email_input.value.strip(),
                "password": pass_input.value.strip(),
            })
            if res and res.session and res.user:
                app.storage.user["refresh_token"] = res.session.refresh_token
                app.storage.user["user_id"] = str(res.user.id)
                app.storage.user["user_email"] = res.user.email or ""
                app.storage.user["auth_verified_at"] = time.time()

                u_row = supabase.table("users").select("dark_mode, is_admin, first_login_complete").eq("id", str(res.user.id)).execute().data or []
                first_row = next(iter(u_row), {})
                if first_row:
                    app.storage.user["dark_mode"] = bool(first_row.get("dark_mode", False))
                    app.storage.user["is_admin_cached"] = bool(first_row.get("is_admin", False))
                    app.storage.user["is_admin_cached_at"] = time.time()
                    app.storage.user["first_login_complete"] = bool(first_row.get("first_login_complete", False))

                pref_pool, pref_route = get_login_landing_defaults(str(res.user.id))
                app.storage.user["pool"] = pref_pool
                app.storage.user["pool_initialized_for"] = str(res.user.id)
                app.storage.user["active_route"] = pref_route
                ui.notify("Logged in! Session saved for 7 days.", type="positive")
                if pref_route != "/":
                    ui.run_javascript(f"window.location.href = {pref_route!r}")
                else:
                    ui.navigate.reload()
        except Exception as e:
            ui.notify(f"Login Error: {str(e)}", type="negative", timeout=8000)

    email_input.on("keydown.enter", attempt_login)
    pass_input.on("keydown.enter", attempt_login)
    ui.button("Login", on_click=attempt_login).classes("w-full mt-3 bg-blue-600 text-white font-bold")

    def open_forgot_password_dialog():
        with ui.dialog() as fp_dlg, ui.card().classes("w-full max-w-md p-5"):
            ui.label("Reset Your Password").classes("text-lg font-black mb-1")
            ui.label("Enter your account email address and we'll send you a password reset link from Supabase Auth.").classes("text-xs opacity-75 mb-3")

            fp_email = ui.input("Account Email Address", value=(email_input.value or "").strip()).classes("w-full mb-3")

            async def send_reset_link():
                target_em = (fp_email.value or "").strip().lower()
                if not target_em or "@" not in target_em:
                    ui.notify("Please enter a valid email address.", type="negative")
                    return

                fp_btn.props("loading")
                app_url = os.environ.get("APP_URL", "https://nfl-loser-pool-production.up.railway.app").rstrip("/")
                try:
                    await run.io_bound(
                        lambda: supabase_auth.auth.reset_password_for_email(
                            target_em,
                            {"redirect_to": f"{app_url}/reset-password"},
                        )
                    )
                    fp_dlg.close()
                    ui.notify("If an account exists for that email, a reset link from Supabase Auth has been sent!", type="positive", timeout=6000)
                except Exception as err:
                    ui.notify(f"Reset request error: {err}", type="negative", timeout=8000)
                finally:
                    fp_btn.props(remove="loading")

            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("Cancel", on_click=fp_dlg.close).props("flat")
                fp_btn = ui.button("Send Reset Link", on_click=send_reset_link, color="primary").classes("font-bold")

        fp_dlg.open()

    with ui.row().classes("w-full justify-end mt-1"):
        ui.button("Forgot Password?", on_click=open_forgot_password_dialog).props("flat dense no-caps size=sm").classes(
            "text-xs font-semibold text-blue-600 dark:text-blue-400"
        )

    open_pools = get_open_registration_pools(supabase)
    if open_pools:
        ui.separator().classes("my-4")
        ui.label("Don't have an account yet?").classes("text-xs opacity-75 text-center w-full mb-1")

        def open_guest_join_dialog():
            pool_choices = {k: k.replace("_", " ") for k in open_pools.keys()}
            default_choice = next(iter(pool_choices.keys()))

            with ui.dialog() as join_dlg, ui.card().classes("w-full max-w-md p-5"):
                ui.label("Request to Join the NFL Loser Pool").classes("text-lg font-black mb-1")
                ui.label("Submit your details below. Once approved by the Commissioner, your login will be activated and email sent.").classes("text-xs opacity-75 mb-3")

                pool_sel = ui.select(pool_choices, value=default_choice, label="Pool to Join").classes("w-full mb-2")
                uname_in = ui.input("Desired Display Username (Shown on Standing)").classes("w-full mb-2")
                with ui.row().classes("w-full gap-2 no-wrap mb-2"):
                    fn_in = ui.input("First Name").classes("flex-1")
                    ln_in = ui.input("Last Name").classes("flex-1")
                em_in = ui.input("Email Address").classes("w-full mb-2")
                ph_in = ui.input("Cell Phone (Optional)").classes("w-full mb-3")

                async def submit_guest_request():
                    clean_email = (em_in.value or "").strip().lower()
                    clean_user = (uname_in.value or "").strip()
                    if not clean_email or "@" not in clean_email or not clean_user:
                        ui.notify("Please enter a valid email address and username.", type="negative")
                        return

                    sub_btn.props("loading")
                    payload = {
                        "user_id": None,
                        "email": clean_email,
                        "username": clean_user,
                        "first_name": (fn_in.value or "").strip(),
                        "last_name": (ln_in.value or "").strip(),
                        "cell_phone": (ph_in.value or "").strip(),
                        "game_type": pool_sel.value,
                        "status": "Pending",
                    }
                    try:
                        await run.io_bound(lambda: supabase.table("enrollment_requests").insert(payload).execute())
                        await run.io_bound(notify_admins_of_join_request, supabase, payload)
                        join_dlg.close()
                        ui.notify("Join request sent! The Commissioner has been notified.", type="positive", timeout=6000)
                    finally:
                        sub_btn.props(remove="loading")

                with ui.row().classes("w-full justify-end gap-2 mt-2"):
                    ui.button("Cancel", on_click=join_dlg.close).props("flat")
                    sub_btn = ui.button("Submit Request", on_click=submit_guest_request, color="primary").classes("font-bold")

            join_dlg.open()

        ui.button("Request to Join Pool", icon="person_add", on_click=open_guest_join_dialog, color="secondary").props("outline").classes("w-full font-bold")

def render_password_recovery_box():
    ui.label("Set New Password").classes("text-2xl font-bold mb-1")
    ui.label("Enter your new password below to finish resetting your account.").classes("text-xs opacity-75 mb-3")

    new_pwd = ui.input("New Password (Min 6 characters)", password=True, password_toggle_button=True).classes("w-full mb-2")
    conf_pwd = ui.input("Confirm New Password", password=True, password_toggle_button=True).classes("w-full mb-3")

    async def complete_reset():
        p1 = (new_pwd.value or "").strip()
        p2 = (conf_pwd.value or "").strip()

        if len(p1) < 6:
            ui.notify("Password must be at least 6 characters.", type="negative")
            return
        if p1 != p2:
            ui.notify("Passwords do not match.", type="negative")
            return

        upd_btn.props("loading")
        try:
            # Read both PKCE (?code=...) and Implicit (#access_token=...) directly from browser URL
            url_data = await ui.run_javascript("""
                const url = new URL(window.location.href);
                const hashParams = new URLSearchParams(window.location.hash.substring(1));
                return {
                    code: url.searchParams.get('code') || '',
                    access_token: hashParams.get('access_token') || url.searchParams.get('access_token') || ''
                };
            """, timeout=5.0)

            code_val = (url_data or {}).get("code", "").strip()
            token_val = (url_data or {}).get("access_token", "").strip()

            target_uid = None
            if code_val:
                session_res = await run.io_bound(lambda: supabase_auth.auth.exchange_code_for_session({"auth_code": code_val}))
                if session_res and session_res.user:
                    target_uid = str(session_res.user.id)
            elif token_val:
                user_info = await run.io_bound(lambda: supabase.auth.get_user(token_val))
                if user_info and user_info.user:
                    target_uid = str(user_info.user.id)

            if not target_uid:
                ui.notify("Invalid or expired recovery link. Request a new reset link on the login screen.", type="negative", timeout=8000)
                return

            await run.io_bound(lambda: supabase.auth.admin.update_user_by_id(target_uid, {"password": p1}))
            ui.notify("Password updated! Please log in with your new password.", type="positive", timeout=6000)
            ui.run_javascript("window.location.href = '/'")
        except Exception as err:
            ui.notify(f"Password reset error: {err}", type="negative", timeout=8000)
        finally:
            upd_btn.props(remove="loading")

    upd_btn = ui.button("Update Password", on_click=complete_reset, color="primary").classes("w-full font-bold")

@ui.page("/")
@ui.page("/{subpath:path}")
def spa_shell(subpath: str = ""):
    is_dark = app.storage.user.get("dark_mode", False)
    ui.dark_mode(value=is_dark)
    ui.query("body").classes("bg-slate-950" if is_dark else "bg-slate-100")

    ui.add_head_html("""
        <link rel="icon" type="image/png" href="/static/loser-logo.png?v=2">
        <link rel="shortcut icon" href="/static/favicon.ico?v=2">
        <link rel="apple-touch-icon" href="/static/loser-logo.png?v=2">
    """)

    # Sync active_route on initial page load / refresh
    app.storage.user["active_route"] = "/" + subpath.strip("/") if subpath.strip("/") else "/"

    user = get_authenticated_user()
    if user:
        active_uid = str(user.id)
        if app.storage.user.get("pool_initialized_for") != active_uid:
            pref_pool, pref_route = get_login_landing_defaults(active_uid)
            app.storage.user["pool"] = pref_pool
            app.storage.user["pool_initialized_for"] = active_uid
            if app.storage.user.get("active_route", "/") == "/" and pref_route != "/":
                app.storage.user["active_route"] = pref_route
                ui.navigate.to(pref_route)
    elif app.storage.user.get("pool") not in ["Main", "2nd_Chance"]:
        app.storage.user["pool"] = "Main"

    logo_url = "/static/loser-logo.png" if os.path.exists("static/loser-logo.png") else ""

    # Masquerade Banner
    if user and app.storage.user.get("masquerade_uid"):
        masq_name = app.storage.user.get("masquerade_name", "Player")
        with ui.row().classes("w-full bg-purple-700 text-white px-4 py-1.5 items-center justify-between text-xs font-bold"):
            ui.label(f"MASQUERADE MODE ACTIVE — Viewing as: {masq_name}")

            def exit_masquerade():
                app.storage.user.pop("masquerade_uid", None)
                app.storage.user.pop("masquerade_name", None)
                app.storage.user.pop("pool_initialized_for", None)
                app.storage.user["active_route"] = "/admin"
                ui.run_javascript("window.location.href = '/admin'")

            ui.button("Exit Masquerade", on_click=exit_masquerade, color="black").props("dense no-caps").classes(
                "bg-black text-white font-bold px-3 py-1 rounded text-xs"
            )

    @ui.refreshable
    def app_shell():
        current_tab = app.storage.user.get("pool", "Main")
        is_2nd = (current_tab == "2nd_Chance")
        pool_hex = "#974706" if is_2nd else "#1d3d70"
        active_path = app.storage.user.get("active_route", "/")

        banner_bg = "bg-slate-950 text-white" if is_dark else "bg-slate-100 text-slate-900"
        week_hdr_cls = "text-amber-400" if is_dark else ("text-amber-800" if is_2nd else "text-blue-900")
        purse_cls = "text-amber-300" if is_dark else ("text-amber-900" if is_2nd else "text-blue-950")
        text_muted = "text-white/75" if is_dark else "text-slate-600"

        with ui.column().classes(f"w-full items-center pt-2 px-3 pb-0 {banner_bg}"):
            # 1. Centered Logo + Title
            with ui.row().classes("w-full max-w-5xl items-center justify-center gap-2.5 mt-1 no-wrap"):
                if logo_url:
                    ui.html(f'<img src="{logo_url}" class="h-10 w-10 md:h-12 md:w-12 object-contain p-0.5 shrink-0 rounded" />')
                ui.label("NFL Loser Pool").classes("text-2xl sm:text-3xl md:text-4xl font-black tracking-tight whitespace-nowrap")

            # 2. Centered Rules Summary, Deadline Pill, & Purse History
            with ui.column().classes("w-full max-w-5xl items-center text-center justify-center gap-1 md:gap-2 mt-2"):
                with ui.row().classes("w-full justify-center gap-4 md:gap-10 text-xs md:text-sm"):
                    with ui.column().classes("items-center gap-0 md:gap-0.5"):
                        ui.label("Weeks 1-14").classes(f"font-extrabold {week_hdr_cls}")
                        ui.label("Pick 1 team to lose")
                    with ui.column().classes("items-center gap-0 md:gap-0.5"):
                        ui.label("Weeks 15-18").classes(f"font-extrabold {week_hdr_cls}")
                        ui.label("Pick 2 teams to lose")
                    with ui.column().classes("items-center gap-0 md:gap-0.5"):
                        ui.label("Playoffs").classes(f"font-extrabold {week_hdr_cls}")
                        ui.label("Pick ALL losers (repeats allowed)")

                ui.label("Weekly Deadline: Noon ET Sunday, or by kickoff of earlier game").classes(
                    "text-xs md:text-sm font-bold text-white px-3 md:px-5 py-1 md:py-1.5 rounded-full mt-1"
                ).style(f"background-color: {pool_hex};")

                s_map = get_pool_settings_map(supabase)
                cfg = s_map["2nd_Chance"] if is_2nd else s_map["Main"]
                p_cnt = int(cfg.get("player_count") or 0)
                p1, p2, p3 = cfg.get("first_place_payout", 0), cfg.get("second_place_payout", 0), cfg.get("third_place_payout", 0)
                total_purse = float(p1 or 0) + float(p2 or 0) + float(p3 or 0)
                sep_char = ":" if is_2nd else " |"
                ui.label(
                    f"{p_cnt} Players{sep_char} {fmt_money(total_purse)} Purse ({fmt_money(p1)} 1st / {fmt_money(p2)} 2nd / {fmt_money(p3)} 3rd)"
                ).classes(f"text-xs md:text-base font-bold mt-1 {purse_cls}")
                if cfg.get("last_year_losers"):
                    ui.label(f"Last Year's Losers: {cfg['last_year_losers']}").classes(f"text-[11px] md:text-sm {text_muted}")

            # 3. 50/50 Split Primary Pool Selector Bar
            def select_pool(target_pool: str):
                if app.storage.user.get("pool") != target_pool:
                    app.storage.user["pool"] = target_pool
                    app_shell.refresh()

            border_bar = "border-slate-700" if is_dark else "border-slate-300"
            inactive_txt = "text-slate-200 hover:bg-white/10" if is_dark else "text-slate-700 hover:bg-slate-200/70"

            with ui.row().classes(f"w-full max-w-5xl mt-3 rounded-lg overflow-hidden border {border_bar} gap-0 no-wrap"):
                main_active = (current_tab == "Main")
                main_el = ui.label("Main").classes(
                    "flex-1 py-2.5 text-center font-black text-sm md:text-base cursor-pointer select-none transition-colors "
                    + ("text-white" if main_active else f"bg-transparent {inactive_txt}")
                )
                if main_active:
                    main_el.style("background-color: #1d3d70;")
                main_el.on("click", lambda: select_pool("Main"))

                sc_active = (current_tab == "2nd_Chance")
                sc_el = ui.label("2nd Chance").classes(
                    "flex-1 py-2.5 text-center font-black text-sm md:text-base cursor-pointer select-none transition-colors "
                    + ("text-white" if sc_active else f"bg-transparent {inactive_txt}")
                )
                if sc_active:
                    sc_el.style("background-color: #974706;")
                sc_el.on("click", lambda: select_pool("2nd_Chance"))

            # 4. Instant SPA Navigation Row
            is_masquerading = bool(app.storage.user.get("masquerade_uid"))
            is_adm = False if is_masquerading else get_cached_admin_status(user)
            pending_joins = get_pending_join_count() if is_adm else 0
            unread_chat = get_unread_chat_count(user) if active_path != "/chat" else 0

            with ui.row().classes("w-full max-w-5xl justify-around items-center py-2.5 mt-1 text-xs md:text-sm font-bold flex-wrap gap-2"):
                nav_items = [
                    ("Picks", "/"),
                    ("Standings", "/standings"),
                    ("Chat", "/chat"),
                    ("Rules", "/rules"),
                    ("Profile", "/profile"),
                ]
                if is_adm:
                    nav_items.append(("Admin", "/admin"))

                for label, route in nav_items:
                    is_active = (active_path == route)
                    if is_active:
                        cls = "text-amber-400 underline underline-offset-4" if is_dark else (
                            "text-amber-700 underline underline-offset-4" if is_2nd else "text-blue-700 underline underline-offset-4"
                        )
                    else:
                        cls = "text-white/80 hover:text-white" if is_dark else "text-slate-600 hover:text-slate-900"

                    with ui.row().classes("items-center gap-1 no-wrap cursor-pointer") as nav_btn:
                        ui.label(label).classes(cls)
                        if label == "Chat" and unread_chat > 0:
                            badge_txt = "9+" if unread_chat > 9 else str(unread_chat)
                            ui.label(badge_txt).classes(
                                "bg-red-600 text-white text-[10px] font-black px-1.5 py-0.2 rounded-full leading-tight shadow-sm"
                            )
                        elif label == "Admin" and pending_joins > 0:
                            badge_txt = "9+" if pending_joins > 9 else str(pending_joins)
                            ui.label(badge_txt).classes(
                                "bg-red-600 text-white text-[10px] font-black px-1.5 py-0.2 rounded-full leading-tight shadow-sm"
                            )

                    def go_to_route(r=route):
                        app.storage.user["active_route"] = r
                        ui.navigate.to(r)
                        app_shell.refresh()

                    nav_btn.on("click", go_to_route)

        # --- MAIN CONTENT CONTAINER WITH ui.sub_pages ---
        card_theme = "bg-slate-950 text-white border border-slate-800" if is_dark else "bg-slate-100 text-slate-900 border border-slate-200"
        with ui.column().classes("w-full items-center px-3 pb-8 pt-1"):
            with ui.card().classes(f"w-full max-w-5xl p-5 rounded-xl shadow-xl {card_theme}").style(f"border-top: 4px solid {pool_hex};"):

                if not user:
                    if active_path == "/reset-password":
                        render_password_recovery_box()
                    else:
                        render_login_box()
                elif not app.storage.user.get("first_login_complete", True) and not app.storage.user.get("masquerade_uid"):
                    render_first_login_password_box(user)
                else:
                    pool_now = app.storage.user.get("pool", "Main")
                    ui.sub_pages({
                        "/": lambda: render_picks_view(supabase, user, pool_now),
                        "/standings": lambda: render_overview_view(supabase, user, pool_now),
                        "/chat": lambda: render_chat_view(supabase, user),
                        "/rules": lambda: render_rules_view(pool_now),
                        "/profile": lambda: render_profile_view(supabase, user),
                        "/admin": lambda: render_admin_view(supabase, user),
                    }).classes("w-full")

    app_shell()

def render_first_login_password_box(user):
    uid = str(user.id)
    ui.label("Welcome! Set Your New Password").classes("text-2xl font-bold mb-1")
    ui.label("Since this is your first time logging in with a temporary password, please set a personal password before continuing.").classes("text-xs opacity-75 mb-3")

    new_pwd = ui.input("New Password (Min 6 characters)", password=True, password_toggle_button=True).classes("w-full mb-2")
    conf_pwd = ui.input("Confirm New Password", password=True, password_toggle_button=True).classes("w-full mb-3")

    async def save_first_password():
        p1 = (new_pwd.value or "").strip()
        p2 = (conf_pwd.value or "").strip()
        if len(p1) < 6:
            ui.notify("Password must be at least 6 characters.", type="negative")
            return
        if p1 != p2:
            ui.notify("Passwords do not match.", type="negative")
            return

        btn.props("loading")
        try:
            await run.io_bound(lambda: supabase.auth.admin.update_user_by_id(uid, {"password": p1}))
            await run.io_bound(lambda: supabase.table("users").update({"first_login_complete": True}).eq("id", uid).execute())
            app.storage.user["first_login_complete"] = True
            ui.notify("Password saved! Welcome to the NFL Loser Pool.", type="positive", timeout=5000)
            ui.run_javascript("window.location.href = '/'")
        except Exception as err:
            ui.notify(f"Error updating password: {err}", type="negative", timeout=8000)
        finally:
            btn.props(remove="loading")

    btn = ui.button("Save Password & Continue", on_click=save_first_password, color="primary").classes("w-full font-bold")

from pathlib import Path

if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8080)),
        title="NFL Loser Pool",
        favicon=Path("static/favicon.ico"),
        storage_secret=os.environ.get("STORAGE_SECRET", "nfl_loser_pool_secret_2026_key"),
        ws_max_size=16777216,
        reconnect_timeout=30.0,
    )
