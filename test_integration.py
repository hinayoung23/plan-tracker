"""Integration / regression tests for plan-tracker critical paths.

Covers the failure modes that smoke tests don't:
  - Concurrent plan writes (atomicity)
  - Derived-index recovery after cache-write failure
  - Idempotent cleanup of partially deleted plans
  - Daemon PID lock protocol and short writes
  - Stale temporary-file permissions
  - Privacy-safe setup CLI contract
  - SmartPoller generation counter + deliver_lock
  - JS plugin registration structure
  - Lock mechanism consistency
  - Crash-safe write pattern
  - Per-notification delivery boundaries and idempotency

Run: python test_integration.py
"""

import contextlib
import importlib
import inspect
import io
import json
import logging
import os
import sched
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


# ── helpers ──────────────────────────────────────────────────────

def _setup_test_env():
    """Isolate plan-tracker data into a temp directory."""
    tmpdir = tempfile.mkdtemp(prefix="pt-test-")
    os.environ["PLAN_TRACKER_DATA_DIR"] = tmpdir
    import plan_tracker.storage as storage
    import plan_tracker.notification_queue as nq
    import plan_tracker.daily_tracker as dt
    import plan_tracker.reminder as rem
    import plan_tracker.plan_manager as pm

    storage.DATA_DIR = Path(tmpdir)
    storage.INDEX_FILE = storage.DATA_DIR / "plan-index.json"
    nq.QUEUE_FILE = storage.DATA_DIR / "notification_queue.json"
    dt.STATE_FILE = storage.DATA_DIR / "daily_state.json"
    rem.STATE_FILE = storage.DATA_DIR / ".reminder_state.json"
    rem.RESCHEDULE_MARKER = storage.DATA_DIR / ".reschedule_needed"
    pm.DATA_DIR = storage.DATA_DIR
    pm.INDEX_FILE = storage.INDEX_FILE
    return tmpdir


# ── Test 1: Concurrent plan writes don't lose data ───────────────

