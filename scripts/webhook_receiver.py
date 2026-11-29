#!/usr/bin/env python3
"""Authenticated local wake-ups and independent delivery of the durable outbox."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import queue
import re
import select
import sqlite3
import shutil
import socket
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import uuid

from plan_tracker import __version__, notification_queue
from plan_tracker.file_lock import safe_write_json
from plan_tracker.notification.email_channel import EmailChannel
from plan_tracker.reminder_policy import delivery_hold_until
from plan_tracker.routes import chat_routes, destinations, email_config, route_key, wake_key, wake_signature
from plan_tracker.storage import DATA_DIR, load_plan

_PKG_DIR = Path(__file__).resolve().parent.parent
_DATA_DIR = DATA_DIR
_WEBHOOK_LOG = _DATA_DIR / "webhook-stderr.log"
logger = logging.getLogger("webhook-receiver")
_LOGGING_CONFIGURED = False


def _configure_logging() -> None:
    """Configure receiver logging only in the service process."""
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(_DATA_DIR, 0o700)
    # RotatingFileHandler and rotated logs are private from first creation.
    os.umask(0o077)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [webhook-receiver] %(levelname)s: %(message)s",
        handlers=[
            logging.handlers.RotatingFileHandler(
                _WEBHOOK_LOG, maxBytes=1_048_576, backupCount=3,
                encoding="utf-8",
            ),
        ],
    )
    try:
        os.chmod(_WEBHOOK_LOG, 0o600)
    except OSError:
        pass
    _LOGGING_CONFIGURED = True

# Resolve the openclaw binary (not the shell function)
def _resolve_openclaw_bin() -> str | None:
    """Use the operator's configured host before consulting legacy NVM paths."""
    explicit = os.environ.get("PLAN_TRACKER_OPENCLAW_BIN")
    if explicit:
        return explicit if Path(explicit).is_absolute() and os.access(explicit, os.X_OK) else None
    standard = [shutil.which("openclaw"), str(Path.home() / ".local/bin/openclaw"),
                "/opt/homebrew/bin/openclaw", "/usr/local/bin/openclaw"]
    for candidate in standard:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate

    # 1. Try the currently active nvm Node.js version
    _nvm_current = Path.home() / ".nvm" / "versions" / "node"
    if _nvm_current.is_dir():
        try:
            def _version_key(path: Path) -> tuple[int, ...]:
                return tuple(int(part) for part in re.findall(r"\d+", path.name))

            _versions = sorted(
                [d for d in _nvm_current.iterdir() if d.is_dir()],
                key=_version_key,
                reverse=True,
            )
            for _v in _versions:
                _candidate = _v / "bin" / "openclaw"
                if _candidate.is_file() and os.access(_candidate, os.X_OK):
                    return str(_candidate)
        except OSError:
            pass

    return None

_OPENCLAW_BIN = _resolve_openclaw_bin()


# ── Exponential backoff sequence (seconds) ─────────────────────────
# After each empty poll the backoff doubles.  When the last level
# returns empty the poller goes dormant until the next webhook POST.
_DELIVERY_TIMEOUT = 90  # Includes CLI startup, plugin loading and the 15s send RPC.
_PROCESS_EXIT_GRACE = 2
_MIN_FREE_BYTES = 1024 ** 3


