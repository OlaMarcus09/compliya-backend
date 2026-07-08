"""
Compliya — Rules Engine (v0.1)

Core logic: given a company profile and the seeded `rules` table, decide
which obligations apply and compute their due dates. This module is split
into two layers:

  1. Pure functions (evaluate_condition, compute_due_date) — no I/O,
     fully unit-testable, and this is where the actual "business logic"
     asset lives.
  2. A thin FastAPI + Supabase integration layer that reads rules/companies
     from the database and writes matching rows to `obligations`.

Run standalone tests at the bottom of this file with:
    python compliya_rules_engine.py --test
"""

from __future__ import annotations

import os
import calendar
from datetime import date, timedelta, datetime, timezone
from typing import Any, Literal

from dateutil.relativedelta import relativedelta
from fastapi import FastAPI, HTTPException, Depends, Header
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# 1. CONDITION EVALUATOR  (evaluates `rules.applies_if` against a company)
# ---------------------------------------------------------------------------

def _get_field(company: dict, field: str) -> Any:
    if field not in company:
        raise KeyError(f"Company profile is missing expected field: '{field}'")
    return company[field]


def _compare(actual: Any, op: str, expected: Any) -> bool:
    if op == ">":
        return actual > expected
    if op == ">=":
        return actual >= expected
    if op == "<":
        return actual < expected
    if op == "<=":
        return actual <= expected
    if op == "=":
        return actual == expected
    if op == "!=":
        return actual != expected
    if op == "in":
        return actual in expected
    if op == "not_in":
        return actual not in expected
    if op == "before_months_ago":
        # actual is expected to be an ISO date string or date; true if that
        # date is more than `expected` months in the past relative to today.
        if isinstance(actual, str):
            actual_date = date.fromisoformat(actual)
        else:
            actual_date = actual
        cutoff = date.today() - relativedelta(months=expected)
        return actual_date <= cutoff
    raise ValueError(f"Unsupported operator in applies_if: '{op}'")


def evaluate_condition(condition: dict, company: dict) -> bool:
    """
    Recursively evaluate an `applies_if` JSON condition against a company
    profile dict. Supports:
      {"always": true}
      {"field": "...", "op": "...", "value": ...}
      {"any": [<condition>, ...]}   -> logical OR
      {"all": [<condition>, ...]}   -> logical AND
    """
    if condition.get("always") is True:
        return True

    if "any" in condition:
        return any(evaluate_condition(c, company) for c in condition["any"])

    if "all" in condition:
        return all(evaluate_condition(c, company) for c in condition["all"])

    if "field" in condition and "op" in condition:
        actual = _get_field(company, condition["field"])
        return _compare(actual, condition["op"], condition["value"])

    raise ValueError(f"Malformed applies_if condition: {condition}")


# ---------------------------------------------------------------------------
# 2. DUE DATE CALCULATOR  (evaluates `rules.due_date_rule`)
# ---------------------------------------------------------------------------

def _add_months_safe(d: date, months: int) -> date:
    return d + relativedelta(months=months)


def compute_due_date(due_date_rule: dict, company: dict, today: date | None = None) -> date:
    """
    Compute a concrete due date from a `due_date_rule` JSON spec.

    Supported types:
      offset_from_field   -> {field, unit: 'days'|'months'|'years', amount}
      fixed_annual_date    -> {month, day}  (next occurrence on/after today)
      recurring_monthly    -> {day_of_month, offset_months}
      event_triggered      -> {offset_days}  (anchored to `today`, since no
                               event-date column exists yet in the MVP schema
                               — see note at bottom of file)
    """
    today = today or date.today()
    rule_type = due_date_rule.get("type")

    if rule_type == "offset_from_field":
        field_value = _get_field(company, due_date_rule["field"])
        base_date = date.fromisoformat(field_value) if isinstance(field_value, str) else field_value
        unit = due_date_rule["unit"]
        amount = due_date_rule["amount"]
        if unit == "days":
            return base_date + timedelta(days=amount)
        if unit == "months":
            return _add_months_safe(base_date, amount)
        if unit == "years":
            return _add_months_safe(base_date, amount * 12)
        raise ValueError(f"Unsupported unit in offset_from_field: '{unit}'")

    if rule_type == "fixed_annual_date":
        month, day = due_date_rule["month"], due_date_rule["day"]
        candidate = date(today.year, month, day)
        if candidate < today:
            candidate = date(today.year + 1, month, day)
        return candidate

    if rule_type == "recurring_monthly":
        day_of_month = due_date_rule["day_of_month"]
        offset_months = due_date_rule.get("offset_months", 0)
        target_month_date = _add_months_safe(today, offset_months)
        last_day = calendar.monthrange(target_month_date.year, target_month_date.month)[1]
        safe_day = min(day_of_month, last_day)
        candidate = date(target_month_date.year, target_month_date.month, safe_day)
        if candidate < today:
            candidate = _add_months_safe(candidate, 1)
        return candidate

    if rule_type == "event_triggered":
        return today + timedelta(days=due_date_rule.get("offset_days", 0))

    raise ValueError(f"Unsupported due_date_rule type: '{rule_type}'")


