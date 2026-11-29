"""Milestone lifecycle management and check-in operations."""

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone

from plan_tracker.runtime_state import transaction
from plan_tracker.storage import load_plan, modify_plan_and_index, parse_due_date, plan_path, sanitize_plan, validate_plan_name

VALID_STATUSES = ("pending", "in_progress", "completed", "blocked")
VALID_MORALE = ("struggling", "neutral", "good", "great")
_MILESTONE_FIELDS = {"title", "description", "status", "target_date", "effort_hours_estimate", "notes"}


def validate_milestone_fields(values: dict, *, initial: bool = False, allow_id: bool = False) -> None:
    allowed = _MILESTONE_FIELDS | ({"id"} if allow_id else set())
    if not isinstance(values, dict) or set(values) - allowed:
        raise ValueError("unsupported milestone field")
    if initial and not {"title", "target_date"} <= values.keys():
        raise ValueError("milestone requires a title and target date")
    for field in allowed & values.keys() - {"effort_hours_estimate"}:
        if not isinstance(values[field], str):
            raise ValueError(f"{field} must be a string")
    if "title" in values and not values["title"].strip():
        raise ValueError("milestone title cannot be blank")
    if "id" in values and not values["id"].strip():
        raise ValueError("milestone ID cannot be blank")
    if "target_date" in values:
        parse_due_date(values["target_date"])
    if "status" in values and values["status"] not in VALID_STATUSES:
        raise ValueError("invalid milestone status")
    effort = values.get("effort_hours_estimate", 0)
    if type(effort) not in (int, float) or not 0 <= effort <= 1e12:
        raise ValueError("effort_hours_estimate must be a finite nonnegative number of hours")


def initialize_milestone(values: dict, ident: str, order: int) -> dict:
    status = values.get("status", "pending")
    complete = status == "completed"
    return {"description": "", "effort_hours_estimate": 0, "notes": "", **values,
            "id": ident, "order": order, "status": status,
            "actual_date": datetime.now().date().isoformat() if complete else None,
            "completion_pct": 100 if complete else 0, "effort_hours_actual": None, "checkins": []}


def _next_milestone_id(milestones: list[dict]) -> str:
    """Generate the next milestone ID without renumbering existing ones."""
    max_n = 0
    for m in milestones:
        try:
            n = int(m["id"].split("-")[-1])
            if n > max_n:
                max_n = n
        except (ValueError, IndexError):
            pass
    return f"ms-{max_n + 1:03d}"


def add_milestone(plan_name: str, milestone: dict,
                  after_milestone_id: str | None = None) -> dict:
    """Add a new milestone to a plan (atomic)."""
    validate_plan_name(plan_name)
    validate_milestone_fields(milestone, initial=True, allow_id=True)

    result = [None]

    def _add(plan):
        milestones = plan.setdefault("milestones", [])
        insert_at = len(milestones)
        if after_milestone_id:
            found = False
            for i, m in enumerate(milestones):
                if m["id"] == after_milestone_id:
                    insert_at = i + 1; found = True; break
            if not found:
                raise ValueError(f"Milestone '{after_milestone_id}' not found")

        new_ms = initialize_milestone(milestone, _next_milestone_id(milestones), insert_at + 1)

        milestones.insert(insert_at, new_ms)
        for i, m in enumerate(milestones):
            m["order"] = i + 1
        result[0] = new_ms

    plan = modify_plan_and_index(plan_name, _add)
    return result[0]


def update_milestone(plan_name: str, milestone_id: str, updates: dict) -> dict:
    """Update milestone fields (atomic).

    When status is changed to ``completed``, syncs completion_pct to
    100 and actual_date to today.  When reopened from completed, clears
    stale completion data so the milestone can start fresh.
    """
    validate_plan_name(plan_name)
    validate_milestone_fields(updates)

    result = [None]

    def _update(plan):
        ms = _find_milestone(plan, milestone_id)
        old_status = ms["status"]
        ms.update(updates)

        if ms["status"] == "completed":
            ms["completion_pct"] = 100
            if not ms.get("actual_date"):
                ms["actual_date"] = datetime.now().strftime("%Y-%m-%d")

        if old_status == "completed" and ms["status"] != "completed":
            ms["completion_pct"] = 0
            ms["actual_date"] = None
            ms["effort_hours_actual"] = 0
            ms["checkin_epoch"] = datetime.now(timezone.utc).isoformat()
            ms.pop("checkin_baseline", None)
        if "status" in updates:
            ms["manual_checkin_status"] = updates["status"]

        result[0] = ms

    plan = modify_plan_and_index(plan_name, _update)
    return sanitize_plan(result[0])


_CHECKIN_FIELDS = {"progress_pct", "hours_spent", "notes", "blockers", "morale"}


def _checkin_id(milestone: dict, index: int, record: dict) -> str:
    legacy_key = f"{milestone['id']}:{index}:{record.get('date', '')}"
    return record.get("id") or "legacy-" + hashlib.sha256(legacy_key.encode()).hexdigest()[:20]


