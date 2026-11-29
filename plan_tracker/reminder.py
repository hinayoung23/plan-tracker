"""Scheduled reminder engine.

Uses sched to fire reminders at exact configured times instead of
polling every 5 minutes. On startup, catches up on any reminders
that were missed while the daemon was down.

Notifications are dispatched through configured channels.
"""

import os
import sqlite3
import logging
import sched
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from functools import wraps

from plan_tracker.file_lock import safe_write_json
from plan_tracker.runtime_state import document, transaction
from plan_tracker.reminder_policy import paused, quiet_end
from plan_tracker.routes import destinations, migrate_email

from plan_tracker.storage import INDEX_FILE, DATA_DIR, load_plan, load_index, parse_due_date
from plan_tracker.notification_queue import (
    enqueue as enqueue_notification,
)
from plan_tracker.daily_tracker import (
    get_day_state,
    record_checkin_reminded,
    record_review_reminded,
    check_review_timeout,
    pending_review_deadlines,
    auto_mark_incomplete,
    get_archived_for_date,
    catch_up_past_timeouts,
    review_id,
    _load_state as read_daily_state,
)

logger = logging.getLogger("plan_tracker.reminder")

NOTIFICATION_COOLDOWN_HOURS = 12
STATE_FILE = DATA_DIR / ".reminder_state.json"
RESCHEDULE_MARKER = DATA_DIR / ".reschedule_needed"


def _locked_state():
    """Backwards-compatible wrapper around LockedFile for reminder state."""
    return document(STATE_FILE, {})


def check_now() -> None:
    """Module-level helper: run a one-shot check of all plans.

    Creates a temporary ReminderEngine that runs _check_all and
    immediately stops.  Safe to call from the MCP server process
    without interfering with the running daemon.
    """
    engine = ReminderEngine()
    try:
        engine._check_all()
    finally:
        engine.stop()


def _local_now() -> datetime:
    """Wall-clock time in the system's local timezone."""
    return datetime.now()


def _cooldown_now_iso() -> str:
    """Local-time timestamp for cooldown state storage."""
    return _local_now().isoformat()


_HEARTBEAT_SECONDS = 60
_RELOAD_CHECK_SECONDS = 2
_RECOVERY_WINDOW = timedelta(hours=3)
_RETRY_PRIORITY = 2


def _atomic(operation):
    @wraps(operation)
    def run(self, *args, **kwargs):
        with transaction(STATE_FILE.parent):
            return operation(self, *args, **kwargs)
    return run