def _stop_delivery_processes(process: subprocess.Popen) -> None:
    """Reap the launcher and stop the process group it owns."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
        deadline = time.monotonic() + _PROCESS_EXIT_GRACE
        while time.monotonic() < deadline:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # A retired launcher may leave a kernel-visible group that this process
        # can no longer signal. Always reap the tracked child itself.
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=_PROCESS_EXIT_GRACE)
            except subprocess.TimeoutExpired:
                process.kill()
    process.wait()


def _run_delivery(payload: str) -> subprocess.CompletedProcess:
    """Own each CLI process tree and its scratch files for the entire attempt."""
    if shutil.disk_usage(tempfile.gettempdir()).free < _MIN_FREE_BYTES:
        raise OSError("delivery paused: less than 1 GiB of temporary disk space")
    with tempfile.TemporaryDirectory(prefix="plan-tracker-delivery-") as scratch:
        env = {**os.environ,
               "PATH": f"{Path(_OPENCLAW_BIN).parent}:{os.environ.get('PATH', '')}",
               "TMPDIR": scratch, "TMP": scratch, "TEMP": scratch}
        command = [_OPENCLAW_BIN, "plan-tracker-deliver"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=env,
                              start_new_session=True) as process:
            try:
                stdout, stderr = process.communicate(payload, timeout=_DELIVERY_TIMEOUT)
                return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            finally:
                _stop_delivery_processes(process)


class GatewayPipe:
    """One private OpenClaw process and a multiplexed request stream."""

    def __init__(self):
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._process = None
        self._scratch = None
        self._pending = {}
        self._hello = threading.Event()
        self._unsupported_until = 0.0
        self.version = None
        self.plugin_path = None
        self.reused_connection = False
        self._shutdown = False

    def _receive(self, process, hello):
        try:
            while raw := process.stdout.readline(65537):
                try:
                    record = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(record, dict):
                    continue
                with self._lock:
                    if process is not self._process:
                        return
                    if record.get("protocol") == "plan-tracker-delivery/1":
                        self.version = record.get("version")
                        plugin_path = record.get("pluginPath")
                        if (isinstance(plugin_path, str) and len(plugin_path) <= 4096
                                and not re.search(r"[\x00-\x1f\x7f]", plugin_path)
                                and Path(plugin_path).is_absolute()):
                            self.plugin_path = plugin_path
                        hello.set()
                    elif isinstance(record.get("gatewayReady"), bool):
                        self.reused_connection = record["gatewayReady"]
                    elif isinstance(record.get("id"), str):
                        target = self._pending.pop(record["id"], None)
                        if target:
                            target.put_nowait(record)
        finally:
            hello.set()
            with self._lock:
                if process is self._process:
                    self.reused_connection = False
                    for waiting in self._pending.values():
                        waiting.put_nowait({"ok": False, "code": "transport_closed"})
                    self._pending.clear()

    def _start(self):
        with self._lock:
            if self._shutdown:
                raise OSError("delivery worker is stopping")
            if self._process is not None and self._process.poll() is None:
                return self._process, self._hello
            if self._process is not None:
                _stop_delivery_processes(self._process)
                self._process.stdin.close()
                self._process.stdout.close()
            if self._scratch is not None:
                self._scratch.cleanup()
                self._scratch = None
            if _OPENCLAW_BIN is None:
                raise OSError("OpenClaw binary unavailable")
            if shutil.disk_usage(tempfile.gettempdir()).free < _MIN_FREE_BYTES:
                raise OSError("delivery temporary disk space is low")
            scratch = tempfile.TemporaryDirectory(prefix="plan-tracker-bridge-")
            env = {**os.environ,
                   "PATH": f"{Path(_OPENCLAW_BIN).parent}:{os.environ.get('PATH', '')}",
                   "TMPDIR": scratch.name, "TMP": scratch.name, "TEMP": scratch.name}
            try:
                process = subprocess.Popen(
                    [_OPENCLAW_BIN, "plan-tracker-deliver", "--stream"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=env, start_new_session=True,
                )
            except OSError:
                scratch.cleanup()
                raise
            self._process, self._scratch = process, scratch
            self._hello = threading.Event()
            self.version = None
            self.plugin_path = None
            self.reused_connection = False
            threading.Thread(target=self._receive, args=(process, self._hello), daemon=True).start()
            return process, self._hello

    def warm(self):
        if time.monotonic() >= self._unsupported_until:
            self._start()

    def send(self, payload: dict) -> dict:
        if time.monotonic() < self._unsupported_until:
            return self._legacy(payload)
        process, hello = self._start()
        if not hello.wait(_DELIVERY_TIMEOUT):
            self.close(expected=process)
            return {"ok": False, "code": "bridge_start_timeout"}
        ident = uuid.uuid4().hex
        answer = queue.Queue(maxsize=1)
        fd = None
        raw = (json.dumps({"id": ident, "payload": payload}, ensure_ascii=False) + "\n").encode()
        if len(raw) > 65536:
            return {"ok": False, "code": "INVALID_REQUEST"}
        with self._lock:
            if self._process is not process:
                return {"ok": False, "code": "transport_closed"}
            if self.version is None:
                self._unsupported_until = time.monotonic() + 300
            else:
                try:
                    fd = os.dup(process.stdin.fileno())
                except OSError:
                    return {"ok": False, "code": "transport_closed"}
                self._pending[ident] = answer
        if fd is None:
            self.close(expected=process)
            return self._legacy(payload)
        try:
            self._write_frame(fd, raw)
        except (OSError, TimeoutError):
            # A partial frame makes the stream unusable for other writers.
            self.close(expected=process)
            return {"ok": False, "code": "transport_timeout"}
        finally:
            os.close(fd)
        try:
            return answer.get(timeout=25)
        except queue.Empty:
            with self._lock:
                self._pending.pop(ident, None)
            return {"ok": False, "code": "transport_timeout"}

    def _write_frame(self, fd: int, raw: bytes, timeout: float = 5) -> None:
        deadline = time.monotonic() + timeout
        if not self._write_lock.acquire(timeout=timeout):
            raise TimeoutError("delivery pipe busy")
        try:
            os.set_blocking(fd, False)
            remaining = memoryview(raw)
            while remaining:
                seconds = deadline - time.monotonic()
                if seconds <= 0 or not select.select([], [fd], [], seconds)[1]:
                    raise TimeoutError("delivery pipe not reading")
                try:
                    written = os.write(fd, remaining)
                except BlockingIOError:
                    continue
                if not written:
                    raise OSError("delivery pipe closed")
                remaining = remaining[written:]
        finally:
            self._write_lock.release()

    @staticmethod
    def _legacy(payload):
        result = _run_delivery(json.dumps(payload, ensure_ascii=False))
        return {"ok": result.returncode == 0, "code": "delivery_failed"}

    def close(self, expected=None):
        with self._lock:
            if expected is None:
                self._shutdown = True
            process, scratch = self._process, self._scratch
            if expected is not None and process is not expected:
                return
            self._process = self._scratch = None
            for waiting in self._pending.values():
                waiting.put_nowait({"ok": False, "code": "transport_closed"})
            self._pending.clear()
        if process:
            try:
                process.stdin.close()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                _stop_delivery_processes(process)
            finally:
                process.stdout.close()
        if scratch:
            scratch.cleanup()


def _idempotency_key(notification_id: str) -> str:
    return hashlib.sha256(notification_id.encode("ascii")).hexdigest()[:32]


_SAFE_ERRORS = {"INVALID_REQUEST", "FORBIDDEN", "NOT_FOUND", "UNAVAILABLE", "route_removed",
                "transport_closed", "transport_timeout", "bridge_start_timeout", "delivery_failed"}
_LEASE_SECONDS = 240


def deliver_one(note: dict, pipe: GatewayPipe, root: Path) -> dict | None:
    """Send one leased item, verifying its route and privacy at delivery time."""
    observed = time.time()
    begun = time.perf_counter()
    plan = load_plan(note["plan_name"])
    if plan is None:
        notification_queue.settle(note, error="plan_removed", permanent=True)
        return None
    reminders = plan.get("reminders", {})
    until = delivery_hold_until(reminders, datetime.now())
    if until is not None:
        if notification_queue.defer_for_policy(note):
            return None
        plan = load_plan(note["plan_name"])
        if plan is None:
            notification_queue.settle(note, error="plan_removed", permanent=True)
            return None

    destination = note["destination"]
    error = None
    permanent = False
    try:
        if destination["kind"] == "chat" and note.get("operator_reroute") is True:
            approved = {route_key(item) for item in chat_routes(root).values()}
        else:
            approved = {route_key(item) for item in destinations(root, plan)}
        if note["route"] not in approved:
            error, permanent = "route_removed", True
        elif destination["kind"] == "email":
            credentials = email_config(root, destination["ref"])
            if credentials["recipient"] != destination["target"]:
                error, permanent = "route_removed", True
            else:
                if not notification_queue.lease_is_current(note):
                    return None
                content = {**note.get("details", {}), **note}
                mail = EmailChannel(credentials)
                if not mail.send(
                    content, note["plan_name"], note["milestone_title"], note["milestone_id"],
                    idempotency_key=_idempotency_key(note["id"]),
                ):
                    error = mail.error or "email_delivery_unknown"
                    permanent = error not in {"email_connection_unavailable", "email_rate_limited"}
        else:
            message = f"--- [{note['type']}] {note['plan_title']} ---\n{note['message']}".rstrip()
            if len(message.encode()) > 32768:
                error, permanent = "message_too_large", True
            else:
                if not notification_queue.lease_is_current(note):
                    return None
                result = pipe.send({
                    "channel": destination["channel"], "target": destination["target"],
                    "agentId": destination["agentId"], "message": message,
                    "idempotencyKey": _idempotency_key(note["id"]),
                })
                if result.get("ok") is not True:
                    code = result.get("code")
                    error = code if code in _SAFE_ERRORS else "delivery_failed"
                    permanent = error in {"INVALID_REQUEST", "FORBIDDEN", "NOT_FOUND"}
    except (OSError, subprocess.SubprocessError):
        error = "transport_unavailable"
    except (KeyError, TypeError, ValueError):
        error, permanent = "invalid_delivery_configuration", True

    sent = time.perf_counter()
    if not notification_queue.settle(note, error=error, permanent=permanent):
        return None
    metrics = {
        "time": time.time(), "queue_ms": round(max(0, observed - note["enqueued_at"]) * 1000, 2),
        "transport_ms": round((sent - begun) * 1000, 2),
        "settle_ms": round((time.perf_counter() - sent) * 1000, 2), "result": error or "delivered",
    }
    logger.info("Delivery result=%s queue_ms=%.2f transport_ms=%.2f settle_ms=%.2f",
                metrics["result"], metrics["queue_ms"], metrics["transport_ms"], metrics["settle_ms"])
    return metrics


class NotificationWorker:
    def __init__(self, root: Path, pipe=None):
        self.root = root
        self.pipe = pipe or GatewayPipe()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="plan-tracker-delivery", daemon=True)

    @staticmethod
    def _eligible_routes(routes, busy):
        eligible = routes - busy
        for transport in ("chat:", "email:"):
            if sum(route.startswith(transport) for route in busy) >= 3:
                eligible = {route for route in eligible if not route.startswith(transport)}
        return sorted(eligible)

    def run(self):
        active = {}
        latest = None
        seen_db = None
        next_run = 0.0
        # Either transport can use at most three of the four workers while alone.
        with ThreadPoolExecutor(max_workers=4) as pool:
            while not self.stop.is_set():
                try:
                    for future in list(active):
                        if future.done():
                            del active[future]
                            try:
                                latest = future.result() or latest
                            except (OSError, sqlite3.Error, ValueError, TypeError):
                                logger.error("Delivery state could not be saved; lease will expire")
                            self._write_health(latest)
                    stamps = tuple((self.root / name).stat().st_mtime_ns
                                   if (self.root / name).exists() else 0
                                   for name in ("runtime.sqlite3", "runtime.sqlite3-wal"))
                    if stamps != seen_db or time.monotonic() >= next_run or self.wake.is_set():
                        seen_db = stamps
                        self.wake.clear()
                        routes = notification_queue.active_delivery_routes()
                        if any(route.startswith("chat:") for route in routes):
                            try:
                                self.pipe.warm()
                            except OSError:
                                pass
                        while len(active) < 4:
                            eligible = self._eligible_routes(routes, set(active.values()))
                            note = notification_queue.claim(sorted(eligible), lease_seconds=_LEASE_SECONDS)
                            if note is None:
                                break
                            future = pool.submit(deliver_one, note, self.pipe, self.root)
                            active[future] = note["route"]
                            future.add_done_callback(lambda _: self.wake.set())
                        due = notification_queue.next_attempt(self._eligible_routes(routes, set(active.values())))
                        next_run = time.monotonic() + (min(max(0.5, due - time.time()), 30) if due else 30)
                        self._write_health(latest)
                except (OSError, sqlite3.Error, ValueError, TypeError):
                    logger.error("Delivery queue unavailable; will retry")
                    self.stop.wait(2)
                self.wake.wait(0.5)
        self.pipe.close()

    def _write_health(self, metrics):
        safe_write_json(self.root / "delivery-health.json", {
            "version": __version__, "plugin_version": self.pipe.version,
            "plugin_path": getattr(self.pipe, "plugin_path", None),
            "pid": os.getpid(), "heartbeat": time.time(),
            "reused_gateway_connection": self.pipe.reused_connection, "last_delivery": metrics,
        })


class WakeServer(HTTPServer):
    def __init__(self, address, worker, key):
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.worker = worker
        self.key = key
        self.nonces = {}
        super().__init__(address, WakeHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address

    def authorize(self, timestamp, nonce, signature):
        now = time.time()
        if not self.key or not re.fullmatch(r"[0-9]{1,12}", timestamp or "") or not re.fullmatch(
            r"[a-f0-9]{32}", nonce or "",
        ) or not re.fullmatch(r"[a-f0-9]{64}", signature or ""):
            return False
        if abs(now - int(timestamp)) > 30 or not hmac.compare_digest(
            signature, wake_signature(self.key, timestamp, nonce),
        ):
            return False
        self.nonces = {value: expiry for value, expiry in self.nonces.items() if expiry > now}
        if nonce in self.nonces or len(self.nonces) >= 1024:
            return False
        self.nonces[nonce] = now + 60
        return True


class WakeHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/wake":
            self.send_error(404)
            return
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0":
            self.send_error(400)
            return
        if not self.server.authorize(
            self.headers.get("X-Plan-Tracker-Time"), self.headers.get("X-Plan-Tracker-Nonce"),
            self.headers.get("X-Plan-Tracker-Signature"),
        ):
            self.send_error(403)
            return
        self.server.worker.wake.set()
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args):
        pass


def main():
    _configure_logging()
    parser = argparse.ArgumentParser(description="Plan Tracker notification worker")
    parser.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "localhost", "::1"))
    parser.add_argument("--port", type=int, default=9876)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")

    worker = NotificationWorker(_DATA_DIR)
    server = WakeServer((args.host, args.port), worker, wake_key(_DATA_DIR))
    worker.thread.start()
    logger.info("Notification worker listening on a loopback address")
    def terminate(_sig, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        worker.stop.set()
        worker.wake.set()
        worker.pipe.close()
        worker.thread.join(timeout=5)


if __name__ == "__main__":
    main()
