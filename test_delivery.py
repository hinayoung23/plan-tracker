"""Delivery regressions: isolated child processes; no gateway or real messages."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch


def receiver():
    spec = importlib.util.spec_from_file_location(
        "delivery_test_receiver", Path(__file__).parent / "scripts/webhook_receiver.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DeliveryTests(unittest.TestCase):
    def test_process_tree_and_scratch_are_reclaimed(self):
        mod = receiver()
        mod._DELIVERY_TIMEOUT = 0.5
        mod._PROCESS_EXIT_GRACE = 0.1
        with tempfile.TemporaryDirectory() as root:
            launcher = Path(root) / "fake-openclaw"
            launcher.write_text(f"#!{sys.executable}\n" + '''
import json, os, pathlib, signal, subprocess, sys, time
payload = json.load(sys.stdin)
scratch = pathlib.Path(os.environ["TMPDIR"])
(scratch / "openclaw-plugin-build-test").mkdir()
(scratch / "openclaw-plugin-build-test" / "dependency").write_bytes(b"x" * 4096)
child = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
pathlib.Path(payload["record"]).write_text(json.dumps({"scratch": str(scratch), "group": os.getpid()}))
time.sleep(0.15)
if payload["mode"] == "timeout":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(60)
sys.exit(0 if payload["mode"] == "success" else 7)
''')
            launcher.chmod(0o700)
            mod._OPENCLAW_BIN = str(launcher)
            for mode in ("timeout", "failure", "success"):
                with self.subTest(mode=mode):
                    record = Path(root) / "record.json"
                    payload = json.dumps({"mode": mode, "record": str(record)})
                    if mode == "timeout":
                        with self.assertRaises(subprocess.TimeoutExpired):
                            mod._run_delivery(payload)
                    else:
                        result = mod._run_delivery(payload)
                        self.assertEqual(result.returncode, 0 if mode == "success" else 7)
                    observed = json.loads(record.read_text())
                    self.assertFalse(Path(observed["scratch"]).exists())
                    deadline = time.monotonic() + 3
                    while True:
                        try:
                            os.killpg(observed["group"], 0)
                        except ProcessLookupError:
                            break
                        if time.monotonic() >= deadline:
                            self.fail("delivery process group survived cleanup")
                        time.sleep(0.05)

    def test_spawn_failure_cleans_scratch(self):
        mod = receiver()
        mod._OPENCLAW_BIN = "/nonexistent/plan-tracker-test-openclaw"
        with tempfile.TemporaryDirectory() as root:
            original = tempfile.TemporaryDirectory
            with patch.object(mod.tempfile, "TemporaryDirectory",
                              side_effect=lambda **kw: original(dir=root, **kw)):
                with self.assertRaises(FileNotFoundError):
                    mod._run_delivery("{}")
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_low_disk_does_not_spawn(self):
        mod = receiver()
        with patch.object(mod.shutil, "disk_usage", return_value=types.SimpleNamespace(free=0)), \
                patch.object(mod.subprocess, "Popen") as spawn:
            with self.assertRaises(OSError):
                mod._run_delivery("{}")
            spawn.assert_not_called()

    def test_full_bridge_pipe_times_out_without_holding_connection_lock(self):
        mod = receiver()
        pipe = mod.GatewayPipe()
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
            with self.assertRaises(BlockingIOError):
                while True:
                    os.write(write_fd, b"x" * 4096)
            with os.fdopen(write_fd, "wb") as sink:
                fake = types.SimpleNamespace(stdin=sink)
                pipe._process, pipe.version = fake, "test"
                pipe._hello.set()
                started = threading.Event()
                result = []
                write = pipe._write_frame

                def blocked(fd, raw):
                    started.set()
                    write(fd, raw, timeout=0.15)

                with patch.object(pipe, "_start", return_value=(fake, pipe._hello)), \
                        patch.object(pipe, "_write_frame", side_effect=blocked), patch.object(pipe, "close") as close:
                    worker = threading.Thread(target=lambda: result.append(pipe.send({"message": "synthetic"})))
                    worker.start()
                    self.assertTrue(started.wait(1))
                    self.assertTrue(pipe._lock.acquire(timeout=0.05))
                    pipe._lock.release()
                    worker.join(1)
                    self.assertEqual(result, [{"ok": False, "code": "transport_timeout"}])
                    close.assert_called_once_with(expected=fake)
        finally:
            os.close(read_fd)

    def test_stream_multiplexes_requests_and_reuses_client(self):
        script = """
const plugin = require('./src/index.js');
let created = 0;
class Client {
  constructor(options) { this.options = options; created++; }
  start() { this.options.onHelloOk(); }
  stop() {}
  async request(method, params) {
    if (method !== 'send' || !params.idempotencyKey || created !== 1) throw new Error('bad request');
  }
}
plugin.deliveryStream({gateway:{mode:'local',port:12345}}, async () => ({
  GatewayClient: Client, resolveGatewayAuth() { return {mode:'none'}; },
})).catch(() => { process.exitCode = 1; });
"""
        payload = {"channel": "demo", "target": "fake", "message": "synthetic", "idempotencyKey": "stable"}
        records = [{"id": format(i, "032x"), "payload": payload} for i in range(1, 4)]
        records.append({"id": format(4, "032x"), "payload": {**payload, "message": "x" * 33000}})
        result = subprocess.run(["node", "-e", script],
                                input="x" * 200000 + "\n" + "\n".join(json.dumps(item) for item in records) + "\n", text=True,
                                capture_output=True, cwd=Path(__file__).parent, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        results = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(results[0]["protocol"], "plan-tracker-delivery/1")
        self.assertEqual(Path(results[0]["pluginPath"]).resolve(), (Path(__file__).parent / "src/index.js").resolve())
        self.assertEqual(sum(item.get("ok") is True for item in results), 3)
        self.assertIn({"id": format(4, "032x"), "ok": False, "code": "INVALID_REQUEST"}, results)

    def test_cli_error_returns_to_host_cleanup(self):
        script = '''
const plugin = require('./src/index.js');
let action;
const command = { command() { return this; }, description() { return this; }, option() { return this; },
  action(fn) { action = fn; return this; } };
plugin.register({registerCli(register) { register({program: command}); }});
action().then(() => console.log('HOST_CLEANUP_REACHED'));
'''
        result = subprocess.run(["node", "-e", script], input='{"message":SYNTHETIC_PRIVATE_FRAGMENT}', text=True,
                                capture_output=True, cwd=Path(__file__).parent, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn("HOST_CLEANUP_REACHED", result.stdout)
        self.assertNotIn("SYNTHETIC_PRIVATE_FRAGMENT", result.stderr)
        manifest = json.loads((Path(__file__).parent / "openclaw.plugin.json").read_text())
        self.assertIn("plan-tracker-deliver", manifest["activation"]["onCommands"])


if __name__ == "__main__":
    unittest.main()
