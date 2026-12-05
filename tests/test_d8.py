# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""Session sync merges by content. Run: /usr/bin/python3 -IB tests/test_d8.py -v"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

GATE = Path(__file__).resolve().parent / "test_claude_b.py"
spec = importlib.util.spec_from_file_location("gate_d8", GATE)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
MAIN, T = gate.MAIN, gate.BASE_TIME
REAL_RUN = subprocess.run


def rec(act=0, edge=0, turns=0, **kw):
    """A session record with the progress triple; other fields as given."""
    d = {"lastActivityAt": act, "lastTurnEdgeAt": edge, "completedTurns": turns}
    d.update(kw)
    return d


class MergeRules(unittest.TestCase):
    """merge() alone: field groups, ties, missing and odd stamps."""

    def setUp(self):
        s = importlib.util.spec_from_file_location("b_d8", gate.ROOT / "claude_dual.py")
        self.b = importlib.util.module_from_spec(s)
        s.loader.exec_module(self.b)

    def m(self, a, b, am=1, bm=0):
        return self.b.merge(a, b, am, bm)

    def test_progress_newer_carries_all_other_fields_and_cli_session(self):
        a = rec(100, 100, 3, cliSessionId="old", model="x", lastFocusedAt=999)
        b = rec(200, 190, 4, cliSessionId="new", model="y", lastFocusedAt=5, extra=1)
        out, w = self.m(a, b)
        self.assertEqual(w, "b")
        self.assertEqual(out, b)  # cliSessionId, lastFocusedAt follow progress (X1 dropped)

    def test_progress_compares_activity_then_edge_then_turns(self):
        self.assertEqual(self.m(rec(200, 1, 1), rec(100, 9, 9), 0, 1)[1], "a")
        self.assertEqual(self.m(rec(100, 1, 9), rec(100, 2, 1), 1, 0)[1], "b")
        self.assertEqual(self.m(rec(100, 2, 3), rec(100, 2, 4), 1, 0)[1], "b")

    def test_progress_tie_goes_to_newer_file(self):
        self.assertEqual(self.m(rec(1), rec(1, x=1), am=5, bm=9)[1], "b")
        self.assertEqual(self.m(rec(1), rec(1, x=1), am=9, bm=5)[1], "a")

    def test_archive_group_by_archive_stamp(self):
        # A progress newer; B archived after A's last activity: archived, B's stamp, A's progress
        a = rec(100, 100, 5, isArchived=False, archiveSetAtMs=50, cliSessionId="a")
        b = rec(90, 90, 4, isArchived=True, archiveSetAtMs=150, cliSessionId="b")
        out, w = self.m(a, b)
        self.assertEqual(w, "a")
        self.assertEqual((out["isArchived"], out["archiveSetAtMs"], out["cliSessionId"]), (True, 150, "a"))
        self.assertNotIn("archivedInTerminalAtMs", out)

    def test_archive_group_moves_whole_including_absent_keys(self):
        a = rec(100, isArchived=True, archiveSetAtMs=300, archivedInTerminalAtMs=7)
        b = rec(200, isArchived=True, archiveSetAtMs=400)
        out, _ = self.m(a, b)
        self.assertEqual(out["archiveSetAtMs"], 400)
        self.assertNotIn("archivedInTerminalAtMs", out)

    def test_archive_older_than_merged_activity_follows_progress_m2(self):
        a = rec(100, isArchived=True, archiveSetAtMs=150)  # archived in A at 150
        b = rec(200, isArchived=False)  # B went on at 200 without seeing it
        out, w = self.m(a, b)
        self.assertEqual((w, out["isArchived"]), ("b", False))
        self.assertNotIn("archiveSetAtMs", out)

    def test_m2_only_for_an_archived_result_t1(self):
        a = rec(100, isArchived=False, archiveSetAtMs=150)  # unarchived at 150
        out, w = self.m(a, rec(200), 0, 1)
        self.assertEqual((w, out["isArchived"], out["archiveSetAtMs"]), ("b", False, 150))

    def test_archive_stamp_equal_to_activity_keeps_archive(self):
        out, _ = self.m(rec(100, isArchived=True, archiveSetAtMs=200), rec(200, isArchived=False))
        self.assertTrue(out["isArchived"])

    def test_archive_after_activity_survives(self):  # the SEB shape
        a = rec(1345, 1345, 4, isArchived=False)
        b = rec(1314, 1314, 3, isArchived=True, archiveSetAtMs=1627)
        out, w = self.m(a, b, am=0, bm=1)
        self.assertEqual((w, out["isArchived"], out["archiveSetAtMs"], out["completedTurns"]), ("a", True, 1627, 4))

    def test_archive_stamp_tie_follows_progress(self):
        a = rec(100, isArchived=True, archiveSetAtMs=500)
        b = rec(200, isArchived=False, archiveSetAtMs=500)
        out, _ = self.m(a, b)
        self.assertFalse(out["isArchived"])

    def test_title_group_by_title_stamp_with_source_and_previous(self):
        a = rec(200, title="auto name", titleSource="auto", previousTitles=["x"])
        b = rec(100, title="【ok】mine", titleSource="user", titleSetAtMs=150)
        out, w = self.m(a, b)
        self.assertEqual(w, "a")
        self.assertEqual((out["title"], out["titleSource"], out["titleSetAtMs"]), ("【ok】mine", "user", 150))
        self.assertNotIn("previousTitles", out)  # the group moves whole

    def test_title_tie_follows_progress(self):
        a = rec(200, title="A", titleSetAtMs=5)
        b = rec(100, title="B", titleSetAtMs=5)
        self.assertEqual(self.m(a, b)[0]["title"], "A")

    def test_float_title_stamp_counts_n1(self):
        a = rec(100, title="renamed", titleSetAtMs=1796290000000.5)
        b = rec(200, title="older", titleSetAtMs=1796280000000)
        self.assertEqual(self.m(a, b)[0]["title"], "renamed")

    def test_missing_null_bool_and_string_stamps_count_zero(self):
        self.assertEqual(self.b.num(None), 0)
        self.assertEqual(self.b.num(True), 0)
        self.assertEqual(self.b.num("5"), 0)
        self.assertEqual(self.b.num(2.5), 2.5)
        a = rec(True, title="A", titleSetAtMs=None)  # bool activity is not a number
        b = rec(1, title="B", titleSetAtMs=False)
        out, w = self.m(a, b)
        self.assertEqual((w, out["title"]), ("b", "B"))
        c = rec(1, title="C")  # missing stamp loses to a present one
        d = rec(9, title="D", titleSetAtMs=None)
        self.assertEqual(self.m(c, rec(0, title="E", titleSetAtMs=3))[0]["title"], "E")
        self.assertEqual(self.m(d, c)[0]["title"], "D")

    def test_merge_is_idempotent(self):
        a = rec(100, 1, 5, isArchived=False, title="t", titleSetAtMs=9, cliSessionId="a")
        b = rec(90, 1, 4, isArchived=True, archiveSetAtMs=150, title="u", titleSource="user",
                titleSetAtMs=20, cliSessionId="b")
        out, _ = self.m(a, b)
        self.assertEqual(self.m(out, a)[0], out)
        self.assertEqual(self.m(b, out)[0], out)
        self.assertEqual(self.m(out, b, 0, 1)[0], out)

    def test_inputs_not_mutated(self):
        a, b = rec(1, title="a", titleSetAtMs=9), rec(2, isArchived=True, archiveSetAtMs=5)
        ca, cb = json.dumps(a), json.dumps(b)
        self.m(a, b)
        self.assertEqual((json.dumps(a), json.dumps(b)), (ca, cb))