class ReminderEngine:
    def __init__(self):
        self._stop = threading.Event()
        self._changed = threading.Event()
        self._scheduler = sched.scheduler(_time.time, lambda _: None)
        self._thread = None
        self._heartbeat_at = 0.0

    def _signal_wake(self) -> None:
        self._changed.set()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="plan-tracker-reminder",
        )
        self._thread.start()

    def _run_loop(self):
        """Own the scheduler, including reloads, on this thread."""
        self._scheduler = sched.scheduler(_time.time, lambda _: None)
        self._cleanup_notification_queue()
        for entry in load_index().get("plans", []):
            try:
                migrate_email(STATE_FILE.parent, entry["name"])
            except (OSError, ValueError):
                logger.warning("Legacy email configuration requires local review")
        self._check_all()
        self._recover_missed()
        self._schedule_all_events()
        logger.info("Reminder engine started (event-scheduled mode)")
        last_tick = _time.time()
        while not self._stop.is_set():
            self._changed.clear()
            try:
                now = _time.time()
                try:
                    RESCHEDULE_MARKER.unlink()
                    reload_requested = True
                except FileNotFoundError:
                    reload_requested = False
                drift = now - last_tick
                if drift > 120:
                    self._check_all()
                    self._recover_missed()
                if drift > 120 or drift < -2:
                    reload_requested = True
                if reload_requested:
                    self._schedule_all_events()
                    self._write_health(force=True)
                    logger.info("Reminder schedule reloaded")
                delay = self._scheduler.run(blocking=False)
                self._write_health()
                last_tick = now
                self._changed.wait(min(max(delay, 0.0), _RELOAD_CHECK_SECONDS)
                                   if delay is not None else _RELOAD_CHECK_SECONDS)
            except (OSError, ValueError, sqlite3.Error):
                logger.exception("Reminder loop iteration failed")
                self._changed.wait(_RELOAD_CHECK_SECONDS)

    def _run_event(self, callback, args):
        try:
            callback(*args)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            logger.exception("Scheduled reminder failed (%s); retrying", callback.__name__)
            self._scheduler.enter(30, _RETRY_PRIORITY, self._run_event, (callback, args))

    def _enter(self, deadline: datetime, callback, args):
        self._scheduler.enterabs(deadline.timestamp(), 1, self._run_event, (callback, args))

    def _write_health(self, force=False):
        from plan_tracker import __version__
        now = _time.time()
        if not force and now - self._heartbeat_at < _HEARTBEAT_SECONDS:
            return
        pending = self._scheduler.queue
        next_event = next((event for event in pending
                           if event.argument[0] != self._fire_queue_cleanup), None)
        info = {"version": __version__, "pid": os.getpid(), "heartbeat": now,
                "next_at": next_event.time if next_event else None,
                "next_kind": next_event.argument[0].__name__ if next_event else None}
        safe_write_json(STATE_FILE.parent / "runtime-health.json", info)
        with document(STATE_FILE.parent / "scheduler-history.json", {}) as history:
            history["last_active"] = now
        self._heartbeat_at = now

    def _recover_missed(self):
        with document(STATE_FILE.parent / "scheduler-history.json", {}, write=False) as history:
            last = history.get("last_active")
        now = _local_now()
        if not isinstance(last, (int, float)) or last >= now.timestamp() - 120:
            return
        start = max(datetime.fromtimestamp(last), datetime.combine(
            (now - timedelta(days=7)).date(), datetime.min.time()))
        daily = read_daily_state()
        for entry in load_index().get("plans", []):
            plan = load_plan(entry["name"])
            if not plan:
                continue
            config = plan.get("reminders", {})
            if not config.get("enabled", True) or not config.get("missed_summary_enabled", True):
                continue
            try:
                created = datetime.fromisoformat(plan["created_at"]).astimezone().replace(tzinfo=None)
            except (KeyError, ValueError, TypeError):
                created = start
            gaps = self._missed_slots(entry["name"], config, daily, max(start, created), now)
            if not gaps:
                continue
            with document(STATE_FILE.parent / "scheduler-history.json", {}) as history:
                summarized = history.setdefault("summarized", {})
                name = entry["name"]
                old = {slot for slot in summarized.get(name, []) if slot[:10] >= start.date().isoformat()}
                current = [slot for slot in gaps if slot not in old]
                if current:
                    self._dispatch([{
                        "plan_name": name, "plan_title": entry["title"], "type": "missed_summary",
                        "message": "错过的提醒：\n" + "\n".join(current),
                        "event_key": f"{name}:missed:{','.join(current)}",
                    }])
                    summarized[name] = sorted(old.union(current))

    @staticmethod
    def _missed_slots(name, config, daily, start, now):
        day = start.date()
        gaps = []
        while day <= now.date():
            if paused(config, datetime.combine(day, datetime.min.time())):
                day += timedelta(days=1)
                continue
            status = daily.get(name, {}).get(day.isoformat(), {})
            for kind, title, default in (
                ("checkin", "早间提醒", "08:30"), ("review", "晚间确认", "21:30"),
            ):
                slot = config.get(f"daily_{kind}_time", default)
                if not _validate_time_str(slot) or not config.get(f"daily_{kind}_enabled", True):
                    continue
                h, m = map(int, slot.split(":"))
                target = datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m)
                if start < target <= now - _RECOVERY_WINDOW and not status.get(f"{kind}_reminded"):
                    if kind != "review" or not status.get("confirmed"):
                        gaps.append(f"{day.isoformat()} {title}")
            day += timedelta(days=1)
        return gaps

    def stop(self):
        self._stop.set()
        self._changed.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        logger.info("Reminder engine stopped")

    def check_now(self):
        self._check_all()

    def schedule_plan(self, plan_name: str) -> None:
        RESCHEDULE_MARKER.touch()
        self._signal_wake()

    def _schedule_pending_review_timeouts(self, plan_name: str, reminders: dict) -> None:
        """Restore delivered review windows within the catch-up period."""
        timeout_minutes = reminders.get("confirmation_timeout_minutes", 10)
        for review_date, deadline in pending_review_deadlines(plan_name, timeout_minutes).items():
            self._schedule_review_timeout(plan_name, review_date, deadline)

    def _schedule_review_timeout(self, plan_name: str, review_date: str, deadline: datetime) -> None:
        self._enter(deadline, self._fire_review_timeout, (plan_name, review_date))

    @_atomic
    def _fire_weekly_check(self, plan_name: str, slot: tuple[str, str] | None = None) -> None:
        """Fire a weekly summary and self-reschedule for next week."""
        plan = load_plan(plan_name)
        if plan:
            entry = _plan_index_entry(plan_name)
            reminders = plan.get("reminders", {})
            configured = (reminders.get("weekly_checkin_time", "09:00"),
                          reminders.get("weekly_checkin_day", ""))
            if slot is not None and slot != configured:
                return
            if entry and reminders.get("enabled", True) and not paused(reminders, _local_now()):
                note = _build_weekly(entry, plan)
                self._dispatch([note])

        # Self-reschedule for next week
        if plan:
            reminders = plan.get("reminders", {})
            if reminders.get("enabled", True):
                weekly_day = reminders.get("weekly_checkin_day", "")
                if weekly_day:
                    wtime = reminders.get("weekly_checkin_time", "09:00")
                    self._schedule_weekly_event(wtime, weekly_day, plan_name)

    def _schedule_weekly_event(self, time_str: str, day_name: str, plan_name: str) -> None:
        """Schedule a weekly check at *time_str* on the next *day_name*."""
        if not _validate_time_str(time_str):
            return
        days_map = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                    "friday": 4, "saturday": 5, "sunday": 6}
        target_dow = days_map.get(day_name.lower())
        if target_dow is None:
            return
        now = _local_now()
        h, m = map(int, time_str.split(":"))
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        days_ahead = target_dow - now.weekday()
        if days_ahead < 0 or (days_ahead == 0 and target <= now):
            days_ahead += 7
        target += timedelta(days=days_ahead)
        self._enter(target, self._fire_weekly_check, (plan_name, (time_str, day_name)))
        logger.debug("Scheduled weekly check for %s at %s", plan_name, target.isoformat())


    # ── Scheduling ────────────────────────────────────────────────

    def _schedule_all_events(self) -> None:
        """Reload and re-schedule all events, then wake the scheduler."""
        previous = {}
        for event in self._scheduler.queue:
            previous.setdefault(event.argument, event)
            self._scheduler.cancel(event)
        self._schedule_event("03:00", self._fire_queue_cleanup, "__system__")

        index = load_index()
        if not index or not index.get("plans"):
            return
        for entry in index["plans"]:
            plan = load_plan(entry["name"])
            if not plan:
                continue
            reminders = plan.get("reminders", {})
            if not reminders.get("enabled", True):
                continue

            if reminders.get("daily_checkin_enabled", True):
                t = reminders.get("daily_checkin_time", "08:30")
                self._schedule_event(t, self._fire_daily_checkin, entry["name"], args=(t,))

            if reminders.get("daily_review_enabled", True):
                t = reminders.get("daily_review_time", "21:30")
                self._schedule_event(t, self._fire_daily_review, entry["name"], args=(t,))
                self._schedule_pending_review_timeouts(entry["name"], reminders)

            t = reminders.get("daily_checkin_time", "08:30")
            self._schedule_event(t, self._fire_milestone_check, entry["name"],
                                offset_minutes=5, args=(t,))

            weekly_day = reminders.get("weekly_checkin_day", "")
            if weekly_day:
                wtime = reminders.get("weekly_checkin_time", "09:00")
                self._schedule_weekly_event(wtime, weekly_day, entry["name"])

        # Preserve an unchanged slot if it came due while the schedule was being rebuilt.
        # Older recurring slots are handled by the downtime recovery path.
        now = _local_now().timestamp()
        for event in self._scheduler.queue:
            old = previous.get(event.argument)
            if old is None:
                continue
            if event.argument[0] == self._fire_review_timeout:
                retain = old.priority == _RETRY_PRIORITY and event.time <= min(now, old.time)
            else:
                retain = now - _RECOVERY_WINDOW.total_seconds() < old.time < event.time
            if retain:
                self._scheduler.cancel(event)
                self._scheduler.enterabs(old.time, old.priority, old.action, old.argument)
        self._signal_wake()

    def _schedule_event(self, time_str: str, callback, plan_name: str,
                        offset_minutes: int = 0, *, args: tuple = ()) -> None:
        """Schedule *callback(plan_name)* at the next occurrence of HH:MM (+ offset)."""
        if not _validate_time_str(time_str):
            logger.warning("Invalid time string '%s' for plan '%s' — skipping", time_str, plan_name)
            return
        try:
            h, m = map(int, time_str.split(":"))
        except (ValueError, IndexError):
            return
        now = _local_now()
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        target += timedelta(minutes=offset_minutes)
        if target <= now:
            target += timedelta(days=1)
        self._enter(target, callback, (plan_name, *args))
        logger.debug("Scheduled %s for %s at %s",
                     callback.__name__, plan_name, target.isoformat())

    # ── Event callbacks ───────────────────────────────────────────

    @_atomic
    def _fire_daily_checkin(self, plan_name: str, slot: str | None = None) -> None:
        plan = load_plan(plan_name)
        if not plan:
            return
        reminders = plan.get("reminders", {})
        if not reminders.get("enabled", True) or not reminders.get("daily_checkin_enabled", True):
            return
        configured = reminders.get("daily_checkin_time", "08:30")
        if slot is not None and slot != configured:
            return
        entry = _plan_index_entry(plan_name)
        date = _slot_date(_local_now(), slot) if slot is not None else _today_str()
        if entry and date:
            self._dispatch(self._daily_note(entry, plan, "checkin", date))
        self._schedule_event(configured, self._fire_daily_checkin, plan_name, args=(configured,))

    @_atomic
    def _fire_daily_review(self, plan_name: str, slot: str | None = None) -> None:
        plan = load_plan(plan_name)
        if not plan:
            return
        reminders = plan.get("reminders", {})
        if not reminders.get("enabled", True) or not reminders.get("daily_review_enabled", True):
            return
        configured = reminders.get("daily_review_time", "21:30")
        if slot is not None and slot != configured:
            return
        entry = _plan_index_entry(plan_name)
        review_date = _slot_date(_local_now(), slot) if slot is not None else _today_str()
        if entry and review_date:
            self._dispatch(self._daily_note(entry, plan, "review", review_date))

        self._schedule_event(configured, self._fire_daily_review, plan_name, args=(configured,))
        timeout_minutes = reminders.get("confirmation_timeout_minutes", 10)
        deadline = pending_review_deadlines(plan_name, timeout_minutes).get(review_date)
        if deadline is not None and not paused(reminders, _local_now()):
            self._schedule_review_timeout(plan_name, review_date, deadline)

    @_atomic
    def _fire_review_timeout(self, plan_name: str, review_date: str) -> None:
        plan = load_plan(plan_name)
        if not plan:
            return
        reminders = plan.get("reminders", {})
        if not reminders.get("enabled", True) or not reminders.get("daily_review_enabled", True):
            return
        current = _local_now()
        if paused(reminders, current):
            resume = datetime.fromisoformat(reminders["paused_until"]) + timedelta(days=1)
            self._schedule_review_timeout(plan_name, review_date, resume)
            return
        timeout_minutes = reminders.get("confirmation_timeout_minutes", 10)
        deadline = pending_review_deadlines(plan_name, timeout_minutes).get(review_date)
        if deadline is None:
            return
        if datetime.now(timezone.utc) < deadline:
            self._schedule_review_timeout(plan_name, review_date, deadline)
            return
        entry = _plan_index_entry(plan_name)
        if entry and auto_mark_incomplete(plan_name, review_date):
            self._dispatch([_build_daily_timeout(entry, [review_date])])

    def _fire_milestone_check(self, plan_name: str, slot: str | None = None) -> None:
        """Check all milestones for one plan (overdue/upcoming/stale/weekly), then reschedule."""
        plan = load_plan(plan_name)
        if not plan:
            return
        reminders = plan.get("reminders", {})
        t = reminders.get("daily_checkin_time", "08:30")
        if reminders.get("enabled", True) and (slot is None or slot == t):
            self._check_milestones_for_plan(plan_name)
            self._schedule_event(t, self._fire_milestone_check, plan_name,
                                 offset_minutes=5, args=(t,))

    # ── Full check (used on startup and check_now) ────────────────

    def _check_all(self) -> None:
        for entry in load_index().get("plans", []):
            try:
                with transaction(STATE_FILE.parent):
                    plan = load_plan(entry["name"])
                    if not plan or not plan.get("reminders", {}).get("enabled", True):
                        continue
                    self._dispatch(self._check_daily(entry, plan))
                    self._check_milestones_for_plan(entry["name"], entry=entry, plan=plan)
            except (KeyError, TypeError, ValueError):
                logger.warning("Skipped reminder check for invalid plan data (%s)", entry.get("name"))

    def _cleanup_notification_queue(self) -> None:
        """Periodic maintenance: rebuild index, trim queue, trim state."""
        # Rebuild index under lock to prevent overwriting concurrent updates
        try:
            from plan_tracker.storage import _rebuild_index, INDEX_FILE, _lock_file_path
            import fcntl, os
            lock_path = _lock_file_path(INDEX_FILE)
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                rebuilt = _rebuild_index()
                from plan_tracker.file_lock import safe_write_json
                safe_write_json(INDEX_FILE, rebuilt)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            logger.debug("Index rebuilt: %d plans", len(rebuilt.get("plans", [])))
        except Exception:
            logger.debug("Index rebuild skipped", exc_info=True)

        try:
            from plan_tracker.notification_queue import clear_all
            removed = clear_all()
            if removed > 0:
                logger.info("Cleaned up %d delivered notification(s)", removed)
        except Exception:
            logger.debug("Notification queue cleanup skipped", exc_info=True)

        try:
            from plan_tracker.daily_tracker import trim_old_entries
            trimmed = trim_old_entries(retention_days=90)
            if trimmed > 0:
                logger.info("Trimmed %d old daily state entries", trimmed)
        except Exception:
            logger.debug("Daily state trim skipped", exc_info=True)

    def _fire_queue_cleanup(self, _plan_name: str) -> None:
        """Periodic callback to purge delivered notifications."""
        self._cleanup_notification_queue()
        # Reschedule for tomorrow
        self._schedule_event("03:00", self._fire_queue_cleanup, "__system__")

    @_atomic
    def _check_milestones_for_plan(self, plan_name: str, *, entry: dict | None = None,
                                   plan: dict | None = None) -> None:
        """Check milestones for a single plan and dispatch any notifications."""
        plan = plan if plan is not None else load_plan(plan_name)
        if not plan:
            return
        entry = entry if entry is not None else _plan_index_entry(plan_name)
        if not entry:
            return

        reminders = plan.get("reminders", {})
        if not reminders.get("enabled", True) or paused(reminders, _local_now()):
            return
        before_days = reminders.get("before_due_days", 3)
        notifications = []

        with _locked_state() as state:
            for m in plan.get("milestones", []):
                if not isinstance(m, dict) or m.get("status") in ("completed", "blocked"):
                    continue
                target = m.get("target_date", "")
                if not target:
                    continue
                target_dt = _parse_date(target)
                if target_dt is None:
                    continue
                days_remaining = (target_dt - _local_now().astimezone(timezone.utc)).days

                if days_remaining < 0:
                    key = _cooldown_key(entry['name'], m['id'], "overdue")
                    if _should_notify(state, key, "overdue"):
                        notifications.append(_build_overdue(m, entry, days_remaining))
                        state[key] = {"type": "overdue", "time": _cooldown_now_iso()}
                elif 0 <= days_remaining <= before_days:
                    key = _cooldown_key(entry['name'], m['id'], "upcoming")
                    if _should_notify(state, key, "upcoming"):
                        notifications.append(_build_upcoming(m, entry, days_remaining))
                        state[key] = {"type": "upcoming", "time": _cooldown_now_iso()}
                if _is_stale(m):
                    key = _cooldown_key(entry['name'], m['id'], "stale")
                    if _should_notify(state, key, "stale"):
                        notifications.append(_build_stale(m, entry))
                        state[key] = {"type": "stale", "time": _cooldown_now_iso()}

        if notifications:
            self._dispatch(notifications)

    # ── Dispatch ──────────────────────────────────────────────────

    def _dispatch(self, notifications):
        for note in notifications:
            name = note["plan_name"]
            plan = load_plan(name)
            if not plan:
                continue
            reminders = plan.get("reminders", {})
            now = _local_now()
            after_quiet = quiet_end(reminders, now)
            available = note.get("available", after_quiet.timestamp() if after_quiet else None)
            kind = note["type"]
            milestone_id = note.get("milestone_id", "")
            event_key = note.get("event_key") or f"{name}:{_today_str()}:{kind}:{milestone_id}"
            try:
                routes = destinations(STATE_FILE.parent, plan)
            except (OSError, ValueError, TypeError):
                logger.warning("Notification delivery configuration needs review")
                routes = [{"kind": "unconfigured"}]
            for destination in routes:
                enqueue_notification(
                    plan_name=name, ntype=kind, message=note["message"],
                    plan_title=note.get("plan_title", name),
                    milestone_title=note.get("milestone_title", ""), milestone_id=milestone_id,
                    destination=destination, event_key=event_key, available=available,
                    policy_deferred=available is not None,
                    details={key: value for key, value in note.items() if key not in
                             {"message", "plan_name", "milestone_id", "milestone_title",
                              "plan_title", "type", "available", "event_key"}},
                )

    def _daily_note(self, entry: dict, plan: dict, kind: str, date: str) -> list[dict]:
        reminders = plan.get("reminders", {})
        now = _local_now()
        if paused(reminders, now):
            return []
        name = entry["name"]
        state = get_day_state(name, date)
        if state.get(f"{kind}_reminded") or (kind == "review" and state.get("confirmed")):
            return []
        milestone = _get_active_milestone(plan)
        if kind == "checkin":
            record_checkin_reminded(name, date)
            return [_build_daily_checkin(entry, milestone, get_archived_for_date(name, date), date)]
        timeout = reminders.get("confirmation_timeout_minutes", 10)
        available = quiet_end(reminders, now)
        record_review_reminded(name, date, available=available, awaiting_delivery=True)
        return [_build_daily_review(entry, plan, milestone, timeout, date=date,
                                    available=available.timestamp() if available else None)]

    def _check_daily(self, entry: dict, plan: dict) -> list[dict]:
        reminders = plan.get("reminders", {})
        now = _local_now()
        notifications = []
        if paused(reminders, now):
            return notifications
        timeout_minutes = reminders.get("confirmation_timeout_minutes", 10)
        if reminders.get("daily_review_enabled", True):
            past = catch_up_past_timeouts(entry["name"], timeout_minutes, plan=plan)
            if past:
                notifications.append(_build_daily_timeout(
                    entry, [result["date"] for result in past], catch_up=True,
                ))
        for kind, default in (("checkin", "08:30"), ("review", "21:30")):
            if reminders.get(f"daily_{kind}_enabled", True):
                date = _slot_date(now, reminders.get(f"daily_{kind}_time", default))
                if date:
                    notifications.extend(self._daily_note(entry, plan, kind, date))
        date = _today_str()
        if reminders.get("daily_review_enabled", True) and check_review_timeout(
            entry["name"], timeout_minutes, target_date=date,
        ):
            if auto_mark_incomplete(entry["name"], date):
                notifications.append(_build_daily_timeout(entry, [date]))
        return notifications


