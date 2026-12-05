# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""Isolated round-two probes. KNOWN means assertions document a deviation that is still there (not fixed on purpose)."""
import contextlib
import filecmp
import importlib.util
import io
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "round2_helpers", Path(__file__).resolve().parent / "test_robustness.py"
)
helpers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helpers)
gate = helpers.gate
evidence = helpers.evidence


class CopyEdges(gate.Fixture):
    def test_destination_symlink_is_replaced_without_touching_referent(self):
        src = self.session(gate.MAIN, "link", "source", age=60)
        referent = self.org(self.spare) / "referent.json"
        gate.write_json(referent, {"payload": "referent"})
        os.utime(referent, (gate.BASE_TIME, gate.BASE_TIME))
        before = gate.file_state(referent)
        dst = self.org(self.spare) / src.name
        dst.symlink_to(referent)

        out = self.b.sync(self.cs)

        self.assertEqual(out["changes"], 1)
        self.assertFalse(dst.is_symlink())
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.assertEqual(gate.file_state(referent), before)
        evidence("OK destination symlink", changes=1, still_link=False, referent_unchanged=True)

    def test_dangling_destination_symlink_stops_before_any_write(self):
        b = self.b
        src = self.session(gate.MAIN, "dangling", "source")
        dst = self.org(self.spare) / src.name
        missing = self.org(self.spare) / "missing.json"
        dst.symlink_to(missing)
        with patch.object(b, "write_session", wraps=b.write_session) as write:
            with self.assertRaises(FileNotFoundError):
                b.sync(self.cs)
            write.assert_not_called()
        self.assertTrue(dst.is_symlink())
        self.assertFalse(missing.exists())
        self.b.checked_copy(str(src), str(dst))
        self.assertFalse(dst.is_symlink())
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.assertFalse(missing.exists())
        evidence("KNOWN dangling destination symlink", sync_error="FileNotFoundError",
                 writes=0, standalone_checked_copy_replaced_link=True)

    def test_read_only_destination_does_not_change_target(self):
        src = self.session(gate.MAIN, "read_only", "source", age=60)
        dst = self.session(self.spare, "read_only", "old target")
        before = gate.file_state(dst)
        mode = dst.parent.stat().st_mode & 0o777
        dst.parent.chmod(0o500)
        try:
            with self.assertRaises(PermissionError) as error:
                self.b.checked_copy(str(src), str(dst))
        finally:
            dst.parent.chmod(mode)

        self.assertEqual(gate.file_state(dst), before)
        self.assertFalse(dst.with_suffix(".json.claude-b-tmp").exists())
        evidence("OK read-only directory", errno=error.exception.errno,
                 target_unchanged=True, temp_exists=False)

    def test_source_rewrite_after_read_stamps_old_bytes_with_old_mtime(self):
        b = self.b
        cs = self.cs
        src = self.session(gate.MAIN, "after_read", "read version", age=60)
        dst = self.session(self.spare, "after_read", "old target")
        read_mtime = src.stat().st_mtime_ns
        real_utime = os.utime
        done = []

        def change_before_utime(path, *args, **kwargs):
            if not done:
                done.append(1)
                self.assertEqual(Path(path).read_bytes(), src.read_bytes())
                self.session(gate.MAIN, "after_read", "rewritten after read", age=120)
            return real_utime(path, *args, **kwargs)

        with patch.object(os, "utime", side_effect=change_before_utime):
            first = b.sync(cs)
        self.assertEqual(json.loads(dst.read_bytes())["payload"], "read version")
        self.assertEqual(dst.stat().st_mtime_ns, read_mtime)  # the mtime of the bytes read
        self.assertLess(dst.stat().st_mtime_ns, src.stat().st_mtime_ns)
        second = b.sync(cs)
        self.assertEqual((first["changes"], second["changes"]), (1, 1))  # the rewrite is seen next time
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.notify.assert_not_called()
        evidence("OK changed after read", source_payload="rewritten after read",
                 first_target_payload="read version", mtime_of_read_bytes=True,
                 first_changes=1, retry_changes=1, notices=0)

    def test_source_rewrite_after_replace_is_seen_next_sync(self):
        src = self.session(gate.MAIN, "after_replace", "first version", age=60)
        dst = self.org(self.spare) / src.name
        self.assertEqual(self.b.sync(self.cs)["changes"], 1)
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.session(gate.MAIN, "after_replace", "second version", age=120)

        self.assertEqual(self.b.sync(self.cs)["changes"], 1)
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        evidence("OK changed after replace", next_changes=1, bytes_match=True)

    def test_large_valid_source_copies_and_reports_peak_rss(self):
        src = self.home / "large.json"
        dst = self.home / "large-copy.json"
        with src.open("wb") as file:
            file.write(b'{"payload":"')
            chunk = b"x" * (1024 * 1024)
            for _ in range(32):
                file.write(chunk)
            file.write(b'"}')
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

        self.b.checked_copy(str(src), str(dst))

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        self.assertTrue(filecmp.cmp(src, dst, shallow=False))
        self.assertFalse(dst.with_suffix(".json.claude-b-tmp").exists())
        self.assertEqual(src.stat().st_mtime_ns, dst.stat().st_mtime_ns)
        evidence("OK large JSON", bytes=src.stat().st_size, same_bytes=True,
                 rss_high_water_delta_bytes_darwin=peak - before)

    def test_partial_sync_is_reported_as_incomplete(self):
        b = self.b
        cs = self.cs
        valid = self.session(self.spare, "a_valid_first", "valid")  # D8 walks names in sorted order
        corrupt = self.session(gate.MAIN, "b_invalid_later", "invalid")
        corrupt.write_bytes(b"{")
        valid_dst = self.org(gate.MAIN) / valid.name
        corrupt_dst = self.org(self.spare) / corrupt.name
        with patch.object(b, "checked_copy", wraps=b.checked_copy) as copy:
            dry = b.sync(cs, dry=True)
            copy.assert_not_called()
        self.assertEqual(dry["changes"], 2)
        self.assertFalse(valid_dst.exists())

        with patch.object(cs, "backup"), patch.object(b, "state", return_value=False), \
                patch.object(b, "reopen", return_value=True):
            self.assertEqual(b.handle(cs, "A", False), (True, None))

        self.assertEqual(valid_dst.read_bytes(), valid.read_bytes())
        self.assertFalse(corrupt_dst.exists())
        messages = [c.args[0].replace(str(self.home), "<HOME>") for c in self.notify.call_args_list]
        self.assertIn("同步失败", messages[0])
        self.assertIn("同步没有完成", messages[1])
        self.assertIn("可能已同步了一部分", messages[1])
        self.assertNotIn("这次没有同步", messages[1])
        evidence("OK partial sync", first_file_committed=True, invalid_file_copied=False,
                 dry_run_changes=dry["changes"], dry_run_validated=0, notices=messages)


