"""Plan Tracker MCP Server.

Provides tools for managing long-term plans with milestones,
check-ins, progress analysis, and scheduled reminders.

On startup, ensures the plan-tracker daemon is running and monitors
its health.  On macOS the daemon is owned by launchd so it does not
inherit an MCP host's network sandbox.
"""

import fcntl
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from plan_tracker.plan_manager import (
    create_plan,
    get_plan,
    list_plans,
    update_plan,
    delete_plan,
    get_plan_analysis,
)
from plan_tracker.milestone_manager import (
    add_milestone,
    update_milestone,
    add_checkin,
    list_checkins,
    revise_checkin,
    get_current_milestone,
    get_upcoming_milestones,
)
from plan_tracker.notification_queue import fetch_page, mark_delivered
from plan_tracker.storage import DATA_DIR
from plan_tracker.reminder import check_now as reminder_check_now_impl
from plan_tracker.daily_tracker import (
    get_today_state,
    record_confirmation,
    check_review_timeout,
    review_id,
    pending_review_deadlines,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("plan_tracker.server")

mcp = FastMCP("plan-tracker")


def _signal_reschedule() -> None:
    """Touch the reschedule marker so the daemon picks up config changes."""
    try:
        from plan_tracker.reminder import RESCHEDULE_MARKER
        RESCHEDULE_MARKER.parent.mkdir(parents=True, exist_ok=True)
        RESCHEDULE_MARKER.touch()
    except Exception:
        pass


def _json_response(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


# ── Plan tools ──

@mcp.tool()
async def plan_create(
    name: str,
    title: str,
    goal: str,
    target_end_date: str,
    category: str = "custom",
    description: str = "",
    weekly_hours_target: int = 5,
    tags: list[str] | None = None,
    milestones: list[dict] | None = None,
) -> str:
    """Create a new plan. name must be kebab-case. category: learning/project/fitness/reading/custom."""
    try:
        plan = create_plan(
            name=name, title=title, goal=goal,
            target_end_date=target_end_date, category=category,
            description=description, weekly_hours_target=weekly_hours_target,
            tags=tags, milestones=milestones,
        )
        return _json_response({"success": True, "plan": plan})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})


@mcp.tool()
async def plan_get(plan_name: str, include_history: bool = True) -> str:
    """Get a plan by name."""
    try:
        plan = get_plan(plan_name)
    except ValueError as exc:
        return _json_response({"success": False, "error": str(exc)})
    if plan is None:
        return _json_response({"success": False, "error": f"Plan '{plan_name}' not found"})
    if not include_history:
        for milestone in plan.get("milestones", []):
            milestone.pop("checkins", None)
    return _json_response({"success": True, "plan": plan})


@mcp.tool()
async def plan_list() -> str:
    """List all plans."""
    plans = list_plans()
    return _json_response({"success": True, "plans": plans})


@mcp.tool()
async def plan_update(plan_name: str, updates: dict) -> str:
    """Update plan fields. updatable: title, goal, description, category, tags, target_end_date, weekly_hours_target."""
    try:
        plan = update_plan(plan_name, updates)
        return _json_response({"success": True, "plan": plan})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})


@mcp.tool()
async def plan_delete(plan_name: str) -> str:
    """Delete a plan."""
    try:
        ok = delete_plan(plan_name)
        return _json_response({"success": True, "deleted": ok})
    except (ValueError, RuntimeError) as exc:
        return _json_response({"success": False, "error": str(exc)})


@mcp.tool()
async def plan_analysis(plan_name: str) -> str:
    """Get plan statistics: pace, deviation, progress, morale trends."""
    try:
        analysis = get_plan_analysis(plan_name)
        return _json_response({"success": True, "analysis": analysis})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})


# ── Milestone tools ──

@mcp.tool()
async def milestone_add(plan_name: str, milestone: dict,
                        after_milestone_id: str = "") -> str:
    """Add a milestone to a plan. milestone keys: title, target_date, effort_hours_estimate (required); description, status (optional). Use after_milestone_id to insert after a specific milestone instead of appending to the end."""
    try:
        # Support passing after_milestone_id either as explicit param or inside milestone dict
        position = after_milestone_id or milestone.pop("after_milestone_id", "") or None
        result = add_milestone(plan_name, milestone,
                               after_milestone_id=position)
        return _json_response({"success": True, "milestone": result})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})


@mcp.tool()
async def milestone_update(plan_name: str, milestone_id: str, updates: dict) -> str:
    """Update milestone fields. updatable: title, description, status, target_date, effort_hours_estimate, notes."""
    try:
        result = update_milestone(plan_name, milestone_id, updates)
        return _json_response({"success": True, "milestone": result})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})