# ── Helpers ───────────────────────────────────────────────────────

def _plan_index_entry(plan_name: str) -> dict | None:
    """Get the index entry for a plan."""
    index = load_index()
    for p in index.get("plans", []):
        if p["name"] == plan_name:
            return p
    return None


def _get_active_milestone(plan: dict) -> dict | None:
    milestones = [m for m in plan.get("milestones", [])
                  if isinstance(m, dict) and isinstance(m.get("id"), str) and isinstance(m.get("title"), str)]
    for status in ("in_progress", "pending"):
        active = next((m for m in milestones if m.get("status") == status), None)
        if active:
            return active
    return None


def _today_str() -> str:
    return _local_now().strftime("%Y-%m-%d")


def _slot_date(now: datetime, time_str: str) -> str | None:
    """Return the most recent slot's date while it is within the recovery window."""
    if not _validate_time_str(time_str):
        return None
    hour, minute = map(int, time_str.split(":"))
    occurrence = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if occurrence > now:
        occurrence -= timedelta(days=1)
    if now - occurrence < _RECOVERY_WINDOW:
        return occurrence.date().isoformat()
    return None


# ── Notification builders ─────────────────────────────────────────

def _build_daily_checkin(entry: dict, milestone: dict | None, archived: dict | None, date: str) -> dict:
    plan_title = entry.get("title", entry["name"])
    ms_title = milestone["title"] if milestone else ""
    ms_pct = milestone.get("completion_pct", 0) if milestone else 0

    parts = [
        f"[Plan Tracker] ☀ {plan_title} — {date}",
        f"当前: {ms_title} ({ms_pct}%)",
    ]
    if archived:
        line = f"昨日补确认({archived.get('from_date','')}): {archived.get('completion_status','')}"
        if archived.get("notes"):
            line += f" — {archived['notes']}"
        parts.append(line)

    msg = "\n".join(parts)

    return {
        "plan_name": entry["name"],
        "milestone_id": milestone["id"] if milestone else "",
        "milestone_title": ms_title,
        "message": msg,
        "type": "daily_checkin",
        "plan_title": plan_title,
        "event_key": f"{entry['name']}:{date}:daily_checkin",
    }