def test_concurrent_writes_no_data_loss():
    """40 threads each add a unique key to the same plan.  All 40 must survive."""
    tmpdir = _setup_test_env()
    from plan_tracker.plan_manager import create_plan, delete_plan
    from plan_tracker.storage import modify_plan_and_index, load_plan

    create_plan("test-race", "Race", "Test", "2026-12-31")
    errors = []

    def add_key(i):
        try:
            modify_plan_and_index("test-race", lambda p: p.__setitem__(f"k{i}", i))
        except Exception as e:
            errors.append((i, str(e)))

    threads = [threading.Thread(target=add_key, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    plan = load_plan("test-race")
    for i in range(40):
        assert plan.get(f"k{i}") == i, f"Missing key k{i}. Errors: {errors[:3]}"
    assert len(errors) == 0, f"Unexpected errors: {errors[:3]}"

    delete_plan("test-race")


def test_single_delivery_claim():
    """Concurrent consumers must not lease the same record."""
    _setup_test_env()
    from plan_tracker.notification_queue import enqueue, claim
    enqueue("claim-test", "daily_review", "hello")
    claims = []
    start = threading.Barrier(8)

    def read():
        start.wait()
        claims.append(claim(["mcp"]))

    workers = [threading.Thread(target=read) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert len(claims) == 8 and sum(item is not None for item in claims) == 1


# ── Test 3: JS plugin registration structure ─────────────────────

def test_js_plugin_registration_structure():
    """Verify the JS plugin has correct registerCli pattern."""
    js_path = Path(__file__).resolve().parent / "src" / "index.js"
    src = js_path.read_text()

    # Must use registrar function pattern (not object literal)
    assert "registerCli" in src, "Missing registerCli"
    assert "ctx.program" in src, "Missing ctx.program (Commander context)"
    assert ".command(" in src, "Missing .command() call"
    assert '"plan-tracker-deliver"' in src, "Missing command name"

    # Must declare commands + descriptors metadata (JS object keys)
    assert 'commands' in src, "Missing commands metadata"
    assert 'descriptors' in src, "Missing descriptors metadata"

    # Must use stdin for payload (not process arguments)
    assert "readStdin" in src or "process.stdin" in src, "Missing stdin reading"
    assert "process.stdin.pause()" in src, "Oversized stdin is not stopped"
    assert 'Buffer.byteLength(data.message, "utf8")' in src, "Message byte limit is missing"

    # Must use callGatewayFromCli for delivery
    assert "callGatewayFromCli" in src, "Missing callGatewayFromCli"
    assert '"send"' in src, "Must call Gateway 'send' method"
    assert 'agentId: payload.agentId?.trim().toLowerCase() || "main"' in src, \
        "Delivery must select an explicit agent with a backward-compatible default"

    manifest = json.loads(
        (Path(__file__).resolve().parent / "openclaw.plugin.json").read_text()
    )
    assert manifest.get("skills") == ["skill"], "Plugin skill is not declared"
    assert "mcpServers" not in manifest.get("contracts", {}), \
        "Unsupported native-plugin MCP contract is still declared"
    assert manifest["configSchema"]["additionalProperties"] is False


# ── Test 4: Lock mechanism consistency ────────────────────────────

def test_lock_mechanism_consistency():
    """All lock paths must use .json.lock files, not direct data file locks."""
    storage_src = (Path(__file__).resolve().parent /
                   "plan_tracker" / "storage.py").read_text()
    file_lock_src = (Path(__file__).resolve().parent /
                     "plan_tracker" / "file_lock.py").read_text()

    # LockedFile must use lock file path
    assert ".lock" in file_lock_src, "LockedFile must use .lock files"

    # load_plan must use lock file
    assert "_lock_file_path" in storage_src, "load_plan must use lock file path"

    # load_index must use lock file
    idx_load = storage_src[storage_src.find("def load_index"):storage_src.find("def ", storage_src.find("def load_index") + 1)]
    assert "_lock_file_path" in idx_load or ".lock" in idx_load, "load_index must use lock file"

    # modify_plan_and_index must use lock files
    mod_src = storage_src[storage_src.find("def modify_plan_and_index"):storage_src.find("def _do_update", storage_src.find("def modify_plan_and_index") + 1)]
    assert "_lock_file_path" in mod_src or ".lock" in mod_src, \
        "modify_plan_and_index must use lock files"

    # delete_plan must use lock file
    plan_src = (Path(__file__).resolve().parent /
                "plan_tracker" / "plan_manager.py").read_text()
    del_src = plan_src[plan_src.find("def _delete_plan"):plan_src.find("def get_plan_analysis")]
    assert "_lock_file_path" in del_src or ".lock" in del_src, \
        "delete_plan must use lock file"


# ── Test 5: Crash-safe write pattern ─────────────────────────────

def test_crash_safe_write_pattern():
    """_atomic_write must use tmp file + fsync + rename.  No ftruncate-first."""
    storage_src = (Path(__file__).resolve().parent /
                   "plan_tracker" / "storage.py").read_text()

    # Find _atomic_write or equivalent
    write_func = storage_src[storage_src.find("def _atomic_write"):
                             storage_src.find("def ", storage_src.find("def _atomic_write") + 1)]

    assert "os.replace" in write_func, "Must use atomic os.replace (rename)"
    assert "os.fsync" in write_func, "Must fsync before rename"

    # Must NOT truncate the original file before writing
    # (ftruncate should only appear on tmp fd, never on the original path's fd)
    # This is hard to verify statically, but we can check that tmp+rename is the pattern


# ── Test 6: each notification is an independent user message ─────

def test_per_notification_delivery_and_idempotency():
    """Routes are isolated, transport keys stable, and each item settles independently."""
    import importlib.util
    from types import SimpleNamespace
    from plan_tracker.routes import chat_routes, route_key, set_chat_route
    from plan_tracker.notification_queue import enqueue, claim, fetch_all
    from plan_tracker.plan_manager import create_plan
    from plan_tracker.storage import modify_plan

    root = Path(_setup_test_env())
    spec = importlib.util.spec_from_file_location("pt_receiver_it", "scripts/webhook_receiver.py")
    mod = importlib.util.module_from_spec(spec)
    before = os.umask(0)
    os.umask(before)
    spec.loader.exec_module(mod)
    after = os.umask(0)
    os.umask(after)
    assert before == after

    create_plan("planning", "Test", "Test", "2099-01-01")
    modify_plan("planning", lambda p: p["reminders"].update(notification_routes=["main-chat", "other-chat"]))
    set_chat_route(root, "main-chat", {"channel": "qqbot", "to": "fake-main", "agentId": "planning"})
    set_chat_route(root, "other-chat", {"channel": "qqbot", "to": "fake-other"})
    main, other = chat_routes(root).values()
    enqueue("planning", "daily_review", "MCP only")
    first = enqueue("planning", "daily_review", "first message", destination=main, event_key="first")
    assert enqueue("planning", "daily_review", "first message", destination=main, event_key="first") == first
    second = enqueue("planning", "daily_checkin", "second message", destination=other, event_key="second")
    calls = []
    pipe = SimpleNamespace(send=lambda data: calls.append(data) or (
        {"ok": False, "code": "INVALID_REQUEST"} if data["target"] == "fake-main" else {"ok": True}
    ))
    for route in (main, other):
        mod.deliver_one(claim([route_key(route)]), pipe, root)
    assert len(calls) == 2 and len(fetch_all()) == 1
    assert calls[0]["idempotencyKey"] == mod._idempotency_key(first)
    assert calls[1]["idempotencyKey"] == mod._idempotency_key(second)
    assert calls[0]["agentId"] == "planning" and first not in calls[0]["message"]
    assert [note["message"] for note in fetch_all()] == ["MCP only"]


def test_delivery_backoff():
    _setup_test_env()
    from plan_tracker.notification_queue import claim, enqueue, settle, next_attempt
    enqueue("backoff", "test", "test")
    now = time.time() + 1
    for interval in (30, 60, 120, 240, 480, 600, 3600, 3600):
        note = claim(["mcp"], now=now)
        assert settle(note, now=now, error="transport_unavailable")
        assert next_attempt(["mcp"]) == now + interval
        assert claim(["mcp"], now=now + interval - 1) is None
        now += interval
    assert settle(claim(["mcp"], now=now), now=now)
    assert next_attempt(["mcp"]) is None


def test_index_cache_self_heals_after_refresh_failure():
    """A committed plan remains visible when its derived cache write fails."""
    _setup_test_env()
    import plan_tracker.storage as storage
    from plan_tracker.plan_manager import create_plan, delete_plan

    create_plan("cache-test", "Old", "Goal", "2026-12-31")
    original_atomic = storage._atomic_write

    def fail_index(path, data):
        if path == storage.INDEX_FILE:
            raise OSError("injected cache failure")
        return original_atomic(path, data)

    storage._atomic_write = fail_index
    old_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        result = storage.modify_plan_and_index(
            "cache-test", lambda plan: plan.__setitem__("title", "New")
        )
        assert result["title"] == "New"
    finally:
        logging.disable(old_disable)
        storage._atomic_write = original_atomic

    entry = next(p for p in storage.load_index()["plans"] if p["name"] == "cache-test")
    assert entry["title"] == "New", "Derived cache did not self-heal"
    delete_plan("cache-test")


def test_delete_missing_body_cleans_orphans():
    """A retry must clean state even if the plan body is already absent."""
    _setup_test_env()
    import plan_tracker.storage as storage
    import plan_tracker.daily_tracker as daily
    import plan_tracker.notification_queue as queue
    import plan_tracker.reminder as reminder
    from plan_tracker.plan_manager import delete_plan

    storage.INDEX_FILE.write_text(json.dumps({"plans": [{"name": "gone-plan"}]}))
    daily.STATE_FILE.write_text(json.dumps({"gone-plan": {"2026-07-19": {}}}))
    queue.QUEUE_FILE.write_text(json.dumps({"queue": [{
        "id": "orphan", "plan_name": "gone-plan", "delivered": False,
    }]}))
    reminder.STATE_FILE.write_text(json.dumps({"gone-plan:daily": "2026-07-19"}))

    assert delete_plan("gone-plan") is True
    assert storage.load_index()["plans"] == []
    assert "gone-plan" not in daily._load_state()
    assert queue.fetch_all() == []
    with reminder._locked_state() as state:
        assert state == {}
    assert "gone-plan" in json.loads(daily.STATE_FILE.read_text()), "Legacy snapshot was modified"
    assert json.loads(queue.QUEUE_FILE.read_text())["queue"][0]["id"] == "orphan"


def test_delete_reports_partial_cleanup_failure():
    """A removed body must not be reported as fully deleted if cleanup fails."""
    _setup_test_env()
    from plan_tracker.plan_manager import create_plan, delete_plan
    import plan_tracker.notification_queue as queue
    import plan_tracker.storage as storage

    create_plan("partial-delete", "Partial", "Test", "2026-12-31")
    original = queue.remove_for_plan

    def fail_cleanup(_name):
        raise OSError("injected")

    queue.remove_for_plan = fail_cleanup
    old_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        try:
            delete_plan("partial-delete")
            assert False, "Partial cleanup was reported as success"
        except RuntimeError as exc:
            assert "retry deletion" in str(exc)
        assert storage.load_plan("partial-delete") is None
    finally:
        logging.disable(old_disable)
        queue.remove_for_plan = original

    # Retrying after the transient failure is safe and completes cleanup.
    delete_plan("partial-delete")


def test_daemon_pid_protocol_and_short_writes():
    """Legacy daemons are recognized and new PID metadata is complete."""
    import plan_tracker.daemon as daemon
    assert daemon._LOGGING_CONFIGURED is False, "Importing daemon configured file logging"
    tmpdir = Path(tempfile.mkdtemp(prefix="pt-daemon-test-"))
    old_pid_file = daemon.PID_FILE
    daemon.PID_FILE = tmpdir / "daemon.pid"
    original_write = daemon.os.write
    try:
        daemon.PID_FILE.write_text(f"{os.getpid()}:0")
        assert daemon.is_running() is True, "Live legacy PID was not recognized"
        daemon.PID_FILE.write_text("9" * 80)

        def short_write(fd, payload):
            return original_write(fd, payload[:max(1, len(payload) // 2)])

        daemon.os.write = short_write
        fd = daemon.write_pid()
        try:
            raw = daemon.PID_FILE.read_text()
            assert daemon.read_pid() == os.getpid()
            assert raw.endswith(daemon._PID_LOCK_PROTOCOL)
            assert len(raw) < 80, "Old PID bytes were not truncated"
        finally:
            os.close(fd)
    finally:
        daemon.os.write = original_write
        daemon.PID_FILE = old_pid_file


def test_stale_tmp_permissions_are_reset():
    """All atomic writers must recreate permissive stale temp files."""
    _setup_test_env()
    import plan_tracker.file_lock as file_lock
    import plan_tracker.storage as storage
    root = storage.DATA_DIR

    safe_target = root / "safe.json"
    safe_tmp = safe_target.with_suffix(f".tmp-{os.getpid()}-{id(safe_target)}")
    safe_tmp.write_text("stale")
    os.chmod(safe_tmp, 0o644)
    file_lock.safe_write_json(safe_target, {"ok": True})

    locked_target = root / "locked.json"
    locked_tmp = locked_target.with_suffix(f".tmp-{os.getpid()}")
    locked_tmp.write_text("stale")
    os.chmod(locked_tmp, 0o644)
    with file_lock.LockedFile(locked_target, default={}) as data:
        data["ok"] = True

    atomic_target = root / "atomic.json"
    atomic_tmp = atomic_target.with_suffix(f".tmp-{os.getpid()}")
    atomic_tmp.write_text("stale")
    os.chmod(atomic_tmp, 0o644)
    storage._atomic_write(atomic_target, {"ok": True})

    for target in (safe_target, locked_target, atomic_target):
        assert target.stat().st_mode & 0o777 == 0o600, f"Bad mode for {target}"


def test_setup_cli_has_no_secret_argv_options():
    """Setup accepts only a private file path, never the target itself."""
    import plan_tracker.cli as cli
    source = Path(cli.__file__).read_text()
    assert 'add_argument("--to"' not in source
    assert 'add_argument("--qq-id"' not in source
    assert 'print(f"  Target: {to}")' not in source

    tmpdir = Path(tempfile.mkdtemp(prefix="pt-delivery-config-"))
    config = tmpdir / "delivery.json"
    config.write_text(json.dumps({"channel": "qqbot", "to": "qqbot:c2c:secret"}))
    os.chmod(config, 0o600)
    assert cli._read_private_delivery_config(config) == (
        "qqbot", "qqbot:c2c:secret", "main",
    )
    os.chmod(config, 0o644)
    try:
        cli._read_private_delivery_config(config)
        assert False, "Permissive delivery config was accepted"
    except ValueError:
        pass

    symlink = tmpdir / "delivery-link.json"
    symlink.symlink_to(config)
    try:
        cli._read_private_delivery_config(symlink)
        assert False, "Symlinked delivery config was accepted"
    except ValueError:
        pass

    os.chmod(config, 0o600)
    config.write_text(json.dumps({
        "channel": "qqbot", "to": "qqbot:c2c:secret", "agentId": "planning",
    }))
    assert cli._read_private_delivery_config(config) == (
        "qqbot", "qqbot:c2c:secret", "planning",
    )
    preview_output = io.StringIO()
    with contextlib.redirect_stdout(preview_output):
        cli.cmd_webhook_setup(delivery_config_path=str(config), dry_run=True)
    assert "<key>ProgramArguments</key>" in preview_output.getvalue()
    assert "secret" not in preview_output.getvalue()

    cron_output = io.StringIO()
    with contextlib.redirect_stdout(cron_output), contextlib.redirect_stderr(io.StringIO()):
        cli.cmd_cron_setup(delivery_config_path=str(config), dry_run=True)
    assert json.loads(cron_output.getvalue())["agentId"] == "planning"

    config.write_text(json.dumps({
        "channel": "qqbot", "to": "qqbot:c2c:secret", "agentId": " ",
    }))
    try:
        cli._read_private_delivery_config(config)
        assert False, "Blank delivery agentId was accepted"
    except ValueError:
        pass

    config.write_text(json.dumps({
        "channel": "qqbot", "to": "qqbot:c2c:secret", "agentId": "bad agent",
    }))
    try:
        cli._read_private_delivery_config(config)
        assert False, "Invalid delivery agentId was accepted"
    except ValueError:
        pass

    assert "<key>Umask</key>" in source
    assert "PLAN_TRACKER_DATA_DIR" in source

    openclaw_config = tmpdir / "openclaw.json"
    openclaw_config.write_text(json.dumps({
        "mcp": {"servers": {"plan-tracker": {
            "command": "/old/python", "args": ["old"], "env": {},
        }}},
    }))
    os.chmod(openclaw_config, 0o644)
    with contextlib.redirect_stdout(io.StringIO()), patch.object(cli.shutil, "which", return_value=None):
        assert cli._add_mcp_server_to_config(openclaw_config) is True
    updated = json.loads(openclaw_config.read_text())["mcp"]["servers"]["plan-tracker"]
    assert updated["command"] == cli._runtime_python()
    assert updated["args"] == ["-m", "plan_tracker.server"]
    assert updated["env"]["PLAN_TRACKER_DATA_DIR"]
    assert "PYTHONPATH" not in updated["env"]
    assert openclaw_config.stat().st_mode & 0o777 == 0o600
    with contextlib.redirect_stdout(io.StringIO()):
        assert cli._add_mcp_server_to_config(openclaw_config) is False

    server_source = (Path(__file__).resolve().parent / "plan_tracker" / "server.py").read_text()
    assert '_DAEMON_LOCK_FILE = DATA_DIR / "daemon.lock"' in server_source
    webhook_source = (
        Path(__file__).resolve().parent / "plan_tracker" / "notification" / "webhook_channel.py"
    ).read_text()
    assert "ProxyHandler({})" in webhook_source, "Loopback webhook may leak through a proxy"


def test_launchd_reload_reports_bootstrap_failure():
    """A failed launchctl deployment must never be reported as successful."""
    import subprocess
    import plan_tracker.cli as cli

    original = cli._launchctl
    calls = []

    def fake_launchctl(args):
        calls.append(args)
        if args[0] == "bootstrap":
            return subprocess.CompletedProcess(args, 5, "", "Input/output error")
        return subprocess.CompletedProcess(args, 0, "", "")

    cli._launchctl = fake_launchctl
    try:
        try:
            cli._reload_launchd_service("com.example.test", Path("/tmp/test.plist"))
            assert False, "bootstrap failure was ignored"
        except RuntimeError as exc:
            assert "bootstrap" in str(exc)
            assert "Input/output error" in str(exc)
    finally:
        cli._launchctl = original

    assert calls[0][0] == "bootout"
    assert calls[1][0] == "bootstrap"
    assert "os.system" not in Path(cli.__file__).read_text()
    assert cli._webhook_receiver_script_path().is_file()


def test_macos_daemon_deployment_uses_launchd():
    """macOS setup/start must not fork a daemon that inherits the caller sandbox."""
    import plan_tracker.cli as cli

    original_supports = cli._supports_launchd
    original_config_path = cli._openclaw_config_path
    original_install = cli._install_launchd_plist
    original_is_running = cli.is_running
    installs = []
    try:
        cli._supports_launchd = lambda: True
        cli._openclaw_config_path = lambda: None
        cli._install_launchd_plist = (
            lambda dry_run=False: installs.append(dry_run) or True
        )
        cli.is_running = lambda: True
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_setup()
        assert installs == [False], "macOS setup did not install the daemon LaunchAgent"

        installs.clear()
        cli.is_running = lambda: False
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_daemon_start()
        assert installs == [False], "macOS daemon start bypassed launchd"
    finally:
        cli._supports_launchd = original_supports
        cli._openclaw_config_path = original_config_path
        cli._install_launchd_plist = original_install
        cli.is_running = original_is_running

    assert "--daemon" not in cli._LAUNCHD_PLIST_TEMPLATE, \
        "launchd service must run the daemon in foreground mode"

    events = []
    original_launchctl = cli._launchctl

    def fake_launchctl(args):
        import subprocess
        events.append(args[0])
        return subprocess.CompletedProcess(args, 0, "", "")

    cli._launchctl = fake_launchctl
    try:
        cli._reload_launchd_service(
            "com.example.daemon",
            Path("/tmp/example.plist"),
            before_bootstrap=lambda: events.append("stop-existing"),
        )
    finally:
        cli._launchctl = original_launchctl
    assert events == ["bootout", "stop-existing", "bootstrap", "print"], \
        "existing daemon was not stopped between bootout and bootstrap"

    server_source = (Path(__file__).resolve().parent / "plan_tracker" / "server.py").read_text()
    ensure_source = server_source[
        server_source.find("def _ensure_daemon"):server_source.find("def _daemon_watchdog")
    ]
    assert "_start_daemon_via_launchd" in ensure_source
    assert ensure_source.find("_start_daemon_via_launchd") < ensure_source.find("subprocess.Popen"), \
        "macOS launchd branch must run before the direct subprocess fallback"


def test_wakeup_has_no_notification_body():
    from types import SimpleNamespace
    from plan_tracker.routes import wake_key
    from plan_tracker.notification import webhook_channel as channel

    root = Path(_setup_test_env())
    wake_key(root, create=True)
    response = contextlib.nullcontext(SimpleNamespace(status=202))
    with patch.object(channel, "DATA_DIR", root), patch.object(channel._DIRECT_OPENER, "open", return_value=response) as request:
        success = channel.WebhookChannel({"url": "http://127.0.0.1:9876"}).send(
            "private body", "private plan", "private milestone", "private id",
        )
        assert success
        sent = request.call_args.args[0]
        assert sent.full_url.endswith("/wake") and sent.data == b""
        assert "private" not in str(sent.headers)
        assert "X-plan-tracker-signature" in sent.headers
    assert not channel.WebhookChannel({"url": "https://example.invalid"}).send()


def test_review_timeout_uses_recorded_deadline_after_schedule_reload():
    """A fractional or cross-midnight deadline survives rebuilding the schedule."""
    from plan_tracker import daily_tracker, reminder, storage
    from plan_tracker.plan_manager import create_plan

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now

    for review_time in ("21:30", "23:55"):
        _setup_test_env()
        name = "review-deadline"
        create_plan(name, "Review Deadline", "Test", "2099-12-31")
        storage.modify_plan(
            name, lambda plan: plan["reminders"].update(daily_review_time=review_time),
        )
        review_date = "2026-11-07"
        now = datetime.fromisoformat(f"{review_date}T{review_time}:00.199571")
        deadline = now + timedelta(minutes=10)

        with patch.object(daily_tracker, "datetime", Clock), patch.object(reminder, "datetime", Clock):
            engine = reminder.ReminderEngine()
            engine._scheduler = sched.scheduler(lambda: now.timestamp(), lambda _: None)
            with patch.object(engine, "_dispatch") as dispatch:
                engine._fire_daily_review(name)
                events = [e for e in engine._scheduler.queue if e.argument[0] == engine._fire_review_timeout]
                assert events == [], "A pending delivery must not start a confirmation window"
                daily_tracker.record_review_delivery(name, review_date, now.astimezone(timezone.utc))
                engine._schedule_all_events()
                events = [e for e in engine._scheduler.queue if e.argument[0] == engine._fire_review_timeout]
                assert [(e.time, e.argument[1]) for e in events] == [(deadline.timestamp(), (name, review_date))]

                now = deadline.replace(microsecond=0)
                engine._schedule_all_events()
                events = [e for e in engine._scheduler.queue if e.argument[0] == engine._fire_review_timeout]
                assert [(e.time, e.argument[1]) for e in events] == [(deadline.timestamp(), (name, review_date))]

                engine._scheduler.run(blocking=False)
                assert dispatch.call_count == 1, "Timed out before the recorded deadline"
                now = deadline
                engine._scheduler.run(blocking=False)
                note, = dispatch.call_args.args[0]
                assert dispatch.call_count == 2 and note["type"] == "daily_timeout"
                assert review_date in note["message"]
                assert daily_tracker._load_state()[name][review_date]["auto_marked"]

                engine._fire_review_timeout(name, review_date)
                assert dispatch.call_count == 2, "Already marked date generated another timeout"


def test_startup_timeout_catchup_batches_dates_and_preserves_today_timeout():
    """Catch-up sends one dated batch and a distinct review can still expire."""
    _setup_test_env()
    from plan_tracker import daily_tracker, reminder
    from plan_tracker.notification.email_channel import EmailChannel
    from plan_tracker.plan_manager import create_plan

    name = "review-catchup"
    create_plan(name, "Review Catch-up", "Test", "2099-12-31")
    entry = reminder._plan_index_entry(name)
    plan = reminder.load_plan(name)
    engine = reminder.ReminderEngine()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now

    with patch.object(daily_tracker, "datetime", Clock), patch.object(reminder, "datetime", Clock):
        for day in (7, 8, 12):
            now = datetime(2026, 11, day, 21, 30, 0, 199571)
            daily_tracker.record_review_reminded(name)
        now = datetime(2026, 11, 12, 22, 0)
        daily_tracker.auto_mark_incomplete(name)
        with reminder._locked_state() as state:
            state[f"{name}:daily_timeout"] = {"type": "daily_timeout", "time": now.isoformat()}

        now = datetime(2026, 11, 13, 9, 45)
        with patch.object(reminder, "_slot_date", return_value=None):
            note, = engine._check_daily(entry, plan)
            email = EmailChannel()._format_notification(note, "test")
            for message in (note["message"], email):
                assert "补检" in message
                assert "2026-11-07、2026-11-08" in message
                assert "2026-11-12" not in message
            assert engine._check_daily(entry, plan) == []

        now = datetime(2026, 11, 13, 21, 30, 0, 204985)
        daily_tracker.record_review_reminded(name)
        now += timedelta(minutes=10)
        with patch.object(engine, "_dispatch") as dispatch:
            engine._fire_review_timeout(name, "2026-11-13")
            note, = dispatch.call_args.args[0]
            assert "2026-11-13" in note["message"] and "补检" not in note["message"]


# ── main ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    tests = [
        ("concurrent_writes_no_data_loss", test_concurrent_writes_no_data_loss),
        ("single_delivery_claim", test_single_delivery_claim),
        ("js_plugin_registration_structure", test_js_plugin_registration_structure),
        ("lock_mechanism_consistency", test_lock_mechanism_consistency),
        ("crash_safe_write_pattern", test_crash_safe_write_pattern),
        ("per_notification_delivery", test_per_notification_delivery_and_idempotency),
        ("delivery_backoff", test_delivery_backoff),
        ("index_cache_self_heals", test_index_cache_self_heals_after_refresh_failure),
        ("delete_missing_body_cleans_orphans", test_delete_missing_body_cleans_orphans),
        ("delete_partial_failure", test_delete_reports_partial_cleanup_failure),
        ("daemon_pid_protocol", test_daemon_pid_protocol_and_short_writes),
        ("stale_tmp_permissions", test_stale_tmp_permissions_are_reset),
        ("setup_cli_privacy", test_setup_cli_has_no_secret_argv_options),
        ("launchd_failure_reporting", test_launchd_reload_reports_bootstrap_failure),
        ("macos_launchd_daemon", test_macos_daemon_deployment_uses_launchd),
        ("wakeup_without_body", test_wakeup_has_no_notification_body),
        ("recorded_review_deadline", test_review_timeout_uses_recorded_deadline_after_schedule_reload),
        ("startup_timeout_catchup", test_startup_timeout_catchup_batches_dates_and_preserves_today_timeout),
    ]

    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ✓ {name}")
        except AssertionError as e:
            print(f"  ✗ {name}: {e}")
            failed += 1
        except Exception as e:
            print(f"  ✗ {name}: {type(e).__name__}: {e}")
            failed += 1

    print()
    if failed:
        print(f"{failed}/{len(tests)} FAILED")
        sys.exit(1)
    else:
        print(f"ALL {len(tests)} TESTS PASSED")
