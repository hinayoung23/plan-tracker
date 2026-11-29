"""Daily check-in and review state management.

Tracks per-plan, per-date state for the two daily reminder types:
  - Morning check-in reminder (daily_checkin)
  - Evening review confirmation (daily_review)

State is stored in the private runtime database.
"""

import hashlib
import json
import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from plan_tracker.runtime_state import after_commit, encode, read_legacy, transaction
from plan_tracker.storage import DATA_DIR

logger = logging.getLogger("plan_tracker.daily")

STATE_FILE = DATA_DIR / "daily_state.json"
VALID_COMPLETION_STATUSES = ("completed", "partial", "incomplete")
_CATCH_UP_DAYS = 7


_DAILY_MIGRATION = "daily_plan_migrated"


@contextmanager
def _daily_db(*, write=False):
    with transaction(STATE_FILE.parent, write=write) as db:
        if db.execute("SELECT 1 FROM documents WHERE name=?", (_DAILY_MIGRATION,)).fetchone():
            yield db
            return
        if write:
            _migrate_daily(db)
            yield db
            return
    with _daily_db(write=True) as db:
        yield db


def _migrate_daily(db) -> None:
    old = db.execute("SELECT body FROM documents WHERE name=?", (STATE_FILE.name,)).fetchone()
    state = json.loads(old[0]) if old else read_legacy(STATE_FILE, {})
    receipts = {row["event_key"]: row["delivery_at"] for row in db.execute(
        """SELECT event_key, MIN(CASE WHEN state='delivered' THEN settled END) AS delivery_at
           FROM delivery WHERE event_key LIKE '%:daily_review' GROUP BY event_key""",
    )}
    for name, days in state.items():
        for day, entry in days.items():
            key = f"{name}:{day}:daily_review"
            if entry.get("review_reminded") and key in receipts:
                delivered = receipts[key]
                entry["review_pending_delivery"] = delivered is None
                entry["review_available_at"] = entry.get("review_reminded_at")
                if delivered is not None:
                    entry["review_reminded_at"] = datetime.fromtimestamp(delivered, timezone.utc).isoformat()
                elif entry.get("auto_marked"):
                    _clear_automatic_confirmation(entry)
                    from plan_tracker.notification_queue import remove_timeout_date
                    remove_timeout_date(name, day)
                elif entry.get("auto_confirmed_from_checkin"):
                    db.execute("""UPDATE delivery SET error='confirmed_from_checkin'
                                  WHERE event_key=? AND state='superseded' AND error IS NULL""", (key,))
        db.execute("INSERT INTO daily_plan VALUES (?, ?)", (name, encode(days)))
    db.execute("INSERT INTO documents VALUES (?, 'true')", (_DAILY_MIGRATION,))


def _load_state() -> dict:
    with _daily_db() as db:
        return {name: json.loads(body) for name, body in db.execute("SELECT plan_name,body FROM daily_plan")}


def _load_plan_days(plan_name: str) -> dict:
    with _daily_db() as db:
        row = db.execute("SELECT body FROM daily_plan WHERE plan_name=?", (plan_name,)).fetchone()
        return json.loads(row[0]) if row else {}


@contextmanager
def _locked_plan_days(plan_name: str):
    with _daily_db(write=True) as db:
        row = db.execute("SELECT body FROM daily_plan WHERE plan_name=?", (plan_name,)).fetchone()
        days = json.loads(row[0]) if row else {}
        yield days
        _save_days(db, plan_name, days, row[0] if row else "{}")


def _save_days(db, plan_name: str, days: dict, previous: str) -> None:
    body = encode(days)
    if body != previous:
        db.execute("INSERT OR REPLACE INTO daily_plan VALUES (?, ?)", (plan_name, body))


@contextmanager
def _locked_daily_state():
    """Bulk maintenance for the whole daily history."""
    with _daily_db(write=True) as db:
        original = dict(db.execute("SELECT plan_name,body FROM daily_plan").fetchall())
        state = {name: json.loads(body) for name, body in original.items()}
        yield state
        for name in original.keys() - state.keys():
            db.execute("DELETE FROM daily_plan WHERE plan_name=?", (name,))
        for name, days in state.items():
            _save_days(db, name, days, original.get(name, "{}"))


def review_id(plan_name: str, date_str: str, *, entry: dict | None = None) -> str:
    if entry is None:
        entry = _load_plan_days(plan_name).get(date_str, {})
    return entry.get("review_id") or hashlib.sha256(f"{plan_name}:{date_str}".encode()).hexdigest()[:16]