@mcp.tool()
async def milestone_current(plan_name: str) -> str:
    """Get the current active milestone (first in_progress or first pending)."""
    result = get_current_milestone(plan_name)
    if result is None:
        return _json_response({"success": False, "error": f"Plan '{plan_name}' not found or has no milestones"})
    return _json_response({"success": True, "milestone": result})


@mcp.tool()
async def milestone_upcoming(plan_name: str, days_ahead: int = 7) -> str:
    """Get milestones due within days_ahead, including overdue ones."""
    try:
        result = get_upcoming_milestones(plan_name, days_ahead)
        return _json_response({"success": True, "upcoming": result})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})


# ── Check-in tools ──

@mcp.tool()
async def checkin_add(
    plan_name: str, milestone_id: str, progress_pct: int, hours_spent: int = 0,
    notes: str = "", blockers: str = "", morale: str = "neutral",
    request_id: str | None = None,
) -> str:
    """Record progress. Use the same request_id when retrying a submission."""
    try:
        result = add_checkin(plan_name, milestone_id, progress_pct, hours_spent, notes,
                             blockers, morale, request_id=request_id, compact=True)
        return _json_response({"success": True, "milestone": result})
    except ValueError as exc:
        return _json_response({"success": False, "error": str(exc)})


@mcp.tool()
async def checkin_history(plan_name: str, milestone_id: str, offset: int = 0,
                          limit: int = 25, include_undone: bool = False) -> str:
    """Read a page of check-ins with stable record IDs."""
    try:
        result = list_checkins(plan_name, milestone_id, offset=offset, limit=limit,
                               include_undone=include_undone)
        return _json_response({"success": True, **result})
    except ValueError as exc:
        return _json_response({"success": False, "error": str(exc)})


@mcp.tool()
async def checkin_update(plan_name: str, milestone_id: str, checkin_id: str, updates: dict) -> str:
    """Correct selected fields of an existing check-in and recalculate progress."""
    try:
        result = revise_checkin(plan_name, milestone_id, checkin_id, updates)
        return _json_response({"success": True, "milestone": result})
    except ValueError as exc:
        return _json_response({"success": False, "error": str(exc)})


@mcp.tool()
async def checkin_undo(plan_name: str, milestone_id: str, checkin_id: str) -> str:
    """Undo one explicitly selected check-in and recalculate progress."""
    try:
        result = revise_checkin(plan_name, milestone_id, checkin_id, undo=True)
        return _json_response({"success": True, "milestone": result})
    except ValueError as exc:
        return _json_response({"success": False, "error": str(exc)})


# ── Reminder tools ──

@mcp.tool()
async def reminder_configure(plan_name: str, config: dict) -> str:
    """Set reminder times, pauses, quiet hours and check-in confirmation policy."""
    from plan_tracker.reminder_policy import configure
    if "notification_channels" in config or "mirror_to_mcp" in config:
        return _json_response({"success": False, "error": "manage notification routes in the local CLI"})
    try:
        reminders = configure(plan_name, config)
    except ValueError as exc:
        return _json_response({"success": False, "error": str(exc)})
    _signal_reschedule()
    return _json_response({"success": True, "reminders": reminders})


@mcp.tool()
async def reminder_toggle(plan_name: str, enabled: bool) -> str:
    """Enable or disable reminders for a plan."""
    from plan_tracker.reminder_policy import configure
    try:
        configure(plan_name, {"enabled": enabled})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})
    _signal_reschedule()
    return _json_response({"success": True, "enabled": enabled})


# ── Daily confirmation tools ──

@mcp.tool()
async def daily_confirm(plan_name: str, status: str, notes: str = "",
                        target_date: str | None = None, reminder_id: str | None = None) -> str:
    """Confirm a review by date or reminder ID. Status is completed, partial, or incomplete."""
    try:
        result = record_confirmation(plan_name, completion_status=status, notes=notes,
                                     target_date=target_date, reminder_id=reminder_id)
        if result.get("is_archived"):
            return _json_response({
                "success": True,
                "message": (
                    f"确认已超时，完成情况已归档到 {result['archive_target_date']}。"
                    f"明天早上的提醒中将包含此信息。"
                ),
                "result": result,
            })
        return _json_response({"success": True, "result": result})
    except ValueError as e:
        return _json_response({"success": False, "error": str(e)})


