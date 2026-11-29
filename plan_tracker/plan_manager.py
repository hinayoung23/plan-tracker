"""Plan-level CRUD operations.

Validates plan structure, manages plan index, delegates milestone operations.
"""

import os
from datetime import datetime, timedelta, timezone

from plan_tracker.runtime_state import transaction
from plan_tracker.storage import (
    DATA_DIR,
    INDEX_FILE,
    load_plan,
    save_plan,
    plan_path,
    modify_plan_and_index,
    delete_plan_file,
    update_index_entry,
    remove_index_entry,
    load_index,
    validate_plan_name,
    parse_due_date,
    sanitize_plan,
    _compute_plan_status,
    weighted_progress,
)

CATEGORIES = ("learning", "project", "fitness", "reading", "custom")
VALID_STATUSES = ("pending", "in_progress", "completed", "blocked")
VALID_MORALE = ("struggling", "neutral", "good", "great")


def _reschedule() -> None:
    """Touch the reschedule marker so the daemon picks up new/changed plans."""
    try:
        from plan_tracker.reminder import RESCHEDULE_MARKER
        RESCHEDULE_MARKER.parent.mkdir(parents=True, exist_ok=True)
        RESCHEDULE_MARKER.touch()
    except Exception:
        pass


def create_plan(
    name: str,
    title: str,
    goal: str,
    target_end_date: str,
    category: str = "custom",
    description: str = "",
    weekly_hours_target: int = 5,
    tags: list[str] | None = None,
    milestones: list[dict] | None = None,
) -> dict:
    """Create a new plan. Returns the created plan dict or raises ValueError."""
    validate_plan_name(name)
    if category not in CATEGORIES:
        raise ValueError(f"Category must be one of: {CATEGORIES}")
    if weekly_hours_target < 0:
        raise ValueError("weekly_hours_target must be >= 0")
    parse_due_date(target_end_date)

    now = datetime.now(timezone.utc).isoformat()

    plan_data = {
        "name": name,
        "title": title,
        "goal": goal,
        "description": description,
        "category": category,
        "tags": tags or [],
        "created_at": now,
        "updated_at": now,
        "target_end_date": target_end_date,
        "weekly_hours_target": max(0, weekly_hours_target),
        "milestones": _init_milestones(milestones or []),
        "reminders": {
            "enabled": True,
            "before_due_days": 3,
            "weekly_checkin_day": "monday",
            "weekly_checkin_time": "09:00",
            "daily_checkin_time": "08:30",
            "daily_review_time": "21:30",
            "daily_checkin_enabled": True,
            "daily_review_enabled": True,
            "confirmation_timeout_minutes": 10,
            "notification_channels": ["mcp", "webhook"],
            "email": {
                "enabled": False,
                "api_url": "https://mail.tempbox.cn/api/send-email",
                "api_key_id": "",
                "api_secret": "",
                "recipient": "",
            },
            "webhook": {
                "url": "http://127.0.0.1:9876",
            },
        },
    }

    # Atomic create: modify_plan_and_index with create=True handles
    # the file creation, population, and index update under dual locks.
    def _populate(plan):
        if plan.get("name"):
            raise ValueError(f"Plan '{name}' already exists")
        plan.update(plan_data)

    with transaction(DATA_DIR) as db:
        if not plan_path(name).exists():
            from plan_tracker import daily_tracker, notification_queue, reminder
            if notification_queue.QUEUE_FILE.exists() or db.execute(
                "SELECT 1 FROM delivery WHERE plan_name=? LIMIT 1", (name,),
            ).fetchone():
                notification_queue.remove_for_plan(name)
            if daily_tracker.STATE_FILE.exists() or db.execute(
                "SELECT 1 FROM daily_plan WHERE plan_name=? UNION ALL SELECT 1 FROM documents WHERE name=? LIMIT 1",
                (name, daily_tracker.STATE_FILE.name),
            ).fetchone():
                daily_tracker.remove_for_plan(name)
            if reminder.STATE_FILE.exists() or db.execute(
                "SELECT 1 FROM documents WHERE name=?", (reminder.STATE_FILE.name,),
            ).fetchone():
                reminder.remove_plan_state(name)
        plan = modify_plan_and_index(name, _populate, create=True)
    _reschedule()
    return sanitize_plan(plan)


