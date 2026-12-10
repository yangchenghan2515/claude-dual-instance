# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for claude_dual.py. Run: /usr/bin/python3 -IB tests/test_claude_b.py -v

Needs the claude-switch engine of Claude Accounts (not shipped here): ~/.local/bin/claude-switch,
or set CLAUDE_SWITCH_SRC to another copy (for example engine/claude-switch of a checkout).
Each test copies it into a temporary HOME; no real Claude data is read or written."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

ROOT = Path(__file__).resolve().parents[1]
MAIN = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
SPARE = "33333333-3333-4333-8333-333333333333"  # account B in the fixture
SWITCH_SRC = os.path.realpath(os.environ.get("CLAUDE_SWITCH_SRC")
                              or os.path.expanduser("~/.local/bin/claude-switch"))
if not os.path.isfile(SWITCH_SRC):
    sys.exit(f"claude-switch not found at {SWITCH_SRC}: install Claude Accounts, "
             "or set CLAUDE_SWITCH_SRC to its engine/claude-switch")
BASE_TIME = 1_700_000_000
PROBE = "--temporary-probe-home"
NO_NAMES = {"mtime": [], "forks": [], "busy": [], "dups": []}  # the name lists sync() returns (D8)
CLONE_APP = "{}/Library/Application Support/Claude-B-app/18.19841.1/Claude.app"


def write_json(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


def file_state(path):
    stat = path.stat()
    return path.read_bytes(), stat.st_ino, stat.st_mtime_ns


def tree_state(root):
    state = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root)
        if path.is_symlink():
            state[name] = ("link", os.readlink(path))
        elif path.is_file():
            state[name] = file_state(path)
        else:
            state[name] = ("dir",)
    return state


class Fixture(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enter(tempfile.TemporaryDirectory(
            prefix="fixture ", dir=os.environ["HOME"])))
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "CLAUDE_SWITCH_TEST": "1"}
        self.enter(patch.dict(os.environ, env, clear=True))
        self.addCleanup(os.umask, os.umask(0o077))
        self.command = self.enter(patch.object(
            subprocess, "run", side_effect=AssertionError("unexpected subprocess")))
        config = self.home / ".config" / "claude-dual" / "config.json"
        config.parent.mkdir(parents=True)
        write_json(config, {"b_account": SPARE, "lang": "zh"})  # the assertions below match the zh texts
        spec = importlib.util.spec_from_file_location("launcher_snapshot", ROOT / "claude_dual.py")
        self.b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.b)
        self.notify = self.enter(patch.object(self.b, "notify"))
        self.a, self.alt = Path(self.b.APP_A), Path(self.b.APP_B)
        self.sess = self.a / "claude-code-sessions"
        self.alt.mkdir(parents=True)
        self.link = self.alt / self.sess.name
        self.link.symlink_to(self.sess, target_is_directory=True)
        self.spare = self.b.B_ACC
        self.accounts = (MAIN, self.spare, OTHER)
        self.schedules = {}
        for account in self.accounts:
            folder = self.org(account)
            folder.mkdir(parents=True)
            schedule = folder / "scheduled-tasks.json"
            write_json(schedule, {"scheduledTasks": [] if account == self.spare else
                                  [{"id": account, "enabled": True}], "sentinel": account})
            self.schedules[account] = schedule
        write_json(self.a / "config.json", {"lastKnownAccountUuid": MAIN, "prefs": "keep A"})
        write_json(self.alt / "config.json",
                   {"lastKnownAccountUuid": self.spare, "prefs": "keep B"})
        (self.a / "Cookies").write_bytes(b"A cookie sentinel")
        (self.alt / "Cookies").write_bytes(b"old B cookie")
        self.switcher = self.a.parent / "Claude Account Switcher"
        self.settings = self.switcher / "settings.json"
        self.profile = self.switcher / "profiles" / self.spare
        self.profile.mkdir(parents=True)
        self.settings.write_text('{ "owned": ["' + MAIN + '", "' + OTHER + '"], "backupKeep": 2 }\n')
        (self.profile / "Cookies").write_bytes(b"saved B cookie")
        write_json(self.profile / "config-keys.json", {
            "lastKnownAccountUuid": self.spare, "oauth:tokenCacheV2": "fake token",
        })
        engine = Path(self.b.SWITCH)
        engine.parent.mkdir(parents=True)
        shutil.copy2(SWITCH_SRC, engine)
        self.cs = self.b.load_cs()
        self.assertEqual(Path(self.cs.APP), self.a)
        self.assertEqual(Path(self.cs.BASE), self.switcher)
        for name in ("quit_claude", "open_claude", "claude_running"):
            self.enter(patch.object(self.cs, name, side_effect=AssertionError(name)))

    @property
    def P(self):
        return self.b.POLL  # seconds between samples, read from the module under test

    @property
    def G(self):
        return self.b.GRACE

    @property
    def S(self):
        return self.b.STUCK

    def enter(self, context):
        result = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        return result

    def org(self, account, name="org"):
        return self.sess / account / name

    def session(self, account, key, payload, age=0, org="org"):
        folder = self.org(account, org)
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / f"local_{key}.json"
        write_json(file, {"payload": payload})
        os.utime(file, (BASE_TIME + age, BASE_TIME + age))
        return file

    def tombstone(self, account, key):
        (self.org(account) / f"deleted_{key}").write_bytes(b"")

    def pending(self):
        write_json(self.switcher / "journal.json", {"op": "switch", "step": "saved"})

    def pause(self):
        Path(self.b.PAUSED).touch()

    def states_from(self, running):
        """patch b.states so that it reads `running` ({"A": .., "B": ..}) at call time."""
        return self.enter(patch.object(self.b, "states", side_effect=lambda: dict(running)))


class PreflightTests(Fixture):
    def test_problems_valid(self):
        self.assertEqual(self.b.problems(self.cs), [])
        self.assertEqual(self.b.exclusion_problems(self.cs), [])

    def test_problems_reports_each_bad_state(self):
        def wrong_link():
            self.link.unlink()
            self.link.symlink_to(self.org(OTHER))

        config_a = self.a / "config.json"
        config_b = self.alt / "config.json"
        schedule = self.schedules[self.spare]
        second_org = self.org(self.spare, "second-org")
        second_org.mkdir()
        second_schedule = second_org / schedule.name

        cases = (
            ("missing link", self.link.unlink, "软链"),
            ("wrong link", wrong_link, "软链"),
            ("nonempty task list in second org",
             lambda: write_json(second_schedule, {"scheduledTasks": [{"id": "B task"}]}),
             "B 账号的定时任务表不是空的"),
            ("invalid task list", lambda: schedule.write_bytes(b"{ bad json"),
             "B 账号的定时任务表不是空的"),
            ("unreadable task list", lambda: schedule.chmod(0o000),
             "B 账号的定时任务表不是空的"),
            ("spare marked mine", lambda: write_json(self.settings, {"owned": [self.spare]}), "mine"),
            ("A signed in as B",
             lambda: write_json(config_a, {"lastKnownAccountUuid": self.spare}), "A 登录的是 B 账号"),
            ("A config missing", config_a.unlink, "读不到 A 登录的账号"),
            ("A config unreadable JSON", lambda: config_a.write_bytes(b"broken"),
             "读不到 A 登录的账号"),
            ("A account absent", lambda: write_json(config_a, {}), "读不到 A 登录的账号"),
            ("B signed in as another account",
             lambda: write_json(config_b, {"lastKnownAccountUuid": OTHER}), "Claude B 登录的不是 B 账号"),
            ("unfinished switch", self.pending, "没做完的切换"),
        )
        originals = {p: p.read_bytes() for p in (config_a, config_b, schedule, self.settings)}
        for label, change, expected in cases:
            with self.subTest(label=label):
                change()
                try:
                    problems = self.b.problems(self.cs)
                    self.assertEqual(len(problems), 1, problems)
                    self.assertIn(expected, problems[0])
                finally:
                    schedule.chmod(0o600)
                    for path, content in originals.items():
                        path.write_bytes(content)
                    if self.link.is_symlink():
                        self.link.unlink()
                    self.link.symlink_to(self.sess)
                    for path in (second_schedule, self.switcher / "journal.json"):
                        path.unlink(missing_ok=True)

    def test_exclusion_problems_is_the_task_owned_and_account_subset_of_problems(self):
        config_a = self.a / "config.json"
        schedule = self.schedules[self.spare]
        exclusion_cases = (
            ("nonempty task list", lambda: write_json(schedule, {"scheduledTasks": [{"id": "x"}]}),
             "定时任务表不是空的"),
            ("spare marked mine", lambda: write_json(self.settings, {"owned": [self.spare]}), "mine"),
            ("A signed in as B",
             lambda: write_json(config_a, {"lastKnownAccountUuid": self.spare}), "A 登录的是 B 账号"),
            ("A account unknown", config_a.unlink, "读不到 A 登录的账号"),
        )
        originals = {p: p.read_bytes() for p in (config_a, schedule, self.settings)}
        for label, change, expected in exclusion_cases:
            with self.subTest(label=label):
                change()
                try:
                    excl = self.b.exclusion_problems(self.cs)
                    self.assertEqual(len(excl), 1, excl)
                    self.assertIn(expected, excl[0])
                    self.assertTrue(set(excl) <= set(self.b.problems(self.cs)))
                finally:
                    for path, content in originals.items():
                        path.write_bytes(content)
        # link, B login and unfinished switch are in problems() only
        for label, change in (("missing link", self.link.unlink), ("unfinished switch", self.pending),
                              ("B other account",
                               lambda: write_json(self.alt / "config.json", {"lastKnownAccountUuid": OTHER}))):
            with self.subTest(label=label):
                change()
                self.assertEqual(self.b.exclusion_problems(self.cs), [])
                self.assertTrue(self.b.problems(self.cs))
                (self.switcher / "journal.json").unlink(missing_ok=True)
                if not self.link.is_symlink():
                    self.link.symlink_to(self.sess)
                write_json(self.alt / "config.json", {"lastKnownAccountUuid": self.spare})

    def test_install_login_targets_only_b(self):
        self.pause()
        before = tree_state(self.a)
        profile_before = tree_state(self.profile)
        with patch.object(self.b, "b_running", return_value=False), contextlib.redirect_stdout(io.StringIO()) as out:
            self.b.install_login()
        self.assertEqual(out.getvalue(), "ok\n")
        self.assertEqual((self.alt / "Cookies").read_bytes(), b"saved B cookie")
        self.assertEqual(json.loads((self.alt / "config.json").read_text()), {
            "lastKnownAccountUuid": self.spare, "oauth:tokenCacheV2": "fake token", "prefs": "keep B",
        })
        self.assertEqual(self.link.resolve(), self.sess.resolve())
        self.assertEqual(tree_state(self.a), before)
        self.assertEqual(tree_state(self.profile), profile_before)

    def test_install_login_refuses_before_touching_either_app(self):
        self.pause()
        for label, changes, expected in (
            ("engine points to A", {"load_cs": lambda: self.cs}, r"/Claude$"),
            ("B running", {"b_running": lambda: True}, "quit Claude B first"),
            ("no Cookies", {}, "no saved login"),
            ("no saved profile directory", {}, "no saved login"),
        ):
            with self.subTest(label=label):
                if label == "no Cookies":
                    (self.profile / "Cookies").unlink()
                elif label == "no saved profile directory":
                    shutil.rmtree(self.profile)
                methods = {"b_running": lambda: False, **changes}
                before = tree_state(self.a), tree_state(self.alt)
                with patch.multiple(self.b, **methods), patch.object(self.cs, "load_login") as load_login:
                    with self.assertRaisesRegex(AssertionError, expected):
                        self.b.install_login()
                load_login.assert_not_called()
                self.assertEqual((tree_state(self.a), tree_state(self.alt)), before)

    def test_install_login_refuses_when_not_paused(self):
        before = tree_state(self.a), tree_state(self.alt)
        self.assertFalse(Path(self.b.PAUSED).exists())
        with patch.object(self.b, "b_running", return_value=False) as running, \
                patch.object(self.cs, "load_login") as load_login:
            with self.assertRaisesRegex(AssertionError, "pause first"):
                self.b.install_login()
        running.assert_not_called()
        load_login.assert_not_called()
        self.assertEqual((tree_state(self.a), tree_state(self.alt)), before)

    def test_install_login_rejects_b_directory_aliasing_a(self):
        before = tree_state(self.a)
        shutil.rmtree(self.alt)
        self.alt.symlink_to(self.a, target_is_directory=True)
        with patch.object(self.b, "b_running", return_value=False) as running:
            with self.assertRaisesRegex(AssertionError, r"/Claude-B$"):
                self.b.install_login()
        running.assert_not_called()
        self.assertEqual(tree_state(self.a), before)