@mcp.tool()
async def daily_status(plan_name: str) -> str:
    """Get today's reminder and confirmation status for a plan."""
    from plan_tracker.storage import load_plan

    plan = load_plan(plan_name)
    if plan is None:
        return _json_response({"success": False, "error": f"Plan '{plan_name}' not found"})

    today_state = get_today_state(plan_name)
    reminders = plan.get("reminders", {})
    timeout_minutes = reminders.get("confirmation_timeout_minutes", 10)
    is_timed_out = check_review_timeout(plan_name, timeout_minutes)

    return _json_response({
        "success": True,
        "daily_status": {
            "plan_name": plan_name,
            "date": today_state.get("date", ""),
            "morning_reminder": {
                "sent": today_state.get("checkin_reminded", False),
                "sent_at": today_state.get("checkin_reminded_at"),
                "configured_time": reminders.get("daily_checkin_time", "08:30"),
                "enabled": reminders.get("daily_checkin_enabled", True),
            },
            "open_reviews": [{"date": day, "review_id": review_id(plan_name, day),
                              "deadline": deadline.isoformat()} for day, deadline in
                             pending_review_deadlines(plan_name, timeout_minutes).items()],
            "evening_review": {
                "queued": today_state.get("review_pending_delivery", False),
                "sent": today_state.get("review_reminded", False) and not today_state.get("review_pending_delivery"),
                "sent_at": None if today_state.get("review_pending_delivery") else today_state.get("review_reminded_at"),
                "configured_time": reminders.get("daily_review_time", "21:30"),
                "enabled": reminders.get("daily_review_enabled", True),
                "timeout_minutes": timeout_minutes,
                "is_timed_out": is_timed_out,
            },
            "confirmation": {
                "confirmed": today_state.get("confirmed", False),
                "confirmed_at": today_state.get("confirmed_at"),
                "completion_status": today_state.get("completion_status"),
                "completion_notes": today_state.get("completion_notes"),
                "auto_marked": today_state.get("auto_marked", False),
            },
        },
    })


@mcp.tool()
async def email_configure(plan_name: str, config: dict) -> str:
    """Return the local-only configuration entry point for email delivery."""
    return _json_response({"success": False, "error": "use local notification email-setup"})


@mcp.tool()
async def webhook_configure(plan_name: str, config: dict) -> str:
    """Return the local-only configuration entry point for chat delivery."""
    return _json_response({"success": False, "error": "use local notification route-set and route-assign"})


@mcp.tool()
async def reminder_check_now() -> str:
    """Manually trigger an immediate check for upcoming/overdue milestones."""
    reminder_check_now_impl()
    return _json_response({"success": True, "message": "Check completed."})


# ── Notification queue tools ──

@mcp.tool()
async def notification_claim() -> str:
    """Claim one queued MCP-only notification for exclusive handling."""
    from plan_tracker.notification_queue import claim
    note = claim(["mcp"], lease_seconds=120)
    return _json_response({"success": True, "notification": note})


@mcp.tool()
async def notification_settle(notification_id: str, lease: str, retry: bool = False) -> str:
    """Acknowledge one claimed MCP notification or release it for a retry."""
    from plan_tracker.notification_queue import settle_mcp
    accepted = settle_mcp(notification_id, lease, retry=retry)
    return _json_response({"success": accepted})


@mcp.tool()
async def notification_fetch(limit: int = 100, cursor: str | None = None) -> str:
    """Fetch one page of pending MCP notifications, optionally continuing from a cursor."""
    try:
        pending, next_cursor = fetch_page(limit, cursor)
    except ValueError as exc:
        return _json_response({"success": False, "error": str(exc)})
    return _json_response({
        "success": True,
        "count": len(pending),
        "notifications": pending,
        "next_cursor": next_cursor,
    })


@mcp.tool()
async def notification_ack(notification_ids: list[str]) -> str:
    """Mark notifications as delivered after they have been sent to the user."""
    count = mark_delivered(notification_ids)
    if count < len(notification_ids):
        return _json_response({
            "success": False,
            "error": f"Only {count}/{len(notification_ids)} acknowledged",
            "acknowledged": count,
            "requested": len(notification_ids),
        })
    return _json_response({
        "success": True,
        "acknowledged": count,
    })


# ── Daemon lifecycle management ──

# How often the watchdog checks whether the daemon is still alive
_DAEMON_WATCHDOG_INTERVAL = 300  # 5 minutes
# Max wait time for daemon PID file to appear after launching
_DAEMON_START_TIMEOUT = 10
# Lock file to prevent concurrent daemon starts
_DAEMON_LOCK_FILE = DATA_DIR / "daemon.lock"
_DAEMON_LAUNCHD_LABEL = "com.plan-tracker.daemon"
_DAEMON_LAUNCHD_PLIST = (
    Path.home() / "Library" / "LaunchAgents" / f"{_DAEMON_LAUNCHD_LABEL}.plist"
)


def _supports_launchd() -> bool:
    return sys.platform == "darwin"