def _init_milestones(raw: list[dict]) -> list[dict]:
    """Validate and initialize milestone list with defaults."""
    from plan_tracker.milestone_manager import initialize_milestone, validate_milestone_fields

    # Assign IDs, checking for collisions between auto-generated and explicit
    all_ids = set()
    result = []
    for i, m in enumerate(raw):
        validate_milestone_fields(m, initial=True, allow_id=True)
        mid = m.get("id", f"ms-{i + 1:03d}")
        if mid in all_ids:
            raise ValueError(f"Duplicate milestone ID '{mid}' is not allowed")
        all_ids.add(mid)
        result.append(initialize_milestone(m, mid, i + 1))
    return result


def get_plan(plan_name: str) -> dict | None:
    validate_plan_name(plan_name)
    plan = load_plan(plan_name)
    if plan is None:
        return None
    return sanitize_plan(plan)


def list_plans() -> list[dict]:
    return load_index().get("plans", [])


def update_plan(plan_name: str, updates: dict) -> dict:
    """Update top-level plan fields (atomic)."""
    validate_plan_name(plan_name)
    if "target_end_date" in updates:
        parse_due_date(updates["target_end_date"])
    for key in updates:
        if key == "category" and updates[key] not in CATEGORIES:
            raise ValueError(f"Invalid category: {updates[key]}")
        if key == "weekly_hours_target" and updates[key] < 0:
            raise ValueError("weekly_hours_target must be >= 0")

    def _do(plan):
        updatable = ("title", "goal", "description", "category", "tags",
                    "target_end_date", "weekly_hours_target")
        for key in updatable:
            if key in updates:
                plan[key] = updates[key]

    plan = modify_plan_and_index(plan_name, _do)
    _reschedule()
    return sanitize_plan(dict(plan))


def delete_plan(plan_name: str) -> bool:
    """Idempotently delete a plan and every associated state record.

    Cleanup continues even when the authoritative plan body is already gone,
    allowing a retry to finish a deletion interrupted by a crash.
    """
    validate_plan_name(plan_name)
    with transaction(DATA_DIR):
        deleted = _delete_plan(plan_name)
    if deleted:
        _reschedule()
    return deleted


def _delete_plan(plan_name: str) -> bool:
    import logging, fcntl
    _log = logging.getLogger("plan_tracker.plan_manager")
    from plan_tracker.storage import _lock_file_path
    from plan_tracker.file_lock import LockedFile

    path = DATA_DIR / f"{plan_name}.json"
    lock_path = _lock_file_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    existed = False
    index_had_entry = False
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        # The body is authoritative.  Delete it first; a stale derived index
        # will be repaired by load_index() even if this process then crashes.
        existed = delete_plan_file(plan_name)
        with LockedFile(INDEX_FILE, default={"plans": []}) as index:
            plans = index.get("plans", [])
            if not isinstance(plans, list):
                plans = []
            index_had_entry = any(
                isinstance(entry, dict) and entry.get("name") == plan_name
                for entry in plans
            )
            index["plans"] = [
                entry for entry in plans
                if not isinstance(entry, dict) or entry.get("name") != plan_name
            ]
            # Force the next reader to validate/rebuild this derived cache.
            index.pop("_source_signature", None)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    cleaned = 0
    cleanup_errors = []
    try:
        from plan_tracker.notification_queue import remove_for_plan
        cleaned += remove_for_plan(plan_name)
    except Exception:
        cleanup_errors.append("notification queue")
        _log.exception("Failed to clean notification queue for %s", plan_name)
    try:
        from plan_tracker.daily_tracker import remove_for_plan as remove_daily
        cleaned += remove_daily(plan_name)
    except Exception:
        cleanup_errors.append("daily state")
        _log.exception("Failed to clean daily state for %s", plan_name)
    try:
        from plan_tracker.reminder import remove_plan_state
        cleaned += remove_plan_state(plan_name)
    except Exception:
        cleanup_errors.append("reminder state")
        _log.exception("Failed to clean reminder state for %s", plan_name)

    if cleanup_errors:
        failed = ", ".join(cleanup_errors)
        raise RuntimeError(
            f"Plan body was deleted, but cleanup failed for {failed}; retry deletion"
        )
    if existed or index_had_entry or cleaned:
        return True
    return False


