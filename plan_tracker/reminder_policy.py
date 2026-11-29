"""Shared reminder configuration and local calendar rules."""

from datetime import date, datetime, time, timedelta
import re

from plan_tracker.storage import modify_plan, sanitize_plan

_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_BOOLEANS = {
    "enabled", "daily_checkin_enabled", "daily_review_enabled", "mirror_to_mcp",
    "missed_summary_enabled",
}
_TIMES = {"weekly_checkin_time", "daily_checkin_time", "daily_review_time"}
_NUMBERS = {"before_due_days": 365, "confirmation_timeout_minutes": 1440}
_PUBLIC = _BOOLEANS | _TIMES | _NUMBERS.keys() | {
    "weekly_checkin_day", "paused_until", "quiet_start", "quiet_end",
    "checkin_confirmation", "notification_channels",
}


def _time_value(value: str) -> time:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise ValueError("expected a local time in HH:MM format")
    return time.fromisoformat(value)


def configure(plan_name: str, updates: dict) -> dict:
    """Apply the same public configuration rules for CLI and MCP."""
    if not isinstance(updates, dict) or set(updates) - _PUBLIC:
        raise ValueError("unsupported reminder configuration field")
    values = dict(updates)
    for key in _BOOLEANS & values.keys():
        value = values[key]
        if isinstance(value, str) and value.lower() in ("true", "false"):
            value = value.lower() == "true"
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        values[key] = value
    for key in _TIMES & values.keys():
        _time_value(values[key])
    for key, maximum in _NUMBERS.items():
        if key in values:
            value = values[key]
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError(f"{key} must be between 0 and {maximum}")
    if "weekly_checkin_day" in values and values["weekly_checkin_day"] not in (*_WEEKDAYS, ""):
        raise ValueError("invalid weekly review day")
    if "checkin_confirmation" in values and values["checkin_confirmation"] not in ("off", "window", "same_day"):
        raise ValueError("checkin_confirmation must be off, window, or same_day")
    if "paused_until" in values:
        value = values["paused_until"]
        if value not in (None, "") and (not isinstance(value, str) or date.fromisoformat(value).isoformat() != value or value == "9999-12-31"):
            raise ValueError("paused_until must be YYYY-MM-DD")
        values["paused_until"] = value or None
    if "notification_channels" in values:
        channels = values["notification_channels"]
        if isinstance(channels, str):
            channels = [part.strip() for part in channels.split(",") if part.strip()]
        if not isinstance(channels, list) or any(channel not in ("mcp", "webhook", "email") for channel in channels):
            raise ValueError("invalid notification channel")
        values["notification_channels"] = list(dict.fromkeys(channels))
    for key in ("quiet_start", "quiet_end"):
        if key in values and values[key] not in (None, ""):
            _time_value(values[key])

    def update(plan):
        current = plan.setdefault("reminders", {})
        merged = {**current, **values}
        start, end = merged.get("quiet_start"), merged.get("quiet_end")
        if bool(start) != bool(end) or (start and start == end):
            raise ValueError("set two distinct quiet hours, or clear both")
        if "paused_until" in values:
            merged["pause_started_on"] = date.today().isoformat() if values["paused_until"] else None
        current.update(merged)

    plan = modify_plan(plan_name, update)
    if {"paused_until", "quiet_start", "quiet_end", "enabled"} & values.keys():
        from plan_tracker.notification_queue import recheck_policy
        recheck_policy(plan_name)
    return sanitize_plan(plan)["reminders"]


def paused(reminders: dict, now: datetime) -> bool:
    end = reminders.get("paused_until")
    start = reminders.get("pause_started_on")
    day = now.date().isoformat()
    return isinstance(end, str) and (not start or start <= day) and day <= end


def quiet_end(reminders: dict, now: datetime) -> datetime | None:
    start, end = reminders.get("quiet_start"), reminders.get("quiet_end")
    if not start or not end or start == end:
        return None
    try:
        start_time, end_time = _time_value(start), _time_value(end)
    except ValueError:
        return None
    current = now.time()
    if start_time < end_time:
        if not start_time <= current < end_time:
            return None
    elif current >= start_time:
        now += timedelta(days=1)
    elif current >= end_time:
        return None
    return datetime.combine(now.date(), end_time, tzinfo=now.tzinfo)


def delivery_hold_until(reminders: dict, now: datetime) -> datetime | None:
    quiet = quiet_end(reminders, now)
    if paused(reminders, now):
        resume = datetime.fromisoformat(reminders["paused_until"]) + timedelta(days=1)
        # Pausing can end in the middle of a quiet window.
        return quiet_end(reminders, resume) or resume
    if not reminders.get("enabled", True):
        return max(quiet or now, now + timedelta(minutes=1))
    return quiet
