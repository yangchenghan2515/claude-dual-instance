# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""Audit probes. 'REPRO' lines describe verified deviations in the snapshot."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

GATE = Path(__file__).resolve().parent / "test_claude_b.py"
spec = importlib.util.spec_from_file_location("existing_gate", GATE)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def evidence(label, **values):
    print(f"{label} {json.dumps(values, ensure_ascii=False)}", flush=True)


def actual_notify():
    spec = importlib.util.spec_from_file_location("notification_launcher", gate.ROOT / "claude_dual.py")
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    return launcher.notify


class SyncInputs(gate.Fixture):
    def backup_sync(self):
        with patch.object(self.cs, "backup") as backup:
            result = self.b.backup_sync(self.cs)
        backup.assert_called_once_with(2)
        return result

    def messages(self):
        return [c.args[0] for c in self.notify.call_args_list]

    def test_invalid_a_configs_stop_and_notify(self):
        config = self.a / "config.json"
        self.session(gate.MAIN, "from_a", "valid")
        self.session(self.spare, "from_b", "valid")
        before = gate.tree_state(self.sess)
        for name, content in (("missing", None), ("not-json", "{!"),
                              ("B account", json.dumps({"lastKnownAccountUuid": self.spare}))):
            with self.subTest(name=name):
                if content is None:
                    config.unlink()
                else:
                    config.write_text(content)
                self.notify.reset_mock()
                with patch.object(self.cs, "sync_sessions", wraps=self.cs.sync_sessions) as engine:
                    self.assertIsNone(self.backup_sync())
                engine.assert_not_called()
                self.assertEqual(gate.tree_state(self.sess), before)
                self.assertEqual(len(self.messages()), 1)
                self.assertIn("同步失败", self.messages()[0])
                evidence("OK invalid A", case=name, notice=self.messages()[0], store_unchanged=True)

    def test_missing_b_folder_stops_and_notifies(self):
        self.session(gate.MAIN, "from_a", "valid")
        shutil.rmtree(self.sess / self.spare)
        before = gate.tree_state(self.sess)
        self.assertIsNone(self.backup_sync())
        self.assertEqual(gate.tree_state(self.sess), before)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("sync did not cover both accounts", self.messages()[0])
        evidence("OK missing B", notice=self.messages()[0], store_unchanged=True)

    def test_older_bad_json_stops_the_sync_d8(self):
        # D8 reads both copies to merge them, so a bad copy on either side stops the sync
        old = self.session(gate.MAIN, "same", "old")
        old.write_bytes(b"{broken")
        os.utime(old, (gate.BASE_TIME, gate.BASE_TIME))
        new = self.session(self.spare, "same", "valid", 20)
        before = gate.tree_state(self.sess)
        self.assertIsNone(self.backup_sync())
        self.assertEqual(gate.tree_state(self.sess), before)
        self.assertIn("不是有效的 JSON", self.messages()[0])
        evidence("OK older bad JSON stops (D8)", notice=self.messages())

    def test_newer_corrupt_copy_does_not_overwrite_valid_json(self):
        a = self.session(gate.MAIN, "same", "valid")
        bad = self.session(self.spare, "same", "placeholder")
        bad.write_bytes(b"{broken")
        os.utime(bad, (gate.BASE_TIME + 20, gate.BASE_TIME + 20))
        before = a.read_bytes()
        self.assertIsNone(self.backup_sync())
        self.assertEqual(a.read_bytes(), before)
        json.loads(a.read_bytes())
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("同步失败", self.messages()[0])
        self.assertIn("不是有效的 JSON", self.messages()[0])
        self.assertEqual(list(self.sess.rglob("*.claude-b-tmp")), [])
        self.assertIs(self.cs.shutil, shutil)
        evidence("OK newer corrupt copy", A_json_valid=True, notice=self.messages())

    def test_tombstone_suppresses_missing_copy_but_does_not_protect_existing_copy(self):
        self.tombstone(gate.MAIN, "missing")
        self.session(self.spare, "missing", "kept in B")
        self.tombstone(gate.MAIN, "existing")
        old = self.session(gate.MAIN, "existing", "older file with tombstone")
        new = self.session(self.spare, "existing", "newer file", 20)
        before = {p: gate.file_state(p) for p in self.sess.rglob("deleted_*")}
        self.assertEqual(self.backup_sync(), {"A": 0, "B": 0})
        self.assertFalse((self.org(gate.MAIN) / "local_missing.json").exists())
        self.assertEqual(old.read_bytes(), new.read_bytes())
        self.assertEqual({p: gate.file_state(p) for p in self.sess.rglob("deleted_*")}, before)
        self.notify.assert_not_called()
        evidence("OK tombstone engine rule", missing_copy_stayed_missing=True,
                 existing_copy_updated=True, tombstones_unchanged=True, notice=self.messages())

    def test_copy_error_leaves_target_unchanged_and_retry_succeeds(self):
        a = self.session(gate.MAIN, "same", "valid", 20)
        b = self.session(self.spare, "same", "prior valid", 0)
        prior = b.read_bytes()

        with patch.object(os, "utime", side_effect=OSError("injected write failure")):
            self.assertIsNone(self.backup_sync())
        self.assertEqual(b.read_bytes(), prior)
        self.assertEqual(list(self.sess.rglob("*.claude-b-tmp")), [])
        self.assertIs(self.cs.shutil, shutil)
        failure = self.messages()[0]
        self.assertIn("同步失败", failure)
        self.notify.reset_mock()
        self.assertEqual(self.backup_sync(), {"A": 0, "B": 0})
        self.assertEqual(b.read_bytes(), a.read_bytes())
        self.notify.assert_not_called()
        evidence("OK partial copy", first_notice=failure, B_unchanged=True,
                 retry_notice=self.messages())