class SyncTests(Fixture):
    def test_sync_checks_both_directions_and_preserves_other_files(self):
        a_only = self.session(MAIN, "a_only", "A source")
        b_only = self.session(self.spare, "b_only", "B source")
        a_new = self.session(MAIN, "a_new", "A newer", 20)
        b_old = self.session(self.spare, "a_new", "B older")
        b_new = self.session(self.spare, "b_new", "B newer", 30)
        a_old = self.session(MAIN, "b_new", "A older")
        self.session(OTHER, "a_only", "third account is newest", 90)
        self.session(OTHER, "foreign", "third only")
        a_deleted = self.session(MAIN, "gone_by_b", "A kept copy")
        b_deleted = self.session(self.spare, "gone_by_a", "B kept copy")
        self.tombstone(MAIN, "gone_by_a")
        self.tombstone(self.spare, "gone_by_b")
        protected = (a_only, b_only, a_new, b_new, a_deleted, b_deleted, self.settings,
                     *self.schedules.values(), self.org(MAIN) / "deleted_gone_by_a",
                     self.org(self.spare) / "deleted_gone_by_b")
        before = {p: file_state(p) for p in protected}
        third = tree_state(self.sess / OTHER)
        before_dry = tree_state(self.sess)
        with patch.object(self.cs, "session_index", wraps=self.cs.session_index) as index:
            dry = self.b.sync(self.cs, dry=True)
            self.assertEqual({call.args[0] for call in index.call_args_list}, {MAIN, self.spare})
        self.assertEqual(dry["accounts"], {MAIN: 2, self.spare: 2})
        self.assertEqual(dry["changes"], 4)
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["new"], {"A": 1, "B": 1})  # D8: a dry run counts what it would copy
        self.assertEqual(tree_state(self.sess), before_dry)

        out = self.b.sync(self.cs)
        self.assertEqual(out["accounts"], dry["accounts"])
        # A had no b_only; B had no a_only. The a_new / b_new keys existed on both sides.
        self.assertEqual(out["new"], {"A": 1, "B": 1})
        copies = {self.org(MAIN) / b_only.name: b_only,
                  self.org(self.spare) / a_only.name: a_only, a_old: b_new, b_old: a_new}
        for dest, source in copies.items():
            self.assertEqual(dest.read_bytes(), source.read_bytes())
            self.assertEqual(dest.stat().st_mtime_ns, source.stat().st_mtime_ns)
        self.assertFalse((self.org(MAIN) / b_deleted.name).exists())
        self.assertFalse((self.org(self.spare) / a_deleted.name).exists())
        self.assertFalse((self.org(MAIN) / "deleted_gone_by_b").exists())
        self.assertFalse((self.org(self.spare) / "deleted_gone_by_a").exists())
        self.assertEqual(tree_state(self.sess / OTHER), third)
        after = tree_state(self.sess)
        again = self.b.sync(self.cs)
        self.assertEqual(again["changes"], 0)
        self.assertEqual(again["new"], {"A": 0, "B": 0})
        self.assertEqual(tree_state(self.sess), after)
        self.assertEqual({p: file_state(p) for p in protected}, before)

    def test_sync_counts_new_sessions_per_side(self):
        for i in range(3):
            self.session(MAIN, f"a{i}", "only A")
        self.session(self.spare, "b0", "only B")
        self.session(MAIN, "both", "on both")
        self.session(self.spare, "both", "on both")
        out = self.b.sync(self.cs)
        self.assertEqual(out["new"], {"A": 1, "B": 3})

    def test_sync_uses_current_main_account(self):
        original = self.session(MAIN, "original", "original main only")
        b_only = self.session(self.spare, "spare", "current B")
        next_main = self.session(OTHER, "next_main", "new main")
        write_json(self.a / "config.json", {"lastKnownAccountUuid": OTHER})
        previous_main = tree_state(self.sess / MAIN)
        settings = file_state(self.settings)
        out = self.b.sync(self.cs)
        self.assertEqual(out["accounts"], {OTHER: 1, self.spare: 1})
        self.assertEqual(out["new"], {"A": 1, "B": 1})
        self.assertEqual(tree_state(self.sess / MAIN), previous_main)
        self.assertEqual((self.org(OTHER) / b_only.name).read_bytes(), b_only.read_bytes())
        self.assertEqual((self.org(self.spare) / next_main.name).read_bytes(), next_main.read_bytes())
        self.assertFalse((self.org(self.spare) / original.name).exists())
        self.assertEqual(file_state(self.settings), settings)

    def test_sync_rejects_a_missing_account_folder(self):
        self.session(MAIN, "only_a", "x")
        shutil.rmtree(self.sess / self.spare)
        before = tree_state(self.sess)
        with self.assertRaisesRegex(RuntimeError, "sync did not cover both accounts"):
            self.b.sync(self.cs)
        self.assertEqual(tree_state(self.sess), before)

    def test_sync_rejects_missing_or_spare_main_account(self):
        for account in ("", self.spare):
            with self.subTest(account=account):
                write_json(self.a / "config.json", {"lastKnownAccountUuid": account})
                with patch.object(self.cs, "account_dirs") as sync:  # stops before reading the store
                    with self.assertRaisesRegex(RuntimeError, "instance A account is"):
                        self.b.sync(self.cs)
                sync.assert_not_called()


class ProcessTests(Fixture):
    def test_is_b_line_boundaries(self):
        b = self.b
        cases = (
            (f"{b.BIN} {b.FLAG}", True),
            (f"{b.BIN} --foo {b.FLAG} --bar=baz", True),
            (f"{b.BIN} {b.FLAG} --foo", True),
            (f"{b.BIN} {b.FLAG}2", False),
            (f"{b.BIN} --type=renderer {b.FLAG}", False),
            (f"{b.BIN} {b.FLAG} --type=gpu-process", False),
            (f"/Applications/Claude.app/Contents/Frameworks/Claude Helper.app/x {b.FLAG}", False),
            (f"{b.BIN} --user-data-dir={b.APP_A}", False),
            (f"{b.BIN} --foo", False),
            (b.BIN, False),
        )
        self.assertIn("Application Support", b.FLAG)
        self.assertIn("fixture ", b.FLAG)
        for line, result in cases:
            with self.subTest(line=line):
                self.assertIs(b.is_b_line(line), result)

    def test_is_a_line_boundaries(self):
        b = self.b
        for line, expected in (
            (b.BIN, True),
            (f"{b.BIN} --startup", True),
            (f"{b.BIN} --user-data-dir={b.APP_A}", True),
            (f"{b.BIN} --startup {b.FLAG}", False),
            (f"{b.BIN} --type=renderer", False),
            (f"{b.BIN} {b.FLAG} --type=gpu-process", False),
            ("/Applications/Claude.app/Contents/Frameworks/Claude Helper.app/x", False),
            (f"{b.BIN}2 --startup", False),
            (f"{b.BIN} --user-data-dir={b.APP_A}-x", False),
        ):
            with self.subTest(line=line):
                self.assertIs(b.is_a_line(line), expected)

    def test_ps_filters_lines_and_uses_expected_command(self):
        argv = ["/bin/ps", "-axo", "args"]
        self.command.return_value = subprocess.CompletedProcess(
            argv, 0, f"ARGS\n{self.b.BIN}\n{self.b.BIN} {self.b.FLAG}\n", "")
        self.command.side_effect = None
        self.assertTrue(self.b.b_running())
        self.command.assert_called_once_with(argv, capture_output=True, text=True, errors="replace", timeout=10)

    def test_state_distinguishes_a_and_b_in_healthy_output(self):
        b = self.b
        a_line, b_line = b.BIN, f"{b.BIN} {b.FLAG}"
        for lines, expected in (
            (["ARGS", f"{b.BIN} --type=renderer {b.FLAG}"], (False, False)),
            (["ARGS", a_line], (True, False)),
            (["ARGS", b_line], (False, True)),
            (["ARGS", b_line, a_line], (True, True)),
        ):
            with self.subTest(lines=lines):
                self.command.side_effect = None
                self.command.return_value = subprocess.CompletedProcess([], 0, "\n".join(lines))
                self.assertIs(b.state(b.is_a_line), expected[0])
                self.assertIs(b.state(b.is_b_line), expected[1])

    def test_ps_failures_conservatively_report_b_running(self):
        argv = ["/bin/ps", "-axo", "args"]
        for label, result in (
            ("OSError", OSError("ps unavailable")),
            ("nonzero with no match", subprocess.CompletedProcess(argv, 1, "ARGS\n", "err")),
            ("nonzero with matching output", subprocess.CompletedProcess(
                argv, 1, f"{self.b.BIN}\n{self.b.BIN} {self.b.FLAG}\n", "err")),
            ("empty output with zero status", subprocess.CompletedProcess(argv, 0, "", "")),
            ("timeout", subprocess.TimeoutExpired(argv, 10)),
        ):
            with self.subTest(label=label):
                self.command.reset_mock()
                self.command.side_effect = [result] * 3
                self.assertIsNone(self.b.state(self.b.is_b_line))
                self.assertIsNone(self.b.state(self.b.is_a_line))
                self.assertIs(self.b.b_running(), True)
                self.assertEqual(self.command.call_args_list,
                                 [call(argv, capture_output=True, text=True, errors="replace", timeout=10)] * 3)
        self.command.side_effect = [subprocess.CompletedProcess(argv, 0, "ARGS\n", "")]
        self.assertIs(self.b.b_running(), False)

    def test_wait_for_checks_each_slot_and_stops_at_deadline(self):
        b = self.b
        absent = subprocess.CompletedProcess([], 0, "ARGS\n")
        present = subprocess.CompletedProcess([], 0, f"{b.BIN} {b.FLAG}\n")
        failures = (OSError("ps unavailable"), subprocess.CompletedProcess([], 1, "ARGS\n"),
                    subprocess.CompletedProcess([], 0, ""))
        for failure in failures:
            for failed_slot in range(4):
                with self.subTest(failure=failure, failed_slot=failed_slot):
                    self.command.reset_mock()
                    polls = [absent, absent, absent, present]
                    polls[failed_slot] = failure
                    self.command.side_effect = polls
                    with patch.object(b.time, "sleep") as sleep:
                        result = b.wait_for(lambda: b.state(b.is_b_line) is True, 6, step=2)
                    self.assertIs(result, failed_slot != 3)
                    self.assertEqual(self.command.call_count, 4)
                    self.assertEqual(sleep.call_args_list, [call(2)] * 3)

    def test_wait_for_immediate_success_and_zero_budget(self):
        for seconds, predicate in ((0, True), (0, False), (6, True)):
            with self.subTest(seconds=seconds, predicate=predicate):
                with patch.object(self.b.time, "sleep") as sleep, patch.object(
                    self.b, "state", return_value=True if predicate else None
                ) as state:
                    result = self.b.wait_for(lambda: self.b.state(self.b.is_a_line) is True, seconds)
                    self.assertIs(result, predicate)
                    state.assert_called_once_with(self.b.is_a_line)
                    sleep.assert_not_called()