def _checkin_values(values: dict) -> dict:
    if type(values.get("progress_pct")) is not int or not 0 <= values["progress_pct"] <= 100:
        raise ValueError("progress_pct must be an integer between 0 and 100")
    if type(values.get("hours_spent")) is not int or not 0 <= values["hours_spent"] <= 744:
        raise ValueError("hours_spent must be an integer between 0 and 744")
    if values.get("morale") not in VALID_MORALE:
        raise ValueError("invalid morale")
    for key in ("notes", "blockers"):
        if not isinstance(values.get(key), str) or len(values[key]) > 4096:
            raise ValueError(f"{key} must be at most 4096 characters")
    return {key: values[key] for key in _CHECKIN_FIELDS}


def _history(milestone: dict) -> list:
    history = milestone.get("checkins")
    return history if isinstance(history, list) else []


def _progress(value) -> int | float:
    return value if type(value) in (int, float) and 0 <= value <= 100 else 0


def _hours(value) -> int | float:
    return value if type(value) in (int, float) and 0 <= value <= 1e12 else 0


def _active_checkins(milestone: dict):
    epoch = milestone.get("checkin_epoch", "")
    return [record for record in _history(milestone) if isinstance(record, dict)
            and not record.get("undone_at") and isinstance(record.get("date"), str)
            and record["date"] >= epoch]


def _baseline(milestone: dict) -> None:
    baseline = milestone.get("checkin_baseline")
    if isinstance(baseline, dict) and {"hours", "progress", "status"} <= baseline.keys():
        return
    current = _progress(milestone.get("completion_pct"))
    records = _active_checkins(milestone)
    if (records and records[-1].get("progress_pct") == 100 and current == 0
            and milestone.get("status") != "completed"):
        # Older releases reset these values when reopening a milestone.
        milestone["checkin_epoch"] = datetime.now(timezone.utc).isoformat()
        records = []
    recorded_hours = sum(_hours(record.get("hours_spent")) for record in records)
    inferred = current if not records or current > _progress(records[-1].get("progress_pct")) else 0
    milestone["checkin_baseline"] = {
        "hours": max(0, _hours(milestone.get("effort_hours_actual")) - recorded_hours),
        "progress": inferred, "status": milestone.get("status", "pending") if not records else "pending",
    }


def _recalculate(milestone: dict) -> None:
    baseline = milestone["checkin_baseline"]
    records = _active_checkins(milestone)
    progress = _progress(records[-1].get("progress_pct")) if records else _progress(baseline["progress"])
    manual = milestone.get("manual_checkin_status")
    status = "pending"
    if progress == 100 or manual == "completed":
        progress, status = 100, "completed"
    elif manual in VALID_STATUSES:
        status = manual
    elif records:
        status = "blocked" if any(item.get("blockers") for item in records) else (
            "in_progress" if progress else baseline["status"]
        )
    else:
        status = baseline["status"]
    milestone.update(completion_pct=progress,
                     effort_hours_actual=_hours(baseline["hours"]) + sum(_hours(item.get("hours_spent")) for item in records),
                     status=status, actual_date=None if status != "completed" else (
                         datetime.fromisoformat(records[-1]["date"]).astimezone().date().isoformat()
                         if records else milestone.get("actual_date") or datetime.now().date().isoformat()
                     ))


def _receipt(milestone: dict, record: dict) -> dict:
    return {**{key: value for key, value in milestone.items()
               if key not in ("checkins", "checkin_baseline", "manual_checkin_status", "checkin_epoch", "legacy_checkins")},
            "checkin": {key: value for key, value in record.items() if key != "request_fingerprint"},
            "checkin_count": len(_active_checkins(milestone))}


def add_checkin(
    plan_name: str, milestone_id: str, progress_pct: int, hours_spent: int = 0,
    notes: str = "", blockers: str = "", morale: str = "neutral", *,
    request_id: str | None = None, compact: bool = False,
) -> dict:
    """Record or replay a check-in and maintain milestone aggregates."""
    if request_id is not None and (
        not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id)
    ):
        raise ValueError("invalid check-in request ID")
    values = _checkin_values({"progress_pct": progress_pct, "hours_spent": hours_spent,
                              "notes": notes, "blockers": blockers, "morale": morale})
    fingerprint = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    result = []

    def write(plan):
        milestone = _find_milestone(plan, milestone_id)
        records = _history(milestone)
        if not isinstance(milestone.get("checkins"), list):
            if milestone.get("checkins") is not None:
                milestone.setdefault("legacy_checkins", milestone["checkins"])
            milestone["checkins"] = records
        if request_id:
            for record in records:
                if not isinstance(record, dict) or record.get("request_id") != request_id:
                    continue
                if record.get("request_fingerprint") != fingerprint:
                    raise ValueError("request ID already belongs to a different check-in")
                result.extend((milestone, record))
                return
        if milestone["status"] == "completed":
            raise ValueError(f"Milestone '{milestone_id}' is already completed.")
        if progress_pct < _progress(milestone.get("completion_pct")):
            raise ValueError(f"Progress cannot decrease (current: {milestone['completion_pct']}%)")
        _baseline(milestone)
        record = {"id": uuid.uuid4().hex, "date": datetime.now(timezone.utc).isoformat(), **values}
        if request_id:
            record.update(request_id=request_id, request_fingerprint=fingerprint)
        records.append(record)
        milestone.pop("manual_checkin_status", None)
        _recalculate(milestone)
        result.extend((milestone, record))

    from plan_tracker.daily_tracker import reconcile_checkin_confirmation
    with transaction(plan_path(plan_name).parent):
        modify_plan_and_index(plan_name, write)
        milestone, record = result
        reconcile_checkin_confirmation(plan_name, affected_id=record["id"], recorded_at=record["date"])
    return _receipt(milestone, record) if compact else sanitize_plan(milestone)


