"""Release acceptance for transactional, calendar and operational workflows."""

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import sched
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from plan_tracker import daily_tracker as daily, diagnostics, notification_queue as queue, plan_manager, reminder, storage
from plan_tracker import milestone_manager, reminder_policy, routes, runtime_state
from plan_tracker.milestone_manager import add_checkin, list_checkins, revise_checkin

ROOT = Path(__file__).parent


def load_receiver():
    spec = importlib.util.spec_from_file_location("test_acceptance_receiver", ROOT / "scripts/webhook_receiver.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RuntimeAcceptance(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="pt-release-")))
        self.stack.enter_context(patch.dict(os.environ, {"PLAN_TRACKER_DATA_DIR": str(self.root)}))
        for module, fields in [
            (storage, {"DATA_DIR": self.root, "INDEX_FILE": self.root / "plan-index.json"}),
            (plan_manager, {"DATA_DIR": self.root, "INDEX_FILE": self.root / "plan-index.json"}),
            (daily, {"STATE_FILE": self.root / "daily_state.json"}),
            (queue, {"QUEUE_FILE": self.root / "notification_queue.json"}),
            (reminder, {"STATE_FILE": self.root / ".reminder_state.json",
                        "RESCHEDULE_MARKER": self.root / ".reschedule_needed"}),
        ]:
            self.stack.enter_context(patch.multiple(module, **fields))
        plan_manager.create_plan("test-plan", "Test", "Synthetic", "2099-12-31", milestones=[
            {"id": "first", "title": "First", "target_date": "2099-11-30", "effort_hours_estimate": 3},
            {"id": "next", "title": "Next", "target_date": "2099-12-29", "effort_hours_estimate": 1},
        ])

    def set_clock(self, when):
        clock = [when]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0].astimezone(tz) if tz is not None else clock[0]

        self.stack.enter_context(patch.object(daily, "datetime", Clock))
        self.stack.enter_context(patch.object(reminder, "datetime", Clock))
        self.stack.enter_context(patch.object(milestone_manager, "datetime", Clock))
        self.stack.enter_context(patch.object(queue, "time", types.SimpleNamespace(time=lambda: clock[0].timestamp())))
        return clock

    def test_atomic_timeout_and_queue_overflow(self):
        when = datetime.now(timezone.utc) - timedelta(minutes=11)
        date = daily.record_review_reminded("test-plan", available=when)
        engine = reminder.ReminderEngine()
        enqueue = queue.enqueue

        def write_then_fail(**args):
            enqueue(**args)
            raise OSError("synthetic crash before commit")

        with patch.object(reminder, "enqueue_notification", side_effect=write_then_fail):
            with self.assertRaises(OSError):
                engine._fire_review_timeout("test-plan", date)
        self.assertFalse(daily._load_state()["test-plan"][date].get("confirmed"))
        self.assertEqual(queue.fetch_all(), [])
        engine._fire_review_timeout("test-plan", date)
        engine._fire_review_timeout("test-plan", date)
        self.assertEqual(len(queue.fetch_all()), 1)
        with runtime_state.transaction(self.root):
            for n in range(505):
                queue.enqueue("test-plan", "notice", f"synthetic {n}", event_key=f"n-{n}")
        self.assertEqual(len(queue.fetch_all()), 506)

    def test_migration_lease_recovery_and_route_privacy(self):
        queue.QUEUE_FILE.write_text(json.dumps({"queue": [
            {"id": "legacy-001", "plan_name": "test-plan", "delivered": False},
        ]}))
        daily.STATE_FILE.write_text('{"test-plan":{"2026-07-19":{"confirmed":true}}}')
        chat = {"kind": "chat", "target": "synthetic", "channel": "qqbot", "agentId": "main"}
        ident = queue.enqueue("test-plan", "notice", "new", destination=chat)
        key = routes.route_key(chat)
        self.assertEqual([n["id"] for n in queue.fetch_all()], ["legacy-001"])
        self.assertEqual(queue.mark_delivered([ident]), 0)
        now = time.time() + 1
        old = queue.claim([key], lease_seconds=1, now=now)
        current = queue.claim([key], now=now + 2)
        self.assertEqual(old["id"], current["id"])
        self.assertFalse(queue.settle(old))
        self.assertFalse(queue.settle_mcp(ident, current["lease"]))
        self.assertTrue(queue.settle(current))
        self.assertTrue(daily._load_state()["test-plan"]["2026-07-19"]["confirmed"])
        self.assertEqual(json.loads(queue.QUEUE_FILE.read_text())["queue"][0]["id"], "legacy-001")
        self.assertEqual(len(queue.fetch_all()), 1)
        self.assertEqual((self.root / runtime_state.DATABASE_NAME).stat().st_mode & 0o777, 0o600)

    def test_mail_migration_and_configuration_output(self):
        from plan_tracker import cli, server
        name = "test-plan"
        secret = "synthetic-private-key"
        storage.modify_plan(name, lambda p: p["reminders"]["email"].update(
            enabled=True, api_secret=secret, api_key_id="synthetic-key-id", recipient="user@example.invalid",
        ))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_code:
            cli.cmd_reminder_configure(types.SimpleNamespace(
                action="configure", command="reminder", plan=name, daily_review_time="22:00",
                clear_quiet=False, resume=False,
            ))
        self.assertEqual(exit_code.exception.code, 0)
        self.assertNotIn(secret, out.getvalue())
        self.assertTrue(routes.migrate_email(self.root, name))
        self.assertFalse(routes.migrate_email(self.root, name))
        self.assertNotIn(secret, (self.root / f"{name}.json").read_text())
        private = self.root / "mail-credentials.json"
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)
        self.assertEqual(routes.email_config(self.root, name)["api_secret"], secret)
        reply = json.loads(asyncio.run(server.email_configure(name, {"api_secret": "synthetic"})))
        self.assertFalse(reply["success"])

    def test_legacy_endpoint_credentials_are_masked_in_cli_and_mcp(self):
        from plan_tracker import cli, server
        name = "test-plan"
        originals = {"webhook": {"url": "http://127.0.0.1:9876/private-path?token=synthetic-query"},
                     "email": {"api_url": "https://user:synthetic-password@example.invalid/#synthetic-fragment"}}
        storage.modify_plan(name, lambda p: p["reminders"].update(originals))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as status:
            cli.cmd_reminder_configure(types.SimpleNamespace(
                action="configure", command="reminder", plan=name, daily_review_time="22:00",
                clear_quiet=False, resume=False,
            ))
        self.assertEqual(status.exception.code, 0)
        for output in (out.getvalue(), asyncio.run(server.plan_get(name))):
            self.assertTrue(json.loads(output)["success"])
            for secret in ("private-path", "synthetic-query", "synthetic-password", "synthetic-fragment"):
                self.assertNotIn(secret, output)
        self.assertEqual(storage.load_plan(name)["reminders"]["webhook"], originals["webhook"])

    def test_email_recipient_rotation_cannot_redirect_queued_notification(self):
        receiver = load_receiver()
        name = "test-plan"
        credentials = {"api_key_id": "synthetic-id", "api_secret": "synthetic-secret",
                       "recipient": "original@example.invalid"}
        routes.save_email(self.root, name, credentials)
        storage.modify_plan(name, lambda p: p["reminders"]["email"].update(enabled=True, credential_ref=name))
        reminder_policy.configure(name, {"notification_channels": ["email"]})
        old = next(iter(routes.destinations(self.root, storage.load_plan(name))))
        queue.enqueue(name, "notice", "synthetic", destination=old)

        def rotate(root, plan):
            allowed = routes.destinations(root, plan)
            routes.save_email(root, name, {**credentials, "recipient": "replacement@example.invalid"})
            return allowed

        note = queue.claim([routes.route_key(old)])
        with patch.object(receiver, "destinations", side_effect=rotate), patch.object(receiver, "EmailChannel") as email:
            self.assertEqual(receiver.deliver_one(note, None, self.root)["result"], "route_removed")
            email.assert_not_called()
        current = next(iter(routes.destinations(self.root, storage.load_plan(name))))
        queue.enqueue(name, "notice", "synthetic new", destination=current)
        note = queue.claim([routes.route_key(current)])
        with patch.object(receiver, "EmailChannel") as email:
            self.assertEqual(receiver.deliver_one(note, None, self.root)["result"], "delivered")
            self.assertEqual(email.call_args.args[0]["recipient"], current["target"])

    def test_operator_reroute_is_scoped_revocable_and_deduplicated(self):
        from plan_tracker import cli

        receiver = load_receiver()
        name = "test-plan"
        routes.set_chat_route(self.root, "backup", {"channel": "test", "to": "backup"})
        backup = routes.chat_routes(self.root)["backup"]
        key = routes.route_key(backup)
        unavailable = {"kind": "unconfigured", "transport": "chat", "name": "default"}
        pipe = types.SimpleNamespace(send=lambda payload: {"ok": payload["target"] == "backup"})

        # A normal queue record cannot grant itself an operator override through its content.
        prior = queue.enqueue(name, "notice", "synthetic", destination=backup,
                              event_key="first", details={"operator_reroute": True})
        self.assertEqual(receiver.deliver_one(queue.claim([key]), pipe, self.root)["result"], "route_removed")
        failed = queue.enqueue(name, "notice", "synthetic", destination=unavailable, event_key="first")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as status:
            cli.cmd_delivery_config(types.SimpleNamespace(action="retry", id=failed, route="backup"))
        self.assertEqual(status.exception.code, 0)
        self.assertEqual(json.loads(out.getvalue())["data"]["id"], prior)
        self.assertEqual(receiver.deliver_one(queue.claim([key]), pipe, self.root)["result"], "delivered")
        self.assertEqual(storage.load_plan(name)["reminders"].get("notification_routes", ["default"]), ["default"])

        duplicate = queue.enqueue(name, "notice", "synthetic", event_key="first",
                                  destination={**unavailable, "name": "other"})
        with self.assertRaisesRegex(ValueError, "already has a notification"):
            queue.redrive(duplicate, backup)
        with self.assertRaisesRegex(ValueError, "select an approved route"):
            queue.redrive(duplicate)

        failed = queue.enqueue(name, "notice", "synthetic", destination=unavailable, event_key="revoked")
        moved = queue.redrive(failed, backup)
        self.assertIsNone(queue.redrive(failed, backup))
        routes.set_chat_route(self.root, "backup", {"channel": "test", "to": "rotated"})
        note = queue.claim([key])
        self.assertEqual(note["id"], moved)
        self.assertEqual(receiver.deliver_one(note, None, self.root)["result"], "route_removed")

    def test_chat_and_email_each_keep_a_worker_when_other_transport_stalls(self):
        receiver = load_receiver()
        for stalled, free in (("email", "chat"), ("chat", "email")):
            with self.subTest(stalled=stalled):
                release = threading.Event()
                reserved = threading.Event()
                started = threading.Semaphore(0)
                pipe = types.SimpleNamespace(warm=lambda: None, close=lambda: None,
                                             version=None, reused_connection=False)
                worker = receiver.NotificationWorker(self.root, pipe)

                def deliver(note, *_):
                    if note["destination"]["kind"] == stalled:
                        started.release()
                        release.wait(5)
                    else:
                        reserved.set()
                    queue.settle(note)

                with patch.object(receiver, "deliver_one", side_effect=deliver):
                    for index in range(4):
                        queue.enqueue("test-plan", "notice", "synthetic",
                                      destination={"kind": stalled, "target": str(index)})
                    worker.thread.start()
                    try:
                        for _ in range(3):
                            self.assertTrue(started.acquire(timeout=3))
                        queue.enqueue("test-plan", "notice", "synthetic",
                                      destination={"kind": free, "target": "new"})
                        worker.wake.set()
                        self.assertTrue(reserved.wait(2))
                    finally:
                        release.set()
                        worker.stop.set()
                        worker.wake.set()
                        worker.thread.join(5)
                    self.assertFalse(worker.thread.is_alive())
                queue.remove_for_plan("test-plan")

    def test_checkin_idempotency_revision_history_and_weighted_report(self):
        plan, milestone = "test-plan", "first"
        reminder_policy.configure(plan, {"checkin_confirmation": "same_day"})
        first = add_checkin(plan, milestone, 60, 2, "initial", request_id="test-weekly", compact=True)
        again = add_checkin(plan, milestone, 60, 2, "initial", request_id="test-weekly", compact=True)
        self.assertEqual(again["checkin"], first["checkin"])
        self.assertEqual(again["effort_hours_actual"], 2)
        with self.assertRaises(ValueError):
            add_checkin(plan, milestone, 70, 2, "initial", request_id="test-weekly")
        ident = first["checkin"]["id"]
        result = revise_checkin(plan, milestone, ident, {"hours_spent": 3, "progress_pct": 40})
        self.assertEqual(result["effort_hours_actual"], 3)
        activity = plan_manager.get_plan_analysis(plan)["weekly_activity"]
        self.assertEqual(activity["progress_pct"], 30)
        self.assertEqual(activity["hours_spent"], 3)
        self.assertEqual(storage.load_index()["plans"][0]["overall_progress_pct"], 30)
        self.assertTrue(daily.get_today_state(plan)["confirmed"])
        revise_checkin(plan, milestone, ident, undo=True)
        self.assertFalse(daily.get_today_state(plan)["confirmed"])
        self.assertEqual(list_checkins(plan, milestone)["total"], 0)
        self.assertEqual(list_checkins(plan, milestone, include_undone=True)["checkins"][0]["id"], ident)
        self.assertEqual(plan_manager.get_plan_analysis(plan)["weekly_activity"]["hours_spent"], 0)

    def test_undo_legacy_checkin_reopens_auto_confirmation_but_preserves_manual_one(self):
        name = "test-plan"
        opened = datetime(2099, 10, 16, 21, 30)
        clock = self.set_clock(opened + timedelta(minutes=5))
        day = opened.date().isoformat()
        prior_day = (opened - timedelta(days=1)).date().isoformat()
        checked_at = opened + timedelta(minutes=1)
        storage.modify_plan(name, lambda p: p["milestones"][0].update(checkins=[
            {"date": at.astimezone(timezone.utc).isoformat(), "progress_pct": 40, "hours_spent": 1}
            for at in (checked_at - timedelta(days=1), checked_at)
        ]))
        daily.record_review_reminded(name, day, opened)
        with daily._locked_daily_state() as state:
            state[name][day].update(confirmed=True, auto_confirmed_from_checkin=True,
                                    confirmed_at=(checked_at + timedelta(milliseconds=8)).astimezone(timezone.utc).isoformat(),
                                    completion_status="partial")
            state[name][prior_day] = {"confirmed": True, "completion_status": "completed"}
        records = list_checkins(name, "first")["checkins"]
        ident = next(row["id"] for row in records if row["date"] == checked_at.astimezone(timezone.utc).isoformat())
        revise_checkin(name, "first", ident, undo=True)
        state = daily._load_state()[name]
        self.assertFalse(state[day]["confirmed"])
        self.assertEqual(state[prior_day]["completion_status"], "completed")
        clock[0] = opened + timedelta(minutes=11)
        reminder.ReminderEngine()._fire_review_timeout(name, day)
        self.assertTrue(daily._load_state()[name][day]["auto_marked"])

    def test_cross_midnight_confirmation_and_quiet_window(self):
        name = "test-plan"
        now = datetime(2099, 10, 16, 23, 55)
        clock = self.set_clock(now)
        reminder_policy.configure(name, {"quiet_start": "23:00", "quiet_end": "08:00"})
        engine = reminder.ReminderEngine()
        engine._fire_daily_review(name)
        current = now.date().isoformat()
        release = datetime(2099, 10, 17, 8, 0)
        self.assertNotIn(current, daily.pending_review_deadlines(name, 10))
        self.assertIsNone(queue.claim(["mcp"], now=release.timestamp()-1))
        now = release + timedelta(minutes=1)
        clock[0] = now
        note = queue.claim(["mcp"], now=now.timestamp())
        self.assertEqual(note["details"]["review_date"], current)
        self.assertTrue(queue.settle(note))
        self.assertEqual(daily.pending_review_deadlines(name, 10)[current],
                         (now + timedelta(minutes=10)).astimezone(timezone.utc))
        self.assertEqual(daily.record_confirmation(name, "partial")["date"], current)
        self.assertNotIn(now.date().isoformat(), daily._load_state()[name])
        self.assertIsNone(daily.pending_review_deadlines(name, 10).get(current))

    def test_quiet_policy_releases_queued_review_and_moves_its_timeout(self):
        name = "test-plan"
        when = datetime(2099, 10, 16, 23, 55)
        clock = self.set_clock(when)
        clock[0] -= timedelta(hours=1)
        retry = queue.enqueue(name, "retry", "synthetic retry")
        self.assertTrue(queue.settle(queue.claim(["mcp"]), error="consumer_retry"))
        retry_due = clock[0].timestamp() + 30
        clock[0] = when
        reminder_policy.configure(name, {"quiet_start": "23:00", "quiet_end": "08:00"})
        engine = reminder.ReminderEngine()
        engine._fire_daily_review(name)
        day = when.date().isoformat()
        release = datetime(2099, 10, 17, 8)
        self.assertEqual(queue.next_attempt(["mcp"]), release.timestamp())
        self.assertEqual(diagnostics.snapshot(self.root)["queue"]["recent_failures"], [])
        with runtime_state.transaction(self.root) as db:
            # Previously queued reviews used a future availability without recording the policy hold.
            db.execute("UPDATE delivery SET error=NULL WHERE plan_name=?", (name,))
        clock[0] = datetime(2099, 10, 17, 0, 1)
        reminder_policy.configure(name, {"quiet_end": "00:15"})
        shortened = datetime(2099, 10, 17, 0, 15)
        self.assertNotIn(day, daily.pending_review_deadlines(name, 10))
        self.assertEqual(daily.get_day_state(name, day)["review_available_at"], shortened.astimezone(timezone.utc).isoformat())
        reminder_policy.configure(name, {"quiet_start": "", "quiet_end": ""})
        self.assertEqual(queue.next_attempt(["mcp"]), retry_due)
        with runtime_state.transaction(self.root, write=False) as db:
            self.assertEqual(db.execute("SELECT available FROM delivery WHERE id=?", (retry,)).fetchone()[0], retry_due)
        self.assertTrue(queue.mark_delivered([retry]))
        note = queue.claim(["mcp"])
        self.assertEqual(note["details"]["review_date"], day)
        queue.settle(note)
        due = clock[0] + timedelta(minutes=10)
        self.assertEqual(daily.pending_review_deadlines(name, 10)[day], due.astimezone(timezone.utc))
        clock[0] = due - timedelta(milliseconds=1)
        engine._fire_review_timeout(name, day)
        self.assertFalse(daily._load_state()[name][day]["confirmed"])
        clock[0] = due
        engine._fire_review_timeout(name, day)
        self.assertTrue(daily._load_state()[name][day]["auto_marked"])

    def test_quiet_policy_preserves_deadline_if_one_route_already_delivered(self):
        name = "test-plan"
        when = datetime(2099, 10, 16, 23, 55)
        clock = self.set_clock(when)
        routes.set_chat_route(self.root, "default", {"channel": "test", "to": "backup"})
        reminder_policy.configure(name, {"mirror_to_mcp": True})
        reminder.ReminderEngine()._fire_daily_review(name)
        note = queue.claim(["mcp"])
        self.assertTrue(queue.settle(note))
        original = daily.pending_review_deadlines(name, 10)
        clock[0] += timedelta(minutes=2)
        reminder_policy.configure(name, {"quiet_start": "23:00", "quiet_end": "08:00"})
        self.assertEqual(daily.pending_review_deadlines(name, 10), original)
        chat = routes.route_key(routes.chat_routes(self.root)["default"])
        self.assertIsNone(queue.claim([chat]))

    def test_cleared_quiet_policy_cannot_redefer_a_leased_notification(self):
        receiver = load_receiver()
        name = "test-plan"
        when = datetime(2099, 10, 16, 23, 55)
        self.stack.enter_context(patch.object(queue, "time", types.SimpleNamespace(time=when.timestamp)))
        routes.set_chat_route(self.root, "default", {"channel": "test", "to": "backup"})
        reminder_policy.configure(name, {"quiet_start": "23:00", "quiet_end": "08:00"})
        destination = routes.chat_routes(self.root)["default"]
        queue.enqueue(name, "notice", "synthetic", destination=destination)
        note = queue.claim([routes.route_key(destination)])

        def clear_policy_after_read(reminders, _now):
            reminder_policy.configure(name, {"quiet_start": "", "quiet_end": ""})
            return reminder_policy.delivery_hold_until(reminders, when)

        pipe = types.SimpleNamespace(send=lambda payload: {"ok": True})
        with patch.object(receiver, "delivery_hold_until", side_effect=clear_policy_after_read):
            result = receiver.deliver_one(note, pipe, self.root)
        self.assertEqual(result["result"], "delivered")

    def test_reloading_at_due_time_delivers_unchanged_slot_once(self):
        name = "test-plan"
        due = datetime(2099, 10, 16, 21, 30)
        clock = self.set_clock(due - timedelta(milliseconds=200))
        engine = reminder.ReminderEngine()
        engine._scheduler = sched.scheduler(lambda: clock[0].timestamp(), lambda _: None)
        engine._schedule_all_events()
        clock[0] = due + timedelta(milliseconds=200)
        engine._schedule_all_events()
        engine._scheduler.run(blocking=False)
        engine._schedule_all_events()
        engine._scheduler.run(blocking=False)
        notes = queue.fetch_all()
        self.assertEqual([note["type"] for note in notes], ["daily_review"])
        self.assertEqual(notes[0]["details"]["review_date"], due.date().isoformat())
        self.assertEqual(queue.mark_delivered([notes[0]["id"]]), 1)
        engine._schedule_all_events()
        self.assertEqual(sum(event.argument[0] == engine._fire_review_timeout for event in engine._scheduler.queue), 1)

    def test_reloading_respects_an_edited_slot_and_retains_transient_retries(self):
        name = "test-plan"
        due = datetime(2099, 10, 16, 21, 30)
        clock = self.set_clock(due - timedelta(milliseconds=200))
        engine = reminder.ReminderEngine()
        engine._scheduler = sched.scheduler(lambda: clock[0].timestamp(), lambda _: None)
        engine._schedule_all_events()
        clock[0] = due + timedelta(milliseconds=200)
        reminder_policy.configure(name, {"daily_review_time": "21:31"})
        engine._schedule_all_events()
        engine._scheduler.run(blocking=False)
        self.assertEqual(queue.fetch_all(), [])
        clock[0] = due + timedelta(minutes=1)
        with patch.object(engine, "_daily_note", side_effect=OSError("synthetic failure")):
            with self.assertLogs("plan_tracker.reminder", level="ERROR"):
                engine._scheduler.run(blocking=False)
        engine._schedule_all_events()
        clock[0] += timedelta(seconds=30)
        engine._scheduler.run(blocking=False)
        self.assertEqual([note["type"] for note in queue.fetch_all()], ["daily_review"])

    def test_startup_after_midnight_recovers_both_notifications_for_the_previous_day(self):
        name = "test-plan"
        now = datetime(2099, 10, 17, 0, 1)
        self.set_clock(now)
        reminder_policy.configure(name, {"daily_checkin_time": "23:54", "daily_review_time": "23:55"})
        engine = reminder.ReminderEngine()
        engine._check_all()
        engine._check_all()
        previous = (now - timedelta(days=1)).date().isoformat()
        state = daily._load_state()[name]
        self.assertEqual(set(state), {previous})
        self.assertTrue(state[previous]["checkin_reminded"] and state[previous]["review_reminded"])
        notes = queue.fetch_all()
        self.assertEqual({note["type"] for note in notes}, {"daily_checkin", "daily_review"})
        self.assertEqual(len(notes), 2)
        self.assertTrue(all(previous in note["message"] for note in notes))
        self.assertEqual(queue.mark_delivered([note["id"] for note in notes]), 2)
        self.assertEqual(daily.record_confirmation(name, "completed")["date"], previous)

    def test_pause_and_missed_digest_reentrant(self):
        name = "test-plan"
        now = datetime(2099, 10, 19, 16)
        clock = self.set_clock(now)
        reminder_policy.configure(name, {"paused_until": "2099-10-19"})
        engine = reminder.ReminderEngine()
        engine._fire_daily_checkin(name)
        self.assertEqual(queue.fetch_all(), [])
        with runtime_state.document(self.root / "scheduler-history.json", {}) as state:
            state["last_active"] = (now - timedelta(days=2)).timestamp()
        now += timedelta(days=1)
        clock[0] = now
        engine._recover_missed()
        engine._recover_missed()
        notes = queue.fetch_all()
        self.assertEqual(len(notes), 1)
        self.assertNotIn("2099-10-19", notes[0]["message"])
        self.assertIn("2099-10-20", notes[0]["message"])

    def test_health_and_scheduler_single_owner(self):
        engine = reminder.ReminderEngine()
        owners = []
        entered = threading.Event()

        def capture():
            owners.append(threading.get_ident())
            entered.set()

        original_reload = engine._schedule_all_events

        def reload():
            capture()
            original_reload()

        neutral = {}
        with patch.object(engine, "_schedule_all_events", side_effect=reload), patch.object(
            engine, "_check_all", side_effect=capture,
        ), patch.object(reminder, "_RELOAD_CHECK_SECONDS", 0.01):
            engine.start()
            try:
                self.assertTrue(entered.wait(2))
                reminder.RESCHEDULE_MARKER.touch()
                engine._signal_wake()
                deadline = time.monotonic() + 2
                while (len(owners) < 3 or not diagnostics.snapshot(self.root)["scheduler"]["healthy"]) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertGreaterEqual(len(owners), 3)
                self.assertEqual(set(owners), {engine._thread.ident})
                neutral = diagnostics.snapshot(self.root)
            finally:
                engine.stop()
        self.assertTrue(neutral["scheduler"]["healthy"])
        self.assertIn("next_at", neutral["scheduler"])

    def test_diagnose_is_read_only_on_a_fresh_installation(self):
        unused = self.root / "pristine"
        result = subprocess.run(
            [sys.executable, "-B", "-m", "plan_tracker.cli", "diagnose"],
            cwd=ROOT, env={**os.environ, "PLAN_TRACKER_DATA_DIR": str(unused)},
            capture_output=True, text=True, check=True,
        )
        self.assertTrue(json.loads(result.stdout)["success"])
        self.assertFalse(unused.exists())

    def test_plan_tools_reject_private_and_non_plan_documents(self):
        from plan_tracker import server
        routes.wake_key(self.root, create=True)
        routes.set_chat_route(self.root, "default", {"channel": "test", "to": "private-target"})
        unrelated = self.root / "unrelated.json"
        unrelated.write_text('{"value":"private"}')
        for name in ("webhook-wake", "notification-routes", "plan-index", "runtime-health", "scheduler-history", "unrelated"):
            before = (self.root / (name + ".json"))
            original = before.read_bytes() if before.exists() else None
            for method in (server.plan_get, server.plan_delete):
                self.assertFalse(json.loads(asyncio.run(method(name)))["success"])
            with self.assertRaises(ValueError):
                plan_manager.create_plan(name, "Synthetic", "Test", "2099-12-31")
            self.assertEqual(before.read_bytes() if before.exists() else None, original)
        alias = self.root / "alias.json"
        alias.symlink_to(self.root / "test-plan.json")
        self.assertIsNone(storage.load_plan("alias"))
        with self.assertRaises(ValueError):
            plan_manager.delete_plan("alias")

    def test_milestone_inputs_are_validated_before_commit_and_offsets_are_supported(self):
        name = "test-plan"
        before = storage.plan_path(name).read_bytes()
        spec = {"title": "Third", "target_date": "2099-10-16T22:00:00+08:00"}
        for extra in ({"completion_pct": "invalid"}, {"checkins": "invalid"}, {"effort_hours_estimate": float("inf")}):
            with self.assertRaises(ValueError):
                milestone_manager.add_milestone(name, {**spec, **extra})
            self.assertEqual(storage.plan_path(name).read_bytes(), before)
        with self.assertRaises(ValueError):
            milestone_manager.update_milestone(name, "first", {"target_date": "invalid"})
        added = milestone_manager.add_milestone(name, spec)
        self.assertEqual(added["target_date"], spec["target_date"])
        self.assertEqual(storage.parse_due_date(spec["target_date"]).hour, 14)
        storage.modify_plan(name, lambda p: p["milestones"][0].update(completion_pct="legacy invalid", checkins="legacy malformed"))
        self.assertEqual(len(storage.load_index()["plans"]), 1)
        reminder.ReminderEngine()._check_all()
        new_checkin = add_checkin(name, "first", 35, compact=True)
        self.assertEqual(new_checkin["completion_pct"], 35)
        self.assertEqual(list_checkins(name, "first")["total"], 1)
        self.assertEqual(storage.load_plan(name)["milestones"][0]["legacy_checkins"], "legacy malformed")

    def test_committed_on_time_checkin_survives_interrupted_reconciliation(self):
        name = "test-plan"
        start = datetime(2099, 10, 16, 21, 30)
        clock = self.set_clock(start)
        engine = reminder.ReminderEngine()
        engine._fire_daily_review(name)
        note = queue.claim(["mcp"])
        self.assertTrue(queue.settle_mcp(note["id"], note["lease"]))
        clock[0] = start + timedelta(minutes=9, seconds=59)
        with patch.object(daily, "reconcile_checkin_confirmation", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                add_checkin(name, "first", 100, 1, request_id="synthetic-interruption")
        clock[0] = start + timedelta(minutes=10, seconds=1)
        engine._fire_review_timeout(name, start.date().isoformat())
        self.assertEqual(daily.get_today_state(name)["completion_status"], "completed")
        self.assertEqual(queue.fetch_all(), [])

    def test_timeout_waits_for_receipt_and_cancels_still_pending_mirror(self):
        name = "test-plan"
        start = datetime(2099, 10, 16, 21, 30)
        clock = self.set_clock(start)
        routes.set_chat_route(self.root, "default", {"channel": "test", "to": "synthetic"})
        reminder_policy.configure(name, {"mirror_to_mcp": True})
        engine = reminder.ReminderEngine()
        engine._fire_daily_review(name)
        day = start.date().isoformat()
        clock[0] += timedelta(minutes=45)
        engine._fire_review_timeout(name, day)
        self.assertNotIn(day, daily.pending_review_deadlines(name, 10))
        self.assertFalse(daily.get_today_state(name)["confirmed"])
        note = queue.claim(["mcp"])
        self.assertTrue(queue.settle_mcp(note["id"], note["lease"]))
        chat_key = routes.route_key(routes.chat_routes(self.root)["default"])
        stale = queue.claim([chat_key])
        self.assertIsNotNone(stale)
        clock[0] += timedelta(minutes=10)
        engine._fire_review_timeout(name, day)
        self.assertFalse(queue.lease_is_current(stale))
        self.assertFalse(queue.settle(stale))
        self.assertEqual([row["type"] for row in queue.fetch_all()], ["daily_timeout"])
        self.assertEqual(queue.claim([chat_key])["type"], "daily_timeout")

    def test_undeliverable_review_and_legacy_false_timeout_recover_without_user_penalty(self):
        name = "test-plan"
        start = datetime(2099, 10, 16, 21, 30)
        clock = self.set_clock(start)
        day = start.date().isoformat()
        old = {name: {day: {"review_reminded": True, "review_reminded_at": start.astimezone(timezone.utc).isoformat(),
                           "confirmed": True, "auto_marked": True, "completion_status": "incomplete"}}}
        receiptless = {"kind": "unconfigured", "transport": "chat"}
        with runtime_state.transaction(self.root) as db:
            db.execute("INSERT INTO documents VALUES (?, ?)", (daily.STATE_FILE.name, json.dumps(old)))
            db.execute("PRAGMA user_version=1")
        queue.enqueue(name, "daily_review", "synthetic", destination=receiptless, event_key=f"{name}:{day}:daily_review")
        queue.enqueue(name, "daily_timeout", "synthetic", event_key=f"{name}:timeout:{day}", details={"review_dates": [day]})
        clock[0] += timedelta(days=1)
        engine = reminder.ReminderEngine()
        engine._fire_review_timeout(name, day)
        state = daily.get_day_state(name, day)
        self.assertFalse(state["confirmed"])
        self.assertTrue(state["review_pending_delivery"])
        self.assertEqual(queue.fetch_all(), [])

    def test_catchup_batch_is_corrected_even_if_already_leased(self):
        name = "test-plan"
        now = datetime(2099, 10, 17, 16)
        self.set_clock(now)
        days = ("2099-10-15", "2099-10-16")
        for day in days:
            daily.record_review_reminded(name, day, datetime.fromisoformat(day + "T21:30:00"))
        reminder.ReminderEngine()._check_all()
        original = queue.claim(["mcp"])
        self.assertEqual(original["details"]["review_dates"], list(days))
        daily.record_confirmation(name, "completed", target_date=days[1])
        self.assertFalse(queue.settle_mcp(original["id"], original["lease"]))
        after = queue.claim(["mcp"])
        self.assertEqual(after["details"]["review_dates"], [days[0]])
        self.assertNotIn(days[1], after["message"])
        daily.record_confirmation(name, "completed", target_date=days[0])
        self.assertFalse(queue.settle_mcp(after["id"], after["lease"]))
        self.assertIsNone(queue.claim(["mcp"]))

    def test_undo_restores_unsent_review_and_ignores_undone_record_for_staleness(self):
        name = "test-plan"
        start = datetime(2099, 10, 16, 21, 30)
        clock = self.set_clock(start)
        engine = reminder.ReminderEngine()
        engine._fire_daily_review(name)
        ident = queue.fetch_all()[0]["id"]
        clock[0] += timedelta(minutes=2)
        checkin = add_checkin(name, "first", 40, compact=True)["checkin"]
        self.assertEqual(queue.fetch_all(), [])
        revise_checkin(name, "first", checkin["id"], undo=True)
        self.assertEqual(queue.fetch_all()[0]["id"], ident)
        clock[0] += timedelta(minutes=11)
        engine._fire_review_timeout(name, start.date().isoformat())
        self.assertEqual([row["type"] for row in queue.fetch_all()], ["daily_review"])
        prior = (start - timedelta(days=10)).astimezone(timezone.utc).isoformat()
        self.assertTrue(reminder._is_stale({"checkins": [{"date": prior}, {**checkin, "undone_at": checkin["date"]}]}))

    def test_due_mcp_retry_obeys_quiet_hours_even_without_config_reload(self):
        name = "test-plan"
        clock = self.set_clock(datetime(2099, 10, 16, 22, 59, 55))
        reminder_policy.configure(name, {"quiet_start": "23:00", "quiet_end": "08:00"})
        ident = queue.enqueue(name, "notice", "synthetic retry")
        self.assertTrue(queue.settle(queue.claim(["mcp"]), error="consumer_retry"))
        clock[0] += timedelta(minutes=1)
        self.assertEqual(queue.fetch_page()[0], [])
        self.assertIsNone(queue.claim(["mcp"]))
        clock[0] = datetime(2099, 10, 17, 8)
        self.assertEqual(queue.claim(["mcp"])["id"], ident)

    def test_recreating_plan_waits_for_cleanup_and_invalidates_old_lease(self):
        name = "test-plan"
        day = daily.record_review_reminded(name, awaiting_delivery=True)
        old_review_id = daily.review_id(name, day)
        route = {"kind": "chat", "channel": "synthetic", "target": "synthetic", "agentId": "main"}
        ident = queue.enqueue(name, "one", "old", destination=route, event_key="synthetic-generation")
        old = queue.claim([routes.route_key(route)])
        entered, release, recreated = (threading.Event() for _ in range(3))
        original = queue.remove_for_plan
        results = []

        def delay_cleanup(plan_name):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test timed out")
            return original(plan_name)

        def create_again():
            plan_manager.create_plan(name, "New generation", "Synthetic", "2099-12-31")
            results.append(queue.enqueue(name, "one", "new", destination=route, event_key="synthetic-generation"))
            daily.record_confirmation(name, "completed")
            recreated.set()

        delete = threading.Thread(target=plan_manager.delete_plan, args=(name,))
        create = threading.Thread(target=create_again)
        with patch.object(queue, "remove_for_plan", side_effect=delay_cleanup):
            delete.start()
            try:
                self.assertTrue(entered.wait(2))
                create.start()
                self.assertFalse(recreated.wait(0.08))
            finally:
                release.set()
                delete.join(3)
                create.join(3)
        self.assertTrue(recreated.is_set())
        self.assertFalse(queue.lease_is_current(old))
        self.assertNotEqual(results, [ident])
        self.assertEqual(queue.claim([routes.route_key(route)])["message"], "new")
        self.assertTrue(daily.get_today_state(name)["confirmed"])
        daily.record_review_reminded(name, day, awaiting_delivery=True)
        self.assertNotEqual(daily.review_id(name, day), old_review_id)
        with self.assertRaises(ValueError):
            daily.record_confirmation(name, "completed", reminder_id=old_review_id)

    def test_queue_pages_are_bounded_cursor_survives_ack_and_reader_does_not_block_writer(self):
        name = "test-plan"
        self.set_clock(datetime(2099, 10, 16, 12))
        with runtime_state.transaction(self.root):
            for n in range(250):
                queue.enqueue(name, "notice", str(n), event_key=f"batch-{n}")
        first, cursor = queue.fetch_page()
        self.assertEqual(len(first), 100)
        self.assertEqual(queue.mark_delivered([row["id"] for row in first]), 100)
        second, cursor = queue.fetch_page(cursor=cursor)
        third, cursor = queue.fetch_page(cursor=cursor)
        self.assertEqual(len({r["id"] for r in first + second + third}), 250)
        self.assertIsNone(cursor)
        reached, release, written = (threading.Event() for _ in range(3))
        decode = queue._note

        def pause_decode(row):
            reached.set()
            release.wait(2)
            return decode(row)

        def write():
            queue.enqueue(name, "notice", "concurrent")
            written.set()

        with patch.object(queue, "_note", side_effect=pause_decode):
            reader = threading.Thread(target=queue.fetch_page, args=(1,))
            writer = threading.Thread(target=write)
            reader.start()
            self.assertTrue(reached.wait(2))
            writer.start()
            try:
                self.assertTrue(written.wait(1))
            finally:
                release.set()
                reader.join(3)
                writer.join(3)

    def test_private_routes_reject_oversized_write_without_corrupting_previous_config(self):
        path = self.root / "notification-routes.json"
        for index in range(100):
            previous = path.read_bytes() if path.is_file() else None
            try:
                routes.set_chat_route(self.root, f"route-{index}", {"channel": "test", "to": "t" * 1024})
            except ValueError:
                self.assertEqual(path.read_bytes(), previous)
                self.assertEqual(len(routes.chat_routes(self.root)), index)
                return
        self.fail("expected a bounded private file")

    def test_setup_delegates_json5_and_uses_active_profile(self):
        from plan_tracker import cli
        custom = self.root / "profile.json"
        authored = "{\n // Synthetic profile\n mcp: {servers: {}},\n}\n"
        custom.write_text(authored)
        with patch.dict(os.environ, {"OPENCLAW_CONFIG_PATH": str(custom)}), \
                patch.object(cli.shutil, "which", return_value="/synthetic/openclaw"), \
                patch.object(cli.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)) as runner, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli._openclaw_config_path(), custom)
            self.assertTrue(cli._add_mcp_server_to_config(custom, dry_run=True))
        self.assertEqual(custom.read_text(), authored)
        args = runner.call_args.args[0]
        self.assertEqual(args[1:4], ["config", "set", "mcp.servers.plan-tracker"])
        self.assertIn("--dry-run", args)
        self.assertEqual(runner.call_args.kwargs["env"]["OPENCLAW_CONFIG_PATH"], str(custom.resolve()))

    def test_email_timeout_is_uncertain_and_stable_key_only_retries_on_operator_request(self):
        from plan_tracker.notification import email_channel
        receiver = load_receiver()
        name = "test-plan"
        routes.save_email(self.root, name, {"api_key_id": "synthetic", "api_secret": "synthetic", "recipient": "test@example.invalid"})
        storage.modify_plan(name, lambda p: p["reminders"]["email"].update(enabled=True, credential_ref=name))
        reminder_policy.configure(name, {"notification_channels": ["email"]})
        destination = routes.destinations(self.root, storage.load_plan(name))[0]
        ident = queue.enqueue(name, "notice", "synthetic", destination=destination)
        route = routes.route_key(destination)
        with patch.object(email_channel._EMAIL_OPENER, "open", side_effect=[TimeoutError(), io.BytesIO(b'{"status":"ok"}')]) as gateway:
            first = receiver.deliver_one(queue.claim([route]), None, self.root)
            self.assertEqual(first["result"], "email_delivery_unknown")
            self.assertIsNone(queue.claim([route], now=time.time() + 3600))
            self.assertEqual(queue.redrive(ident), ident)
            self.assertEqual(receiver.deliver_one(queue.claim([route]), None, self.root)["result"], "delivered")
        keys = [call.args[0].get_header("Idempotency-key") for call in gateway.call_args_list]
        self.assertEqual(keys, [receiver._idempotency_key(ident)] * 2)

    def test_diagnose_distinguishes_configured_plugin_from_loaded_entry(self):
        receiver = load_receiver()
        configured = self.root / "configured"
        entry = configured / "src" / "index.js"
        entry.parent.mkdir(parents=True)
        entry.touch()
        (configured / "openclaw.plugin.json").write_text(json.dumps({"id": "plan-tracker", "version": "2.14.2"}))
        config = self.root / "openclaw.json"
        self.stack.enter_context(patch.dict(os.environ, {"OPENCLAW_CONFIG_PATH": str(config)}))
        loaded = self.root / "loaded" / "src" / "index.js"
        pipe = receiver.GatewayPipe()
        hello = threading.Event()
        record = {"protocol": "plan-tracker-delivery/1", "version": "2.15.0", "pluginPath": str(loaded)}
        process = types.SimpleNamespace(stdout=io.BytesIO(json.dumps(record).encode() + b"\n"))
        pipe._process = process
        pipe._receive(process, hello)
        self.assertTrue(hello.is_set())
        receiver.NotificationWorker(self.root, pipe)._write_health(None)

        for plugins, source in (
            ({"load": {"paths": [str(entry)]}}, entry),
            ({"installs": {"plan-tracker": {"installPath": str(configured)}}}, configured),
        ):
            config.write_text(json.dumps({"plugins": plugins}))
            report = diagnostics.snapshot(self.root)
            self.assertEqual(report["configured_plugin_path"], str(source))
            self.assertEqual(report["configured_plugin_version"], "2.14.2")
            self.assertEqual(report["delivery"]["plugin_path"], str(loaded))
            self.assertEqual(report["delivery"]["plugin_version"], "2.15.0")

    def test_wake_auth_freshness_replay_and_empty_body(self):
        receiver = load_receiver()
        server = object.__new__(receiver.WakeServer)
        server.key = routes.wake_key(self.root, create=True)
        server.nonces = {}
        when = str(int(time.time()))
        nonce = "a" * 32
        signature = routes.wake_signature(server.key, when, nonce)
        self.assertFalse(server.authorize(when, nonce, "0" * 64))
        self.assertTrue(server.authorize(when, nonce, signature))
        self.assertFalse(server.authorize(when, nonce, signature))
        old = str(int(time.time()) - 90)
        self.assertFalse(server.authorize(old, nonce, routes.wake_signature(server.key, old, nonce)))
        wake = threading.Event()
        server.worker = types.SimpleNamespace(wake=wake)
        handler = object.__new__(receiver.WakeHandler)
        handler.server, handler.path = server, "/wake"
        handler.headers = {"Content-Length": "1"}
        errors = []
        handler.send_error = lambda code: errors.append(code)
        handler.do_POST()
        self.assertEqual(errors, [400])
        self.assertFalse(wake.is_set())


if __name__ == "__main__":
    unittest.main()