def _build_daily_review(entry: dict, plan: dict, milestone: dict | None,
                        timeout_minutes: int, *, date: str, available: float | None) -> dict:
    plan_title = entry.get("title", entry["name"])
    ms_title = f"「{milestone['title']}」" if milestone else ""
    ident = review_id(entry["name"], date)

    msg = (
        f"[Plan Tracker] 🌙 {plan_title} — {date} 进展如何？{ms_title}\n"
        f"回复: 已完成/部分完成/未完成 ({timeout_minutes}分钟内)\n"
        f"日期：{date} · 确认编号 {ident}"
    )

    return {
        "plan_name": entry["name"],
        "milestone_id": milestone["id"] if milestone else "",
        "milestone_title": milestone["title"] if milestone else "",
        "message": msg,
        "type": "daily_review",
        "plan_title": plan_title,
        "timeout_minutes": timeout_minutes, "available": available,
        "review_id": ident, "review_date": date,
        "event_key": f"{entry['name']}:{date}:daily_review",
    }


def _build_daily_timeout(entry: dict, dates: list[str], *, catch_up: bool = False) -> dict:
    plan_title = entry.get("title", entry["name"])
    label = "晚间确认超时（补检）" if catch_up else "晚间确认超时"
    detail = f"{label}，已自动标记为未完成。\n日期：{'、'.join(dates)}"
    if not catch_up:
        detail += "\n可使用 daily_confirm 补确认。"

    return {
        "plan_name": entry["name"],
        "milestone_id": "",
        "milestone_title": "",
        "message": f"[Plan Tracker] ⏰ {plan_title} — {detail}",
        "timeout_detail": detail,
        "event_key": f"{entry['name']}:timeout:{','.join(dates)}",
        "review_dates": dates,
        "catch_up": catch_up,
        "type": "daily_timeout",
        "plan_title": plan_title,
    }


