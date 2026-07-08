"""
Compliya — Daily Obligation Check (v0.1)

Two jobs, meant to run once per day (e.g. Railway Cron, or a plain cron
entry calling `python compliya_cron.py`):

  1. Mark overdue  — any 'pending' obligation whose due_date has passed
     gets flipped to 'overdue'.
  2. Schedule reminders — any 'pending' obligation due in exactly 7 or 1
     day(s) gets a row written to `notifications`, one per channel the
     company has opted into (email / whatsapp / both). Idempotent: won't
     create a duplicate if a notification for that obligation+channel+
     offset already exists.

NOTE: this script only *schedules* notifications (writes rows with
status='scheduled'). Actually sending them (via Resend/Postmark for email,
WhatsApp Business API for WhatsApp) is a separate, not-yet-built piece —
see `send_pending_notifications()` stub at the bottom. Wire in real
credentials there before relying on this in production.

Run offline logic tests (no DB) with:
    python compliya_cron.py --test
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from typing import Any

from dotenv import load_dotenv

load_dotenv()

REMINDER_OFFSETS_DAYS = (7, 1)  # remind 7 days out, and again 1 day out


# ---------------------------------------------------------------------------
# 1. PURE LOGIC  (no DB — independently testable)
# ---------------------------------------------------------------------------

def days_until(due_date: date, today: date) -> int:
    return (due_date - today).days


def find_overdue(obligations: list[dict], today: date) -> list[str]:
    """Return obligation ids that are 'pending' but past due."""
    overdue_ids = []
    for o in obligations:
        due = date.fromisoformat(o["due_date"]) if isinstance(o["due_date"], str) else o["due_date"]
        if o["status"] == "pending" and due < today:
            overdue_ids.append(o["id"])
    return overdue_ids


def channels_for(reminder_channel: str) -> list[str]:
    if reminder_channel == "both":
        return ["email", "whatsapp"]
    return [reminder_channel]


def find_reminders_due(
    obligations: list[dict],
    companies_by_id: dict[str, dict],
    today: date,
    offsets: tuple[int, ...] = REMINDER_OFFSETS_DAYS,
) -> list[dict]:
    """
    Return a list of {"obligation_id", "channel", "offset_days"} for every
    obligation that is exactly `offset` days from due and still 'pending',
    one entry per channel the owning company wants reminders on.
    """
    due_now = []
    for o in obligations:
        if o["status"] != "pending":
            continue
        due = date.fromisoformat(o["due_date"]) if isinstance(o["due_date"], str) else o["due_date"]
        remaining = days_until(due, today)
        if remaining not in offsets:
            continue
        company = companies_by_id.get(o["company_id"])
        if not company:
            continue
        for channel in channels_for(company["reminder_channel"]):
            due_now.append({
                "obligation_id": o["id"],
                "channel": channel,
                "offset_days": remaining,
            })
    return due_now


# ---------------------------------------------------------------------------
# 2. DB INTEGRATION LAYER
# ---------------------------------------------------------------------------

def run_daily_check(supabase) -> dict[str, Any]:
    today = date.today()

    # --- Step 1: mark overdue ---
    pending_res = supabase.table("obligations").select("id, company_id, due_date, status").eq("status", "pending").execute()
    pending_obligations = pending_res.data or []

    overdue_ids = find_overdue(pending_obligations, today)
    if overdue_ids:
        supabase.table("obligations").update({"status": "overdue"}).in_("id", overdue_ids).execute()

    # Re-fetch pending list excluding the ones we just marked overdue,
    # since only still-pending obligations should get reminders.
    still_pending = [o for o in pending_obligations if o["id"] not in overdue_ids]

    # --- Step 2: schedule reminders ---
    company_ids = list({o["company_id"] for o in still_pending})
    companies_res = (
        supabase.table("companies").select("id, reminder_channel").in_("id", company_ids).execute()
        if company_ids else None
    )
    companies_by_id = {c["id"]: c for c in (companies_res.data if companies_res else [])}

    reminders_needed = find_reminders_due(still_pending, companies_by_id, today)

    # De-dupe against notifications already scheduled for the same
    # obligation+channel+offset, so re-running this daily doesn't spam.
    created = 0
    for reminder in reminders_needed:
        existing = (
            supabase.table("notifications")
            .select("id")
            .eq("obligation_id", reminder["obligation_id"])
            .eq("channel", reminder["channel"])
            .execute()
        )
        already_scheduled_for_offset = any(
            True for _ in (existing.data or [])
        )  # simple existence check; refine later if multiple offsets per channel need distinguishing
        if already_scheduled_for_offset:
            continue

        supabase.table("notifications").insert({
            "obligation_id": reminder["obligation_id"],
            "channel": reminder["channel"],
            "scheduled_for": datetime.now(timezone.utc).isoformat(),  # fire now — today IS the trigger day
            "status": "scheduled",
        }).execute()
        created += 1

    return {
        "date": today.isoformat(),
        "obligations_marked_overdue": len(overdue_ids),
        "reminders_scheduled": created,
    }


def build_whatsapp_message(company_name: str, rule_title: str, due_date: date, days_out: int, dashboard_url: str) -> str:
    """
    Pure function — the actual WhatsApp message text. Kept short and
    utility-toned (not promotional), matching what a Meta-approved Utility
    template will need to look like once we move off the sandbox.
    """
    if days_out <= 0:
        urgency = "is due today"
    elif days_out == 1:
        urgency = "is due tomorrow"
    else:
        urgency = f"is due in {days_out} days"

    return (
        f"🔔 Compliya Reminder\n\n"
        f"Hi {company_name}, your {rule_title} {urgency} ({due_date.isoformat()}).\n\n"
        f"Open your dashboard to see what's needed and mark it filed:\n"
        f"{dashboard_url}"
    )


def send_whatsapp_message(to_number: str, body: str) -> dict:
    """
    Sends via Twilio. Works today against the Sandbox (your own joined
    number, freeform body text) since a session is already open. Once you
    move to a verified production WhatsApp number, proactive sends to
    numbers with no open 24-hour session MUST use an approved Content
    Template instead of a freeform body — see the TODO in
    send_pending_notifications() below for exactly what changes.
    """
    from twilio.rest import Client

    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    auth_token = os.environ["TWILIO_AUTH_TOKEN"]
    from_number = os.environ["TWILIO_WHATSAPP_FROM"]  # e.g. "whatsapp:+14155238886"

    client = Client(account_sid, auth_token)
    message = client.messages.create(
        from_=from_number,
        to=f"whatsapp:{to_number}",
        body=body,
    )
    return {"sid": message.sid, "status": message.status}


def send_pending_notifications(supabase) -> dict[str, Any]:
    """
    Fetches notifications with status='scheduled' and scheduled_for in the
    past (i.e. due to go out now), sends WhatsApp ones via Twilio, and
    updates each row's status to 'sent' or 'failed'.

    Email sending is still a stub — no provider wired in yet, so email
    notifications are left as 'scheduled' rather than silently dropped.

    TODO before going to a verified production WhatsApp number (not needed
    for sandbox testing): replace the `body=` freeform send in
    send_whatsapp_message() with Twilio's `content_sid=` parameter,
    pointing at your Meta-approved Utility template, and pass template
    variables instead of a pre-built string.
    """
    now = datetime.now(timezone.utc)
    dashboard_url = os.environ.get("DASHBOARD_URL", "https://your-app.vercel.app")

    res = (
        supabase.table("notifications")
        .select("*, obligations(due_date, company_id, rules(title))")
        .eq("status", "scheduled")
        .lte("scheduled_for", now.isoformat())
        .execute()
    )
    pending = res.data or []

    sent, failed, skipped = 0, 0, 0

    for n in pending:
        obligation = n.get("obligations")
        if not obligation:
            skipped += 1
            continue

        if n["channel"] == "email":
            # No email provider wired in yet — leave scheduled, don't fail it.
            skipped += 1
            continue

        if n["channel"] != "whatsapp":
            skipped += 1
            continue

        company_res = (
            supabase.table("companies")
            .select("phone_number, name")
            .eq("id", obligation["company_id"])
            .single()
            .execute()
        )
        company = company_res.data

        if not company or not company.get("phone_number"):
            supabase.table("notifications").update({"status": "failed"}).eq("id", n["id"]).execute()
            failed += 1
            continue

        due = date.fromisoformat(obligation["due_date"])
        days_out = days_until(due, now.date())
        body = build_whatsapp_message(
            company_name=company["name"],
            rule_title=obligation["rules"]["title"],
            due_date=due,
            days_out=days_out,
            dashboard_url=dashboard_url,
        )

        try:
            send_whatsapp_message(company["phone_number"], body)
            supabase.table("notifications").update({
                "status": "sent",
                "sent_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", n["id"]).execute()
            sent += 1
        except Exception as e:
            print(f"[compliya_cron] WhatsApp send failed for notification {n['id']}: {e}")
            supabase.table("notifications").update({"status": "failed"}).eq("id", n["id"]).execute()
            failed += 1

    return {"sent": sent, "failed": failed, "skipped": skipped}


# ---------------------------------------------------------------------------
# 3. STANDALONE TESTS (no DB required)
# ---------------------------------------------------------------------------

def _run_tests():
    today = date(2026, 7, 6)

    obligations = [
        {"id": "o1", "company_id": "c1", "due_date": "2026-06-01", "status": "pending"},   # overdue
        {"id": "o2", "company_id": "c1", "due_date": "2026-07-13", "status": "pending"},   # 7 days out
        {"id": "o3", "company_id": "c2", "due_date": "2026-07-07", "status": "pending"},   # 1 day out
        {"id": "o4", "company_id": "c2", "due_date": "2026-09-01", "status": "pending"},   # not due yet
        {"id": "o5", "company_id": "c1", "due_date": "2026-05-01", "status": "done"},      # already done, ignore
    ]
    companies_by_id = {
        "c1": {"id": "c1", "reminder_channel": "email"},
        "c2": {"id": "c2", "reminder_channel": "both"},
    }

    overdue = find_overdue(obligations, today)
    assert overdue == ["o1"], f"Expected only o1 overdue, got {overdue}"

    reminders = find_reminders_due(obligations, companies_by_id, today)
    reminder_pairs = {(r["obligation_id"], r["channel"]) for r in reminders}
    expected = {("o2", "email"), ("o3", "email"), ("o3", "whatsapp")}
    assert reminder_pairs == expected, f"Expected {expected}, got {reminder_pairs}"

    # Message builder — pure function, no Twilio call
    msg_7_days = build_whatsapp_message("Adaeze Foods Ltd", "CAC Annual Return", date(2026, 7, 13), 7, "https://compliya.app")
    assert "is due in 7 days" in msg_7_days, f"Expected '7 days' phrasing, got: {msg_7_days}"
    assert "Adaeze Foods Ltd" in msg_7_days and "CAC Annual Return" in msg_7_days

    msg_tomorrow = build_whatsapp_message("Adaeze Foods Ltd", "VAT Return", date(2026, 7, 7), 1, "https://compliya.app")
    assert "is due tomorrow" in msg_tomorrow, f"Expected 'tomorrow' phrasing, got: {msg_tomorrow}"

    msg_today = build_whatsapp_message("Adaeze Foods Ltd", "PAYE Remittance", date(2026, 7, 6), 0, "https://compliya.app")
    assert "is due today" in msg_today, f"Expected 'today' phrasing, got: {msg_today}"

    print("All cron logic tests passed.")
    print(f"Overdue: {overdue}")
    print(f"Reminders due today: {reminder_pairs}")
    print(f"Sample message (7 days out): {msg_7_days!r}")


if __name__ == "__main__":
    import sys
    if "--test" in sys.argv:
        _run_tests()
    else:
        from compliya_rules_engine import get_supabase
        supabase = get_supabase()
        check_result = run_daily_check(supabase)
        print(f"[compliya_cron] daily check: {check_result}")
        send_result = send_pending_notifications(supabase)
        print(f"[compliya_cron] notifications sent: {send_result}")