def _today_str() -> str:
    """Today's date in local time — used to key daily state entries.

    Using local time ensures that morning/evening reminders align with
    the user's actual day/night cycle rather than UTC.
    """
    return datetime.now().strftime("%Y-%m-%d")


def get_today_state(plan_name: str) -> dict:
    return get_day_state(plan_name, _today_str())


def get_day_state(plan_name: str, day: str) -> dict:
    """Get (or create) the daily state entry for a local calendar date."""
    # Read-only fast path: check if entry already exists
    days = _load_plan_days(plan_name)
    if day in days:
        return {"date": day, **days[day]}
    # Create entry under lock
    with _locked_plan_days(plan_name) as days:
        entry = days.setdefault(day, {
            "date": day,
            "checkin_reminded": False,
            "checkin_reminded_at": None,
            "review_reminded": False,
            "review_reminded_at": None,
            "confirmed": False,
            "confirmed_at": None,
            "completion_status": None,
            "completion_notes": "",
        })
    return entry


def record_checkin_reminded(plan_name: str, date_str: str | None = None) -> None:
    date_str = date_str or _today_str()
    with _locked_plan_days(plan_name) as days:
        entry = days.setdefault(date_str, {})
        entry["checkin_reminded"] = True
        entry["checkin_reminded_at"] = datetime.now(timezone.utc).isoformat()