def _build_overdue(m, entry, days):
    ago = abs(days)
    return {
        "plan_name": entry["name"],
        "milestone_id": m["id"],
        "milestone_title": m["title"],
        "message": (
            f"提醒：计划「{entry['title']}」中的里程碑「{m['title']}」已过期 {ago} 天"
            f"（目标日期：{m.get('target_date', '')}），当前进度 {m.get('completion_pct', 0)}%。"
        ),
        "type": "overdue",
        "plan_title": entry["title"],
        "target_date": m.get("target_date", ""),
        "progress_pct": m.get("completion_pct", 0),
        "days_overdue": ago,
    }


def _build_upcoming(m, entry, days):
    return {
        "plan_name": entry["name"],
        "milestone_id": m["id"],
        "milestone_title": m["title"],
        "message": (
            f"提醒：计划「{entry['title']}」中的里程碑「{m['title']}」将在 {days} 天后到期"
            f"（{m.get('target_date', '')}），当前进度 {m.get('completion_pct', 0)}%。"
        ),
        "type": "upcoming",
        "plan_title": entry["title"],
        "target_date": m.get("target_date", ""),
        "progress_pct": m.get("completion_pct", 0),
        "days_remaining": days,
    }


def _build_stale(m, entry):
    return {
        "plan_name": entry["name"],
        "milestone_id": m["id"],
        "milestone_title": m["title"],
        "message": (
            f"提醒：计划「{entry['title']}」中的里程碑「{m['title']}」已超过 7 天"
            f"没有更新进度（当前进度 {m.get('completion_pct', 0)}%）。"
        ),
        "type": "stale",
        "plan_title": entry["title"],
        "progress_pct": m.get("completion_pct", 0),
    }