def _start_daemon_via_launchd() -> bool:
    """Start the installed daemon service without inheriting the MCP sandbox."""
    if not _DAEMON_LAUNCHD_PLIST.is_file():
        logger.error(
            "Daemon LaunchAgent is not installed; run `python -m plan_tracker.cli setup`"
        )
        return False

    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{_DAEMON_LAUNCHD_LABEL}"
    try:
        probe = subprocess.run(
            ["launchctl", "print", target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        if probe.returncode == 0:
            action = ["launchctl", "kickstart", target]
        else:
            action = ["launchctl", "bootstrap", domain, str(_DAEMON_LAUNCHD_PLIST)]
        result = subprocess.run(
            action,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        if result.returncode != 0:
            logger.error("Failed to start daemon through launchd (exit %d)", result.returncode)
            return False
    except (OSError, subprocess.TimeoutExpired):
        logger.exception("Failed to invoke launchd for the reminder daemon")
        return False

    from plan_tracker.daemon import is_running, read_pid
    deadline = time.monotonic() + _DAEMON_START_TIMEOUT
    while time.monotonic() < deadline:
        if is_running():
            logger.info("Daemon started through launchd (PID: %d)", read_pid())
            return True
        time.sleep(0.5)
    logger.error("launchd accepted the daemon service, but no daemon acquired the PID lock")
    return False


def _ensure_daemon() -> bool:
    """Start the plan-tracker daemon if it is not already running.

    Uses a file lock to prevent concurrent attempts from spawning
    multiple daemon instances.  Returns True if the daemon was
    already running or was started successfully; False if the
    daemon could not be started.
    """
    from plan_tracker.daemon import is_running, read_pid

    if is_running():
        logger.debug("Daemon already running (PID: %d)", read_pid())
        return True

    # Acquire an exclusive lock so only one caller tries to start
    _DAEMON_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(_DAEMON_LOCK_FILE.parent, 0o700)
    lock_fd = None
    try:
        lock_fd = os.open(_DAEMON_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        os.fchmod(lock_fd, 0o600)
    except OSError:
        logger.exception("Cannot open daemon startup lock")
        if lock_fd is not None:
            os.close(lock_fd)
        return False

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        lock_fd = None
        # Another caller is already starting the daemon — wait for it
        logger.debug("Another process is starting the daemon, waiting...")
        deadline = time.monotonic() + _DAEMON_START_TIMEOUT + 5
        while time.monotonic() < deadline:
            if is_running():
                logger.info("Daemon started by another process (PID: %d)", read_pid())
                return True
            time.sleep(0.5)
        logger.warning("Timed out waiting for another process to start daemon")
        return False
    except OSError:
        logger.exception("Cannot lock daemon startup lock")
        os.close(lock_fd)
        return False

    try:
        # Double-check after acquiring lock
        if is_running():
            logger.debug("Daemon already running (PID: %d) — started after lock wait", read_pid())
            return True

        if _supports_launchd():
            return _start_daemon_via_launchd()

        logger.info("Daemon not running — starting...")
        pkg_path = str(Path(__file__).resolve().parent.parent)
        env = {
            **os.environ,
            "PYTHONPATH": pkg_path,
            "PLAN_TRACKER_DATA_DIR": str(DATA_DIR),
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "plan_tracker.daemon", "--daemon"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        proc.wait(timeout=5)

        # The daemon double-forks, so the direct child exits quickly.
        # Give the grandchild a moment to write its PID file.
        deadline = time.monotonic() + _DAEMON_START_TIMEOUT
        while time.monotonic() < deadline:
            if is_running():
                logger.info("Daemon started (PID: %d)", read_pid())
                return True
            time.sleep(0.5)

        logger.warning("Daemon did not appear after %ds — check daemon.log",
                       _DAEMON_START_TIMEOUT)
        return False
    except Exception:
        logger.exception("Failed to start daemon")
        return False
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except OSError:
                pass


def _daemon_watchdog() -> None:
    """Background thread: periodically check daemon health and restart if needed."""
    from plan_tracker.daemon import is_running

    while True:
        time.sleep(_DAEMON_WATCHDOG_INTERVAL)
        try:
            if not is_running():
                logger.warning("Watchdog: daemon has stopped — restarting...")
                _ensure_daemon()
        except Exception:
            logger.exception("Watchdog check failed")


def main():
    # Ensure the reminder daemon is running (auto-start if needed)
    _ensure_daemon()

    # Background thread that revives the daemon if it dies
    watchdog = threading.Thread(
        target=_daemon_watchdog,
        daemon=True,
        name="plan-tracker-watchdog",
    )
    watchdog.start()

    mcp.run()


if __name__ == "__main__":
    main()