def record_review_reminded(
    plan_name: str, date_str: str | None = None, available: datetime | None = None,
    *, awaiting_delivery: bool = False,
) -> str:
    date_str = date_str or _today_str()
    with _locked_plan_days(plan_name) as days:
        entry = days.setdefault(date_str, {})
        entry["review_reminded"] = True
        entry["review_reminded_at"] = (available or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        if not entry.get("review_id"):
            entry["review_id"] = uuid.uuid4().hex[:16] if awaiting_delivery else review_id(plan_name, date_str, entry=entry)
        if awaiting_delivery:
            entry["review_pending_delivery"] = True
            entry["review_available_at"] = entry["review_reminded_at"]
    return date_str


def record_review_delivery(plan_name: str, day: str, at: datetime) -> None:
    """Start the confirmation window on the first successful delivery receipt."""
    from plan_tracker.plan_manager import _reschedule

    with _locked_plan_days(plan_name) as days:
        entry = days.get(day, {})
        if not entry.get("review_pending_delivery"):
            return
        entry["review_pending_delivery"] = False
        entry["review_reminded_at"] = at.isoformat()
        after_commit(_reschedule)


def _valid_date(value: str) -> str:
    from datetime import date
    if not isinstance(value, str):
        raise ValueError("expected a date in YYYY-MM-DD format")
    try:
        parsed = date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError("expected a date in YYYY-MM-DD format") from None
    if parsed != value or parsed > _today_str():
        raise ValueError("expected today or a past date in YYYY-MM-DD format")
    return parsed


def record_confirmation(
    plan_name: str, completion_status: str = "completed", notes: str = "",
    target_date: str | None = None, reminder_id: str | None = None,
) -> dict:
    """Confirm an exact review, including a window that crosses midnight."""
    if completion_status not in VALID_COMPLETION_STATUSES:
        raise ValueError(f"Invalid completion status: {completion_status}")
    if not isinstance(notes, str) or len(notes) > 4096:
        raise ValueError("confirmation notes must be at most 4096 characters")

    from plan_tracker.storage import load_plan
    date_str = _valid_date(target_date) if target_date is not None else None
    today = _today_str()
    now = datetime.now(timezone.utc)
    archive_date = None

    with _locked_plan_days(plan_name) as days:
        # The plan may have been deleted while acquiring the runtime lock.
        plan = load_plan(plan_name)
        if plan is None:
            raise ValueError(f"Plan '{plan_name}' not found")
        timeout_minutes = plan.get("reminders", {}).get("confirmation_timeout_minutes", 10)
        if reminder_id is not None:
            match = next((day for day, entry in days.items() if entry.get("review_reminded")
                          and review_id(plan_name, day, entry=entry) == reminder_id), None)
            if not match or (date_str is not None and date_str != match):
                raise ValueError("review ID does not identify the requested plan and date")
            date_str = match
        if date_str is None:
            open_days = [
                day for day, entry in days.items()
                if (deadline := _review_deadline(entry, timeout_minutes)) is not None
                and _timestamp(entry["review_reminded_at"]) <= now <= deadline
            ]
            if len(open_days) > 1:
                raise ValueError("multiple open reviews; provide a date or reminder ID")
            date_str = open_days[0] if open_days else today
        if date_str < today and date_str not in days:
            raise ValueError("no review found for the requested date")

        entry = days.setdefault(date_str, {})
        entry.setdefault("date", date_str)
        deadline = _review_deadline({**entry, "confirmed": False}, timeout_minutes)
        if deadline is not None and now > deadline:
            archive_date = (datetime.now() + timedelta(days=1)).date().isoformat()
            archive = {"from_date": date_str, "completion_status": completion_status,
                       "notes": notes, "confirmed_at": now.isoformat()}
            next_entry = days.setdefault(archive_date, {})
            next_entry.setdefault("archived_confirmations", {})[date_str] = archive
            next_entry["archived_confirmation"] = archive  # legacy morning summary
            entry["late_confirmation"] = archive
        if entry.get("auto_marked"):
            entry.setdefault("timeout_at", entry.get("confirmed_at"))
        entry.update(confirmed=True, confirmed_at=now.isoformat(),
                     completion_status=completion_status, completion_notes=notes,
                     confirmation_source="manual", auto_marked=False, auto_confirmed_from_checkin=False)
        entry.pop("confirmation_checkin_id", None)
        confirmation_id = review_id(plan_name, date_str, entry=entry)

        from plan_tracker.notification_queue import remove_timeout_date, supersede_event
        supersede_event(f"{plan_name}:{date_str}:daily_review", plan_name=plan_name)
        remove_timeout_date(plan_name, date_str)

    return {"plan_name": plan_name, "date": date_str, "review_id": confirmation_id,
            "completion_status": completion_status, "notes": notes, "confirmed_at": now.isoformat(),
            "is_archived": archive_date is not None, "archive_target_date": archive_date}


def _timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    return result if result.tzinfo is not None else result.replace(tzinfo=timezone.utc)


def _review_deadline(entry: dict, timeout_minutes: int) -> datetime | None:
    """Return the deadline for a sent, unconfirmed review."""
    if not entry.get("review_reminded") or entry.get("confirmed") or entry.get("review_pending_delivery"):
        return None
    try:
        return _timestamp(entry.get("review_reminded_at")) + timedelta(minutes=timeout_minutes)
    except (ValueError, TypeError, OverflowError):
        return None


def check_review_timeout(
    plan_name: str, timeout_minutes: int = 10, *, target_date: str | None = None,
) -> bool:
    """Check if the evening review has timed out without confirmation."""
    date_str = target_date or _today_str()
    entry = _load_plan_days(plan_name).get(date_str, {})
    deadline = _review_deadline(entry, timeout_minutes)
    return deadline is not None and datetime.now(timezone.utc) >= deadline


def pending_review_deadlines(plan_name: str, timeout_minutes: int) -> dict[str, datetime]:
    """Read outstanding deadlines for today and the catch-up window."""
    today = datetime.now().date()
    cutoff = (today - timedelta(days=_CATCH_UP_DAYS)).isoformat()
    deadlines = {}
    for date_str, entry in _load_plan_days(plan_name).items():
        if cutoff <= date_str <= today.isoformat():
            deadline = _review_deadline(entry, timeout_minutes)
            if deadline is not None:
                deadlines[date_str] = deadline
    return deadlines


def auto_mark_incomplete(plan_name: str, target_date: str | None = None) -> dict | None:
    """Auto-mark the given review date as incomplete due to timeout."""
    from plan_tracker.storage import load_plan

    date_str = target_date or _today_str()
    with _locked_plan_days(plan_name) as days:
        entry = days.get(date_str, {})
        plan = load_plan(plan_name)
        if plan is None or not entry.get("review_reminded") or entry.get("review_pending_delivery") or entry.get("confirmed"):
            return None
        if _confirm_eligible_checkin(plan, date_str, entry):
            return None
        entry["confirmed"] = True
        entry["confirmed_at"] = datetime.now(timezone.utc).isoformat()
        entry["completion_status"] = "incomplete"
        entry["completion_notes"] = "[自动判定] 超时未确认，标记为未完成"
        entry["auto_marked"] = True
        _cancel_review(plan_name, date_str, reason="review_expired")
        result = {
            "plan_name": plan_name,
            "date": date_str,
            "completion_status": "incomplete",
            "auto_marked": True,
        }
    return result


def catch_up_past_timeouts(plan_name: str, timeout_minutes: int = 10, *, plan: dict | None = None) -> list[dict]:
    """Auto-mark past days that have unconfirmed reviews.

    When the daemon restarts, this catches up on days where the evening
    review was sent but no confirmation (manual or auto) was recorded.
    Returns a list of auto-marked results (empty if nothing to do).
    """
    today = datetime.now().date()
    cutoff = (today - timedelta(days=_CATCH_UP_DAYS)).isoformat()
    now_utc = datetime.now(timezone.utc)
    results = []

    with _locked_plan_days(plan_name) as plan_state:
        if plan is None:
            from plan_tracker.storage import load_plan
            plan = load_plan(plan_name)
        if plan is None:
            return []
        for date_str in sorted(plan_state.keys()):
            if not cutoff <= date_str < today.isoformat():
                continue
            entry = plan_state[date_str]
            deadline = _review_deadline(entry, timeout_minutes)
            if deadline is None or now_utc < deadline:
                continue
            if _confirm_eligible_checkin(plan, date_str, entry):
                continue
            entry["confirmed"] = True
            entry["confirmed_at"] = now_utc.isoformat()
            entry["completion_status"] = "incomplete"
            entry["completion_notes"] = (
                f"[自动判定·补检] {date_str} 晚间确认超时未响应，自动标记为未完成"
            )
            entry["auto_marked"] = True
            _cancel_review(plan_name, date_str, reason="review_expired")
            results.append({
                "plan_name": plan_name,
                "date": date_str,
                "completion_status": "incomplete",
                "auto_marked": True,
                "catch_up": True,
            })

    if results:
        logger.info(
            "Catch-up: auto-marked %d past unconfirmed day(s) for %s",
            len(results), plan_name,
        )

    return results


def get_archived_for_date(plan_name: str, date_str: str) -> dict | None:
    """Get archived (late) confirmation info for a specific date.

    Used to include yesterday's late confirmation in today's morning reminder.
    """
    entry = _load_plan_days(plan_name).get(date_str, {})
    archived = entry.get("archived_confirmation")
    if archived:
        return {
            "plan_name": plan_name,
            "date": date_str,
            **archived,
        }
    return None


def _checkin_candidates(plan: dict, day: str, entry: dict) -> list[tuple[datetime, dict]]:
    from plan_tracker.milestone_manager import _checkin_id

    config = plan.get("reminders", {})
    mode = config.get("checkin_confirmation", "window")
    if mode == "off":
        return []
    try:
        delivered = _timestamp(entry["review_reminded_at"])
        start = min(delivered, _timestamp(entry.get("review_available_at") or entry["review_reminded_at"]))
        deadline = delivered + timedelta(minutes=config.get("confirmation_timeout_minutes", 10))
    except (KeyError, ValueError, TypeError, OverflowError):
        start = deadline = None

    candidates = []
    for milestone in plan.get("milestones", []):
        history = milestone.get("checkins", [])
        for index, record in enumerate(history if isinstance(history, list) else []):
            if not isinstance(record, dict) or record.get("undone_at"):
                continue
            try:
                at = _timestamp(record["date"])
            except (KeyError, ValueError, TypeError):
                continue
            if (start is not None and start <= at <= deadline) or (
                mode == "same_day" and at.astimezone().date().isoformat() == day
                and (deadline is None or at <= deadline)
            ):
                candidates.append((at, {**record, "id": _checkin_id(milestone, index, record)}))
    return candidates


def _cancel_review(plan_name: str, day: str, *, reason: str) -> None:
    from plan_tracker.notification_queue import supersede_event
    supersede_event(f"{plan_name}:{day}:daily_review", plan_name=plan_name, reason=reason)


def _clear_automatic_confirmation(entry: dict) -> None:
    entry.update(confirmed=False, confirmed_at=None, completion_status=None, completion_notes="",
                 confirmation_source=None, auto_marked=False, auto_confirmed_from_checkin=False)
    entry.pop("confirmation_checkin_id", None)


def _confirm_eligible_checkin(plan: dict, day: str, entry: dict, *, candidates=None) -> bool:
    candidates = _checkin_candidates(plan, day, entry) if candidates is None else candidates
    if not candidates:
        return False
    checked_at, selected = max(candidates, key=lambda candidate: candidate[0])
    progress = selected.get("progress_pct")
    entry.update(confirmed=True, confirmed_at=checked_at.isoformat(),
                 completion_status="completed" if type(progress) is int and progress >= 100 else "partial",
                 completion_notes="[自动确认] 已记录进度打卡", confirmation_source="checkin",
                 auto_marked=False, auto_confirmed_from_checkin=True, confirmation_checkin_id=selected.get("id"))
    from plan_tracker.notification_queue import remove_timeout_date
    _cancel_review(plan["name"], day, reason="confirmed_from_checkin")
    remove_timeout_date(plan["name"], day)
    return True


def _legacy_confirmation_source(plan: dict, day: str, entry: dict) -> str | None:
    """Find the check-in immediately preceding an old automatic confirmation."""
    try:
        opened = _timestamp(entry["review_reminded_at"])
        confirmed = _timestamp(entry["confirmed_at"])
    except (KeyError, TypeError, ValueError):
        return None
    latest = None
    for milestone in plan.get("milestones", []):
        history = milestone.get("checkins", [])
        for record in history if isinstance(history, list) else []:
            if not isinstance(record, dict):
                continue
            try:
                at = _timestamp(record["date"])
                undone = _timestamp(record["undone_at"]) if record.get("undone_at") else None
            except (KeyError, TypeError, ValueError):
                continue
            if (opened <= at <= confirmed and at.astimezone().date().isoformat() == day
                    and (undone is None or undone > confirmed) and (latest is None or at > latest[0])):
                latest = (at, record.get("id"))
    return latest[1] if latest is not None else None


def reconcile_checkin_confirmation(
    plan_name: str, *, affected_id: str | None = None, recorded_at: str | None = None,
) -> bool:
    """Refresh the confirmation affected by a committed check-in or correction."""
    from plan_tracker.storage import load_plan
    at = _timestamp(recorded_at) if recorded_at else datetime.now(timezone.utc)
    activity_day = at.astimezone().date().isoformat()
    changed = False
    with _locked_plan_days(plan_name) as days:
        plan = load_plan(plan_name)
        if plan is None:
            return False
        mode = plan.get("reminders", {}).get("checkin_confirmation", "window")
        if mode == "same_day":
            days.setdefault(activity_day, {})
        for day, entry in days.items():
            prior_id = entry.get("confirmation_checkin_id")
            opened = _review_deadline({**entry, "confirmed": False},
                                      plan.get("reminders", {}).get("confirmation_timeout_minutes", 10))
            relevant = day == activity_day or (opened is not None and
                       _timestamp(entry["review_reminded_at"]) <= at <= opened)
            if not relevant and not (affected_id is not None and affected_id == prior_id):
                continue
            if entry.get("confirmed") and not (entry.get("auto_confirmed_from_checkin") or entry.get("auto_marked")):
                continue
            candidates = _checkin_candidates(plan, day, entry)
            if not candidates:
                if not prior_id and affected_id and entry.get("auto_confirmed_from_checkin"):
                    prior_id = _legacy_confirmation_source(plan, day, entry)
                if prior_id and affected_id == prior_id:
                    _clear_automatic_confirmation(entry)
                    if entry.get("review_pending_delivery"):
                        from plan_tracker.notification_queue import restore_review
                        restore_review(plan_name, day)
                    from plan_tracker.plan_manager import _reschedule
                    after_commit(_reschedule)
                    changed = True
                continue
            changed = _confirm_eligible_checkin(plan, day, entry, candidates=candidates) or changed
    return changed


def auto_confirm_from_checkin(plan_name: str, progress_pct: int = 0) -> bool:
    """Compatibility entry point for callers that already persisted a check-in."""
    return reconcile_checkin_confirmation(plan_name)


def remove_for_plan(plan_name: str) -> int:
    """Remove all daily state entries for a plan (called on plan delete)."""
    with _daily_db(write=True) as db:
        return db.execute("DELETE FROM daily_plan WHERE plan_name=?", (plan_name,)).rowcount


def trim_old_entries(retention_days: int = 90) -> int:
    """Remove daily state entries older than *retention_days*."""
    from datetime import timedelta
    cutoff = (datetime.now() - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    trimmed = 0
    with _locked_daily_state() as state:
        for plan_name in list(state.keys()):
            plan_dates = state[plan_name]
            for date_str in list(plan_dates.keys()):
                if date_str < cutoff:
                    del plan_dates[date_str]
                    trimmed += 1
            if not plan_dates:
                del state[plan_name]
    return trimmed