def _build_weekly(entry, plan):
    from plan_tracker.plan_manager import weekly_activity
    activity = weekly_activity(plan)
    milestones = plan.get("milestones", [])
    completed = sum(1 for m in milestones if m["status"] == "completed")
    total = len(milestones)
    return {
        "plan_name": entry["name"],
        "milestone_id": "",
        "milestone_title": "",
        "message": (
            f"每周回顾：计划「{entry['title']}」加权进度 {activity['progress_pct']}%。\n"
            f"近 7 天：{activity['checkins']} 次打卡，投入 {activity['hours_spent']} / {activity['hours_target']} 小时。\n"
            f"里程碑：{completed}/{total} 已完成，目标日期 {entry.get('target_end_date', '')}。"
        ),
        "type": "weekly",
        "plan_title": entry["title"],
        "goal": plan.get("goal", ""),
        "progress_pct": activity["progress_pct"],
        "hours_spent": activity["hours_spent"], "hours_target": activity["hours_target"],
        "checkin_count": activity["checkins"],
        "completed": completed,
        "total": total,
        "target_end_date": entry.get("target_end_date", ""),
    }


# ── Utils ─────────────────────────────────────────────────────────

def _parse_date(date_str):
    """Parse a date string, treating date-only values as end-of-day."""
    try:
        return parse_due_date(date_str)
    except (ValueError, TypeError):
        return None