class InstanceFlows(gate.Fixture):
    def setUp(self):
        super().setUp()
        self.fake = gate.FakeLock(self.cs)
        self.running = {"A": True, "B": False}
        self.enter(patch.object(self.cs, "lock", side_effect=self.fake.lock))
        self.backup = self.enter(patch.object(self.cs, "backup"))
        self.enter(patch.object(self.b, "load_cs", return_value=self.cs))
        self.enter(patch.object(self.b, "state", side_effect=lambda pred:
                                self.running["A" if pred is self.b.is_a_line else "B"]))
        self.states_from(self.running)
        self.clone = f"{self.home}/Library/Application Support/Claude-B-app/18.19841.1/Claude.app"
        self.enter(patch.object(self.b, "ensure_b_app", return_value=self.clone))

    def test_b_reopen_keeps_same_lock(self):
        b = self.b
        d = b.Daemon()
        d.cs = self.cs
        d.mem["B"] = (True, self.G - self.P)
        d.hold()
        original_lock = d.lock

        def open_b(argv, **kwargs):
            self.assertEqual(argv, ["/usr/bin/open", "-n", "-a", self.clone, "--args", b.FLAG])
            self.assertEqual(kwargs, {"check": True, "timeout": 60})
            self.running["B"] = True
            return subprocess.CompletedProcess(argv, 0)

        self.command.side_effect = open_b
        with patch.object(d, "daily_backup"):
            d.step()
            self.assertIs(d.lock, original_lock)
            self.assertEqual(d.mem["B"], (True, None))  # reopened: seen stays True
            d.step()
        self.command.assert_called_once()
        self.assertEqual(d.mem["B"], (True, None))
        self.assertIs(d.lock, original_lock)
        self.assertEqual((self.fake.enters, self.fake.exits), (1, 0))
        notice = self.notify.call_args.args[0]
        self.assertIn("已重开 Claude B", notice)
        evidence("OK B real handle/reopen", lock_enters=1, lock_exits=0, notice=notice)

    def test_successful_a_restart_keeps_follow_up_exit_during_b_wait(self):
        b = self.b
        d = b.Daemon()
        d.cs = self.cs
        d.mem = {"A": (True, self.G - self.P), "B": (True, self.G - self.P)}
        self.running.update(A=False, B=False)
        wait_results = []

        def fake_open(argv, **kwargs):
            if "--args" not in argv:
                self.running["A"] = True
            return subprocess.CompletedProcess(argv, 0)

        def fake_wait(pred, seconds):
            started = pred()
            wait_results.append(started)
            if not started:
                # A exits again while the serial B launch is waiting for its deadline.
                self.running["A"] = False
            return started

        self.command.side_effect = fake_open
        with patch.object(d, "daily_backup"), patch.object(b, "wait_for", side_effect=fake_wait):
            d.step()
            first_mem = d.mem["A"]
            self.assertEqual(self.command.call_count, 2)
            counts = []
            for _ in range(self.G // self.P + 1):
                d.step()
                counts.append(d.mem["A"][1])
        self.assertEqual(wait_results, [True, False, True])
        self.assertEqual(first_mem, (True, None))
        self.assertEqual(counts, [i * self.P for i in range(self.G // self.P)] + [None])  # counted from 0, handled at GRACE
        self.assertEqual(self.command.call_count, 3)  # A, B, then A once more
        self.assertIn("已重开 A", self.notify.call_args_list[0].args[0])
        evidence("OK second A exit counted", A_started=True, A_mem_after_success=first_mem,
                 subsequent_rounds=8, extra_A_opens=1)

    def test_open_b_rejected_before_any_write(self):
        self.pending()
        a = self.session(gate.MAIN, "only_a", "valid")
        target = self.org(self.spare) / a.name
        self.assertFalse(target.exists())
        self.assertEqual(self.b.cmd_open_b(), 1)
        self.backup.assert_not_called()
        self.command.assert_not_called()
        self.assertFalse(target.exists())
        self.assertEqual((self.fake.enters, self.fake.exits), (1, 1))
        notice = self.notify.call_args.args[0]
        self.assertIn("没做完的切换", notice)
        evidence("OK open-b preflight order", exit_code=1, backup=0,
                 B_session_written=False, open_calls=0, notice=notice)

    def test_running_b_open_nonzero_returns_failure(self):
        self.running["B"] = True
        with patch.object(self.b, "bring_to_front", return_value=1):
            result = self.b.cmd_open_b()
        self.assertEqual(result, 1)
        self.backup.assert_not_called()
        evidence("OK running B open", front=1, command_exit=result)

    def test_toggle_notification_reaches_switch_log(self):
        self.command.side_effect = None
        self.command.return_value = subprocess.CompletedProcess([], 0)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(self.b, "notify", actual_notify()):
            self.assertEqual(self.b.toggle(), 0)
            self.assertTrue(Path(self.b.PAUSED).exists())
            self.assertEqual(self.b.toggle(), 0)
            self.assertFalse(Path(self.b.PAUSED).exists())
        self.assertEqual(self.command.call_count, 2)
        self.assertTrue(all(c.args[0][0] == "/usr/bin/osascript" for c in self.command.call_args_list))
        self.assertIn("已暂停", err.getvalue())
        self.assertIn("已恢复", err.getvalue())
        log = Path(self.cs.LOG).read_text()
        self.assertIn("claude-dual: 已暂停", log)
        self.assertIn("claude-dual: 已恢复", log)
        evidence("OK toggle log", notifier_calls=2, stderr_lines=len(err.getvalue().splitlines()),
                 switch_log_exists=True)

    def test_unreadable_settings_fail_exclusion(self):
        gate.write_json(self.settings, {"owned": [self.spare]})
        self.assertTrue(self.b.exclusion_problems(self.cs))
        with patch("builtins.open", side_effect=self.permission_gate(open)):
            problems = self.b.problems(self.cs)
            owned = self.cs.settings()["owned"]
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("读不到 Claude Accounts 的设置", problems[0])
        self.assertEqual(owned, [])  # the engine itself still falls back to defaults
        evidence("OK unreadable settings", underlying_owned_B=True,
                 effective_owned=owned, preflight_problems=problems)

    def permission_gate(self, real_open):
        def checked_open(path, *args, **kwargs):
            if os.fspath(path) == str(self.settings):
                raise PermissionError("injected unreadable settings")
            return real_open(path, *args, **kwargs)
        return checked_open


class LoopFlows(gate.DaemonFixture):
    Stop = gate.DaemonLoopTests.Stop
    loop = gate.DaemonLoopTests.loop

    def test_loop_recovers_across_step_seams(self):
        b = self.b
        for seam, when in (("load_cs", "before"), ("states", "before"), ("decide", "before"),
                           ("hold", "after"), ("daily_backup", "after"),
                           ("release", "after"), ("check", "after")):
            with self.subTest(seam=seam), contextlib.ExitStack() as stack:
                self.notify.reset_mock()
                self.fake = gate.FakeLock(self.cs)
                self.cs.lock.side_effect = self.fake.lock
                d = self.daemon()
                base = self.G - 3 * self.P  # not due, and still not due after two more samples
                d.mem["A"] = (True, base)
                self.running.update(A=False, B=seam in ("hold", "daily_backup"))
                if seam == "load_cs":
                    d.cs = None
                    target, real = b, lambda: self.cs
                elif seam in ("states", "decide"):
                    target, real = b, getattr(b, seam)
                else:
                    target, real = d, getattr(d, seam)
                if seam == "release":
                    d.hold()
                count = 0

                def fail_once(*args, **kwargs):
                    nonlocal count
                    count += 1
                    if count == 1:
                        raise OSError(f"injected {seam}")
                    return real(*args, **kwargs)

                stack.enter_context(patch.object(target, seam, side_effect=fail_once))
                seen_between_rounds = []
                self.loop([lambda: seen_between_rounds.append(d.mem["A"])], d)
                self.assertEqual(seen_between_rounds, [(True, base if when == "before" else base + self.P)])
                self.assertEqual(d.mem["A"], (True, base + self.P if when == "before" else base + 2 * self.P))
                self.assertGreater(count, 1)
                self.assertEqual(len(self.messages()), 1)
                self.assertIn(f"injected {seam}", self.messages()[0])
                evidence("OK loop recovered", seam=seam, A_before=seen_between_rounds[0],
                         A_after=d.mem["A"], notice_count=len(self.messages()))

    def test_both_due_processed_a_then_b(self):
        d = self.daemon()
        self.running.update(A=False, B=False)
        d.mem = {"A": (True, self.G - self.P), "B": (True, self.G - self.P)}
        d.step()
        self.assertEqual(self.handle.call_args_list, [
            call(self.cs, "A", False), call(self.cs, "B", False),
        ])
        self.assertEqual((self.fake.enters, self.fake.exits), (1, 1))
        evidence("OK simultaneous due", order=["A", "B"], lock=(1, 1))

    def test_nonbusy_lock_exception_notifies_once_and_stops_retrying(self):
        d = self.daemon()
        self.running["A"] = False
        d.mem["A"] = (True, self.G - self.P)
        with patch.object(d, "hold", side_effect=PermissionError("injected lock OSError")) as hold:
            self.loop([lambda: None, lambda: None], d)
        self.assertEqual(hold.call_count, 1)
        self.assertEqual(d.mem["A"], (False, None))
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("拿不到 claude-switch 的锁", self.messages()[0])
        self.handle.assert_not_called()
        evidence("OK non-Busy lock error", hold_calls=1, A_mem=d.mem["A"],
                 handle_calls=0, notices=self.messages())

    def test_running_b_busy_alerts_after_stuck(self):
        d = self.daemon()
        self.fake.busy_on = "all"
        self.running["B"] = True
        steps = self.S // self.P + 8  # the alert comes at STUCK seconds, 8 samples to spare
        for _ in range(steps):
            d.step()
            self.now += self.b.POLL
        self.assertEqual(self.fake.enters, steps)
        self.assertIsNone(d.lock)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("5 分钟以上拿不到 claude-switch 的锁", self.messages()[0])
        evidence("OK B running warned", busy_attempts=108, seconds=324,
                 held=False, notices=self.messages())

    def test_failed_exclusion_check_is_retried_next_round(self):
        d = self.daemon()
        with patch.object(self.b, "exclusion_problems",
                          side_effect=[OSError("injected exclusions error"), ["fixture problem"]]) as check:
            self.loop([lambda: None], d)
            self.assertEqual(check.call_count, 2)
        self.assertIsNotNone(d.checked)
        self.assertEqual(len(self.messages()), 2)
        evidence("OK exclusion error", next_round_rechecked=True, notices=self.messages())

    def test_notification_oserror_does_not_exit_daemon(self):
        d = self.daemon()
        d.mem["A"] = (True, self.G - self.P)
        self.running["A"] = False
        self.handle.side_effect = RuntimeError("injected handle failure")
        self.command.side_effect = OSError("injected osascript spawn failure")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(self.b, "notify", actual_notify()):
            self.loop([lambda: None], d)  # loop() itself asserts that only Stop ends it
        self.assertEqual(self.command.call_count, 1)
        self.assertEqual(d.mem["A"], (False, None))
        self.assertIn("injected handle failure", err.getvalue())
        self.assertIn("notification failed", err.getvalue())
        log = Path(self.cs.LOG).read_text()
        self.assertIn("injected handle failure", log)
        evidence("OK notifier spawn error", notifier_calls=1, poll_resumed=True,
                 A_mem=d.mem["A"], stderr=err.getvalue())


class ProcessInputs(gate.Fixture):
    def test_step_uses_one_ps_snapshot(self):
        b = self.b
        self.command.side_effect = [
            subprocess.CompletedProcess([], 0, f"ARGS\n{b.BIN}\n{b.BIN} {b.FLAG}\n"),
        ]
        d = b.Daemon()
        d.cs = self.cs
        with patch.object(self.cs, "lock", side_effect=self.cs.Busy("fixture busy")):
            d.step()
        self.assertEqual(self.command.call_count, 1)
        self.assertEqual(d.mem, {"A": (True, None), "B": (True, None)})
        evidence("OK one ps sample", ps_calls=1, remembered_both=True)

    def test_process_line_matrix(self):
        b = self.b
        for label, line, wanted in (
            ("binary prefix", f"{b.BIN}-other {b.FLAG}", (False, False)),
            ("helper marker", f"{b.BIN} --type=gpu-process {b.FLAG}", (False, False)),
            ("other directory", f"{b.BIN} --user-data-dir={b.APP_B}2", (False, False)),
            ("glued flag as value", f"{b.BIN} --trace-label={b.FLAG}", (True, False)),
            ("exact A path", f"{b.BIN} --user-data-dir={b.APP_A}", (True, False)),
            ("exact B path with next switch", f"{b.BIN} {b.FLAG} --another", (False, True)),
            ("space suffix on other directory", f"{b.BIN} {b.FLAG} alternate", (False, True)),
            ("duplicate overrides A path", f"{b.BIN} --user-data-dir={b.APP_A} {b.FLAG}", (True, True)),
        ):
            with self.subTest(label=label):
                result = b.is_a_line(line), b.is_b_line(line)
                self.assertEqual(result, wanted)
                evidence("PROCESS", case=label, A=result[0], B=result[1])


if __name__ == "__main__":
    if sys.argv[1:2] == [gate.PROBE]:
        assert (Path.home() / gate.PROBE).is_file()
        del sys.argv[1]
        unittest.main()
    else:
        with tempfile.TemporaryDirectory(prefix="claude-b-audit-") as directory:
            home = str(Path(directory).resolve())
            (Path(home) / gate.PROBE).touch()
            result = subprocess.run(
                ["/usr/bin/python3", "-IB", "-W", "ignore::ResourceWarning",
                 str(Path(__file__).resolve()), gate.PROBE, *sys.argv[1:]],
                cwd=home, env={"HOME": home, "TMPDIR": home, "PATH": "/usr/bin:/bin",
                               "CLAUDE_SWITCH_TEST": "1", "CLAUDE_SWITCH_SRC": gate.SWITCH_SRC},
            )
        sys.exit(result.returncode)