class DecideTests(unittest.TestCase):
    """decide(obs, mem): pure."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("launcher_decide", ROOT / "claude_dual.py")
        cls.b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.b)

    @property
    def P(self):
        return self.b.POLL  # seconds between samples, read from the module under test

    @property
    def G(self):
        return self.b.GRACE

    @property
    def S(self):
        return self.b.STUCK

    def test_d1_first_absent_sample_counts_zero_then_plus_poll_due_at_grace(self):
        b = self.b
        self.assertEqual(b.GRACE % b.POLL, 0)
        steps = b.GRACE // b.POLL + 1  # samples 0, POLL, ..., GRACE
        mem = {"A": (True, None), "B": (True, None)}
        seen = []
        for n in range(1, steps + 1):
            mem, due = b.decide({"A": False, "B": True}, mem)
            seen.append(mem["A"][1])
            if n < steps:
                self.assertEqual(due, [], (n, mem))
        self.assertEqual(seen, [i * b.POLL for i in range(steps)])
        self.assertEqual(seen[-1], b.GRACE)
        self.assertEqual(due, ["A"])
        self.assertEqual(mem["B"], (True, None))

    def test_d2_unknown_clears_gone_keeps_seen(self):
        mem = {"A": (True, 12), "B": (True, self.G - self.P)}
        new, due = self.b.decide({"A": None, "B": None}, mem)
        self.assertEqual(new, {"A": (True, None), "B": (True, None)})
        self.assertEqual(due, [])
        # also at the boundary: an unknown sample at gone=18 does not become due
        new, due = self.b.decide({"A": None, "B": True}, {"A": (True, self.G - self.P), "B": (True, None)})
        self.assertEqual((new["A"], due), ((True, None), []))

    def test_d3_never_seen_never_counts_or_due(self):
        mem = {"A": (False, None), "B": (False, None)}
        for _ in range(30):
            mem, due = self.b.decide({"A": False, "B": False}, mem)
            self.assertEqual((due, mem), ([], {"A": (False, None), "B": (False, None)}))

    def test_d4_reappearing_clears_gone(self):
        mem = {"A": (True, self.G - self.P), "B": (True, 12)}
        new, due = self.b.decide({"A": True, "B": True}, mem)
        self.assertEqual(new, {"A": (True, None), "B": (True, None)})
        self.assertEqual(due, [])
        new, _ = self.b.decide({"A": False, "B": True}, new)
        self.assertEqual(new["A"], (True, 0))  # the count starts again at 0

    def test_d5_both_due_in_one_round_a_before_b(self):
        mem = {"A": (True, self.G - self.P), "B": (True, self.G - self.P)}
        new, due = self.b.decide({"A": False, "B": False}, mem)
        self.assertEqual(due, ["A", "B"])
        self.assertEqual(new, {"A": (True, self.G), "B": (True, self.G)})

    def test_decide_does_not_mutate_input(self):
        mem = {"A": (True, self.G - self.P), "B": (False, None)}
        self.b.decide({"A": False, "B": False}, mem)
        self.assertEqual(mem, {"A": (True, self.G - self.P), "B": (False, None)})


class HandleTests(Fixture):
    def run_handle(self, x="A", paused=False, st=None, backup_error=None, sync_error=None, wait=True):
        """handle() with ps, backup, sync, open, wait_for stubbed. st: running state per instance
        (first call for x is the 'back already?' check and must say False unless the test wants it)."""
        b, cs = self.b, self.cs
        st = {"A": False, "B": False, **(st or {})}
        events = []

        def backup(keep):
            events.append(("backup", keep))
            if backup_error:
                raise backup_error

        def sync(engine, dry=False):
            events.append(("sync",))
            if sync_error:
                raise sync_error
            return {"accounts": {"a": 0, "b": 0}, "new": {"A": 2, "B": 3}, **NO_NAMES}

        def run(argv, **kw):
            events.append(("run", argv, kw))
            return subprocess.CompletedProcess(argv, 0)

        def wait_for(pred, seconds, step=1):
            events.append(("wait_for", seconds))
            return wait

        self.command.side_effect = run
        self.ensure = self.enter(patch.object(b, "ensure_b_app", return_value=CLONE_APP.format(self.home)))
        with patch.object(b, "state", side_effect=lambda f: st["A" if f is b.is_a_line else "B"]), \
                patch.object(cs, "backup", side_effect=backup), \
                patch.object(b, "sync", side_effect=sync), \
                patch.object(b, "wait_for", side_effect=wait_for):
            result = b.handle(cs, x, paused)
        self.events = events
        return result

    def names(self):
        return [e[0] for e in self.events]

    def messages(self):
        return [c.args[0] for c in self.notify.call_args_list]

    def test_h1_back_already_does_nothing(self):
        self.assertEqual(self.run_handle("A", st={"A": True}), (True, None))
        self.assertEqual(self.events, [])
        self.notify.assert_not_called()

    def test_h2_ps_unreadable_does_nothing(self):
        self.assertIsNone(self.run_handle("B", st={"B": None}))
        self.assertEqual(self.events, [])
        self.notify.assert_not_called()

    def test_h3_a_backup_sync_then_plain_open(self):
        self.assertEqual(self.run_handle("A"), (True, None))  # reopened: seen stays True
        self.assertEqual(self.names(), ["backup", "sync", "run", "wait_for"])
        self.assertEqual(self.events[0], ("backup", 2))
        self.assertEqual(self.events[2], ("run", ["/usr/bin/open", "-n", "-a", "/Applications/Claude.app"],
                                          {"check": True, "timeout": 60}))
        self.assertNotIn("--args", self.events[2][1])
        self.ensure.assert_not_called()  # A always opens from the original
        self.assertEqual(self.events[3], ("wait_for", self.b.START_WAIT))
        msg = self.messages()[-1]
        self.assertIn("已重开 A", msg)
        self.assertIn("A 收到 2 个新会话", msg)
        self.assertIn("Claude B 收到 3 个", msg)

    def test_h4_b_with_failing_problems_syncs_but_does_not_open(self):
        write_json(self.schedules[self.spare], {"scheduledTasks": [{"id": "x"}]})
        self.assertEqual(self.run_handle("B"), (False, None))
        self.assertEqual(self.names(), ["backup", "sync"])
        self.assertIn("没有打开 Claude B", self.messages()[0])
        self.assertIn("B 账号的定时任务表不是空的", self.messages()[0])
        self.assertIn("没有重开 Claude B", self.messages()[-1])
        self.assertIn("A 收到 2 个新会话", self.messages()[-1])

    def test_h4b_b_with_clean_problems_opens_with_flag(self):
        self.assertEqual(self.run_handle("B"), (True, None))
        self.assertEqual(self.names(), ["backup", "sync", "run", "wait_for"])
        self.ensure.assert_called_once_with(self.cs)  # D7: B opens from its own copy
        self.assertEqual(self.events[2][1], ["/usr/bin/open", "-n", "-a", CLONE_APP.format(self.home),
                                             "--args", self.b.FLAG])
        self.assertIn("已重开 Claude B", self.messages()[-1])

    def test_h5_paused_syncs_without_open(self):
        self.assertEqual(self.run_handle("A", paused=True), (False, None))
        self.assertEqual(self.names(), ["backup", "sync"])
        self.assertIn("暂停中", self.messages()[-1])
        self.assertIn("A 收到 2 个新会话", self.messages()[-1])
        self.assertEqual(len(self.messages()), 1)

    def test_h6_backup_failure_skips_sync_but_still_opens(self):
        self.assertEqual(self.run_handle("A", backup_error=OSError("disk")), (True, None))
        self.assertEqual(self.names(), ["backup", "run", "wait_for"])
        self.assertIn("备份失败", self.messages()[0])
        self.assertIn("同步没有完成", self.messages()[-1])
        self.assertIn("已重开 A", self.messages()[-1])

    def test_h7_sync_failure_still_opens(self):
        self.assertEqual(self.run_handle("A", sync_error=RuntimeError("boom")), (True, None))
        self.assertEqual(self.names(), ["backup", "sync", "run", "wait_for"])
        self.assertIn("同步失败", self.messages()[0])
        self.assertIn("同步没有完成", self.messages()[-1])

    def test_h8_a_with_unfinished_switch_is_not_opened(self):
        self.pending()
        self.assertEqual(self.run_handle("A"), (False, None))
        self.assertEqual(self.names(), ["backup", "sync"])
        self.assertIn("没做完的切换", self.messages()[0])
        self.assertIn("没有重开 A", self.messages()[-1])

    def test_h9_cmd_q_hint_only_when_other_side_runs_and_receives_new(self):
        b = self.b
        for x, y, key in (("A", "B", "B"), ("B", "A", "A")):
            other = "Claude B" if y == "B" else "A"
            for running in (True, False, None):
                for n in (0, 4):
                    with self.subTest(x=x, other_running=running, new=n):
                        counts = {"A": 1, "B": 1}
                        counts[key] = n
                        with patch.object(b, "state", side_effect=lambda f: running):
                            msg = b.summary(x, counts, True, False)
                        hint = f"{other} 要按一次 Cmd-Q 才会显示这 {n} 个。"
                        self.assertEqual(hint in msg, running is True and n > 0, msg)
                        self.assertEqual("Cmd-Q" in msg, running is True and n > 0)
        self.assertEqual(b.summary("A", None, True, False), "已重开 A。同步没有完成（原因见上一条通知；中途停下时可能已同步了一部分）。")

    def test_h9b_summary_queries_only_the_other_instance(self):
        b = self.b
        with patch.object(b, "state", return_value=True) as state:
            b.summary("A", {"A": 1, "B": 1}, True, False)
        state.assert_called_once_with(b.is_b_line)
        with patch.object(b, "state", return_value=True) as state:
            b.summary("B", {"A": 1, "B": 1}, False, True)
        state.assert_called_once_with(b.is_a_line)

    def test_h10_reopen_that_never_appears_notifies_and_returns_false(self):
        b = self.b
        self.command.side_effect = lambda argv, **kw: subprocess.CompletedProcess(argv, 0)
        with patch.object(b, "wait_for", return_value=False) as wait:
            self.assertIs(b.reopen(self.cs, "A"), False)
        self.assertEqual(wait.call_args.args[1], b.START_WAIT)
        self.assertIn("120 秒内没有启动起来", self.notify.call_args.args[0])
        self.assertIn("A", self.notify.call_args.args[0])
        # and through handle(): reported as not reopened
        self.assertEqual(self.run_handle("A", wait=False), (False, None))
        self.assertIn("没有重开 A", self.messages()[-1])


class FakeLock:
    """cs.lock() stand-in. `busy_on`: 1-based __enter__ attempts that raise cs.Busy ("all" = every one)."""

    def __init__(self, cs, busy_on=()):
        self.cs, self.busy_on = cs, busy_on
        self.enters = self.exits = 0

    def lock(self):
        return self

    def __enter__(self):
        self.enters += 1
        if self.busy_on == "all" or self.enters in self.busy_on:
            raise self.cs.Busy("fixture busy")

    def __exit__(self, *exc):
        self.exits += 1
        return False

    @property
    def held(self):
        return self.enters - self.exits - sum(
            1 for n in range(1, self.enters + 1) if self.busy_on == "all" or n in self.busy_on)


class DaemonFixture(Fixture):
    def setUp(self):
        super().setUp()
        b, cs = self.b, self.cs
        self.now = 1000.0
        self.day = "2026-12-05"
        self.running = {"A": True, "B": False}
        self.sleeps = []
        self.fake = FakeLock(cs)
        self.enter(patch.object(cs, "lock", side_effect=self.fake.lock))
        self.enter(patch.object(b, "state", side_effect=lambda f: self.running["A" if f is b.is_a_line else "B"]))
        self.states_from(self.running)
        self.enter(patch.object(b, "time", SimpleNamespace(time=lambda: self.now, sleep=self.sleep)))
        self.enter(patch.object(b, "today", side_effect=lambda: self.day))
        self.backup = self.enter(patch.object(cs, "backup"))
        self.handle = self.enter(patch.object(b, "handle", return_value=(False, None)))

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def daemon(self):
        d = self.b.Daemon()
        d.cs = self.cs
        return d

    def messages(self):
        return [c.args[0] for c in self.notify.call_args_list]


class StepTests(DaemonFixture):
    def test_s1_holds_while_b_runs_and_releases_after_handled(self):
        d = self.daemon()
        self.running["B"] = True
        d.step()
        self.assertIsNotNone(d.lock)
        self.assertEqual((self.fake.enters, self.fake.exits), (1, 0))
        self.running.update(A=False, B=False)
        self.running["A"] = True  # A keeps running; only B quit
        with patch.object(self.b, "PAUSED", str(self.alt / ".dual-paused")):
            Path(self.b.PAUSED).touch()
            for _ in range(self.G // self.P + 1):  # gone 0, POLL, ... GRACE
                d.step()
        self.handle.assert_called_once_with(self.cs, "B", True)
        self.assertIsNone(d.lock)
        self.assertEqual(self.fake.enters, self.fake.exits)
        self.assertEqual(d.mem["B"], (False, None))

    def test_s2_busy_lock_defers_handle_and_alerts_once_per_hour(self):
        d = self.daemon()
        self.fake.busy_on = "all"
        self.running["A"] = False
        d.mem["A"] = (True, self.G - self.P)
        d.step()  # gone GRACE: due, lock busy
        self.handle.assert_not_called()
        self.assertEqual(self.messages(), [])
        grace_stuck = self.b.GRACE + self.b.STUCK
        d.mem["A"] = (True, grace_stuck - 2 * self.P)
        d.step()  # gone = grace_stuck - POLL
        self.assertEqual(self.messages(), [])
        d.step()  # gone = grace_stuck
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("锁一直被占", self.messages()[0])
        d.step()
        d.step()
        self.assertEqual(len(self.messages()), 1)  # same message within an hour
        self.now += 3600
        d.step()
        self.assertEqual(len(self.messages()), 2)
        self.handle.assert_not_called()
        # lock frees up: next round handles A
        self.fake.busy_on = ()
        d.step()
        self.handle.assert_called_once_with(self.cs, "A", False)

    def test_s3_handle_exception_notifies_once_and_stops_retrying(self):
        d = self.daemon()
        self.running["A"] = False
        d.mem["A"] = (True, self.G - self.P)
        self.handle.side_effect = RuntimeError("boom")
        d.step()
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("处理 A 时出错", self.messages()[0])
        self.assertEqual(d.mem["A"], (False, None))
        calls_before = self.backup.call_count
        with patch.object(self.b, "sync") as sync:
            for _ in range(3):
                d.step()
            sync.assert_not_called()
        self.assertEqual(self.handle.call_count, 1)
        self.assertEqual(self.backup.call_count, calls_before)
        self.command.assert_not_called()
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(d.mem["A"], (False, None))

    def test_s5_b_unreadable_keeps_the_lock(self):
        d = self.daemon()
        self.running["B"] = True
        d.step()
        self.running["B"] = None
        d.step()
        d.step()
        self.assertIsNotNone(d.lock)
        self.assertEqual(self.fake.exits, 0)

    def test_s6_b_gone_but_still_in_grace_releases_the_lock(self):
        # Recorded current design behaviour: B was seen, is gone for the first sample (gone=0 < GRACE):
        # the lock is released at once; it is taken again when B is due or back.
        d = self.daemon()
        self.running["B"] = True
        d.step()
        self.running["B"] = False
        d.step()
        self.assertEqual(d.mem["B"], (True, 0))
        self.assertIsNone(d.lock)
        self.assertEqual((self.fake.enters, self.fake.exits), (1, 1))
        self.running["B"] = True
        d.step()
        self.assertEqual(self.fake.enters, 2)
        self.assertIsNotNone(d.lock)

    def test_step_loads_cs_once(self):
        d = self.b.Daemon()
        with patch.object(self.b, "load_cs", return_value=self.cs) as load:
            d.step()
            d.step()
        load.assert_called_once_with()


class DaemonLoopTests(DaemonFixture):
    class Stop(Exception):
        pass

    def loop(self, sleeps, daemon):
        """Run b.daemon() with Daemon() returning `daemon`; sleeps: list of callables run at each
        time.sleep; the loop ends when the list runs out (Stop raised)."""
        it = iter(sleeps)

        def sleep(seconds):
            try:
                next(it)()
            except StopIteration:
                raise self.Stop()

        self.b.time.sleep = sleep
        with patch.object(self.b, "Daemon", return_value=daemon):
            with self.assertRaises(self.Stop):
                self.b.daemon()

    def test_s4_step_error_alerts_once_an_hour_and_keeps_mem(self):
        d = self.b.Daemon()  # d.cs None: load_cs fails inside step
        mem = {"A": (True, 9), "B": (True, None)}
        d.mem = dict(mem)

        def later():
            self.now += 3600

        with patch.object(self.b, "load_cs", side_effect=OSError("no engine")):
            self.loop([lambda: None, later], d)
        msgs = self.messages()
        self.assertEqual(len(msgs), 2, msgs)  # 1st round, (same hour: silent), after one hour
        self.assertTrue(all("Claude 双开后台进程出错" in m and "no engine" in m for m in msgs))
        self.assertEqual(d.mem, mem)
        self.assertEqual(self.sleeps, [])  # the replaced sleep was ours, nothing else slept

    def test_s4_decide_error_alerts_once_and_next_round_decides_normally(self):
        d = self.daemon()
        d.mem = {"A": (True, None), "B": (False, None)}
        real = self.b.decide
        calls = []

        def decide(obs, mem):
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("bad sample")
            return real(obs, mem)

        with patch.object(self.b, "decide", side_effect=decide):
            self.loop([lambda: None], d)
        self.assertEqual(len(calls), 2)
        msgs = self.messages()
        self.assertEqual(len(msgs), 1)
        self.assertIn("bad sample", msgs[0])
        self.assertEqual(d.mem["A"], (True, None))  # A runs: seen kept, decided normally in round 2

    def test_s4_alert_dedupes_same_message_only(self):
        d = self.daemon()
        d.alert("x")
        d.alert("x")
        d.alert("y")
        self.assertEqual(self.messages(), ["x", "y"])


class DailyBackupTests(DaemonFixture):
    def hold_b(self):
        self.running.update(A=False, B=True)
        d = self.daemon()
        return d

    def test_g11_once_per_day_and_again_next_day(self):
        d = self.hold_b()
        d.step()
        self.backup.assert_called_once_with(2)
        d.step()
        d.step()
        self.assertEqual(self.backup.call_count, 1)
        self.day = "2026-12-06"
        d.step()
        self.assertEqual(self.backup.call_count, 2)
        d.step()
        self.assertEqual(self.backup.call_count, 2)
        self.assertEqual(self.messages(), [])

    def test_g11_existing_backup_dir_skips(self):
        (Path(self.cs.BACKUPS) / self.day).mkdir(parents=True)
        d = self.hold_b()
        d.step()
        d.step()
        self.backup.assert_not_called()

    def test_g11_not_run_without_the_lock(self):
        d = self.daemon()
        self.running.update(A=True, B=False)
        d.step()
        self.backup.assert_not_called()

    def test_g11_failure_tried_once_and_notified_once_per_day(self):
        self.backup.side_effect = OSError("rsync died")
        d = self.hold_b()
        for _ in range(4):
            d.step()
        self.assertEqual(self.backup.call_count, 1)
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("每日备份失败", self.messages()[0])
        self.day = "2026-12-06"
        for _ in range(2):
            d.step()
        self.assertEqual(self.backup.call_count, 2)
        self.assertEqual(len(self.messages()), 2)


class CheckTests(DaemonFixture):
    def setUp(self):
        super().setUp()
        self.excl = self.enter(patch.object(self.b, "exclusion_problems", return_value=["p1"]))

    def told(self):
        return [m for m in self.messages() if "定时任务排除检查不通过" in m]

    def test_first_step_checks_immediately_and_not_again_before_check_every(self):
        d = self.daemon()
        d.step()
        self.assertEqual(self.excl.call_count, 1)
        self.assertEqual(self.told(), ["定时任务排除检查不通过：p1"])
        self.now += self.b.CHECK_EVERY - 1
        d.step()
        d.step()
        self.assertEqual(self.excl.call_count, 1)

    def test_same_problem_once_per_day_again_next_day(self):
        d = self.daemon()
        d.step()
        for _ in range(3):  # three hours, same problem, same day
            self.now += self.b.CHECK_EVERY
            d.step()
        self.assertEqual(self.excl.call_count, 4)
        self.assertEqual(len(self.told()), 1)
        self.day = "2026-12-06"
        self.now += self.b.CHECK_EVERY
        d.step()
        self.assertEqual(len(self.told()), 2)

    def test_different_problems_each_notified_once(self):
        d = self.daemon()
        d.step()
        self.excl.return_value = ["p1", "p2"]
        self.now += self.b.CHECK_EVERY
        d.step()
        self.assertEqual(self.told(), ["定时任务排除检查不通过：p1", "定时任务排除检查不通过：p2"])
        self.now += self.b.CHECK_EVERY
        d.step()
        self.assertEqual(len(self.told()), 2)

    def test_no_problem_no_notification(self):
        self.excl.return_value = []
        d = self.daemon()
        d.step()
        self.assertEqual(self.told(), [])


class CommandTests(Fixture):
    def test_toggle_pauses_then_resumes(self):
        paused = Path(self.b.PAUSED)
        self.assertEqual(paused.parent, self.alt)
        self.assertFalse(paused.exists())
        self.assertEqual(self.b.toggle(), 0)
        self.assertTrue(paused.exists())
        self.assertIn("已暂停", self.notify.call_args.args[0])
        self.assertEqual(self.b.toggle(), 0)
        self.assertFalse(paused.exists())
        self.assertIn("已恢复", self.notify.call_args.args[0])
        self.assertEqual(self.notify.call_count, 2)
        for c in self.notify.call_args_list:  # cs given: both notices reach switch.log
            self.assertEqual(len(c.args), 2)
            self.assertTrue(hasattr(c.args[1], "log"))


class OpenBTests(Fixture):
    def setUp(self):
        super().setUp()
        b, cs = self.b, self.cs
        self.events = []
        self.fake = FakeLock(cs)
        self.running = False
        self.enter(patch.object(b, "load_cs", return_value=cs))
        self.enter(patch.object(b, "state", side_effect=lambda f: self.running))
        self.enter(patch.object(cs, "lock", side_effect=self.fake.lock))
        self.enter(patch.object(cs, "backup", side_effect=lambda keep: self.events.append("backup")))
        self.enter(patch.object(b, "sync", side_effect=lambda c: self.events.append("sync")
                                or {"accounts": {}, "new": {"A": 0, "B": 0}, **NO_NAMES}))
        self.enter(patch.object(b, "wait_for", return_value=True))
        self.clone = CLONE_APP.format(self.home)
        self.ensure = self.enter(patch.object(b, "ensure_b_app", return_value=self.clone))
        self.command.side_effect = lambda argv, **kw: self.events.append(("run", argv, kw)) \
            or subprocess.CompletedProcess(argv, 0)

    def test_b_already_running_is_brought_to_front_not_opened_again(self):
        self.running = True
        with patch.object(self.b, "bring_to_front", return_value=0) as front:
            self.assertEqual(self.b.cmd_open_b(), 0)
        front.assert_called_once_with("B", self.cs)
        self.assertEqual(self.events, [])
        self.assertEqual(self.fake.enters, 0)
        self.ensure.assert_not_called()
    def test_ps_unreadable_notifies_and_returns_1(self):
        self.running = None
        self.assertEqual(self.b.cmd_open_b(), 1)
        self.assertEqual(self.events, [])
        self.assertEqual(self.fake.enters, 0)
        self.assertIn("无法读取进程列表", self.notify.call_args.args[0])

    def test_b_not_running_locks_backs_up_syncs_checks_and_opens(self):
        order = []
        with patch.object(self.b, "problems", side_effect=lambda cs: order.append("problems") or []) as problems:
            self.assertEqual(self.b.cmd_open_b(), 0)
        # once in cmd_open_b before any write, once in reopen() after the sync
        self.assertEqual(problems.call_args_list, [call(self.cs)] * 2)
        self.assertEqual([e if isinstance(e, str) else e[0] for e in self.events], ["backup", "sync", "run"])
        self.ensure.assert_called_once_with(self.cs)
        self.assertEqual(self.events[2], ("run", ["/usr/bin/open", "-n", "-a", self.clone,
                                                  "--args", self.b.FLAG], {"check": True, "timeout": 60}))
        self.assertEqual((self.fake.enters, self.fake.exits), (1, 1))

    def test_b_not_running_failing_problems_does_not_backup_sync_or_open(self):
        write_json(self.schedules[self.spare], {"scheduledTasks": [{"id": "x"}]})
        before = tree_state(self.sess)
        self.assertEqual(self.b.cmd_open_b(), 1)
        self.assertEqual(self.events, [])  # no backup, no sync, no open
        self.assertEqual(tree_state(self.sess), before)
        self.assertEqual(self.notify.call_count, 1)
        self.assertIn("没有打开 Claude B", self.notify.call_args_list[0].args[0])
        self.assertEqual((self.fake.enters, self.fake.exits), (1, 1))

    def test_b_running_front_failure_returns_1(self):
        self.running = True
        with patch.object(self.b, "bring_to_front", return_value=1):
            self.assertEqual(self.b.cmd_open_b(), 1)
        self.assertEqual(self.events, [])
        self.assertEqual(self.fake.enters, 0)
    def test_busy_lock_notifies_later_and_returns_1(self):
        self.fake.busy_on = {1}
        self.assertEqual(self.b.cmd_open_b(), 1)
        self.assertEqual(self.events, [])
        self.assertIn("稍后再打开", self.notify.call_args.args[0])


class OpenATests(Fixture):
    def test_a_running_is_brought_to_front(self):
        with patch.object(self.b, "state", return_value=True), \
                patch.object(self.b, "bring_to_front", return_value=0) as front:
            self.assertEqual(self.b.cmd_open_a(), 0)
        front.assert_called_once_with("A")
        self.command.assert_not_called()
    def test_a_not_running_opens_a_new_default_instance_and_waits_for_it(self):
        for came_up, code in ((True, 0), (False, 1)):
            with self.subTest(came_up=came_up):
                self.command.reset_mock()
                self.command.side_effect = [subprocess.CompletedProcess([], 0)]
                with patch.object(self.b, "state", return_value=False), \
                        patch.object(self.b, "wait_for", return_value=came_up) as wait:
                    self.assertEqual(self.b.cmd_open_a(), code)
                self.command.assert_called_once_with(["/usr/bin/open", "-n", "-a", "/Applications/Claude.app"],
                                                     check=True, timeout=60)
                wait.assert_called_once()
        self.assertIn("A 120 秒内没有启动起来", self.notify.call_args.args[0])

    def test_second_click_while_a_starts_does_nothing(self):
        import fcntl
        Path(self.b.OPEN_A_LOCK).parent.mkdir(parents=True, exist_ok=True)
        with open(self.b.OPEN_A_LOCK, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(self.b, "state", side_effect=AssertionError("must not look")):
                self.assertEqual(self.b.cmd_open_a(), 0)
        self.command.assert_not_called()
        self.notify.assert_not_called()

    def test_open_a_command_dispatch(self):
        src = (ROOT / "claude_dual.py").read_text()
        self.assertIn('{"open-a": cmd_open_a, "open-b": cmd_open_b, "toggle": toggle}[cmd]', src)
        self.assertIn('elif cmd in ("open-a", "open-b", "toggle"):', src)

    def test_daemon_reopen_of_a_skips_open_when_a_appeared_meanwhile(self):
        with patch.object(self.b, "state", return_value=True):  # opened by hand during the sync
            self.assertIs(self.b.reopen(self.cs, "A"), True)
        self.command.assert_not_called()

    def test_a_unknown_does_nothing_and_says_so(self):
        with patch.object(self.b, "state", return_value=None):
            self.assertEqual(self.b.cmd_open_a(), 1)
        self.assertIn("判断不了 A 是否在运行", self.notify.call_args.args[0])
        with patch.object(self.b, "state", return_value=True), patch.object(self.b, "bring_to_front", return_value=1):
            self.assertEqual(self.b.cmd_open_a(), 1)
        self.command.assert_not_called()


class BringToFrontTests(Fixture):
    def ps(self, *lines):
        return subprocess.CompletedProcess([], 0, "".join(f"{pid:>6} {args}\n" for pid, args in lines))

    def test_reopens_the_exact_app_without_n(self):
        b = self.b
        clone = CLONE_APP.format(self.home)
        out = self.ps((10, b.BIN), (20, f"{clone}/Contents/MacOS/Claude {b.FLAG}"),
                      (30, f"{b.BIN} --type=gpu-process"))
        for x, app in (("A", "/Applications/Claude.app"), ("B", clone)):
            with self.subTest(x=x):
                self.command.reset_mock()
                self.command.side_effect = [out, subprocess.CompletedProcess([], 0)]
                self.assertEqual(b.bring_to_front(x), 0)
                extra = ["--args", b.FLAG] if x == "B" else []  # B quit meanwhile: a new process is still B
                self.assertEqual(self.command.call_args.args[0], ["/usr/bin/open", "-a", app, *extra])  # no -n
        self.notify.assert_not_called()

    def test_open_failure_is_reported(self):
        b = self.b
        self.command.side_effect = [self.ps((10, b.BIN)), subprocess.CompletedProcess([], 1)]
        self.assertEqual(b.bring_to_front("A"), 1)
        self.assertIn("没能把 A 调到前台", self.notify.call_args.args[0])

    def test_a_and_b_from_one_app_only_activates(self):
        b = self.b  # B's copy could not be made: `open -a` could reach the wrong instance
        self.command.side_effect = [self.ps((10, b.BIN), (20, f"{b.BIN} {b.FLAG}"))]
        with patch.object(b, "activate", return_value=True) as act:
            self.assertEqual(b.bring_to_front("B"), 0)
        act.assert_called_once_with(20)
        self.assertEqual(self.command.call_count, 1)  # ps only, no `open`

    def test_gone_or_unreadable_is_reported(self):
        b = self.b
        for result in (self.ps((10, b.BIN)), OSError("no ps")):
            with self.subTest(result=result):
                self.command.reset_mock()
                self.command.side_effect = [result]
                self.assertEqual(b.bring_to_front("B"), 1)
                self.assertEqual(self.command.call_count, 1)
                self.assertIn("没能把 Claude B 调到前台", self.notify.call_args.args[0])

class MainPidAndActivateTests(Fixture):
    def test_main_pid_reads_pid_and_args(self):
        b = self.b
        out = "\n".join([
            f"  101 {b.BIN} --type=renderer {b.FLAG}",
            f"  202 {b.BIN}",
            f" 3030 {b.BIN} {b.FLAG}",
            "  404 /usr/sbin/cfprefsd agent",
        ]) + "\n"
        for is_line, want in ((b.is_a_line, 202), (b.is_b_line, 3030)):
            self.command.reset_mock()
            self.command.side_effect = [subprocess.CompletedProcess([], 0, out)]
            self.assertEqual(b.main_pid(is_line), want)
            self.assertEqual(self.command.call_args.args[0], ["/bin/ps", "-axo", "pid=,args="])
        self.command.side_effect = [subprocess.CompletedProcess([], 0, "  404 /usr/sbin/cfprefsd agent\n")]
        self.assertEqual(b.main_pid(b.is_b_line), 0)
        for failure in (OSError("no ps"), subprocess.CompletedProcess([], 1, ""), subprocess.CompletedProcess([], 0, "")):
            self.command.side_effect = [failure]
            self.assertIsNone(b.main_pid(b.is_b_line))

    def test_activate_passes_the_pid_and_reads_the_answer(self):
        b = self.b
        for result, want in ((subprocess.CompletedProcess([], 0, "ok\n"), True),
                             (subprocess.CompletedProcess([], 0, "no\n"), False),
                             (subprocess.CompletedProcess([], 1, ""), False),
                             (subprocess.TimeoutExpired(["osascript"], 10), False)):
            self.command.reset_mock()
            self.command.side_effect = [result]
            self.assertIs(b.activate(55), want)
            argv = self.command.call_args.args[0]
            self.assertEqual(argv[:4], ["/usr/bin/osascript", "-l", "JavaScript", "-e"])
            self.assertEqual(argv[5:], ["55"])
            self.assertNotIn("open", " ".join(argv[:4]))


class PsAndNotifyTests(Fixture):
    def test_ps_lines_timeout_and_failures_are_none(self):
        argv = ["/bin/ps", "-axo", "args"]
        for label, effect in (("timeout", subprocess.TimeoutExpired(argv, 10)), ("oserror", OSError("x")),
                              ("nonzero", subprocess.CompletedProcess(argv, 1, "ARGS\n", "")),
                              ("empty", subprocess.CompletedProcess(argv, 0, "", ""))):
            with self.subTest(label=label):
                self.command.side_effect = [effect]
                self.assertIsNone(self.b.ps_lines())
        self.command.side_effect = [subprocess.CompletedProcess(argv, 0, "ARGS\nx\n", "")]
        self.assertEqual(self.b.ps_lines(), ["ARGS", "x"])

    def test_j_states_runs_ps_once_for_both_instances(self):
        b = self.b
        extra = {"copyAsA": False}
        for text, expected in ((f"ARGS\n{b.BIN}\n{b.BIN} {b.FLAG}\n", {"A": True, "B": True, **extra}),
                               (f"ARGS\n{b.BIN}\n", {"A": True, "B": False, **extra}),
                               (f"ARGS\n{b.BIN} {b.FLAG}\n", {"A": False, "B": True, **extra}),
                               ("ARGS\n", {"A": False, "B": False, **extra})):
            with self.subTest(text=text):
                self.command.reset_mock()
                self.command.side_effect = [subprocess.CompletedProcess([], 0, text)]
                self.assertEqual(b.states(), expected)
                self.assertEqual(self.command.call_count, 1)
        self.command.reset_mock()
        self.command.side_effect = [OSError("no ps")]
        self.assertEqual(b.states(), {"A": None, "B": None, "copyAsA": False})
        self.assertEqual(self.command.call_count, 1)

    def real_notify(self):
        spec = importlib.util.spec_from_file_location("launcher_notify", ROOT / "claude_dual.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m.notify

    def test_i_notify_survives_osascript_failure_and_logs_first(self):
        notify = self.real_notify()
        for exc in (OSError("no osascript"), subprocess.TimeoutExpired(["osascript"], 10)):
            with self.subTest(exc=exc):
                self.command.reset_mock()
                self.command.side_effect = exc
                cs = MagicMock()
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    notify("原始消息", cs)  # must not raise
                self.assertIn("原始消息", err.getvalue())
                self.assertIn("notification failed", err.getvalue())
                cs.log.assert_called_once_with("claude-dual: 原始消息")
                self.assertEqual(self.command.call_count, 1)
                self.assertEqual(self.command.call_args.args[0][0], "/usr/bin/osascript")
                self.assertEqual(self.command.call_args.kwargs["timeout"], 10)

    def test_i_notify_without_cs_only_prints_and_notifies(self):
        notify = self.real_notify()
        self.command.side_effect = [subprocess.CompletedProcess([], 0)]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            notify("hello")
        self.assertEqual(err.getvalue(), "hello\n")
        self.assertEqual(self.command.call_count, 1)
        self.assertEqual(self.command.call_args.args[0][-2:], ["hello", "Claude 双开"])  # message, title


class CheckedCopyTests(Fixture):
    def files(self, src_bytes, dst_bytes=b'{"old": 1}'):
        src, dst = self.home / "src.json", self.home / "dst.json"
        src.write_bytes(src_bytes)
        os.utime(src, (BASE_TIME, BASE_TIME))
        dst.write_bytes(dst_bytes)
        return src, dst

    def leftovers(self):
        return sorted(p.name for p in self.home.iterdir() if p.name.endswith(".claude-b-tmp"))

    def test_d_valid_source_replaces_target_without_leftover(self):
        src, dst = self.files(b'{"a": 1}')
        self.b.checked_copy(str(src), str(dst))
        self.assertEqual(dst.read_bytes(), b'{"a": 1}')
        self.assertEqual(dst.stat().st_mtime_ns, src.stat().st_mtime_ns)
        self.assertEqual(self.leftovers(), [])

    def test_d_invalid_source_raises_and_target_untouched(self):
        for label, data in (("broken", b"{broken"), ("empty", b""), ("array", b"[1]"),
                            ("string", b'"x"'), ("null", b"null"), ("binary", b"\xff\xfe\x00")):
            with self.subTest(label=label):
                src, dst = self.files(data)
                before = file_state(dst)
                with self.assertRaisesRegex(RuntimeError, "不是有效的 JSON"):
                    self.b.checked_copy(str(src), str(dst))
                self.assertEqual(file_state(dst), before)
                self.assertEqual(self.leftovers(), [])

    def test_d_failure_midway_leaves_target_and_no_temp(self):
        real_open = open

        class Half:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

            def write(self, data):
                self.f.write(data[:1])
                raise OSError("disk full")

        def half_open(path, mode="r", *a, **k):
            f = real_open(path, mode, *a, **k)
            return Half(f) if str(path).endswith(".claude-b-tmp") else f

        for label, ctx in (
            ("write", patch("builtins.open", side_effect=half_open)),
            ("utime", patch.object(self.b.os, "utime", side_effect=OSError("utime"))),
            ("chmod", patch.object(self.b.os, "chmod", side_effect=OSError("chmod"))),
            ("replace", patch.object(self.b.os, "replace", side_effect=OSError("replace"))),
        ):
            with self.subTest(label=label):
                src, dst = self.files(b'{"a": 1}')
                before = file_state(dst)
                with ctx, self.assertRaises(OSError):
                    self.b.checked_copy(str(src), str(dst))
                self.assertEqual(file_state(dst), before)
                self.assertEqual(self.leftovers(), [])

    def test_d_sync_stops_on_newer_corrupt_copy_and_keeps_valid_file(self):
        a = self.session(MAIN, "same", "valid")
        bad = self.session(self.spare, "same", "placeholder")
        bad.write_bytes(b"{broken")
        os.utime(bad, (BASE_TIME + 20, BASE_TIME + 20))
        before = file_state(a)
        with self.assertRaisesRegex(RuntimeError, "不是有效的 JSON"):
            self.b.sync(self.cs)
        self.assertEqual(file_state(a), before)
        self.assertEqual(sorted(p.name for p in self.sess.rglob("*.claude-b-tmp")), [])

    def test_d_sync_failure_through_backup_sync_notifies_and_returns_none(self):
        a = self.session(MAIN, "same", "valid")
        bad = self.session(self.spare, "same", "placeholder")
        bad.write_bytes(b"{broken")
        os.utime(bad, (BASE_TIME + 20, BASE_TIME + 20))
        before = file_state(a)
        with patch.object(self.cs, "backup"):
            self.assertIsNone(self.b.backup_sync(self.cs))
        self.assertEqual(file_state(a), before)
        self.assertIn("同步失败", self.notify.call_args.args[0])

    def test_e_sync_with_pending_switch_raises_and_writes_nothing(self):
        self.session(MAIN, "only_a", "x")
        self.session(self.spare, "only_b", "y")
        self.pending()
        before = tree_state(self.sess)
        for dry in (False, True):
            with self.subTest(dry=dry):
                with patch.object(self.cs, "sync_sessions") as engine:
                    with self.assertRaisesRegex(RuntimeError, "没做完的切换"):
                        self.b.sync(self.cs, dry=dry)
                engine.assert_not_called()
                self.assertEqual(tree_state(self.sess), before)


class ExclusionSettingsTests(Fixture):
    def test_f_unreadable_settings_each_report_one_problem(self):
        cases = (
            ("missing file", self.settings.unlink),
            ("not json", lambda: self.settings.write_text("{ not json")),
            ("empty file", lambda: self.settings.write_text("")),
            ("owned missing", lambda: write_json(self.settings, {"backupKeep": 2})),
            ("owned is a string", lambda: write_json(self.settings, {"owned": MAIN})),
            ("owned is null", lambda: write_json(self.settings, {"owned": None})),
            ("settings is a list", lambda: write_json(self.settings, [])),
        )
        original = self.settings.read_text()
        for label, change in cases:
            with self.subTest(label=label):
                change()
                try:
                    bad = self.b.exclusion_problems(self.cs)
                    self.assertEqual(len(bad), 1, bad)
                    self.assertIn("读不到 Claude Accounts 的设置", bad[0])
                    self.assertEqual(self.b.problems(self.cs), bad)
                finally:
                    self.settings.write_text(original)
        self.assertEqual(self.b.exclusion_problems(self.cs), [])

    def test_f_owned_contains_b_reports_mine(self):
        write_json(self.settings, {"owned": [MAIN, self.spare]})
        bad = self.b.exclusion_problems(self.cs)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("mine", bad[0])
        self.assertNotIn("读不到", bad[0])


class StepNewTests(DaemonFixture):
    def told(self, text):
        return [m for m in self.messages() if text in m]

    def test_a_handle_returning_none_keeps_mem_and_retries_next_round(self):
        d = self.daemon()
        self.running["A"] = False
        d.mem["A"] = (True, self.G - self.P)
        self.handle.return_value = None  # ps failed inside handle: decide again next sample
        d.step()
        self.assertEqual(d.mem["A"], (True, self.G))
        self.assertEqual(self.handle.call_count, 1)
        d.step()
        self.assertEqual(d.mem["A"], (True, self.G + self.P))
        self.assertEqual(self.handle.call_count, 2)
        self.handle.return_value = (False, None)
        d.step()
        self.assertEqual(d.mem["A"], (False, None))
        self.assertEqual(self.handle.call_count, 3)

    def test_b_a_back_before_grace_notifies_once(self):
        for gone in (0, self.P, self.G - self.P):  # gone=0: one missed sample only, still counts
            with self.subTest(gone=gone):
                self.notify.reset_mock()
                d = self.daemon()
                d.mem["A"] = (True, gone)
                self.running.update(A=True, B=False)
                d.step()
                msgs = self.told("很快又在运行了")
                self.assertEqual(len(msgs), 1, self.messages())
                self.assertIn("A 关掉后很快又在运行了，后台进程这次没有同步", msgs[0])
                self.assertEqual(d.mem["A"], (True, None))
                self.handle.assert_not_called()
                d.step()  # still running: no second notice
                self.assertEqual(len(self.told("很快又在运行了")), 1)

    def test_b_b_back_never_notifies(self):
        for gone in (0, self.P, self.G - self.P, self.G, self.G + self.P):  # open-b syncs by itself
            with self.subTest(gone=gone):
                self.notify.reset_mock()
                d = self.daemon()
                d.mem["B"] = (True, gone)
                self.running.update(A=True, B=True)
                self.fake.busy_on = "all"
                d.step()
                self.assertEqual(self.told("很快又在运行了"), [])
                self.assertEqual(d.mem["B"], (True, None))

    def test_b_a_back_after_grace_wait_for_lock_is_silent(self):
        for gone in (self.G, self.G + self.P, self.S):
            with self.subTest(gone=gone):
                self.notify.reset_mock()
                d = self.daemon()
                d.mem["A"] = (True, gone)  # was due, the lock was busy; A is back before handle() ran
                self.running.update(A=True, B=False)
                d.step()
                self.assertEqual(self.told("很快又在运行了"), [])

    def test_b_never_gone_or_unknown_sample_is_silent(self):
        d = self.daemon()
        d.mem["A"] = (True, None)
        d.step()
        d.mem["A"] = (True, 9)
        self.running["A"] = None  # unknown clears the count; the next True sees gone=None
        d.step()
        self.running["A"] = True
        d.step()
        self.assertEqual(self.told("很快又在运行了"), [])

    def test_b_normal_due_processing_does_not_notify_back_early(self):
        d = self.daemon()
        self.running["A"] = False
        d.mem["A"] = (True, self.G - self.P)
        self.handle.return_value = (True, None)
        d.step()
        self.running["A"] = True  # the reopened A is seen
        d.step()
        self.assertEqual(self.told("很快又在运行了"), [])
        self.assertEqual(self.handle.call_count, 1)

    def test_c_successful_reopen_keeps_seen_so_next_exit_counts_from_zero(self):
        d = self.daemon()
        self.running["A"] = False
        d.mem["A"] = (True, self.G - self.P)
        self.handle.return_value = (True, None)  # what handle() returns after a successful reopen
        d.step()
        self.assertEqual(self.handle.call_count, 1)
        self.assertEqual(d.mem["A"], (True, None))
        # A vanishes again before the next sample ever saw it
        seen = []
        for _ in range(self.G // self.P + 1):
            d.step()
            seen.append(d.mem["A"][1])
        # the sample at GRACE seconds is handled and its entry replaced
        self.assertEqual(seen, [i * self.P for i in range(self.G // self.P)] + [None])
        self.assertEqual(self.handle.call_count, 2)  # handled again only at GRACE seconds
        self.assertEqual(self.told("很快又在运行了"), [])

    def test_g_nonbusy_lock_error_notifies_and_stops_retrying(self):
        d = self.daemon()
        self.running["A"] = False
        d.mem["A"] = (True, self.G - self.P)
        with patch.object(d, "hold", side_effect=PermissionError("lock dir")) as hold:
            d.step()
            d.step()
            d.step()
        self.assertEqual(hold.call_count, 1)
        msgs = self.told("拿不到 claude-switch 的锁")
        self.assertEqual(len(msgs), 1, self.messages())
        self.assertIn("没有同步和重开 A", msgs[0])
        self.assertIn("lock dir", msgs[0])
        self.assertEqual(d.mem["A"], (False, None))
        self.handle.assert_not_called()

    def test_g_nonbusy_lock_error_for_a_does_not_skip_b(self):
        d = self.daemon()
        self.running.update(A=False, B=False)
        d.mem = {"A": (True, self.G - self.P), "B": (True, self.G - self.P)}
        with patch.object(d, "hold", side_effect=PermissionError("lock dir")) as hold:
            d.step()
        self.assertEqual(hold.call_count, 2)  # continue, not break
        self.assertEqual(len(self.told("拿不到 claude-switch 的锁")), 2)
        self.assertEqual(d.mem, {"A": (False, None), "B": (False, None)})

    def test_g_busy_still_breaks_the_loop(self):
        d = self.daemon()
        self.fake.busy_on = "all"
        self.running.update(A=False, B=False)
        d.mem = {"A": (True, self.G - self.P), "B": (True, self.G - self.P)}
        with patch.object(d, "hold", wraps=d.hold) as hold:
            d.step()
        self.assertEqual(hold.call_count, 1)
        self.assertEqual(d.mem["B"], (True, self.G))  # B kept counting

    def test_g_b_running_busy_alerts_at_stuck_once_an_hour_and_resets_on_lock(self):
        d = self.daemon()
        self.fake.busy_on = "all"
        self.running.update(A=True, B=True)
        stuck_steps = self.b.STUCK // self.b.POLL
        for i in range(stuck_steps - 1):
            d.step()
            self.now += self.b.POLL
        self.assertEqual(d.b_busy, self.b.STUCK - self.b.POLL)
        self.assertEqual(self.told("拿不到 claude-switch 的锁"), [])
        d.step()
        self.assertEqual(len(self.told("拿不到 claude-switch 的锁")), 1)
        self.assertIn("5 分钟以上", self.messages()[-1])
        for _ in range(10):
            self.now += self.b.POLL
            d.step()
        self.assertEqual(len(self.told("拿不到 claude-switch 的锁")), 1)  # same hour: silent
        self.now += 3600
        d.step()
        self.assertEqual(len(self.told("拿不到 claude-switch 的锁")), 2)
        self.fake.busy_on = ()
        d.step()
        self.assertIsNotNone(d.lock)
        self.assertEqual(d.b_busy, 0)

    def test_g_b_busy_below_stuck_is_silent_and_confirmed_absence_resets_it(self):
        d = self.daemon()
        self.fake.busy_on = "all"
        self.running.update(A=True, B=True)
        for _ in range(5):
            d.step()
        self.assertEqual(d.b_busy, 5 * self.b.POLL)
        self.assertEqual(self.messages(), [])
        self.running["B"] = None  # unknown: keeps the count
        d.step()
        self.assertEqual(d.b_busy, 5 * self.b.POLL)
        self.running["B"] = False  # confirmed absent: starts again
        d.step()
        self.assertEqual(d.b_busy, 0)
        self.running["B"] = True
        d.step()
        self.assertEqual(d.b_busy, self.b.POLL)
        self.assertEqual(self.messages(), [])

    def test_g_check_exception_is_retried_next_round(self):
        d = self.daemon()
        with patch.object(self.b, "exclusion_problems",
                          side_effect=[OSError("settings gone"), ["p1"], ["p1"]]) as excl:
            with self.assertRaises(OSError):
                d.step()
            self.assertIsNone(d.checked)  # not marked as checked
            d.step()  # same clock: still rechecked
            self.assertEqual(excl.call_count, 2)
            self.assertIsNotNone(d.checked)
            d.step()
            self.assertEqual(excl.call_count, 2)  # now it waits CHECK_EVERY
        self.assertEqual(self.told("定时任务排除检查不通过：p1"), ["定时任务排除检查不通过：p1"])

class ReviewRound2Tests(Fixture):
    def journal(self, kind):
        j = Path(self.cs.JOURNAL)
        if kind == "truncated":
            j.write_bytes(b'{"op":"switch","step":')
        elif kind == "empty":
            j.write_bytes(b"")
        elif kind == "not an object":
            j.write_bytes(b"[1,")
        elif kind == "unreadable":
            j.write_text('{"op":"switch"}')
            j.chmod(0o000)
        elif kind == "dangling link":
            j.symlink_to(self.home / "nowhere")
        return j

    KINDS = ("truncated", "empty", "not an object", "unreadable", "dangling link")

    def clear_journal(self, j):
        if j.is_symlink() or j.exists() or os.path.lexists(j):
            if not j.is_symlink():
                j.chmod(0o600)
            j.unlink()

    def test_1_switch_pending_sees_any_journal_file(self):
        self.assertFalse(self.b.switch_pending(self.cs))
        self.pending()
        self.assertTrue(self.b.switch_pending(self.cs))
        Path(self.cs.JOURNAL).unlink()
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                j = self.journal(kind)
                try:
                    self.assertTrue(self.b.switch_pending(self.cs))
                finally:
                    self.clear_journal(j)
        self.assertFalse(self.b.switch_pending(self.cs))

    def test_1_unreadable_journal_problems_sync_and_reopen_a(self):
        self.session(MAIN, "only_a", "x")
        self.session(self.spare, "only_b", "y")
        before = tree_state(self.sess)
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                j = self.journal(kind)
                try:
                    bad = self.b.problems(self.cs)
                    self.assertEqual(len(bad), 1, bad)
                    self.assertIn("没做完的切换", bad[0])
                    with patch.object(self.cs, "sync_sessions") as engine:
                        with self.assertRaisesRegex(RuntimeError, "没做完的切换"):
                            self.b.sync(self.cs)
                    engine.assert_not_called()
                    self.assertEqual(tree_state(self.sess), before)
                    self.command.reset_mock()
                    self.notify.reset_mock()
                    self.assertIs(self.b.reopen(self.cs, "A"), False)
                    self.command.assert_not_called()  # no open
                    self.assertIn("没有重开 A", self.notify.call_args.args[0])
                    self.assertIs(self.b.reopen(self.cs, "B"), False)
                    self.command.assert_not_called()
                finally:
                    self.clear_journal(j)

    def test_1_unreadable_journal_open_b_stops_before_any_write(self):
        fake = FakeLock(self.cs)
        self.session(MAIN, "only_a", "x")
        j = self.journal("truncated")
        before = tree_state(self.sess)
        with patch.object(self.b, "state", return_value=False), patch.object(self.b, "load_cs", return_value=self.cs), \
                patch.object(self.cs, "lock", side_effect=fake.lock), patch.object(self.cs, "backup") as backup:
            self.assertEqual(self.b.cmd_open_b(), 1)
        backup.assert_not_called()
        self.command.assert_not_called()
        self.assertEqual(tree_state(self.sess), before)
        self.assertIn("没做完的切换", self.notify.call_args.args[0])

    def test_2_owned_with_non_string_members_is_unreadable_settings(self):
        original = self.settings.read_text()
        for label, owned in (("number", [42]), ("object", [{"account": self.spare}]),
                             ("null member", [MAIN, None]), ("nested list", [[MAIN]]), ("bool", [True])):
            with self.subTest(label=label):
                write_json(self.settings, {"owned": owned})
                try:
                    bad = self.b.exclusion_problems(self.cs)
                    self.assertEqual(len(bad), 1, bad)
                    self.assertIn("读不到 Claude Accounts 的设置", bad[0])
                finally:
                    self.settings.write_text(original)
        write_json(self.settings, {"owned": []})  # an empty list of strings is fine
        self.assertEqual(self.b.exclusion_problems(self.cs), [])

    def test_3_copy_stamps_the_bytes_read_not_the_source_now(self):
        src = self.home / "src.json"
        dst = self.home / "dst.json"
        src.write_bytes(b'{"v": "read"}')
        os.utime(src, (BASE_TIME, BASE_TIME + 60))
        dst.write_bytes(b'{"v": "old"}')
        real_utime = os.utime
        done = []

        def rewrite_then_utime(path, *a, **k):
            if not done:
                done.append(1)
                src.write_bytes(b'{"v": "rewritten after read"}')
                real_utime(src, (BASE_TIME, BASE_TIME + 600))
            return real_utime(path, *a, **k)

        with patch.object(self.b.os, "utime", side_effect=rewrite_then_utime):
            self.b.checked_copy(str(src), str(dst))
        self.assertEqual(dst.read_bytes(), b'{"v": "read"}')
        self.assertEqual(dst.stat().st_mtime_ns, (BASE_TIME + 60) * 10**9)
        self.assertGreater(src.stat().st_mtime_ns, dst.stat().st_mtime_ns)  # so the next sync copies again

    def test_3_source_replaced_atomically_after_read_still_stamps_read_mtime(self):
        src = self.home / "src.json"
        dst = self.home / "dst.json"
        src.write_bytes(b'{"v": "read"}')
        os.utime(src, (BASE_TIME, BASE_TIME + 60))
        dst.write_bytes(b'{"v": "old"}')
        real_open = open
        done = []

        class ReplaceAfterRead:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

            def fileno(self):
                return self.f.fileno()

            def read(self, *a):
                data = self.f.read(*a)
                if not done:
                    done.append(1)
                    tmp = self.f.name + ".new"
                    Path(tmp).write_bytes(b'{"v": "replaced"}')
                    os.utime(tmp, (BASE_TIME, BASE_TIME + 600))
                    os.replace(tmp, src)  # new inode: only the open fd still describes the bytes read
                return data

        def open_src(path, mode="r", *a, **k):
            f = real_open(path, mode, *a, **k)
            return ReplaceAfterRead(f) if os.fspath(path) == str(src) and "b" in mode else f

        with patch("builtins.open", side_effect=open_src):
            self.b.checked_copy(str(src), str(dst))
        self.assertEqual(done, [1])
        self.assertEqual(dst.read_bytes(), b'{"v": "read"}')
        self.assertEqual(dst.stat().st_mtime_ns, (BASE_TIME + 60) * 10**9)

    def test_3_copy_keeps_mode_bits_and_ns_mtime(self):
        src = self.home / "src.json"
        dst = self.home / "dst.json"
        src.write_bytes(b"{}")
        src.chmod(0o640)
        os.utime(src, ns=(1_700_000_000_123_456_789, 1_700_000_001_987_654_321))
        dst.write_bytes(b"{}")
        self.b.checked_copy(str(src), str(dst))
        self.assertEqual(dst.stat().st_mode & 0o7777, 0o640)
        self.assertEqual(dst.stat().st_mtime_ns, 1_700_000_001_987_654_321)

    def test_4_osascript_nonzero_is_reported_not_raised(self):
        spec = importlib.util.spec_from_file_location("launcher_notify2", ROOT / "claude_dual.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        argv = ["/usr/bin/osascript"]
        self.command.side_effect = subprocess.CalledProcessError(1, argv, b"", b"boom")
        cs = MagicMock()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            m.notify("hello", cs)  # must not raise
        self.assertIn("hello", err.getvalue())
        self.assertIn("notification failed", err.getvalue())
        cs.log.assert_called_once_with("claude-dual: hello")
        self.assertIs(self.command.call_args.kwargs["check"], True)

    def test_8_toggle_survives_engine_load_failure(self):
        paused = Path(self.b.PAUSED)
        self.assertFalse(paused.exists())
        with patch.object(self.b, "load_cs", side_effect=FileNotFoundError("no engine")):
            self.assertEqual(self.b.toggle(), 0)
            self.assertTrue(paused.exists())  # the switch itself still happened
            self.assertEqual(self.notify.call_count, 1)
            msg, cs = self.notify.call_args.args
            self.assertIsNone(cs)
            self.assertIn("已暂停", msg)
            self.assertIn("没写进 switch.log", msg)
            self.assertIn("no engine", msg)
            self.notify.reset_mock()
            self.assertEqual(self.b.toggle(), 0)
            self.assertFalse(paused.exists())
            self.assertEqual(self.notify.call_count, 1)
            self.assertIn("已恢复", self.notify.call_args.args[0])
            self.assertIn("没写进 switch.log", self.notify.call_args.args[0])

    def test_8_toggle_with_engine_has_no_log_warning(self):
        self.b.toggle()
        self.assertNotIn("没写进", self.notify.call_args.args[0])


class Reproductions(Fixture):
    # Regression cases from the v2 review rounds that still apply.
    def test_malformed_config_is_reported_as_preflight_failure(self):
        write_json(self.a / "config.json", [])
        problems = self.b.problems(self.cs)  # must not raise
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("读不到 A 登录的账号", problems[0])
        with self.assertRaisesRegex(RuntimeError, "instance A account is"):
            self.b.sync(self.cs)

    def test_tombstone_existing_stale_copy_documents_dependency_behavior(self):
        self.tombstone(MAIN, "deleted")
        newer = self.session(MAIN, "deleted", "newer metadata despite A tombstone", 30)
        stale = self.session(self.spare, "deleted", "B existing metadata")
        tombstone = self.org(MAIN) / "deleted_deleted"
        before = file_state(tombstone)
        result = self.b.sync(self.cs)
        self.assertEqual(stale.read_bytes(), newer.read_bytes())
        self.assertEqual(stale.stat().st_mtime_ns, newer.stat().st_mtime_ns)
        self.assertEqual(result["accounts"], {MAIN: 0, self.spare: 1})
        self.assertEqual(result["new"], {"A": 0, "B": 0})  # the key existed on both sides
        self.assertEqual(file_state(tombstone), before)

    def test_is_b_line_requires_standalone_flag(self):
        line = f"{self.b.BIN} --trace-label={self.b.FLAG}"
        self.assertFalse(self.b.is_b_line(line), line)

    def test_install_login_rejects_mismatched_profile_before_replacing_b(self):
        self.pause()
        write_json(self.profile / "config-keys.json", {"lastKnownAccountUuid": OTHER})
        before_a, before_b = tree_state(self.a), tree_state(self.alt)
        with patch.object(self.b, "b_running", return_value=False):
            with self.assertRaises(AssertionError):
                self.b.install_login()
        self.assertEqual(tree_state(self.a), before_a)
        self.assertEqual(tree_state(self.alt), before_b)


class D7Tests(DaemonFixture):
    """Design D7 (gate G14): B opens from its own copy of Claude.app with the "B" icon."""

    ORIG = "18.19841.1"

    def setUp(self):
        super().setUp()
        b = self.b
        self.orig = self.home / "orig" / "Claude.app"
        self.enter(patch.object(b, "BUNDLE", str(self.orig)))
        self.make_app(self.orig, self.ORIG)
        self.clones = Path(b.CLONES)
        self.calls = []
        self.fails = set()  # "cp" | "codesign" | "osascript"
        self.drift = None  # version written into the copy right after cp (mismatch test)
        self.ps = self.enter(patch.object(b, "ps_lines", return_value=["ARGS"]))
        self.command.side_effect = self.fake_run

    @staticmethod
    def make_app(app, version, icon=False):
        app = Path(app)
        (app / "Contents" / "Resources").mkdir(parents=True, exist_ok=True)
        (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleVersion": version}))
        if icon:
            (app / "Icon\r").write_bytes(b"")
        return app

    def clone(self, folder, version, icon=True):
        return self.make_app(self.clones / folder / "Claude.app", version, icon)

    def fake_run(self, argv, **kw):
        name = os.path.basename(argv[0])
        self.calls.append(name)
        if name in self.fails:
            raise subprocess.CalledProcessError(1, argv)
        if name == "cp":
            self.assertEqual(argv[:3], ["/bin/cp", "-c", "-R"])
            self.assertEqual(argv[3], str(self.orig))
            shutil.copytree(argv[3], argv[4], symlinks=True)
            if self.drift:
                self.make_app(argv[4], self.drift)
        elif name == "osascript":
            Path(argv[-1], "Icon\r").write_bytes(b"")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    def partials(self):
        return [p.name for p in self.clones.iterdir() if p.name.endswith(".partial")] if self.clones.exists() else []

    def folders(self):
        return sorted(p.name for p in self.clones.iterdir()) if self.clones.exists() else []

    # ---- process lines ----
    def lines(self):
        b = self.b
        c = f"{b.CLONES}/18.1.0/Claude.app/Contents/MacOS/Claude"
        return {
            "orig A": (b.BIN, ("", False), True, False),
            "orig A startup": (f"{b.BIN} --startup", (" --startup", False), True, False),
            "orig B": (f"{b.BIN} {b.FLAG}", (f" {b.FLAG}", False), False, True),
            "clone B": (f"{c} {b.FLAG}", (f" {b.FLAG}", True), False, True),
            "clone no args = A": (c, ("", True), True, False),
            "clone with A dir": (f"{c} --user-data-dir={b.APP_A}", (f" --user-data-dir={b.APP_A}", True), True, False),
            "clone helper": (f"{c} --type=renderer {b.FLAG}", None, False, False),
            "clone Helper.app": (f"{b.CLONES}/18.1.0/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/Claude Helper --type=gpu",
                                 None, False, False),
            "clone Helper.app no type": (f"{b.CLONES}/18.1.0/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/Claude Helper",
                                         None, False, False),
            "orig Helper.app": ("/Applications/Claude.app/Contents/Frameworks/Claude Helper.app/Contents/MacOS/Claude Helper",
                                None, False, False),
            "other path": (f"{self.home}/Other/Claude.app/Contents/MacOS/Claude {b.FLAG}", None, False, False),
            "sibling of CLONES": (f"{b.CLONES}-x/18.1.0/Claude.app/Contents/MacOS/Claude {b.FLAG}", None, False, False),
            "glued after exe": (f"{b.BIN}2 --startup", None, False, False),
            "glued after clone exe": (f"{c}x {b.FLAG}", None, False, False),
            "FLAG as value": (f"{b.BIN} --trace-label={b.FLAG}", (f" --trace-label={b.FLAG}", False), True, False),
            "clone FLAG as value": (f"{c} --trace-label={b.FLAG}", (f" --trace-label={b.FLAG}", True), True, False),
        }

    def test_main_args_is_a_is_b_matrix(self):
        b = self.b
        for label, (line, args, is_a, is_b) in self.lines().items():
            with self.subTest(label=label):
                self.assertEqual(b.main_args(line), args)
                self.assertIs(b.is_a_line(line), is_a)
                self.assertIs(b.is_b_line(line), is_b)

    def test_has_arg_needs_a_whole_argument(self):
        h = self.b.has_arg
        self.assertTrue(h(" --a --b", "--b"))
        self.assertTrue(h(" --b --a", "--b"))
        self.assertFalse(h(" --b2", "--b"))
        self.assertFalse(h(" x=--b", "--b"))
        self.assertFalse(h("", "--b"))

    # ---- states ----
    def run_states(self, *lines):
        self.command.side_effect = [subprocess.CompletedProcess([], 0, "\n".join(["ARGS", *lines]))]
        return self.fresh().states()

    def fresh(self):  # the real states(): DaemonFixture patches b.states
        spec = importlib.util.spec_from_file_location("launcher_fresh", ROOT / "claude_dual.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_states_ps_failure_has_four_keys(self):
        self.command.side_effect = [OSError("no ps")]
        self.assertEqual(self.fresh().states(), {"A": None, "B": None, "copyAsA": False})

    def test_states_ignores_shipit_line(self):  # no ShipIt guard
        b = self.b
        st = self.run_states(b.BIN, "/Applications/Claude.app/Contents/Frameworks/Squirrel.framework/Resources/ShipIt com.x")
        self.assertEqual(st, {"A": True, "B": False, "copyAsA": False})

    def test_states_clone_without_args_is_a_and_copy_as_a(self):
        b = self.b
        c = f"{b.CLONES}/18.1.0/Claude.app/Contents/MacOS/Claude"
        self.assertEqual(self.run_states(c), {"A": True, "B": False, "copyAsA": True})
        self.assertEqual(self.run_states(f"{c} {b.FLAG}"), {"A": False, "B": True, "copyAsA": False})
        self.assertEqual(self.run_states(f"{c} --type=renderer"), {"A": False, "B": False, "copyAsA": False})
        self.assertFalse(self.run_states(b.BIN, f"{c} {b.FLAG}")["copyAsA"])

    # ---- Daemon.step ----
    def test_step_handles_due_instance_even_if_shipit_flag_present(self):
        d = self.daemon()
        self.running.update(A=False, shipit=True)  # a stale key must not hold the instance back
        d.mem["A"] = (True, self.G - self.P)
        d.step()
        self.handle.assert_called_once_with(self.cs, "A", False)
        self.assertEqual(d.mem["A"], (False, None))

    def test_step_copy_as_a_alerts_once_per_hour(self):
        d = self.daemon()
        self.running["copyAsA"] = True
        for _ in range(3):
            d.step()
        hits = [m for m in self.messages() if "带「B」图标" in m]
        self.assertEqual(len(hits), 1)
        self.assertIn("Cmd-Q", hits[0])
        self.now += 3600
        d.step()
        self.assertEqual(len([m for m in self.messages() if "带「B」图标" in m]), 2)
        self.running["copyAsA"] = False
        self.now += 3600
        d.step()
        self.assertEqual(len([m for m in self.messages() if "带「B」图标" in m]), 2)

    # ---- bundle_version / has_icon ----
    def test_bundle_version_int_tuple_or_none(self):
        bv = self.b.bundle_version
        self.assertEqual(bv(str(self.orig)), (18, 19841, 1))
        self.assertIsNone(bv(str(self.home / "nope")))
        for bad in ("abc", "18.x.1", "", "18..1"):
            with self.subTest(version=bad):
                self.make_app(self.home / "bad" / "Claude.app", bad)
                self.assertIsNone(bv(str(self.home / "bad" / "Claude.app")))
        (self.home / "bad" / "Claude.app" / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"x": 1}))
        self.assertIsNone(bv(str(self.home / "bad" / "Claude.app")))
        (self.home / "bad" / "Claude.app" / "Contents" / "Info.plist").write_bytes(b"not a plist")
        self.assertIsNone(bv(str(self.home / "bad" / "Claude.app")))

    # ---- ensure_b_app (G14) ----
    def test_g14_no_clone_builds_new_with_icon(self):
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertTrue(self.b.has_icon(got))
        self.assertEqual(self.b.bundle_version(got), (18, 19841, 1))
        self.assertEqual(self.partials(), [])
        self.assertEqual(self.folders(), [self.ORIG])
        self.assertEqual(self.calls, ["cp", "codesign", "osascript"])
        self.notify.assert_not_called()

    def test_g14_older_clone_unused_is_replaced_and_removed(self):
        self.clone("18.1.0", "18.1.0")
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertEqual(self.folders(), [self.ORIG])
        self.notify.assert_not_called()

    def test_g14_older_clone_in_use_is_kept(self):
        old = self.clone("18.1.0", "18.1.0")
        self.ps.return_value = ["ARGS", f"{old}/Contents/MacOS/Claude {self.b.FLAG}"]
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertEqual(self.folders(), ["18.1.0", self.ORIG])

    def test_g14_ps_failure_keeps_old_clones(self):  # cannot tell what is in use
        self.clone("18.1.0", "18.1.0")
        self.ps.return_value = None
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertEqual(self.folders(), ["18.1.0", self.ORIG])

    def test_g14_old_clone_removal_failure_is_only_logged(self):
        self.clone("18.1.0", "18.1.0")
        real = shutil.rmtree
        def rm(path, *a, **k):
            if str(path).endswith("18.1.0"):
                raise OSError("protected")
            return real(path, *a, **k)
        with patch.object(self.b.shutil, "rmtree", side_effect=rm), patch.object(self.cs, "log") as log:
            got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertTrue((self.clones / "18.1.0").exists())
        self.assertTrue(any("could not remove" in c.args[0] for c in log.call_args_list))
        self.notify.assert_not_called()

    def test_g14_equal_clone_with_icon_is_reused_without_commands(self):
        app = self.clone(self.ORIG, self.ORIG)
        before = tree_state(self.clones)
        self.assertEqual(self.b.ensure_b_app(self.cs), str(app))
        self.assertEqual(self.calls, [])
        self.assertEqual(tree_state(self.clones), before)
        self.notify.assert_not_called()

    def test_g14_equal_clone_without_icon_is_not_modified_but_replaced(self):  # B's updater updated its copy in place
        old = self.clone(self.ORIG, self.ORIG, icon=False)
        with patch.object(self.b.time, "time", return_value=1234567.9):
            got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / f"{self.ORIG}-1234567" / "Claude.app"))
        self.assertTrue(self.b.has_icon(got))
        self.assertEqual(self.calls, ["cp", "codesign", "osascript"])
        self.assertNotIn(str(old), " ".join(map(str, self.command.call_args.args[0])))  # osascript ran on the new copy
        self.assertEqual(self.folders(), [f"{self.ORIG}-1234567"])  # the iconless copy is removed (not in use)
        self.notify.assert_not_called()

    def test_g14_equal_clone_without_icon_in_use_is_kept(self):
        old = self.clone(self.ORIG, self.ORIG, icon=False)
        self.ps.return_value = ["ARGS", f"{old}/Contents/MacOS/Claude"]  # the updater relaunched it as A
        with patch.object(self.b.time, "time", return_value=1234567.9):
            got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / f"{self.ORIG}-1234567" / "Claude.app"))
        self.assertEqual(self.folders(), [self.ORIG, f"{self.ORIG}-1234567"])
        self.assertFalse(self.b.has_icon(str(old)))

    def test_g14_copy_updated_in_place_under_old_folder_name(self):  # the folder keeps the old version's name
        old = self.clone("18.1.0", self.ORIG, icon=False)
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertEqual(self.calls, ["cp", "codesign", "osascript"])
        self.assertNotIn(str(old), " ".join(map(str, self.command.call_args.args[0])))
        self.assertEqual(self.folders(), [self.ORIG])

    def test_g14_same_version_prefers_the_copy_with_icon(self):
        self.clone(self.ORIG, self.ORIG, icon=False)  # "/" sorts after "-": without the key this one would win
        good = self.clone(f"{self.ORIG}-1234567", self.ORIG)
        self.assertEqual(self.b.ensure_b_app(self.cs), str(good))
        self.assertEqual(self.calls, [])

    def test_g14_newer_without_icon_beats_same_version_with_icon(self):  # version first, icon second
        newer = self.clone("18.20000.0", "18.20000.0", icon=False)
        self.clone(self.ORIG, self.ORIG)
        before = tree_state(self.clones)
        self.assertEqual(self.b.ensure_b_app(self.cs), str(newer))
        self.assertEqual(self.calls, [])
        self.assertEqual(tree_state(self.clones), before)

    def test_g14_repeated_failures_leave_at_most_one_partial(self):
        self.clone(self.ORIG, self.ORIG, icon=False)  # forces the -<timestamp> name, new on every try
        self.fails = {"osascript"}
        for ts in (1000.0, 2000.0, 3000.0):
            with patch.object(self.b.time, "time", return_value=ts):
                self.assertEqual(self.b.ensure_b_app(self.cs), str(self.orig))
        self.assertEqual(self.partials(), [f"{self.ORIG}-3000.partial"])
        self.assertEqual(self.folders(), [self.ORIG, f"{self.ORIG}-3000.partial"])  # nothing else removed

    def test_g14_osascript_stderr_reaches_the_notice(self):
        def run(argv, **kw):
            if os.path.basename(argv[0]) == "osascript":
                raise subprocess.CalledProcessError(7, argv, b"", b"\xff" + b"x" * 400 + "\nsetIcon failed (-2700) \u2717\n".encode())
            return self.fake_run(argv, **kw)
        self.command.side_effect = run
        self.assertEqual(self.b.ensure_b_app(self.cs), str(self.orig))
        msg = self.notify.call_args.args[0]
        self.assertIn(self.b.t("icon_failed", code=7, err=""), msg)
        self.assertTrue(msg.endswith("setIcon failed (-2700) \u2717')"), msg)  # the tail is kept, stripped
        self.assertNotIn("\ufffd", msg)  # the head past 300 characters is cut

    def test_g14_newer_clone_is_not_downgraded(self):
        app = self.clone("18.20000.0", "18.20000.0")
        self.assertEqual(self.b.ensure_b_app(self.cs), str(app))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.folders(), ["18.20000.0"])

    def test_g14_newer_clone_without_icon_is_opened_untouched(self):  # no downgrade, no setIcon on a copy that ran
        app = self.clone("18.20000.0", "18.20000.0", icon=False)
        before = tree_state(self.clones)
        self.assertEqual(self.b.ensure_b_app(self.cs), str(app))
        self.assertEqual(self.calls, [])
        self.assertEqual(tree_state(self.clones), before)
        self.notify.assert_not_called()

    def test_g14_newest_of_several_clones_wins(self):
        self.clone("a", "18.1.0")
        newest = self.clone("b", "18.30000.0")
        self.clone("c", "18.2.0")
        self.assertEqual(self.b.ensure_b_app(self.cs), str(newest))
        self.assertEqual(self.calls, [])

    def test_g14_versions_compare_as_integers(self):
        self.clone("18.9999.0", "18.9999.0")  # "18.9999.0" > "18.19841.1" as strings, lower as numbers
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertIn("cp", self.calls)

    def test_g14_partial_dir_is_not_a_clone(self):
        self.make_app(self.clones / "18.30000.0.partial" / "Claude.app", "18.30000.0", icon=True)
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertIn("cp", self.calls)
        self.assertEqual(self.notify.call_count, 0)

    def test_g14_stale_partial_of_same_name_is_rebuilt(self):
        self.make_app(self.clones / f"{self.ORIG}.partial" / "Claude.app", "1.0.0")
        (self.clones / f"{self.ORIG}.partial" / "junk").write_bytes(b"x")
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertEqual(self.partials(), [])

    def test_g14_unreadable_original_notifies_and_falls_back(self):
        for label, version in (("missing", None), ("non-numeric", "18.x.1")):
            with self.subTest(label=label):
                self.notify.reset_mock()
                shutil.rmtree(self.orig, ignore_errors=True)
                if version:
                    self.make_app(self.orig, version)
                self.assertEqual(self.b.ensure_b_app(self.cs), str(self.orig))
                self.assertEqual(self.notify.call_count, 1)
                self.assertIn("没能准备带「B」图标的 Claude", self.notify.call_args.args[0])
                self.assertFalse(self.clones.exists())
                self.assertEqual(self.calls, [])

    def test_g14_unreadable_original_leaves_existing_clones_alone(self):
        self.clone("18.1.0", "18.1.0")
        shutil.rmtree(self.orig)
        before = tree_state(self.clones)
        self.assertEqual(self.b.ensure_b_app(self.cs), str(self.orig))
        self.assertEqual(tree_state(self.clones), before)

    def test_g14_failures_fall_back_to_original_without_dest(self):
        for what in ("cp", "codesign", "osascript", "drift"):
            with self.subTest(what=what):
                self.notify.reset_mock()
                self.calls.clear()
                self.fails, self.drift = ({what}, None) if what != "drift" else (set(), "18.1.2")
                self.assertEqual(self.b.ensure_b_app(self.cs), str(self.orig))
                self.assertEqual(self.notify.call_count, 1)
                self.assertIn("没能准备带「B」图标的 Claude", self.notify.call_args.args[0])
                self.assertFalse((self.clones / self.ORIG).exists())
                self.assertEqual(self.folders(), self.partials())  # at most a leftover .partial

    def test_g14_failure_leaves_partial_that_is_skipped_next_time(self):
        self.fails = {"codesign"}
        self.assertEqual(self.b.ensure_b_app(self.cs), str(self.orig))
        self.assertEqual(self.partials(), [f"{self.ORIG}.partial"])
        self.fails.clear()
        self.calls.clear()
        got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / self.ORIG / "Claude.app"))
        self.assertEqual(self.partials(), [])

    def test_g14_icon_missing_after_osascript_is_an_error(self):
        with patch.object(self.b, "has_icon", return_value=False):
            self.assertEqual(self.b.ensure_b_app(self.cs), str(self.orig))
        self.assertEqual(self.notify.call_count, 1)
        self.assertFalse((self.clones / self.ORIG).exists())

    def test_g14_same_name_target_gets_timestamp_suffix(self):
        (self.clones / self.ORIG).mkdir(parents=True)  # another old copy used the name; no usable app in it
        (self.clones / self.ORIG / "keep.txt").write_bytes(b"x")
        with patch.object(self.b.time, "time", return_value=1234567.9):
            got = self.b.ensure_b_app(self.cs)
        self.assertEqual(got, str(self.clones / f"{self.ORIG}-1234567" / "Claude.app"))
        self.assertTrue(self.b.has_icon(got))
        self.assertEqual(self.notify.call_count, 0)

    def test_g14_in_use_is_a_path_prefix_test(self):
        iu = self.b.in_use
        self.assertTrue(iu("/x/18.1", ["ARGS", "/x/18.1/Claude.app/Contents/MacOS/Claude"]))
        self.assertFalse(iu("/x/18.1", ["ARGS", "/x/18.10/Claude.app/Contents/MacOS/Claude"]))
        self.assertFalse(iu("/x/18.1", []))


class LanguageAndConfig(unittest.TestCase):
    """Message language and account B come from the config file, else from macOS settings."""

    def load(self, config=None, languages=None):
        tmp = tempfile.TemporaryDirectory(prefix="lang fixture ", dir=os.environ["HOME"])
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        if config is not None:
            path = home / ".config" / "claude-dual" / "config.json"
            path.parent.mkdir(parents=True)
            path.write_text(config)
        if languages is not None:
            prefs = home / "Library" / "Preferences" / ".GlobalPreferences.plist"
            prefs.parent.mkdir(parents=True)
            prefs.write_bytes(plistlib.dumps({"AppleLanguages": languages}, fmt=plistlib.FMT_BINARY))
        with patch.dict(os.environ, {"HOME": str(home)}):
            spec = importlib.util.spec_from_file_location("launcher_lang", ROOT / "claude_dual.py")
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
        return m

    def test_english_by_default(self):
        for config, languages in ((None, None), ("{bad", None), ("[]", ["en-US"]), (None, ["zh-Hant-TW"]),
                                  (None, [42, "zh-Hans"]), (None, []),
                                  ('{"lang": "fr"}', ["de-DE"])):
            with self.subTest(config=config, languages=languages):
                m = self.load(config, languages)
                self.assertEqual(m.LANG, "en")
                self.assertEqual(m.t("sync_failed", e=ValueError("x")), "sync failed: ValueError('x')")

    def test_simplified_chinese_from_system_or_config(self):
        for config, languages in ((None, ["zh-Hans-CN", "en"]), (None, ["zh-CN"]), (None, ["zh"]), (None, ["zh-SG"]),
                                  ('{"lang": "zh"}', ["en-US"])):
            with self.subTest(config=config, languages=languages):
                self.assertEqual(self.load(config, languages).LANG, "zh")
        self.assertEqual(self.load('{"lang": "en"}', ["zh-Hans"]).LANG, "en")

    def test_every_message_has_both_languages_with_the_same_placeholders(self):
        m = self.load()
        fields = lambda s: sorted(f for _, f, _, _ in string.Formatter().parse(s) if f)
        for key, (en, zh) in m.MSG.items():
            with self.subTest(key=key):
                self.assertTrue(en and zh)
                self.assertEqual(fields(en), fields(zh))
                self.assertIsNone(re.search(r"[一-鿿]", en), en)

    def test_english_summary_reads_as_sentences(self):
        m = self.load('{"lang": "en"}')
        with patch.object(m, "state", return_value=True):
            self.assertEqual(m.summary("A", {"A": 2, "B": 1}, True, False),
                             "Relaunched A. Sync: new sessions for A: 2, for Claude B: 1. "
                             "Claude B shows the new ones (1) only after one Cmd-Q.")
        self.assertEqual(m.summary("B", None, False, True), "Paused: Claude B was not relaunched. The sync did not "
                         "finish (see the previous notification; if it stopped half way, part of it may be synced).")
        self.assertEqual(m.summary("A", {"A": 0, "B": 0}, False, False),
                         "A was not relaunched. Sync: new sessions for A: 0, for Claude B: 0.")

    def test_missing_account_b_blocks_sync_and_open(self):
        m = self.load('{"lang": "en"}')
        self.assertEqual(m.B_ACC, "")
        cs = SimpleNamespace(pending=lambda: None, JOURNAL="/nonexistent", SESS="/nonexistent",
                             account_dirs=MagicMock(side_effect=AssertionError("must not read")))
        self.assertEqual(m.exclusion_problems(cs), [f"account B is not set (b_account in {m.CONFIG})"])
        self.assertIn(f"account B is not set (b_account in {m.CONFIG})", m.problems(cs))
        with self.assertRaisesRegex(RuntimeError, "account B is not set"):
            m.sync(cs)
        self.assertEqual(self.load('{"b_account": 7}').B_ACC, "")


class ShellTests(unittest.TestCase):
    """install.py in a temporary HOME with --no-activate: the files it writes and removes."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="install fixture ", dir=os.environ["HOME"])
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = {"HOME": str(self.home), "TMPDIR": str(self.home), "PATH": "/usr/bin:/bin"}
        self.prefix = self.home / "Library" / "Application Support" / "claude-dual"
        self.apps = self.home / "Applications"
        self.plist = self.home / "Library" / "LaunchAgents" / "com.user.claude-dual.plist"
        self.config = self.home / ".config" / "claude-dual" / "config.json"
        self.app_b = self.home / "Library" / "Application Support" / "Claude-B"
        self.store = self.home / "Library" / "Application Support" / "Claude" / "claude-code-sessions"

    def install(self, *args, ok=True):
        result = subprocess.run(
            ["/usr/bin/python3", "-IB", str(ROOT / "install.py"), *args], cwd=self.home, env=self.env,
            capture_output=True, text=True, errors="replace", timeout=120)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def app(self, name, executable, identifier):
        folder = self.apps / name / "Contents"
        with (folder / "Info.plist").open("rb") as file:
            plist = plistlib.load(file)
        self.assertEqual(plist["CFBundleExecutable"], executable)
        self.assertEqual(plist["CFBundleIdentifier"], identifier)
        self.assertEqual(plist["CFBundlePackageType"], "APPL")
        self.assertIs(plist["LSUIElement"], True)
        shell = folder / "MacOS" / executable
        self.assertTrue(os.access(shell, os.X_OK), shell)
        return shell

    def commands(self, shell):
        return [line.strip() for line in shell.read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")]

    def run_with_fake(self, shell, expected_args):
        """Replace the installed claude_dual.py with a fake that checks how the app calls it."""
        (self.prefix / "claude_dual.py").write_text(
            "import sys\n"
            "assert sys.flags.isolated == 1 and sys.flags.optimize == 0\n"
            f"assert sys.argv[1:] == {expected_args!r}, sys.argv\n"
            "print('fake launcher reached')\n")
        result = subprocess.run(["/bin/bash", str(shell)], cwd=self.home, env=self.env,
                                capture_output=True, text=True, errors="replace", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "fake launcher reached\n")
        self.assertEqual(result.stderr, "")

    def test_install_writes_config_core_link_apps_and_plist(self):
        self.install("--no-activate", "--b-account", SPARE, "--lang", "en")
        self.assertEqual(json.loads(self.config.read_text()), {"b_account": SPARE, "lang": "en"})
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.prefix / "claude_dual.py").read_bytes(), (ROOT / "claude_dual.py").read_bytes())
        self.assertTrue((self.prefix / "badge_icon.js").is_file())
        link = self.app_b / "claude-code-sessions"
        self.assertEqual(os.readlink(link), str(self.store))
        core = shlex.quote(str(self.prefix / "claude_dual.py"))
        shell = self.app("Claude B.app", "claude-b", "local.claude-dual.b")
        self.assertEqual(self.commands(shell), [f"exec /usr/bin/python3 -I {core} open-b"])
        toggle = self.app("Claude Auto-Relaunch.app", "claude-dual-toggle", "local.claude-dual.toggle")
        self.assertEqual(self.commands(toggle), [f"exec /usr/bin/python3 -I {core} toggle"])
        a = self.app("Claude A.app", "claude-a", "local.claude-dual.a")
        self.assertEqual(self.commands(a), [f"exec /usr/bin/python3 -I {core} open-a"])
        with self.plist.open("rb") as file:
            plist = plistlib.load(file)
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", "-I", str(self.prefix / "claude_dual.py"), "daemon"])
        self.assertIs(plist["KeepAlive"], True)
        self.assertIs(plist["RunAtLoad"], True)
        self.assertEqual(plist["Label"], "com.user.claude-dual")
        self.run_with_fake(shell, ["open-b"])
        self.run_with_fake(toggle, ["toggle"])
        self.run_with_fake(a, ["open-a"])

    def test_reinstall_in_chinese_renames_the_apps_and_keeps_other_config(self):
        self.install("--no-activate", "--b-account", SPARE, "--lang", "en")
        conf = json.loads(self.config.read_text())
        self.config.write_text(json.dumps(dict(conf, extra=1)))
        self.install("--no-activate", "--lang", "zh")  # account B from the config
        self.assertEqual(json.loads(self.config.read_text()), {"b_account": SPARE, "lang": "zh", "extra": 1})
        self.assertFalse((self.apps / "Claude Auto-Relaunch.app").exists())
        self.app("Claude 自动重开 开关.app", "claude-dual-toggle", "local.claude-dual.toggle")

    def test_install_refuses_a_foreign_link_or_folder(self):
        self.app_b.mkdir(parents=True)
        (self.app_b / "claude-code-sessions").mkdir()
        r = self.install("--no-activate", "--b-account", SPARE, ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not a symlink", r.stderr)
        self.assertEqual(self.written(), [self.app_b])  # made by this test; nothing written

    def written(self):
        """What install.py wrote: the paths it owns that exist."""
        return [p for p in (self.config.parent, self.prefix, self.plist, self.apps, self.app_b) if os.path.lexists(p)]

    def test_install_refuses_a_foreign_app_with_one_of_its_names(self):
        for identifier in ("org.example.other", "local.claude-dual.other", "local.claude-dual.a"):
            with self.subTest(identifier=identifier):
                app = self.apps / "Claude B.app" / "Contents"
                app.mkdir(parents=True)
                (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
                (app / "owner.txt").write_text("keep")
                r = self.install("--no-activate", "--b-account", SPARE, "--lang", "en", ok=False)
                self.assertIn("not made by install.py", r.stderr)
                self.assertEqual((app / "owner.txt").read_text(), "keep")
                self.assertEqual(self.written(), [self.apps])
                shutil.rmtree(self.apps)

    def test_install_refuses_a_config_it_cannot_read(self):
        for content in ("{broken", "[]"):
            with self.subTest(content=content):
                self.config.parent.mkdir(parents=True, exist_ok=True)
                self.config.write_text(content)
                r = self.install("--no-activate", "--b-account", SPARE, ok=False)
                self.assertIn(str(self.config), r.stderr)
                self.assertEqual(self.config.read_text(), content)
                self.assertEqual(self.written(), [self.config.parent])

    def test_install_refuses_a_s_own_account_as_b(self):
        config_a = self.store.parent / "config.json"
        config_a.parent.mkdir(parents=True)
        config_a.write_text(json.dumps({"lastKnownAccountUuid": SPARE}))
        r = self.install("--no-activate", "--b-account", SPARE, ok=False)
        self.assertIn("instance A is signed in to", r.stderr)
        self.assertEqual(self.written(), [])

    def test_truncated_plist_counts_as_foreign(self):
        app = self.apps / "Claude B.app" / "Contents"
        app.mkdir(parents=True)
        (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "local.claude-dual.b"})[:-30])
        r = self.install("--no-activate", "--b-account", SPARE, "--lang", "en", ok=False)
        self.assertIn("not made by install.py", r.stderr)
        self.assertEqual(self.written(), [self.apps])
        self.install("--uninstall", "--no-activate")
        self.assertTrue((app / "Info.plist").exists())

    def test_leftover_temp_config_link_is_not_written_through(self):
        target = self.home / "unrelated.txt"
        target.write_text("keep")
        self.config.parent.mkdir(parents=True)
        (self.config.parent / "config.json.tmp").symlink_to(target)
        self.install("--no-activate", "--b-account", SPARE)
        self.assertEqual(target.read_text(), "keep")
        self.assertFalse(self.config.is_symlink())
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)

    def test_invalid_stored_language_is_replaced(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"b_account": SPARE, "lang": "fr"}))
        self.install("--no-activate")
        self.assertEqual(json.loads(self.config.read_text())["lang"], "en")  # no macOS prefs in this HOME

    def test_install_without_no_activate_refuses_a_fake_home(self):
        # a second guard: launchctl is replaced by a stub that fails, so a broken real_home()
        # can never reach this user's real launchd session from the test
        guarded = ("import runpy, sys; sys.argv = [sys.argv[1], *sys.argv[2:]]\n"
                   "import importlib.util as u; s = u.spec_from_file_location('install', sys.argv[0])\n"
                   "m = u.module_from_spec(s); s.loader.exec_module(m)\n"
                   "def stub(*a, **k): raise SystemExit('launchctl reached')\n"
                   "m.launchctl = stub; m.subprocess.run = stub; sys.exit(m.main())\n")
        for args in (["--b-account", SPARE], ["--uninstall"]):
            with self.subTest(args=args):
                r = subprocess.run(["/usr/bin/python3", "-IB", "-c", guarded, str(ROOT / "install.py"), *args],
                                   cwd=self.home, env=self.env, capture_output=True, text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("HOME is not your home folder", r.stderr)
                self.assertNotIn("launchctl reached", r.stderr)
                self.assertFalse(self.plist.exists())

    def test_uninstall_removes_what_install_made_and_keeps_user_data(self):
        self.install("--no-activate", "--b-account", SPARE, "--lang", "en")
        session = self.store / SPARE / "org" / "local_keep.json"
        session.parent.mkdir(parents=True)
        session.write_text("{}")
        (self.app_b / "config.json").write_text("{}")
        r = self.install("--uninstall", "--no-activate")
        self.assertNotIn("launchctl", r.stdout)
        for gone in (self.plist, self.prefix, self.config.parent, self.apps / "Claude B.app",
                     self.apps / "Claude Auto-Relaunch.app", self.apps / "Claude A.app"):
            self.assertFalse(gone.exists(), gone)
        self.assertEqual(session.read_text(), "{}")
        self.assertTrue((self.app_b / "config.json").exists())
        self.assertTrue((self.app_b / "claude-code-sessions").is_symlink())

    def test_uninstall_removes_only_its_own_files(self):
        self.install("--no-activate", "--b-account", SPARE, "--lang", "en")
        (self.prefix / "notes.txt").write_text("keep")
        for leftover in ("icon-a.png", "icon-b.png", "icon-toggle.png"):  # icons are best effort: make sure
            (self.prefix / leftover).write_bytes(b"png")
        (self.config.parent / "config.json.tmp").write_text("{}")
        (self.config.parent / "other.json").write_text("keep")
        paused = self.app_b / ".dual-paused"
        paused.mkdir()  # odd, but not ours to delete as a folder
        (paused / "x").write_text("keep")
        target = self.home / "elsewhere.app" / "Contents"
        target.mkdir(parents=True)
        (target / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "local.claude-dual.b"}))
        (self.apps / "Claude B.app").rename(self.home / "made.app")
        (self.apps / "Claude B.app").symlink_to(target.parent)
        r = self.install("--uninstall", "--no-activate")
        self.assertIn("kept", r.stdout)
        self.assertEqual(sorted(p.name for p in self.prefix.iterdir()), ["notes.txt"])
        self.assertEqual(sorted(p.name for p in self.config.parent.iterdir()), ["other.json"])
        self.assertEqual((paused / "x").read_text(), "keep")
        self.assertTrue((self.apps / "Claude B.app").is_symlink() and (target / "Info.plist").exists())
        self.assertFalse(self.plist.exists())
        self.assertFalse((self.apps / "Claude A.app").exists())

    def test_uninstall_keeps_files_behind_a_redirected_folder(self):
        self.install("--no-activate", "--b-account", SPARE, "--lang", "en")
        for tag, folder in (("config", self.config.parent), ("prefix", self.prefix)):
            elsewhere = self.home / ("elsewhere-" + tag)
            elsewhere.mkdir()
            for name in ("config.json", "claude_dual.py", "mine.txt"):
                (elsewhere / name).write_text("user")
            shutil.rmtree(folder)
            folder.symlink_to(elsewhere)
        r = self.install("--uninstall", "--no-activate")
        for tag, folder in (("config", self.config.parent), ("prefix", self.prefix)):
            self.assertTrue(folder.is_symlink())
            self.assertIn(f"kept {folder} (a symlink)", r.stdout)
            target = self.home / ("elsewhere-" + tag)
            self.assertEqual(sorted(p.name for p in target.iterdir()), ["claude_dual.py", "config.json", "mine.txt"])
        self.assertFalse(self.plist.exists())

    def test_uninstall_tolerates_odd_plists(self):
        for content in (plistlib.dumps(["x"]), plistlib.dumps({"CFBundleIdentifier": 7}), b"not a plist"):
            with self.subTest(content=content):
                app = self.apps / "Claude A.app" / "Contents"
                app.mkdir(parents=True, exist_ok=True)
                (app / "Info.plist").write_bytes(content)
                self.install("--uninstall", "--no-activate")
                self.assertTrue((app / "Info.plist").exists())

    def test_uninstall_keeps_an_app_it_did_not_make(self):
        mine = self.apps / "Claude B.app" / "Contents"
        mine.mkdir(parents=True)
        (mine / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "local.claude-b"}))
        self.install("--uninstall", "--no-activate")
        self.assertTrue(mine.exists())

    def test_snapshot_selftest_cli(self):
        home = os.environ["HOME"]
        result = subprocess.run(
            ["/usr/bin/python3", "-IB", str(ROOT / "claude_dual.py"), "selftest"], cwd=home,
            env={"HOME": home, "TMPDIR": home, "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True, errors="replace", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "selftest ok\n")


if __name__ == "__main__":
    if sys.argv[1:2] == [PROBE]:
        # unittest subprocesses are born with a disposable HOME. Each test gets its own fixture.
        assert Path(os.environ["HOME"], PROBE).is_file(), "missing temporary HOME marker"
        del sys.argv[1]
        unittest.main()
    else:
        with tempfile.TemporaryDirectory(prefix="Claude B test ") as home:
            Path(home, PROBE).touch()
            result = subprocess.run(
                ["/usr/bin/python3", "-IB", "-W", "ignore::ResourceWarning",
                 str(Path(__file__).resolve()), PROBE, *sys.argv[1:]],
                cwd=home, env={"HOME": home, "TMPDIR": home, "PATH": "/usr/bin:/bin",
                               "CLAUDE_SWITCH_SRC": SWITCH_SRC},
            )
        sys.exit(result.returncode)