def _validate_time_str(time_str: str) -> bool:
    """Check that a time string is valid HH:MM."""
    try:
        h, m = map(int, time_str.split(":"))
        return 0 <= h <= 23 and 0 <= m <= 59
    except (ValueError, IndexError):
        return False


def _is_stale(m):
    from plan_tracker.milestone_manager import _is_checkin_stale
    return _is_checkin_stale(m, now=_local_now().astimezone(timezone.utc))


def _is_today(day_name):
    days_map = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6,
    }
    expected = days_map.get(day_name.lower())
    if expected is None:
        return False
    return _local_now().weekday() == expected


def _should_notify(state, key, ntype):
    if key not in state:
        return True
    last = state[key]
    if last.get("type") != ntype:
        return True
    try:
        # Cooldown timestamps are stored in local time
        last_dt = datetime.fromisoformat(last["time"])
        hours = (_local_now() - last_dt).total_seconds() / 3600
        return hours >= NOTIFICATION_COOLDOWN_HOURS
    except (ValueError, KeyError, TypeError):
        return True


def _cooldown_key(plan_name: str, milestone_id: str, ntype: str) -> str:
    """Build a cooldown key that includes the notification type.

    This prevents type-override races where an overdue notification
    overwrites the cooldown for an upcoming check on the same milestone.
    """
    if milestone_id:
        return f"{plan_name}:{milestone_id}:{ntype}"
    return f"{plan_name}:{ntype}"


def remove_plan_state(plan_name: str) -> int:
    """Remove all cooldown state entries for a plan (called on plan delete)."""
    with _locked_state() as state:
        prefix = f"{plan_name}:"
        keys_to_remove = [k for k in state if k.startswith(prefix)]
        for key in keys_to_remove:
            del state[key]
        return len(keys_to_remove)
