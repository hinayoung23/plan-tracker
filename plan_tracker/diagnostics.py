"""Read-only health snapshots with no routing targets or message content."""

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from plan_tracker import __version__
from plan_tracker.runtime_state import DATABASE_NAME


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _as_utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def _health(root: Path, name: str, now: float) -> dict:
    info = _read(root / name)
    recorded = info.get("heartbeat")
    result = {
        key: info[key] for key in ("version", "pid", "plugin_version", "plugin_path", "next_kind",
                                   "reused_gateway_connection", "last_delivery") if key in info
    }
    result["healthy"] = isinstance(recorded, (int, float)) and now - recorded < 120
    result["last_heartbeat"] = _as_utc(recorded) if isinstance(recorded, (int, float)) else None
    if "next_at" in info:
        result["next_at"] = _as_utc(info["next_at"])
    return result


def _queue_health(root: Path) -> dict:
    path = root / DATABASE_NAME
    if not path.is_file():
        pending = [row for row in _read(root / "notification_queue.json").get("queue", [])
                   if isinstance(row, dict) and not row.get("delivered")]
        return {"legacy_pending": len(pending)}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        states = dict(db.execute("SELECT state,COUNT(*) FROM delivery GROUP BY state"))
        oldest, next_at = db.execute(
            """SELECT MIN(created),MIN(CASE WHEN state='sending' THEN lease_until ELSE available END)
               FROM delivery WHERE state IN ('pending','sending')""",
        ).fetchone()
        failures = [
            {"id": note_id, "reason": reason, "state": state} for note_id, reason, state in db.execute(
                """SELECT id,error,state FROM delivery WHERE error <> 'policy_deferred' AND state IN ('pending','failed')
                   ORDER BY COALESCE(settled,available) DESC LIMIT 10""",
            )
        ]
        return {"counts": states, "oldest_pending": _as_utc(oldest), "next_attempt": _as_utc(next_at),
                "recent_failures": failures}


def _configured_plugin() -> tuple[str | None, str | None]:
    state = Path(os.environ.get("OPENCLAW_STATE_DIR") or Path.home() / ".openclaw").expanduser()
    path = Path(os.environ.get("OPENCLAW_CONFIG_PATH") or state / "openclaw.json").expanduser()
    plugins = _read(path).get("plugins") or {}
    install = (plugins.get("installs") or {}).get("plan-tracker") or {}
    paths = (plugins.get("load") or {}).get("paths") or []
    for candidate in [*paths, install.get("installPath")]:
        if not isinstance(candidate, str) or not candidate:
            continue
        source = Path(candidate).expanduser()
        directory = source.parent if source.is_file() else source
        manifest = _read(directory / "openclaw.plugin.json")
        if source.is_file() and manifest.get("id") != "plan-tracker":
            manifest = _read(directory.parent / "openclaw.plugin.json")
        if manifest.get("id") == "plan-tracker":
            return manifest.get("version"), str(source.absolute())
    return None, None


def snapshot(root: Path) -> dict:
    now = time.time()
    root = root.resolve()
    try:
        queue = _queue_health(root)
    except sqlite3.Error:
        queue = {"status": "unavailable"}
    version, path = _configured_plugin()
    return {"python_version": __version__, "configured_plugin_version": version,
            "configured_plugin_path": path,
            "scheduler": _health(root, "runtime-health.json", now),
            "delivery": _health(root, "delivery-health.json", now), "queue": queue}
