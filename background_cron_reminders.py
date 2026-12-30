import os
import smtplib
import socket
import json
import datetime
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr
from zoneinfo import ZoneInfo
from supabase import create_client, Client
from tiebreaker_helper import CURRENT_SEASON, is_actively_picking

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

def send_smtp_email(smtp_user: str, smtp_pass: str, to_addr: str, subject: str, body: str, html_body: str = ""):
    webhook_url = os.environ.get("GMAIL_WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("GMAIL_WEBHOOK_SECRET", "").strip()

    if webhook_url and webhook_secret:
        payload = json.dumps({
            "secret": webhook_secret,
            "to": to_addr.strip(),
            "subject": subject,
            "body": body,
            "htmlBody": html_body,
        }).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            res_data = json.loads(resp.read().decode("utf-8"))
            if not res_data.get("ok"):
                raise RuntimeError(f"Gmail webhook error: {res_data.get('error')}")
        return

    clean_user = smtp_user.strip()
    clean_pass = smtp_pass.replace(" ", "").strip()
    smtp_server = ".".join(["smtp", "gmail", "com"])

    msg = EmailMessage()
    msg["From"] = formataddr(("NFL Loser Pool", clean_user))
    msg["To"] = to_addr.strip()
    msg["Subject"] = subject
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP_SSL(smtp_server, 465, local_hostname="localhost", timeout=15) as server:
        server.login(clean_user, clean_pass)
        server.send_message(msg)

def send_ntfy_push(topic: str, title: str, message: str, click_url: str = ""):
    if not topic:
        return
    app_url = os.environ.get("APP_URL", "https://nfl-loser-pool-production.up.railway.app").rstrip("/")
    icon_url = f"{app_url}/static/loser-logo.png"
    ntfy_host = ".".join(["ntfy", "sh"])
    url = f"https://{ntfy_host}/{topic.strip()}"

    headers = {
        "Title": title,
        "Priority": "high",
        "Icon": icon_url,
        "Markdown": "yes",
        "Content-Type": "text/plain; charset=utf-8",
    }
    if click_url:
        headers["Click"] = click_url

    req = urllib.request.Request(url, data=message.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()

def resolve_week_default_teams(supabase: Client, target_week: int, required_count: int) -> tuple[list[str], bool]:
    """Returns (ordered default teams up to required_count, all_slots_explicitly_saved)."""
    rows = (
        supabase.table("default_picks")
        .select("week, slot, team")
        .order("week", desc=False)
        .order("slot", desc=False)
        .execute()
        .data or []
    )
    by_week: dict[int, dict[int, str]] = {}
    for r in rows:
        tm = (r.get("team") or "").upper().strip()
        if not tm:
            continue
        wk = int(r["week"])
        sl = int(r.get("slot") or 1)
        by_week.setdefault(wk, {})[sl] = tm

    cur_slots = by_week.get(target_week, {})
    prior_weeks = [w for w in sorted(by_week.keys(), reverse=True) if w < target_week]

    teams: list[str] = []
    all_saved = True
    for sl in range(1, required_count + 1):
        if sl in cur_slots:
            teams.append(cur_slots[sl])
            continue
        all_saved = False
        inherited = None
        for pw in prior_weeks:
            cand = by_week[pw].get(sl) or by_week[pw].get(1)
            if cand and cand not in teams:
                inherited = cand
                break
        if inherited:
            teams.append(inherited)
    return teams, all_saved

def resolve_week_default_info(supabase: Client, current_week: int) -> tuple[str, bool]:
    """Returns comma-joined active default teams and whether all required slots are saved."""
    matches = supabase.table("nfl_schedule").select("id").eq("season", CURRENT_SEASON).eq("week", current_week).execute().data or []
    req_cnt = get_required_picks(current_week, len(matches))
    teams, all_saved = resolve_week_default_teams(supabase, current_week, req_cnt)
    return (", ".join(teams) if teams else "NONE SET"), all_saved

def main():
    supabase_url = os.environ["SUPABASE_URL"]
    supabase_key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ["SUPABASE_KEY"]
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_pass = os.environ.get("SMTP_PASS", "")
    app_url = os.environ.get("APP_URL", "https://railway.app")
    has_email_cfg = bool(
        (os.environ.get("GMAIL_WEBHOOK_URL") and os.environ.get("GMAIL_WEBHOOK_SECRET"))
        or (smtp_user and smtp_pass)
    )

    supabase: Client = create_client(supabase_url, supabase_key)
    current_week = get_current_nfl_week()

    users = supabase.table("users").select(
        "id, username, email, alert_personal_topic, alert_email, alert_sms, is_admin"
    ).execute().data or []
    user_map = {str(u["id"]): u for u in users}

    # --- 1. ADMIN DEFAULT TEAM VERIFICATION REMINDER ---
    default_team, is_saved = resolve_week_default_info(supabase, current_week)
    status_note = (
        f"Explicitly saved for Week {current_week}"
        if is_saved
        else f"Inherited from prior week (not saved for Week {current_week})"
    )
    admin_users = [u for u in users if u.get("is_admin")]

    for adm in admin_users:
        adm_name = adm.get("username") or "Admin"
        if has_email_cfg and adm.get("alert_email") and adm.get("email"):
            adm_subj = f"Admin Check: Week {current_week} Default Pick is {default_team}"
            adm_body = (
                f"Hey {adm_name},\n\n"
                f"Please verify the Week {current_week} auto-pick default team before Sunday at NOON ET.\n\n"
                f"Current Default Team: {default_team} - {status_note}\n\n"
                f"Update or confirm in the Admin Console: \n\n{app_url}/admin\n"
            )
            adm_html = (
                f'<div style="font-family:Arial,sans-serif;font-size:15px;line-height:1.5;color:#1e293b;max-width:600px;">'
                f'<p>Hey {adm_name},</p>'
                f'<p>Please verify the Week {current_week} auto-pick default team before Sunday at NOON ET.</p>'
                f'<p><strong>Current Default Team:</strong> {default_team} - {status_note}</p>'
                f'<p><a href="{app_url}/admin" style="display:inline-block;padding:10px 18px;background:#1d3d70;color:#ffffff;text-decoration:none;border-radius:6px;font-weight:bold;">Open Admin Console</a></p>'
                f'</div>'
            )
            try:
                send_smtp_email(smtp_user, smtp_pass, adm["email"], adm_subj, adm_body, html_body=adm_html)
            except Exception as e:
                print(f"Admin email failed for {adm_name}: {e}")

        if adm.get("alert_sms"):
            adm_topic = (adm.get("alert_personal_topic") or "").strip() or f"nflloserpool-{str(adm['id'])[:8]}"
            try:
                send_ntfy_push(
                    adm_topic,
                    f"Admin Check: Wk {current_week} Default",
                    f"Verify Week {current_week} auto-pick default team before Sunday at NOON ET.\n\n"
                    f" \n\nCurrent Default Team: {default_team} - {status_note}",
                    f"{app_url}/admin",
                )
            except Exception as e:
                print(f"Admin push failed for {adm_name}: {e}")

    # --- 2. PLAYER PICK REMINDERS (ALL MULTI-PICK SCENARIOS) ---
    raw_regs = supabase.table("tournament_registrations").select(
        "user_id, game_type, is_enrolled, bracket_status"
    ).eq("season", CURRENT_SEASON).eq("is_enrolled", True).execute().data or []
    regs = [r for r in raw_regs if is_actively_picking(r.get("bracket_status"))]

    week_picks = supabase.table("user_picks").select(
        "user_id, game_type, team_picked, pick_state"
    ).eq("season", CURRENT_SEASON).eq("week", current_week).execute().data or []

    matches = supabase.table("nfl_schedule").select("id").eq("season", CURRENT_SEASON).eq("week", current_week).execute().data or []
    required_count = get_required_picks(current_week, len(matches))

    # Build per-user status across each active pool that isn't 100% Finalized
    reminders_by_user = {}
    for r in regs:
        uid = str(r["user_id"])
        gtype = r["game_type"]
        pool_lbl = gtype.replace("_", " ")
        u_wk = [p for p in week_picks if str(p["user_id"]) == uid and p["game_type"] == gtype]

        fin_cnt = sum(1 for p in u_wk if p.get("pick_state") in ["Finalized", "Correct", "Incorrect"])
        if fin_cnt >= required_count:
            # Scenario 1: All required picks are already Finalized -> skip this pool
            continue

        has_confirmed = any(p.get("pick_state") == "Confirmed" for p in u_wk)
        has_missing = len(u_wk) < required_count

        if u_wk:
            saved_str = ", ".join(
                f"{(p.get('team_picked') or '').replace('_SO', '').upper()} ({p.get('pick_state')})"
                for p in u_wk
            )
        else:
            saved_str = f"No saved {'picks' if required_count > 1 else 'pick'}"

        entry = reminders_by_user.setdefault(uid, {
            "pools": [],
            "status_lines": [],
            "has_confirmed": False,
            "has_missing": False,
        })
        entry["pools"].append(pool_lbl)
        entry["status_lines"].append(f"{pool_lbl} Pool: {saved_str}")
        if has_confirmed:
            entry["has_confirmed"] = True
        if has_missing:
            entry["has_missing"] = True

    sent_emails, sent_pushes = 0, 0
    default_note = f" ({default_team})" if default_team != "NONE SET" else ""
    pick_word = "picks" if required_count > 1 else "pick"

    for uid, info in reminders_by_user.items():
        u = user_map.get(uid)
        if not u:
            continue

        uname = u.get("username") or "Player"
        pools_label = " & ".join(info["pools"])

        # 1. Full detailed message for Email
        email_parts = [
            f"Not all entries have been Finalized for Week {current_week} in the {pools_label} Pool ({required_count} {pick_word} required)."
        ]
        email_parts.append(f"Week {current_week} Status:\n" + "\n".join(info["status_lines"]))
        if info["has_confirmed"]:
            email_parts.append(
                "For Confirmed picks, you can Finalize now to reveal league picks, "
                "or leave them Confirmed so you can continue making edits until Sunday NOON ET / earlier game kickoff when they will automatically become Finalized."
            )
        if info["has_missing"]:
            email_parts.append(
                f"Submit before Sunday at NOON ET (or by kickoff of an earlier game) to avoid being given your BYE (if available) "
                f"or the highest favored/ranked team that still has yet to play this week{default_note}."
            )

        # 2. Concise lock-screen friendly message for ntfy Push
        push_lines = [
            f"NFL Loser Pool Week {current_week} ({required_count} {pick_word} req'd):",
            *info["status_lines"],
        ]
        if info["has_confirmed"] and info["has_missing"]:
            push_lines.append(f"Finalize Confirmed picks to reveal league picks, and submit missing picks before Sun Noon ET / kickoff to avoid auto-BYE/default{default_note}.")
        elif info["has_confirmed"]:
            push_lines.append("Finalize now to reveal league picks, or leave Confirmed to edit until Sun Noon ET / earlier kickoff.")
        elif info["has_missing"]:
            push_lines.append(f"Submit before Sun Noon ET / earlier kickoff to avoid auto-BYE or default{default_note}.")

        subj = f"Week {current_week} Reminder"
        body = f"Hey {uname},\n\n" + "\n\n".join(email_parts) + f"\n\nManage your {pick_word} now:\n\n{app_url}\n"
        push_msg = "\n".join(push_lines)

        html_paragraphs = [f"<p>Hey {uname},</p>"]
        for part in email_parts:
            html_paragraphs.append(f"<p>{part.replace(chr(10), '<br>')}</p>")
        html_paragraphs.append(
            f'<p><a href="{app_url}" style="display:inline-block;padding:10px 18px;background:#1d3d70;color:#ffffff;text-decoration:none;border-radius:6px;font-weight:bold;">Manage Your {pick_word.title()} Now</a></p>'
        )
        html_body = (
            f'<div style="font-family:Arial,sans-serif;font-size:15px;line-height:1.5;color:#1e293b;max-width:600px;">'
            f'{"".join(html_paragraphs)}'
            f'</div>'
        )

        if has_email_cfg and u.get("alert_email") and u.get("email"):
            try:
                send_smtp_email(smtp_user, smtp_pass, u["email"], subj, body, html_body=html_body)
                sent_emails += 1
            except Exception as e:
                print(f"Email failed for {uname}: {e}")

        if u.get("alert_sms"):
            personal_topic = (u.get("alert_personal_topic") or "").strip() or f"nflloserpool-{uid[:8]}"
            try:
                send_ntfy_push(personal_topic, subj, push_msg, app_url)
                sent_pushes += 1
            except Exception as e:
                print(f"Push failed for {uname}: {e}")

    print(f"Week {current_week} reminders complete: {sent_emails} email(s), {sent_pushes} push alert(s) sent.")

if __name__ == "__main__":
    main()