class PsDecode(gate.Fixture):
    def test_ps_output_with_invalid_utf8_still_reads(self):
        """2026-12-05: a running process had a Chinese path that ps printed as half octal escapes."""
        real = REAL_RUN  # the fixture replaces subprocess.run
        fake = ["/usr/bin/printf", "cd /x/\\345\\\\206\\262\n%s\n%s --user-data-dir=%s\n",
                self.b.BIN, self.b.BIN, self.b.APP_B]

        def run(argv, **kw):
            self.assertEqual(argv, ["/bin/ps", "-axo", "args"])
            return real(fake, **kw)

        self.command.side_effect = run
        lines = self.b.ps_lines()
        self.assertIsNotNone(lines)
        self.assertEqual(self.b.states(), {"A": True, "B": True, "copyAsA": False})


class SyncD8(gate.Fixture):
    """sync() on a fake store: writes, skips, names, nothing deleted."""

    def put(self, account, key, obj, age=0, org="org"):
        folder = self.org(account, org)
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"local_{key}.json"
        f.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        f.chmod(0o600)
        os.utime(f, (T + age, T + age))
        return f

    def files(self):
        return sorted(p.relative_to(self.sess) for p in self.sess.rglob("*") if p.is_file())

    def test_merged_result_written_compact_to_both_sides(self):
        a = self.put(MAIN, "s", rec(200, 200, 5, cliSessionId="new", title="中文"), age=0)
        b = self.put(self.spare, "s", rec(100, 100, 4, isArchived=True, archiveSetAtMs=300,
                                          cliSessionId="old", title="中文"), age=50)
        files = self.files()
        out = self.b.sync(self.cs)
        want = rec(200, 200, 5, cliSessionId="new", title="中文", isArchived=True, archiveSetAtMs=300)
        for f in (a, b):
            self.assertEqual(json.loads(f.read_bytes()), want)
            self.assertEqual(f.read_bytes(), json.dumps(json.loads(f.read_bytes()), ensure_ascii=False,
                                                         separators=(",", ":")).encode())
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertIn("中文".encode(), a.read_bytes())
        self.assertEqual(out["accounts"], {MAIN: 1, self.spare: 1})
        self.assertEqual(out["mtime"], ["local_s.json"])  # newest file (B) would have won
        self.assertEqual(out["forks"], [])
        self.assertEqual(self.files(), files)  # nothing added, nothing deleted
        again = self.b.sync(self.cs)
        self.assertEqual(again["changes"], 0)  # idempotent

    def test_result_equal_to_one_side_copies_its_bytes_and_mtime(self):
        a = self.put(MAIN, "s", rec(100, 100, 3), age=90)
        b = self.put(self.spare, "s", rec(200, 200, 4, model="m"), age=10)
        b.chmod(0o640)
        out = self.b.sync(self.cs)
        self.assertEqual(a.read_bytes(), b.read_bytes())
        self.assertEqual(a.stat().st_mtime_ns, b.stat().st_mtime_ns)
        self.assertEqual(a.stat().st_mode & 0o777, 0o640)
        self.assertEqual(out["accounts"], {MAIN: 1, self.spare: 0})
        self.assertEqual(out["mtime"], ["local_s.json"])

    def test_same_content_different_bytes_writes_nothing(self):
        a = self.org(MAIN) / "local_s.json"
        b = self.org(self.spare) / "local_s.json"
        a.write_text('{"lastActivityAt": 1, "x": 2}')
        b.write_text('{"x":2,"lastActivityAt":1}')
        before = gate.tree_state(self.sess)
        self.assertEqual(self.b.sync(self.cs)["changes"], 0)
        self.assertEqual(gate.tree_state(self.sess), before)

    def test_fork_named_when_winner_has_fewer_turns(self):
        self.put(MAIN, "s", rec(100, 100, 16), age=90)
        self.put(self.spare, "s", rec(200, 200, 15), age=10)
        self.assertEqual(self.b.sync(self.cs)["forks"], ["local_s.json"])

    def test_hard_link_errors_other_than_exists_stop_the_sync(self):
        self.put(MAIN, "only_a", rec(1))
        before = gate.tree_state(self.sess)
        with patch.object(self.b.os, "link", side_effect=OSError(45, "Operation not supported")):
            with self.assertRaises(OSError):
                self.b.sync(self.cs)
        self.assertEqual(gate.tree_state(self.sess), before)

    def test_merged_nan_is_never_written(self):
        self.put(MAIN, "s", rec(200, x=1), age=0)
        self.put(self.spare, "s", rec(100, isArchived=True, archiveSetAtMs=300), age=50)
        real = self.b.merge
        before = gate.tree_state(self.sess)
        with patch.object(self.b, "merge", side_effect=lambda *a: ({**real(*a)[0], "x": float("nan")}, real(*a)[1])):
            with self.assertRaises(ValueError):
                self.b.sync(self.cs)
        self.assertEqual(gate.tree_state(self.sess), before)

    def test_log_line_names_the_three_lists_t2(self):
        self.put(MAIN, "m", rec(200, 200, 3), age=0)
        self.put(self.spare, "m", rec(100, 100, 5), age=50)  # newest file loses, winner has fewer turns
        self.put(MAIN, "e", rec(200, 200, 4), age=0)
        self.put(self.spare, "e", rec(100, 100, 4), age=50)  # equal turns: not a fork
        with patch.object(self.cs, "backup"), patch.object(self.cs, "log") as log:
            self.b.backup_sync(self.cs)
        line = [c.args[0] for c in log.call_args_list if c.args[0].startswith("claude-dual: sync")][0]
        self.assertIn("content != newest file: ['local_e.json', 'local_m.json']", line)
        self.assertIn("winner has fewer turns: ['local_m.json']", line)
        self.assertIn("changed while syncing, next time: []", line)

    def test_target_changed_after_read_is_skipped_m3(self):
        a = self.put(MAIN, "s", rec(200, 200, 5), age=0)
        b = self.put(self.spare, "s", rec(100, 100, 4), age=50)
        real = self.b.merge

        def write_meanwhile(*args):
            self.put(self.spare, "s", rec(300, 300, 6, by="running B"), age=70)  # B writes a new turn
            return real(*args)

        with patch.object(self.b, "merge", side_effect=write_meanwhile):
            out = self.b.sync(self.cs)
        self.assertEqual(out["busy"], ["local_s.json"])
        self.assertEqual(out["changes"], 0)
        self.assertEqual(json.loads(b.read_bytes())["by"], "running B")  # not overwritten
        self.assertEqual(json.loads(a.read_bytes())["completedTurns"], 5)
        out = self.b.sync(self.cs)  # next sync merges it
        self.assertEqual(out["busy"], [])
        self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_second_target_changed_after_first_write_is_skipped(self):
        a = self.put(MAIN, "s", rec(200, cliSessionId="A"), age=0)
        b = self.put(self.spare, "s", rec(100, title="new", titleSetAtMs=9), age=50)  # both sides change
        real = self.b.write_session
        calls = []

        def write(dst, *args, **kw):
            calls.append(dst)
            if len(calls) == 2:  # B moves on after A was written
                self.put(self.spare, "s", rec(400, cliSessionId="B-new"), age=70)
            return real(dst, *args, **kw)

        with patch.object(self.b, "write_session", side_effect=write):
            out = self.b.sync(self.cs)
        self.assertEqual(json.loads(b.read_bytes())["cliSessionId"], "B-new")
        self.assertEqual(out["busy"], ["local_s.json"])
        self.assertEqual(out["accounts"], {MAIN: 1, self.spare: 0})
        self.b.sync(self.cs)
        self.assertEqual(json.loads(a.read_bytes())["cliSessionId"], "B-new")  # next sync merges it

    def test_size_only_change_is_seen(self):
        self.put(MAIN, "s", rec(200), age=0)
        b = self.put(self.spare, "s", rec(100), age=50)
        real, st = self.b.merge, b.stat()

        def grow(*args):
            b.write_bytes(b.read_bytes() + b" ")
            os.utime(b, ns=(st.st_atime_ns, st.st_mtime_ns))
            return real(*args)

        with patch.object(self.b, "merge", side_effect=grow):
            self.assertEqual(self.b.sync(self.cs)["busy"], ["local_s.json"])

    def test_same_mtime_and_size_new_inode_is_seen(self):
        self.put(MAIN, "s", rec(200), age=0)
        b = self.put(self.spare, "s", rec(100), age=50)
        real, st = self.b.merge, b.stat()

        def swap(*args):
            tmp = b.with_suffix(".new")
            tmp.write_bytes(json.dumps(rec(300)).encode()[:st.st_size].ljust(st.st_size, b" "))
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, b)
            return real(*args)

        with patch.object(self.b, "merge", side_effect=swap):
            self.assertEqual(self.b.sync(self.cs)["busy"], ["local_s.json"])

    def test_one_side_target_created_meanwhile_is_not_replaced(self):
        self.put(MAIN, "s", rec(200), age=0)
        real = self.b.read_session

        def create_b(path):
            r = real(path)
            self.put(self.spare, "s", rec(400, by="B"), age=5)
            return r

        with patch.object(self.b, "read_session", side_effect=create_b):
            out = self.b.sync(self.cs)
        self.assertEqual(json.loads((self.org(self.spare) / "local_s.json").read_bytes())["by"], "B")
        self.assertEqual((out["busy"], out["new"]), (["local_s.json"], {"A": 0, "B": 0}))
        self.assertEqual(list(self.sess.rglob("*.claude-b-tmp")), [])

    def test_non_finite_numbers_and_non_utf8_are_rejected(self):
        for label, data in (("nan", b'{"lastActivityAt": NaN}'), ("inf", b'{"lastActivityAt": Infinity}'),
                            ("minf", b'{"x": -Infinity}'), ("big", b'{"lastActivityAt": 1e999}'),
                            ("utf16", '{"lastActivityAt": 1}'.encode("utf-16"))):
            with self.subTest(label=label):
                self.put(MAIN, "s", rec(100), age=0)
                (self.org(self.spare) / "local_s.json").write_bytes(data)
                before = gate.tree_state(self.sess)
                with self.assertRaisesRegex(RuntimeError, "不是有效的 JSON"):
                    self.b.sync(self.cs)
                self.assertEqual(gate.tree_state(self.sess), before)
        self.assertEqual(self.b.finite("1.5"), 1.5)

    def test_bool_and_number_are_different(self):
        a = self.put(MAIN, "s", {"lastActivityAt": 1}, age=0)
        self.put(self.spare, "s", {"lastActivityAt": True}, age=50)
        out = self.b.sync(self.cs)
        self.assertEqual(out["changes"], 1)  # A wins progress (1 > 0); B gets A's bytes
        self.assertEqual((self.org(self.spare) / "local_s.json").read_bytes(), a.read_bytes())

    def test_same_size_rewrite_is_still_seen(self):
        a = self.put(MAIN, "s", rec(200), age=0)
        b = self.put(self.spare, "s", rec(100), age=50)
        real = self.b.merge

        def touch(*args):
            os.utime(b, (T + 51, T + 51))  # same bytes, new mtime
            return real(*args)

        with patch.object(self.b, "merge", side_effect=touch):
            self.assertEqual(self.b.sync(self.cs)["busy"], ["local_s.json"])

    def test_target_deleted_after_read_is_skipped(self):
        self.put(MAIN, "s", rec(200), age=0)
        b = self.put(self.spare, "s", rec(100), age=50)
        real = self.b.merge

        def remove(*args):
            b.unlink()
            return real(*args)

        with patch.object(self.b, "merge", side_effect=remove):
            out = self.b.sync(self.cs)
        self.assertEqual(out["busy"], ["local_s.json"])
        self.assertFalse(b.exists())  # not recreated this time

    def test_same_name_in_two_orgs_is_left_alone_and_notified(self):
        a1 = self.put(MAIN, "s", rec(100), age=0)
        a2 = self.put(MAIN, "s", rec(300), age=0, org="org2")
        b = self.put(self.spare, "s", rec(200), age=0)
        self.put(MAIN, "only_a", rec(1))
        before = {p: gate.file_state(p) for p in (a1, a2, b)}
        with patch.object(self.cs, "backup"):
            new = self.b.backup_sync(self.cs)
        self.assertEqual({p: gate.file_state(p) for p in (a1, a2, b)}, before)
        self.assertEqual(new, {"A": 0, "B": 1})  # the rest still syncs
        msgs = [c.args[0] for c in self.notify.call_args_list]
        self.assertEqual(len(msgs), 1)
        self.assertIn("local_s.json", msgs[0])
        self.assertIn("两个组织文件夹", msgs[0])

    def test_one_side_only_copied_to_the_fuller_org_unless_tombstoned(self):
        src = self.put(self.spare, "only_b", rec(5), age=7)
        src.chmod(0o640)
        self.put(self.spare, "gone", rec(5))
        self.tombstone(MAIN, "gone")
        self.put(MAIN, "gone_by_b", rec(5))
        self.tombstone(self.spare, "gone_by_b")
        self.put(MAIN, "x1", rec(1), org="org2")
        self.put(MAIN, "x2", rec(1), org="org2")
        self.put(MAIN, "x3", rec(1), org="org2")
        self.put(MAIN, "x4", rec(1), org="org2")  # org2: 4 files; org: tasks, gone_by_b, deleted_gone
        out = self.b.sync(self.cs)
        dst = self.org(MAIN, "org2") / src.name
        self.assertEqual(dst.read_bytes(), src.read_bytes())
        self.assertEqual((dst.stat().st_mtime_ns, dst.stat().st_mode & 0o777), (src.stat().st_mtime_ns, 0o640))
        self.assertEqual([p.parent.parent.name for p in self.sess.rglob("local_gone.json")], [self.spare])
        self.assertFalse((self.org(self.spare) / "local_gone_by_b.json").exists())
        self.assertEqual(out["new"]["A"], 1)
        self.assertEqual(out["new"]["B"], 4)  # x1..x4

    def test_tombstone_does_not_stop_merging_files_on_both_sides(self):
        a = self.put(MAIN, "both", rec(100), age=0)
        b = self.put(self.spare, "both", rec(200), age=0)
        self.tombstone(MAIN, "both")
        self.b.sync(self.cs)
        self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_bad_json_on_either_side_stops_before_writing(self):
        for label, data in (("array", b"[1]"), ("broken", b"{"), ("null", b"null")):
            with self.subTest(label=label):
                good = self.put(MAIN, "s", rec(100), age=0)
                bad = self.org(self.spare) / "local_s.json"
                bad.write_bytes(data)
                self.put(MAIN, "t_after", rec(1))
                before = gate.tree_state(self.sess)
                with self.assertRaisesRegex(RuntimeError, "不是有效的 JSON"):
                    self.b.sync(self.cs)
                self.assertEqual(gate.tree_state(self.sess), before)
                self.assertTrue(good.exists())

    def test_dry_run_writes_nothing_but_counts(self):
        self.put(MAIN, "s", rec(200), age=0)
        self.put(self.spare, "s", rec(100, isArchived=True, archiveSetAtMs=300), age=50)
        self.put(MAIN, "only_a", rec(1))
        before = gate.tree_state(self.sess)
        out = self.b.sync(self.cs, dry=True)
        self.assertEqual(gate.tree_state(self.sess), before)
        self.assertEqual(out["accounts"], {MAIN: 1, self.spare: 2})
        self.assertEqual(out["new"], {"A": 0, "B": 1})

    def test_unencodable_text_stops_and_leaves_target_k22(self):
        self.put(MAIN, "s", rec(200), age=0)
        b = self.put(self.spare, "s", rec(100, isArchived=True, archiveSetAtMs=300), age=50)
        a = self.org(MAIN) / "local_s.json"
        a.write_bytes(b'{"lastActivityAt":200,"t":"\\ud83d"}')  # lone surrogate, valid JSON
        before = gate.tree_state(self.sess)
        with self.assertRaises(UnicodeEncodeError):
            self.b.sync(self.cs)
        self.assertEqual(gate.tree_state(self.sess), before)
        self.assertEqual(list(self.sess.rglob("*.claude-b-tmp")), [])

    def test_stale_write_back_with_newest_mtime_loses_to_progress(self):
        """A quitting instance can write its old in-memory state back with the newest mtime.
        The other side's later progress must win, and the fork (fewer turns) is named."""
        a = self.put(MAIN, "w", rec(1000, 1000, 16, cliSessionId="old", title="t"), age=3600)
        b = self.put(self.spare, "w", rec(2000, 1990, 15, cliSessionId="new", title="t"), age=0)
        b_bytes = b.read_bytes()
        out = self.b.sync(self.cs)
        self.assertEqual(a.read_bytes(), b_bytes)
        self.assertEqual(json.loads(a.read_bytes())["lastActivityAt"], 2000)
        self.assertEqual(out["mtime"], ["local_w.json"])
        self.assertEqual(out["forks"], ["local_w.json"])  # 15 turns beat 16
        self.assertEqual(out["accounts"], {MAIN: 1, self.spare: 0})


if __name__ == "__main__":
    unittest.main()