def get_plan_analysis(plan_name: str) -> dict:
    """Compute statistics for a plan: pace, deviation, trends."""
    from plan_tracker.milestone_manager import _history, _hours

    validate_plan_name(plan_name)
    plan = load_plan(plan_name)
    if plan is None:
        raise ValueError(f"Plan '{plan_name}' not found")

    milestones = [item for item in plan.get("milestones", []) if isinstance(item, dict)]
    now = datetime.now(timezone.utc)

    total_est = sum(_hours(m.get("effort_hours_estimate")) for m in milestones)
    total_actual = sum(
        _hours(m.get("effort_hours_actual"))
        for m in milestones
        if m.get("effort_hours_actual") is not None
    )

    completed = [m for m in milestones if m.get("status") == "completed"]
    in_progress = [m for m in milestones if m.get("status") == "in_progress"]
    pending = [m for m in milestones if m.get("status") == "pending"]
    blocked = [m for m in milestones if m.get("status") == "blocked"]

    paces = []
    for m in completed:
        estimate, actual = _hours(m.get("effort_hours_estimate")), _hours(m.get("effort_hours_actual"))
        if estimate and actual:
            paces.append(actual / estimate)

    avg_pace = round(sum(paces) / len(paces), 2) if paces else 1.0

    remaining_est = sum(
        _hours(m.get("effort_hours_estimate"))
        for m in milestones
        if m.get("status") != "completed"
    )
    adjusted_remaining = round(remaining_est * avg_pace, 1)

    target = plan.get("target_end_date", "")
    days_total = 0
    days_remaining = 0
    days_elapsed = 0
    if target:
        try:
            target_date = parse_due_date(target)
            created = datetime.fromisoformat(plan["created_at"])
            days_total = max((target_date - created).days, 1)
            days_remaining = max((target_date - now).days, 0)
            days_elapsed = min((now - created).days, days_total)
        except (ValueError, KeyError):
            pass

    time_elapsed_pct = round(days_elapsed / days_total * 100) if days_total else 0
    progress_pct = weighted_progress(milestones)

    weekly = weekly_activity(plan, now=now)
    records = sorted(
        (c for m in milestones for c in _history(m)
         if isinstance(c, dict) and not c.get("undone_at") and c.get("morale")),
        key=lambda c: str(c.get("date", "")),
    )
    morale_trend = [c["morale"] for c in records[-5:]]

    return {
        "total_milestones": len(milestones),
        "completed": len(completed),
        "in_progress": len(in_progress),
        "pending": len(pending),
        "blocked": len(blocked),
        "total_est_hours": total_est,
        "total_actual_hours": total_actual,
        "average_pace": avg_pace,
        "remaining_est_hours": remaining_est,
        "adjusted_remaining_hours": adjusted_remaining,
        "days_total": days_total,
        "days_remaining": days_remaining,
        "days_elapsed": days_elapsed,
        "time_elapsed_pct": time_elapsed_pct,
        "progress_pct": progress_pct,
        "morale_trend": morale_trend,
        "weekly_activity": weekly,
        "status": _compute_plan_status(plan),
    }



def weekly_activity(plan: dict, *, now: datetime | None = None) -> dict:
    from plan_tracker.milestone_manager import _history, _hours

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)
    current_count = 0
    current_hours = 0
    for milestone in plan.get("milestones", []):
        if not isinstance(milestone, dict):
            continue
        for record in _history(milestone):
            if not isinstance(record, dict) or record.get("undone_at"):
                continue
            try:
                when = datetime.fromisoformat(record["date"])
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
            except (KeyError, ValueError, TypeError):
                continue
            if cutoff <= when <= now:
                current_count += 1
                current_hours += _hours(record.get("hours_spent"))
    return {"hours_spent": current_hours, "checkins": current_count,
            "hours_target": plan.get("weekly_hours_target", 0),
            "progress_pct": weighted_progress(plan.get("milestones", []))}