def list_checkins(plan_name: str, milestone_id: str, *, offset: int = 0,
                  limit: int = 25, include_undone: bool = False) -> dict:
    if not 0 <= offset or not 1 <= limit <= 100:
        raise ValueError("offset must be nonnegative and limit must be between 1 and 100")
    plan = load_plan(plan_name)
    if plan is None:
        raise ValueError("plan not found")
    milestone = _find_milestone(plan, milestone_id)
    records = [
        {**{key: value for key, value in record.items() if key != "request_fingerprint"},
         "id": _checkin_id(milestone, index, record)}
        for index, record in reversed(list(enumerate(_history(milestone))))
        if isinstance(record, dict) and (include_undone or not record.get("undone_at"))
    ]
    return {"checkins": records[offset:offset + limit], "total": len(records),
            "next_offset": offset + limit if offset + limit < len(records) else None}


def revise_checkin(plan_name: str, milestone_id: str, checkin_id: str,
                   updates: dict | None = None, *, undo: bool = False) -> dict:
    values = updates or {}
    if set(values) - _CHECKIN_FIELDS or (undo and values):
        raise ValueError("unsupported check-in correction")
    result = []

    def write(plan):
        milestone = _find_milestone(plan, milestone_id)
        _baseline(milestone)
        records = _history(milestone)
        record = next((row for index, row in enumerate(records)
                       if isinstance(row, dict) and _checkin_id(milestone, index, row) == checkin_id), None)
        if record is None:
            raise ValueError("check-in not found")
        for index, row in enumerate(records):
            if isinstance(row, dict):
                row.setdefault("id", _checkin_id(milestone, index, row))
        if undo:
            record.setdefault("undone_at", datetime.now(timezone.utc).isoformat())
        elif record.get("undone_at"):
            raise ValueError("check-in has been undone")
        else:
            record.update(_checkin_values({**record, **values}))
            record["revised_at"] = datetime.now(timezone.utc).isoformat()
        _recalculate(milestone)
        result.extend((milestone, record))

    from plan_tracker.daily_tracker import reconcile_checkin_confirmation
    with transaction(plan_path(plan_name).parent):
        modify_plan_and_index(plan_name, write)
        milestone, record = result
        reconcile_checkin_confirmation(plan_name, affected_id=checkin_id, recorded_at=record["date"])
    return _receipt(milestone, record)


def get_current_milestone(plan_name: str) -> dict | None:
    """Get the first in-progress or first pending milestone."""
    plan = load_plan(plan_name)
    if plan is None:
        return None
    for m in plan.get("milestones", []):
        if m["status"] == "in_progress":
            return sanitize_plan(m)
    for m in plan.get("milestones", []):
        if m["status"] == "pending":
            return sanitize_plan(m)
    return None


def get_upcoming_milestones(plan_name: str, days_ahead: int = 7) -> list[dict]:
    """Get milestones that are upcoming or overdue."""
    plan = load_plan(plan_name)
    if plan is None:
        raise ValueError(f"Plan '{plan_name}' not found")

    now = datetime.now(timezone.utc)
    result = []

    for m in plan.get("milestones", []):
        if m["status"] in ("completed", "blocked"):
            continue
        target = m.get("target_date", "")
        if not target:
            continue
        try:
            target_dt = parse_due_date(target)
            diff = (target_dt - now).days
        except (ValueError, TypeError):
            continue

        if diff <= days_ahead:
            result.append({
                "plan_name": plan_name,
                "milestone_id": m["id"],
                "milestone_title": m["title"],
                "status": m["status"],
                "target_date": target,
                "days_remaining": max(diff, 0),
                "completion_pct": m.get("completion_pct", 0),
                "is_overdue": diff < 0,
                "is_stale": _is_checkin_stale(m),
            })

    return result


def _find_milestone(plan: dict, milestone_id: str) -> dict:
    """Find a milestone by id, raise if not found."""
    for m in plan.get("milestones", []):
        if m["id"] == milestone_id:
            return m
    raise ValueError(f"Milestone '{milestone_id}' not found in plan")


def _is_checkin_stale(milestone: dict, max_days: int = 7, *, now: datetime | None = None) -> bool:
    """Check if the most recent check-in is older than max_days."""
    checkins = _active_checkins(milestone)
    if not checkins:
        return False
    last = checkins[-1]
    try:
        last_dt = datetime.fromisoformat(last["date"])
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        return ((now or datetime.now(timezone.utc)) - last_dt).days > max_days
    except (ValueError, KeyError, TypeError):
        return False
