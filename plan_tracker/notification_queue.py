"""Durable notification outbox with route-scoped claims and acknowledgments."""

import base64
import json
import math
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from plan_tracker.reminder_policy import delivery_hold_until
from plan_tracker.routes import MCP_ROUTE, route_key
from plan_tracker.runtime_state import encode, read_legacy, transaction
from plan_tracker.storage import DATA_DIR

QUEUE_FILE = DATA_DIR / "notification_queue.json"
_RETRY_SECONDS = (30, 60, 120, 240, 480, 600, 3600)
_MAX_ATTEMPTS = 12
_PAGE_LIMIT = 100


@contextmanager
def _queue(*, write=True):
    with transaction(QUEUE_FILE.parent, write=write) as db:
        if not db.execute("SELECT 1 FROM documents WHERE name='imported_outbox'").fetchone():
            if write:
                _import_legacy(db)
            else:
                db = None
        if db is not None:
            yield db
            return
    with _queue():
        pass
    with _queue(write=False) as db:
        yield db


def _import_legacy(db):
    for note in read_legacy(QUEUE_FILE, {"queue": []})["queue"]:
        try:
            created = datetime.fromisoformat(note["created_at"]).timestamp()
        except (KeyError, ValueError, TypeError):
            created = time.time()
        settled = created if note.get("delivered") else None
        db.execute(
            """INSERT INTO delivery
                (id,plan_name,event_key,route,body,created,state,available,settled)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (note["id"], note["plan_name"], "legacy:" + note["id"], MCP_ROUTE,
             encode(note), created, "delivered" if settled is not None else "pending", created, settled),
        )
    db.execute("INSERT INTO documents VALUES ('imported_outbox','true')")


def enqueue(plan_name: str, ntype: str, message: str,
            plan_title: str = "", milestone_title: str = "",
            milestone_id: str = "", channel: str = "mcp", *,
            destination: dict | None = None, event_key: str | None = None,
            available: float | None = None, details: dict | None = None,
            policy_deferred: bool = False) -> str:
    """Persist a notification exactly once for a given business event and route."""
    destination = destination or {"kind": "mcp"}
    route = route_key(destination)
    event_key = event_key or uuid.uuid4().hex
    now = time.time()
    note_id = uuid.uuid4().hex[:24]
    body = {
        "id": note_id, "created_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "plan_name": plan_name, "type": ntype, "message": message, "plan_title": plan_title,
        "milestone_title": milestone_title, "milestone_id": milestone_id, "channel": channel,
        "destination": destination,
    }
    if details:
        body["details"] = details
    state = "failed" if destination["kind"] == "unconfigured" else "pending"
    error = "policy_deferred" if policy_deferred else None
    if state == "failed":
        error = "route_unconfigured"
    with _queue() as db:
        inserted = db.execute(
            """INSERT INTO delivery
                (id,plan_name,event_key,route,body,created,available,state,error,settled)
               VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_key,route) DO NOTHING""",
            (note_id, plan_name, event_key, route, encode(body), now,
             now if available is None else available, state, error,
             now if state == "failed" else None),
        ).rowcount
        if not inserted:
            return db.execute("SELECT id FROM delivery WHERE event_key=? AND route=?", (event_key, route)).fetchone()[0]
    return note_id


def _note(row) -> dict:
    return {**json.loads(row["body"]), "delivered": row["state"] == "delivered",
            "delivered_at": datetime.fromtimestamp(row["settled"], timezone.utc).isoformat()
            if row["state"] == "delivered" else None}


def fetch_all() -> list[dict]:
    """Read due MCP notifications for local compatibility callers."""
    now = time.time()
    with _queue(write=False) as db:
        rows = db.execute(
            """SELECT * FROM delivery WHERE route=? AND state='pending' AND available<=?
               ORDER BY created,id""", (MCP_ROUTE, now),
        ).fetchall()
    return [_note(row) for row in _mcp_policy(rows, now)]


def _mcp_policy(rows, now):
    from plan_tracker.storage import load_plan

    allowed = {}
    local_now = datetime.fromtimestamp(now)
    for row in rows:
        if row["route"] != MCP_ROUTE:
            yield row
            continue
        name = row["plan_name"]
        if name not in allowed:
            try:
                plan = load_plan(name)
            except ValueError:
                plan = None
            allowed[name] = not plan or delivery_hold_until(plan.get("reminders", {}), local_now) is None
        if allowed[name]:
            yield row


def fetch_page(limit: int = _PAGE_LIMIT, cursor: str | None = None) -> tuple[list[dict], str | None]:
    """Read a page with a stable cursor that survives acknowledgement of earlier items."""
    if type(limit) is not int or not 1 <= limit <= _PAGE_LIMIT:
        raise ValueError(f"limit must be between 1 and {_PAGE_LIMIT}")
    now = time.time()
    args = (MCP_ROUTE, now)
    query = "SELECT * FROM delivery INDEXED BY delivery_page WHERE route=? AND state='pending' AND available<=?"
    if cursor is not None:
        try:
            if not isinstance(cursor, str) or len(cursor) > 300:
                raise ValueError
            created, note_id = json.loads(base64.urlsafe_b64decode(cursor))
            if (type(created) not in (int, float) or not math.isfinite(created)
                    or not isinstance(note_id, str) or not note_id.isascii() or len(note_id) > 128):
                raise ValueError
        except (ValueError, TypeError, UnicodeError, OverflowError):
            raise ValueError("invalid notification cursor") from None
        query += " AND (created,id)>(?,?)"
        args += (float(created), note_id)
    selected = []
    next_cursor = None
    with _queue(write=False) as db:
        for row in _mcp_policy(db.execute(query + " ORDER BY created,id", args), now):
            if len(selected) == limit:
                previous = selected[-1]
                token = encode([previous["created"], previous["id"]]).encode()
                next_cursor = base64.urlsafe_b64encode(token).decode("ascii")
                break
            selected.append(row)
    return [_note(row) for row in selected], next_cursor


def mark_delivered(ids: list[str]) -> int:
    with _queue() as db:
        now = time.time()
        count = 0
        for note_id in set(ids):
            changed = db.execute(
                """UPDATE delivery SET state='delivered',settled=?,error=NULL,retry_at=NULL
                   WHERE id=? AND route=? AND state='pending' AND available<=?""",
                (now, note_id, MCP_ROUTE, now),
            ).rowcount
            if changed:
                _record_receipt(db, note_id, now)
                count += 1
        return count


def claim(routes: list[str], *, now: float | None = None, lease_seconds: int = 125) -> dict | None:
    if not routes:
        return None
    now = time.time() if now is None else now
    placeholders = ",".join("?" for _ in routes)
    with _queue() as db:
        sql = f"""SELECT * FROM delivery WHERE route IN ({placeholders}) AND
                  ((state='pending' AND available<=?) OR (state='sending' AND lease_until<=?))
                  ORDER BY available,created,id"""
        rows = db.execute(sql if MCP_ROUTE in routes else sql + " LIMIT 1", (*routes, now, now))
        row = next(_mcp_policy(rows, now), None)
        if row is None:
            return None
        lease = uuid.uuid4().hex
        db.execute(
            "UPDATE delivery SET state='sending',lease=?,lease_until=? WHERE id=?",
            (lease, now + lease_seconds, row["id"]),
        )
        return {**_note(row), "lease": lease, "route": row["route"], "attempts": row["attempts"],
                "enqueued_at": row["created"]}


def settle(note: dict, *, error: str | None = None, permanent: bool = False,
           now: float | None = None) -> bool:
    now = time.time() if now is None else now
    attempts = note["attempts"] + 1
    if error is None:
        state, available, settled = "delivered", now, now
    elif permanent or attempts >= _MAX_ATTEMPTS:
        state, available, settled = "failed", now, now
    else:
        state, available, settled = "pending", now + _RETRY_SECONDS[min(attempts - 1, len(_RETRY_SECONDS) - 1)], None
    with _queue() as db:
        changed = db.execute(
            """UPDATE delivery SET state=?,available=?,settled=?,attempts=?,error=?,retry_at=?,
                 lease=NULL,lease_until=NULL
               WHERE id=? AND route=? AND lease=? AND state='sending'""",
            (state, available, settled, attempts, error, available if state == "pending" else None,
             note["id"], note["route"], note["lease"]),
        ).rowcount == 1
        if changed and error is None:
            _record_receipt(db, note["id"], now)
        return changed


def _record_receipt(db, note_id: str, now: float) -> None:
    row = db.execute("SELECT event_key,body FROM delivery WHERE id=?", (note_id,)).fetchone()
    if not row["event_key"].endswith(":daily_review"):
        return
    note = json.loads(row["body"])
    date = note.get("details", {}).get("review_date")
    if note.get("type") == "daily_review" and date:
        from plan_tracker.daily_tracker import record_review_delivery
        record_review_delivery(note["plan_name"], date, datetime.fromtimestamp(now, timezone.utc))


def lease_is_current(note: dict) -> bool:
    with _queue(write=False) as db:
        return db.execute(
            """SELECT 1 FROM delivery WHERE id=? AND route=? AND state='sending' AND lease=? AND lease_until>?""",
            (note["id"], note["route"], note["lease"], time.time()),
        ).fetchone() is not None


def next_attempt(routes: list[str]) -> float | None:
    if not routes:
        return None
    placeholders = ",".join("?" for _ in routes)
    with _queue(write=False) as db:
        return db.execute(
            f"""SELECT MIN(CASE WHEN state='sending' THEN lease_until ELSE available END)
                FROM delivery WHERE route IN ({placeholders}) AND state IN ('pending','sending')""",
            tuple(routes),
        ).fetchone()[0]


def wake_route_due() -> bool:
    """Whether a background worker has work that can be claimed now."""
    with _queue(write=False) as db:
        now = time.time()
        return db.execute(
            """SELECT 1 FROM delivery WHERE (route LIKE 'chat:%' OR route LIKE 'email:%')
               AND ((state='pending' AND available<=?) OR (state='sending' AND lease_until<=?))
               LIMIT 1""", (now, now),
        ).fetchone() is not None


def get_pending_text() -> str:
    return "\n\n".join(
        f"--- [{n['type']}] {n['plan_title']} ---\n{n['message']}\n(id: {n['id']})" for n in fetch_all()
    )


def clear_all() -> int:
    """Expire old successful delivery receipts. Keep pending and failed work."""
    with _queue() as db:
        return db.execute(
            "DELETE FROM delivery WHERE state IN ('delivered','superseded') AND settled<?", (time.time() - 30 * 86400,),
        ).rowcount


def remove_for_plan(plan_name: str) -> int:
    with _queue() as db:
        return db.execute("DELETE FROM delivery WHERE plan_name=?", (plan_name,)).rowcount


def redrive(note_id: str, destination: dict | None = None) -> str | None:
    """Explicitly retry a failed delivery or move it to an approved route."""
    with _queue() as db:
        row = db.execute("SELECT * FROM delivery WHERE id=? AND state='failed'", (note_id,)).fetchone()
        if row is None:
            return None
        if destination is None and row["route"].startswith("unconfigured:"):
            raise ValueError("select an approved route for this notification")
        now = time.time()
        if destination is None:
            db.execute(
                """UPDATE delivery SET state='pending',available=?,attempts=0,error=NULL,settled=NULL,retry_at=NULL
                   WHERE id=?""", (now, note_id),
            )
            recheck_policy(row["plan_name"])
            return note_id
        if destination["kind"] not in {"chat", "mcp"}:
            raise ValueError("select an approved chat route or MCP")
        route = route_key(destination)
        replacement = db.execute(
            "SELECT id,state,error FROM delivery WHERE event_key=? AND route=?", (row["event_key"], route),
        ).fetchone()
        if replacement and replacement["state"] != "failed" and replacement["error"] != "rerouted":
            raise ValueError("this event already has a notification on that route")
        note = json.loads(row["body"])
        new_id = replacement["id"] if replacement else enqueue(
            row["plan_name"], note["type"], note["message"], note["plan_title"],
            note["milestone_title"], note["milestone_id"], destination=destination,
            event_key=row["event_key"], details=note.get("details"), available=now,
        )
        # The override comes only from this local administrative operation.
        body = json.loads(db.execute("SELECT body FROM delivery WHERE id=?", (new_id,)).fetchone()[0])
        if destination["kind"] == "chat":
            body["operator_reroute"] = True
        db.execute(
            """UPDATE delivery SET body=?,state='pending',available=?,attempts=0,
                 error=NULL,settled=NULL,lease=NULL,lease_until=NULL,retry_at=NULL WHERE id=?""",
            (encode(body), now, new_id),
        )
        if new_id != note_id:
            db.execute(
                "UPDATE delivery SET state='superseded',settled=?,error='rerouted' WHERE id=?",
                (now, note_id),
            )
        recheck_policy(row["plan_name"])
        return new_id


def active_delivery_routes() -> set[str]:
    with _queue(write=False) as db:
        return {row[0] for row in db.execute(
            """SELECT DISTINCT route FROM delivery WHERE state IN ('pending','sending')
               AND (route LIKE 'chat:%' OR route LIKE 'email:%')""",
        )}


def defer_for_policy(note: dict) -> bool:
    """Defer a leased delivery if the latest policy still requires it."""
    from plan_tracker.storage import load_plan

    with _queue() as db:
        plan = load_plan(note["plan_name"])
        if plan is None:
            settle(note, error="plan_removed", permanent=True)
            return True
        hold = delivery_hold_until(plan.get("reminders", {}), datetime.fromtimestamp(time.time()))
        if hold is None:
            return False
        changed = db.execute(
            """UPDATE delivery SET state='pending',available=MAX(?,COALESCE(retry_at,0)),lease=NULL,lease_until=NULL,
                 error='policy_deferred'
               WHERE id=? AND route=? AND state='sending' AND lease=?""",
            (hold.timestamp(), note["id"], note["route"], note["lease"]),
        ).rowcount
        if changed:
            event_key = db.execute("SELECT event_key FROM delivery WHERE id=?", (note["id"],)).fetchone()[0]
            _refresh_review_window(db, note["plan_name"], event_key, note)
        return True


def recheck_policy(plan_name: str) -> None:
    """Recalculate policy holds and their associated review windows together."""
    from plan_tracker.storage import load_plan

    with _queue() as db:
        plan = load_plan(plan_name)
        if plan is None:
            return
        now = time.time()
        hold = delivery_hold_until(plan.get("reminders", {}), datetime.fromtimestamp(now))
        until = hold.timestamp() if hold is not None else None
        rows = db.execute(
            """SELECT id,event_key,body,available,error,retry_at,attempts FROM delivery WHERE plan_name=?
               AND state='pending'""",
            (plan_name,),
        )
        changed_reviews = {}
        for row in rows.fetchall():
            # A future, unattempted row without an error can be a hold created by the previous build.
            if until is None and row["error"] != "policy_deferred":
                if row["error"] is not None or row["attempts"] or row["available"] <= now:
                    continue
            retry_at = row["retry_at"]
            if until is not None:
                available = max(until, retry_at or 0)
            else:
                available = retry_at if retry_at is not None else min(now, row["available"])
            error = "policy_deferred" if until is not None else None
            db.execute("UPDATE delivery SET available=?,error=? WHERE id=?", (available, error, row["id"]))
            if available != row["available"]:
                changed_reviews[row["event_key"]] = json.loads(row["body"])
        for event_key, note in changed_reviews.items():
            _refresh_review_window(db, plan_name, event_key, note)


def _refresh_review_window(db, plan_name: str, event_key: str, note: dict) -> None:
    date = note.get("details", {}).get("review_date")
    if note["type"] != "daily_review" or not date:
        return
    routes = db.execute("SELECT state,attempts,available FROM delivery WHERE event_key=?", (event_key,)).fetchall()
    if any(row["attempts"] or row["state"] in {"delivered", "sending"} for row in routes):
        return
    next_at = min((row["available"] for row in routes if row["state"] == "pending"), default=None)
    if next_at is not None:
        from plan_tracker.daily_tracker import record_review_reminded
        record_review_reminded(plan_name, date, datetime.fromtimestamp(next_at, timezone.utc), awaiting_delivery=True)


def supersede_event(event_key: str, *, plan_name: str | None = None, reason: str | None = None) -> None:
    with _queue() as db:
        query = """UPDATE delivery SET state='superseded',settled=?,error=?,lease=NULL,lease_until=NULL
                   WHERE event_key=? AND state IN ('pending','sending','failed')"""
        args = (time.time(), reason, event_key)
        if plan_name is not None:
            query += " AND plan_name=?"
            args += (plan_name,)
        db.execute(query, args)


def restore_review(plan_name: str, day: str) -> None:
    from plan_tracker.storage import load_plan

    with _queue() as db:
        plan = load_plan(plan_name)
        now = time.time()
        hold = delivery_hold_until(plan.get("reminders", {}), datetime.fromtimestamp(now)) if plan else None
        available = hold.timestamp() if hold is not None else now
        db.execute(
            """UPDATE delivery SET state=CASE WHEN route LIKE 'unconfigured:%' THEN 'failed' ELSE 'pending' END,
                 settled=NULL,available=MAX(?,COALESCE(retry_at,0)),
                 error=CASE WHEN route LIKE 'unconfigured:%' THEN 'route_unconfigured' ELSE ? END
               WHERE plan_name=? AND event_key=? AND state='superseded' AND error='confirmed_from_checkin'""",
            (available, "policy_deferred" if hold is not None else None, plan_name, f"{plan_name}:{day}:daily_review"),
        )


def remove_timeout_date(plan_name: str, day: str) -> None:
    """Remove a corrected date from pending individual and batched timeout notices."""
    from plan_tracker.reminder import _build_daily_timeout

    with _queue() as db:
        rows = db.execute(
            """SELECT id,event_key,body,state FROM delivery WHERE plan_name=? AND event_key LIKE ?
               AND state IN ('pending','sending','failed')""",
            (plan_name, f"{plan_name}:timeout:%"),
        ).fetchall()
        for row in rows:
            note = json.loads(row["body"])
            details = note.get("details", {})
            dates = details.get("review_dates", row["event_key"].split(":", 2)[-1].split(","))
            if day not in dates:
                continue
            remaining = [date for date in dates if date != day]
            if not remaining:
                db.execute("""UPDATE delivery SET state='superseded',settled=?,error=NULL,
                              lease=NULL,lease_until=NULL WHERE id=?""", (time.time(), row["id"]))
                continue
            replacement = _build_daily_timeout({"name": plan_name, "title": note["plan_title"]}, remaining,
                                               catch_up=details.get("catch_up", "补检" in note["message"]))
            note["message"] = replacement["message"]
            note["details"] = {**details, "review_dates": remaining, "timeout_detail": replacement["timeout_detail"],
                               "catch_up": replacement["catch_up"]}
            db.execute("""UPDATE delivery SET body=?,state=CASE WHEN state='sending' THEN 'pending' ELSE state END,
                          lease=NULL,lease_until=NULL WHERE id=?""", (encode(note), row["id"]))


def settle_mcp(note_id: str, lease: str, *, retry: bool = False) -> bool:
    with _queue() as db:
        row = db.execute(
            "SELECT attempts FROM delivery WHERE id=? AND route=? AND lease=? AND state='sending'",
            (note_id, MCP_ROUTE, lease),
        ).fetchone()
        return row is not None and settle(
            {"id": note_id, "route": MCP_ROUTE, "lease": lease, "attempts": row["attempts"]},
            error="consumer_retry" if retry else None,
        )