# ---------------------------------------------------------------------------
# 3. OBLIGATION GENERATION  (ties evaluator + calculator to Supabase rows)
# ---------------------------------------------------------------------------

def generate_obligations_for_company(company: dict, rules: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Given a company profile dict and the full list of active rules,
    return (obligations, errors):
      - obligations: rows to upsert into `obligations`
      - errors: [{"rule_code": ..., "rule_id": ..., "error": "..."}] for any
        rule that failed to evaluate, so one bad/misconfigured rule can't
        take down the whole batch.
    Pure function — no DB access — so it's independently testable.
    """
    obligations = []
    errors = []
    for rule in rules:
        if not rule.get("active", True):
            continue
        try:
            if evaluate_condition(rule["applies_if"], company):
                due = compute_due_date(rule["due_date_rule"], company)
                obligations.append({
                    "company_id": company["id"],
                    "rule_id": rule["id"],
                    "due_date": due.isoformat(),
                    "status": "pending",
                })
        except Exception as e:
            errors.append({
                "rule_code": rule.get("code", "unknown"),
                "rule_id": rule.get("id", "unknown"),
                "error": str(e),
            })
    return obligations, errors


# ---------------------------------------------------------------------------
# 4. FASTAPI + SUPABASE INTEGRATION LAYER
# ---------------------------------------------------------------------------
# Requires: pip install fastapi supabase python-dateutil uvicorn

try:
    from supabase import create_client, Client
except ImportError:
    create_client = None
    Client = None

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

app = FastAPI(title="Compliya Rules Engine")

from fastapi.middleware.cors import CORSMiddleware

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],  # Next.js dev server; add your deployed frontend URL later
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_supabase() -> "Client":
    if create_client is None:
        raise RuntimeError("supabase-py is not installed. Run: pip install supabase")
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise RuntimeError("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY environment variables.")
    return create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)


# ---------------------------------------------------------------------------
# AUTH — every endpoint below uses the service_role key, which BYPASSES
# Row Level Security. That means this app-layer check is the only thing
# standing between one user and another user's company data. Every
# company-scoped endpoint must go through get_current_user() and
# verify_company_ownership() — never trust company_id from the URL alone.
# ---------------------------------------------------------------------------

def get_current_user(authorization: str = Header(default=None)) -> dict:
    """
    Verifies the Supabase JWT sent by the frontend (Authorization: Bearer <token>,
    from supabase.auth.getSession() on the Next.js side) and returns the
    authenticated user's id/email. Raises 401 if missing, malformed, or invalid.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or malformed Authorization header")
    token = authorization.removeprefix("Bearer ").strip()

    supabase = get_supabase()
    try:
        user_res = supabase.auth.get_user(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    if not user_res or not user_res.user:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return {"id": user_res.user.id, "email": user_res.user.email}


def verify_company_ownership(company_id: str, user: dict, supabase) -> dict:
    """
    Fetches the company and confirms it belongs to the authenticated user.
    Returns 404 (not 403) on mismatch OR if the company doesn't exist at
    all, so we don't confirm to a caller that a company_id exists under
    someone else's account — and so a missing row is a clean 404, not a
    raw 500 from an uncaught PostgREST error.
    """
    try:
        res = supabase.table("companies").select("*").eq("id", company_id).single().execute()
    except Exception:
        raise HTTPException(status_code=404, detail="Company not found")

    if not res.data or res.data["owner_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Company not found")
    return res.data


class CompanyCreate(BaseModel):
    name: str
    rc_number: str | None = None
    incorporation_date: str  # ISO date, e.g. "2024-06-01"
    sector: str
    state: str
    turnover_band: Literal["under_25m", "25m_to_100m", "over_100m"]
    employee_count: int = 0
    has_tin: bool = False
    prior_filing_status: Literal["unknown", "up_to_date", "has_gap"] = "unknown"
    processes_personal_data: bool = False
    data_subject_count_band: Literal["under_200_6mo", "over_200_6mo", "not_applicable"] | None = None
    reminder_channel: Literal["email", "whatsapp", "both"] = "email"
    phone_number: str | None = None


class CompanyCreateResponse(BaseModel):
    company_id: str
    obligations_created: int


@app.post("/companies", response_model=CompanyCreateResponse)
def create_company(body: CompanyCreate, user: dict = Depends(get_current_user)):
    """
    Creates the company row from the onboarding questionnaire, then
    immediately runs the rules engine against it and writes the resulting
    obligations — steps 1→2→3 of the user journey, in one call. owner_id
    is taken from the verified token, never from the request body.
    """
    supabase = get_supabase()

    payload = body.model_dump()
    payload["owner_id"] = user["id"]

    company_res = supabase.table("companies").insert(payload).execute()
    if not company_res.data:
        raise HTTPException(status_code=500, detail="Failed to create company")
    company = company_res.data[0]

    rules_res = supabase.table("rules").select("*").eq("active", True).execute()
    rules = rules_res.data or []

    obligations, errors = generate_obligations_for_company(company, rules)
    if errors:
        for err in errors:
            print(f"[create_company] Skipped rule {err['rule_code']}: {err['error']}")
    if obligations:
        supabase.table("obligations").upsert(
            obligations, on_conflict="company_id,rule_id,due_date"
        ).execute()

    return CompanyCreateResponse(company_id=company["id"], obligations_created=len(obligations))


class RuleError(BaseModel):
    rule_code: str
    rule_id: str
    error: str


class GenerateObligationsResponse(BaseModel):
    company_id: str
    obligations_created: int
    rules_evaluated: int
    rules_failed: int
    errors: list[RuleError] = []


@app.get("/companies/me")
def get_my_company(user: dict = Depends(get_current_user)):
    """
    Returns the authenticated user's company, if they have one onboarded.
    This is what the frontend should call right after login to find out
    whether to route to onboarding (no company yet) or the dashboard
    (company_id in hand) — the only other place company_id ever surfaces
    is the one-time POST /companies response, which isn't durable across
    sessions/devices on its own.
    """
    supabase = get_supabase()
    res = supabase.table("companies").select("*").eq("owner_id", user["id"]).execute()

    if not res.data:
        raise HTTPException(status_code=404, detail="No company found for this user")

    # A user should have exactly one company in the current MVP scope; if
    # multiple ever exist, return the most recently created one rather than
    # erroring, so this endpoint stays usable while that edge case gets sorted.
    companies = sorted(res.data, key=lambda c: c["created_at"], reverse=True)
    return companies[0]
def generate_obligations(company_id: str, user: dict = Depends(get_current_user)):
    """
    Fetch the company + all active rules from Supabase, evaluate the rules
    engine, and upsert the resulting obligations. Safe to re-run (upsert is
    keyed on company_id+rule_id+due_date). Manual re-trigger only — company
    creation now calls this logic automatically via POST /companies.

    A rule that fails to evaluate (e.g. a missing/misconfigured field) is
    logged and skipped rather than crashing the whole request — every other
    rule still gets evaluated and its obligations still get created.
    """
    supabase = get_supabase()
    company = verify_company_ownership(company_id, user, supabase)

    rules_res = supabase.table("rules").select("*").eq("active", True).execute()
    rules = rules_res.data or []

    obligations, errors = generate_obligations_for_company(company, rules)

    if errors:
        for err in errors:
            print(f"[rules_engine] Skipped rule {err['rule_code']} ({err['rule_id']}): {err['error']}")

    if obligations:
        supabase.table("obligations").upsert(
            obligations, on_conflict="company_id,rule_id,due_date"
        ).execute()

    return GenerateObligationsResponse(
        company_id=company_id,
        obligations_created=len(obligations),
        rules_evaluated=len(rules),
        rules_failed=len(errors),
        errors=[RuleError(**e) for e in errors],
    )


@app.get("/companies/{company_id}/obligations")
def list_obligations(company_id: str, user: dict = Depends(get_current_user)):
    supabase = get_supabase()
    verify_company_ownership(company_id, user, supabase)
    res = (
        supabase.table("obligations")
        .select("*, rules(title, plain_explanation, regulator, regulation_reference, penalty_summary, checklist)")
        .eq("company_id", company_id)
        .order("due_date")
        .execute()
    )
    return res.data


@app.get("/companies/{company_id}/obligations/{obligation_id}")
def get_obligation(company_id: str, obligation_id: str, user: dict = Depends(get_current_user)):
    """
    Single-item lookup, mainly so the detail page can load fast on a hard
    refresh instead of re-fetching and filtering the whole list.
    """
    supabase = get_supabase()
    verify_company_ownership(company_id, user, supabase)
    try:
        res = (
            supabase.table("obligations")
            .select("*, rules(title, plain_explanation, regulator, regulation_reference, penalty_summary, checklist)")
            .eq("id", obligation_id)
            .eq("company_id", company_id)
            .single()
            .execute()
        )
    except Exception:
        raise HTTPException(status_code=404, detail="Obligation not found")
    if not res.data:
        raise HTTPException(status_code=404, detail="Obligation not found")
    return res.data


class UpdateObligationRequest(BaseModel):
    status: Literal["done", "pending"]
    notes: str | None = None


@app.patch("/companies/{company_id}/obligations/{obligation_id}")
def update_obligation(
    company_id: str,
    obligation_id: str,
    body: UpdateObligationRequest,
    user: dict = Depends(get_current_user),
):
    """
    Marks an obligation done/pending and saves notes — this is what
    "Mark as filed" and the Notes field should actually call, so the
    change persists in Supabase instead of only living in frontend state.

    Setting status='done' stamps completed_at with the current time.
    Reverting to status='pending' clears completed_at back to null.
    """
    supabase = get_supabase()
    verify_company_ownership(company_id, user, supabase)

    try:
        existing = (
            supabase.table("obligations")
            .select("id, company_id")
            .eq("id", obligation_id)
            .single()
            .execute()
        )
    except Exception:
        raise HTTPException(status_code=404, detail="Obligation not found")
    if not existing.data:
        raise HTTPException(status_code=404, detail="Obligation not found")
    if existing.data["company_id"] != company_id:
        # Don't leak whether the obligation exists under a different company —
        # treat it the same as not found.
        raise HTTPException(status_code=404, detail="Obligation not found")

    update_payload: dict[str, Any] = {
        "status": body.status,
        "notes": body.notes,
        "completed_at": datetime.now(timezone.utc).isoformat() if body.status == "done" else None,
    }

    res = (
        supabase.table("obligations")
        .update(update_payload)
        .eq("id", obligation_id)
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=500, detail="Update failed")
    return res.data[0]


# ---------------------------------------------------------------------------
# 5. STANDALONE TESTS  (no DB required — run: python compliya_rules_engine.py --test)
# ---------------------------------------------------------------------------

def _sample_rules() -> list[dict]:
    """A slimmed-down copy of a few seeded rules, enough to exercise every
    condition/due-date-rule type. Mirrors compliya_schema.sql."""
    return [
        {
            "id": "r1", "active": True,
            "applies_if": {"always": True},
            "due_date_rule": {"type": "offset_from_field", "field": "incorporation_date", "unit": "months", "amount": 18},
        },
        {
            "id": "r2", "active": True,
            "applies_if": {"field": "employee_count", "op": ">", "value": 0},
            "due_date_rule": {"type": "recurring_monthly", "day_of_month": 10, "offset_months": 1},
        },
        {
            "id": "r3", "active": True,
            "applies_if": {"field": "employee_count", "op": ">=", "value": 3},
            "due_date_rule": {"type": "recurring_monthly", "day_of_month": 7, "offset_months": 0},
        },
        {
            "id": "r4", "active": True,
            "applies_if": {"field": "turnover_band", "op": "in", "value": ["25m_to_100m", "over_100m"]},
            "due_date_rule": {"type": "fixed_annual_date", "month": 6, "day": 30},
        },
        {
            "id": "r5", "active": True,
            "applies_if": {"any": [
                {"field": "data_subject_count_band", "op": "=", "value": "over_200_6mo"},
                {"field": "sector", "op": "in", "value": ["finance", "health"]},
            ]},
            "due_date_rule": {"type": "event_triggered", "offset_days": 180},
        },
    ]


def _run_tests():
    solo_founder = {
        "id": "c1", "incorporation_date": "2026-01-15", "employee_count": 0,
        "turnover_band": "under_25m", "sector": "retail",
        "data_subject_count_band": "under_200_6mo",
    }
    growing_sme = {
        "id": "c2", "incorporation_date": "2024-03-01", "employee_count": 5,
        "turnover_band": "over_100m", "sector": "fintech",
        "data_subject_count_band": "over_200_6mo",
    }

    rules = _sample_rules()

    solo_obligations, solo_errors = generate_obligations_for_company(solo_founder, rules)
    solo_rule_ids = {o["rule_id"] for o in solo_obligations}
    assert solo_rule_ids == {"r1"}, f"Solo founder should only get r1 (always), got {solo_rule_ids}"
    assert solo_errors == [], f"Expected no errors, got {solo_errors}"

    sme_obligations, sme_errors = generate_obligations_for_company(growing_sme, rules)
    sme_rule_ids = {o["rule_id"] for o in sme_obligations}
    assert sme_rule_ids == {"r1", "r2", "r3", "r4", "r5"}, f"SME should trigger all 5 rules, got {sme_rule_ids}"
    assert sme_errors == [], f"Expected no errors, got {sme_errors}"

    # Spot-check a due date calculation
    r1_due = next(o["due_date"] for o in solo_obligations if o["rule_id"] == "r1")
    assert r1_due == "2027-07-15", f"Expected AGM due 2027-07-15 (18 months after incorporation), got {r1_due}"

    # A rule with a broken/missing field should be skipped, not crash the batch
    broken_rules = rules + [{
        "id": "r_broken", "code": "BROKEN_RULE", "active": True,
        "applies_if": {"always": True},
        "due_date_rule": {"type": "offset_from_field", "field": "financial_year_end", "unit": "months", "amount": 6},
    }]
    obligations_with_broken, errors_with_broken = generate_obligations_for_company(solo_founder, broken_rules)
    assert len(errors_with_broken) == 1, f"Expected exactly 1 error, got {errors_with_broken}"
    assert errors_with_broken[0]["rule_code"] == "BROKEN_RULE"
    assert {o["rule_id"] for o in obligations_with_broken} == {"r1"}, \
        "Other rules should still generate obligations even when one rule fails"

    print("All rules engine tests passed.")
    print(f"Solo founder ({solo_founder['sector']}, {solo_founder['employee_count']} staff): "
          f"{len(solo_obligations)} obligation(s) -> {solo_rule_ids}")
    print(f"Growing SME ({growing_sme['sector']}, {growing_sme['employee_count']} staff): "
          f"{len(sme_obligations)} obligation(s) -> {sme_rule_ids}")
    print(f"Resilience check: 1 broken rule correctly skipped, other rules still generated -> "
          f"{errors_with_broken[0]['error']}")


if __name__ == "__main__":
    import sys
    if "--test" in sys.argv:
        _run_tests()
    else:
        import uvicorn
        uvicorn.run(app, host="0.0.0.0", port=8000)


# ---------------------------------------------------------------------------
# NOTE ON event_triggered RULES (e.g. CAC change filing, NDPC status change)
# ---------------------------------------------------------------------------
# These are anchored to "today" in this MVP because the schema doesn't yet
# track discrete business events (e.g. "director changed on 2026-08-01").
# For now, treat these as manually-triggered: expose an endpoint or dashboard
# action the user clicks when the event happens ("I changed a director"),
# which calls generate_obligations again with today's date as the anchor.
# A future version could add an `events` table to track these properly.