class ProcessEdges(gate.Fixture):
    def setUp(self):
        super().setUp()
        b = self.b
        self.real_states = b.states
        self.now = 1000
        self.running = {"A": True, "B": False}
        self.fake = gate.FakeLock(self.cs)
        self.enter(patch.object(self.cs, "lock", side_effect=self.fake.lock))
        self.enter(patch.object(self.cs, "backup"))
        self.enter(patch.object(b, "state", side_effect=lambda matcher:
                                self.running["A" if matcher is b.is_a_line else "B"]))
        self.states_from(self.running)
        self.enter(patch.object(b, "time", SimpleNamespace(time=lambda: self.now)))
        self.handle = self.enter(patch.object(b, "handle", wraps=b.handle))

    daemon = gate.DaemonFixture.daemon
    messages = gate.DaemonFixture.messages

    def trace_steps(self, d, a_states):
        trace = []
        for value in a_states:
            self.running["A"] = value
            d.step()
            trace.append(d.mem["A"][1])
            self.now += self.b.POLL
        return trace

    def simulate_open(self):
        def command(argv, **kwargs):
            self.assertEqual(argv[0], "/usr/bin/open")
            self.assertEqual(kwargs, {"check": True, "timeout": 60})
            self.running["A"] = True
            return subprocess.CompletedProcess(argv, 0)

        self.command.side_effect = command

    def test_normal_cmd_q_then_exit_before_next_sample(self):
        self.simulate_open()
        d = self.daemon()
        n = self.G // self.P  # samples counted 0 .. GRACE-POLL, then the one at GRACE
        first = self.trace_steps(d, [True] + [False] * (n + 1))
        self.assertEqual(first, [None] + [i * self.P for i in range(n)] + [None])
        self.assertEqual(d.mem["A"], (True, None))
        self.assertEqual(self.command.call_count, 1)

        # First reopen was seen in wait_for, but A is gone at the next main sample.
        second = self.trace_steps(d, [False] * (n + 1) + [True])
        self.assertEqual(second, [i * self.P for i in range(n)] + [None, None])
        self.assertEqual(self.command.call_count, 2)
        self.assertEqual(len(self.messages()), 2)
        self.assertTrue(all(msg.startswith("已重开 A。同步") for msg in self.messages()))
        evidence("OK normal Cmd-Q then next exit", first_gone=first, second_gone=second,
                 opens=2, notices=self.messages())

    def test_self_restart_after_success_resets_absence_clock(self):
        self.simulate_open()
        d = self.daemon()
        self.trace_steps(d, [True] + [False] * (self.G // self.P + 1))
        immediate = self.trace_steps(d, [False, True])
        self.assertEqual(immediate, [0, None])
        self.assertEqual(len(self.messages()), 2)  # reopen notice + M1 (gone=0 counts too)
        self.assertIn("A 关掉后很快又在运行了，后台进程这次没有同步", self.messages()[-1])
        short = self.trace_steps(d, [False, False, True])
        self.assertEqual(short, [0, self.P, None])
        self.assertEqual(self.command.call_count, 1)
        self.assertEqual(len(self.messages()), 3)
        self.assertIn("很快又在运行了", self.messages()[-1])
        evidence("OK self-restart after successful reopen", one_miss=immediate,
                 two_misses=short, opens=1, notices=self.messages())

    def test_ps_timeout_resets_absence_without_m1_false_positive(self):
        b = self.b
        d = self.daemon()
        argv = ["/bin/ps", "-axo", "args"]
        present = subprocess.CompletedProcess(argv, 0, f"ARGS\n{b.BIN}\n")
        absent = subprocess.CompletedProcess(argv, 0, "ARGS\n")
        unreadable = subprocess.TimeoutExpired(argv, 10)
        snapshots = [present, absent, absent, unreadable, present, absent, present,
                     absent, absent, present]
        self.command.side_effect = snapshots
        gone = []
        notices = []
        with patch.object(b, "states", self.real_states):
            for _ in snapshots:
                d.step()
                gone.append(d.mem["A"][1])
                notices.append(len(self.messages()))
                self.now += b.POLL
        self.assertEqual(gone, [None, 0, b.POLL, None, None, 0, None, 0, b.POLL, None])
        self.assertEqual(notices, [0] * 6 + [1, 1, 1, 2])  # back after gone 0 (step 7) and 3 (step 10)
        self.handle.assert_not_called()
        evidence("OK M1 with ps timeout", gone=gone, notices_per_step=notices,
                 actual_messages=self.messages())

    def test_no_m1_when_a_returns_after_grace_while_lock_was_busy(self):
        d = self.daemon()
        self.fake.busy_on = "all"
        absence = self.trace_steps(d, [True] + [False] * (self.G // self.P + 2))
        self.assertEqual(absence[-1], self.G + self.P)  # due at GRACE and at GRACE+POLL
        self.assertEqual(self.fake.enters, 2)
        self.trace_steps(d, [True])
        self.handle.assert_not_called()
        self.assertEqual(self.messages(), [])  # gone was GRACE+POLL >= GRACE: not "quickly back"
        evidence("OK no M1 after grace", last_confirmed_gone=self.G + self.P, notices=self.messages())

    def test_b_busy_counter_resets_on_confirmed_absence(self):
        d = self.daemon()
        self.fake.busy_on = "all"
        self.running["B"] = True
        self.trace_steps(d, [True] * (self.S // self.P - 1))
        self.assertEqual(d.b_busy, self.S - self.P)
        self.notify.assert_not_called()
        self.running["B"] = None  # unknown: keeps the count
        self.trace_steps(d, [True])
        self.assertEqual(d.b_busy, self.S - self.P)
        for value in (False, None):
            self.running["B"] = value
            self.trace_steps(d, [True])
        self.assertEqual(d.b_busy, 0)
        self.running["B"] = True
        self.trace_steps(d, [True])
        self.assertEqual(d.b_busy, self.P)
        self.assertEqual(self.messages(), [])
        evidence("OK B Busy counter reset", count_after_absence=0, now_counts=d.b_busy,
                 notices=self.messages())


class FailureEdges(gate.Fixture):
    def test_wait_for_timeout_exceeds_wall_clock_deadline(self):
        b = self.b
        elapsed = 0
        ps_calls = 0
        observed = []

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def command(argv, **kwargs):
            nonlocal ps_calls
            if argv[0] == "/usr/bin/open":
                self.assertEqual(kwargs, {"check": True, "timeout": 60})
                return subprocess.CompletedProcess(argv, 0)
            self.assertEqual(argv, ["/bin/ps", "-axo", "args"])
            self.assertEqual(kwargs["timeout"], 10)
            ps_calls += 1
            advance(kwargs["timeout"])
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        self.command.side_effect = command
        self.notify.side_effect = lambda msg, cs: observed.append((elapsed, msg))
        with patch.object(b.time, "sleep", side_effect=advance):
            self.assertFalse(b.reopen(self.cs, "A"))

        # one ps before `open` (is A back already?) plus 121 while waiting
        self.assertEqual((ps_calls, elapsed), (122, 1340))
        self.assertEqual(observed, [(1340, "A 120 秒内没有启动起来，请手动打开")])
        evidence("KNOWN restart wait wall time", ps_calls=ps_calls, elapsed_seconds=elapsed,
                 notices=observed)

    def test_toggle_pauses_when_engine_load_fails(self):
        b = self.b
        marker = Path(b.PAUSED)
        self.assertFalse(marker.exists())
        with patch.object(b, "load_cs", side_effect=FileNotFoundError("injected missing engine")):
            self.assertEqual(b.toggle(), 0)
        self.assertTrue(marker.exists())
        self.assertEqual(self.notify.call_count, 1)
        msg, cs = self.notify.call_args.args
        self.assertIsNone(cs)
        self.assertIn("已暂停", msg)
        self.assertIn("没写进 switch.log", msg)
        self.assertIn("injected missing engine", msg)
        evidence("OK toggle engine load failure", marker_created=True, notice=msg)

    def test_notification_nonzero_records_the_failure(self):
        argv = ["/usr/bin/osascript"]
        self.command.side_effect = subprocess.CalledProcessError(1, argv, b"", b"synthetic error")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            helpers.actual_notify()("synthetic notice", self.cs)
        log = Path(self.cs.LOG).read_text()
        lines = stderr.getvalue().splitlines()
        self.assertEqual(lines[0], "synthetic notice")
        self.assertTrue(lines[1].startswith("notification failed:"), lines)
        self.assertTrue(log.rstrip().endswith("claude-dual: synthetic notice"))
        self.assertIs(self.command.call_args.kwargs["check"], True)
        self.assertEqual(self.command.call_args.args[0][0], "/usr/bin/osascript")
        evidence("OK osascript nonzero", command_exit=1, message_logged=True,
                 notification_failure_printed=True)

    def test_owned_list_rejects_non_account_elements(self):
        gate.write_json(self.settings, {"owned": [{"account": self.spare}, 42]})
        bad = self.b.problems(self.cs)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("读不到 Claude Accounts 的设置", bad[0])
        with self.assertRaises(TypeError):  # what the engine itself would do with it
            self.cs.owned()
        evidence("OK malformed owned elements", problems=bad, engine_owned_error="TypeError")

    def test_unreadable_journal_counts_as_pending(self):
        b = self.b
        cs = self.cs
        src = self.session(gate.MAIN, "pending_guard", "A session")
        dst = self.org(self.spare) / src.name
        self.pending()

        read = open

        def reject_journal(path, *args, **kwargs):
            if os.fspath(path) == cs.JOURNAL:
                raise PermissionError("injected journal read denial")
            return read(path, *args, **kwargs)

        fake_lock = gate.FakeLock(cs)
        with patch.object(b, "state", return_value=False), patch.object(cs, "lock", side_effect=fake_lock.lock), \
                patch.object(b, "load_cs", return_value=cs), patch.object(cs, "backup") as backup, \
                patch.object(b, "reopen", return_value=True) as reopen:
            self.assertEqual(b.cmd_open_b(), 1)
            self.assertFalse(dst.exists())
            backup.assert_not_called()
            reopen.assert_not_called()

            for kind in ("permission denied", "truncated JSON"):
                with self.subTest(kind=kind), contextlib.ExitStack() as stack:
                    self.notify.reset_mock()
                    if kind == "permission denied":
                        stack.enter_context(patch("builtins.open", side_effect=reject_journal))
                    else:
                        Path(cs.JOURNAL).write_bytes(b'{"op":"switch","step":')
                    self.assertIsNone(cs.pending())
                    self.assertEqual(b.cmd_open_b(), 1)
                    self.assertFalse(dst.exists())
                    backup.assert_not_called()
                    reopen.assert_not_called()
                    self.assertEqual(self.notify.call_count, 1)
                    self.assertIn("没做完的切换", self.notify.call_args.args[0])
                    evidence("OK unreadable switch journal", kind=kind, pending=None,
                             open_b_exit=1, backup_calls=0, copies=0, notices=1)


if __name__ == "__main__":
    if sys.argv[1:2] == [gate.PROBE]:
        assert (Path.home() / gate.PROBE).is_file()
        del sys.argv[1]
        unittest.main()
    else:
        with tempfile.TemporaryDirectory(prefix="claude-b-round2-") as directory:
            home = str(Path(directory).resolve())
            (Path(home) / gate.PROBE).touch()
            result = subprocess.run(
                ["/usr/bin/python3", "-IB", "-W", "ignore::ResourceWarning",
                 str(Path(__file__).resolve()), gate.PROBE, *sys.argv[1:]], cwd=home,
                env={"HOME": home, "TMPDIR": home, "PATH": "/usr/bin:/bin",
                     "CLAUDE_SWITCH_TEST": "1", "CLAUDE_SWITCH_SRC": gate.SWITCH_SRC},
            )
        sys.exit(result.returncode)
