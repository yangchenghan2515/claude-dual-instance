# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""Mutation check for the merge / sync code: each mutant changes one line of claude_dual.py in a
temporary copy of the repository; tests/test_d8.py must then fail.

Usage: /usr/bin/python3 -I tests/mutants.py [--jobs N] [names...]

Verdicts (per mutant, from the exit of test_d8.py in its own temp copy):
  KILLED        exit 1 and "FAILED" in the output
  SURVIVED      exit 0
  UNDETERMINED  anything else (timeout, crash, other exit code); never counted as survived
The mutant "none" changes nothing: it is the control and must SURVIVE, else the run is void.
Exit code: 0 when the control passes and every other mutant is KILLED, else 1.
"""
import argparse, concurrent.futures as cf, os, shutil, signal, subprocess, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
M = {  # name: (file, old, new)
 "none": ("claude_dual.py", "PROGRESS = (", "PROGRESS = ("),
 "no_archive_group": ("claude_dual.py", '    take(ARCHIVE, "archiveSetAtMs")\n', '\n'),
 "no_m2": ("claude_dual.py", '    if out.get("isArchived") is True and num', '    if False and num'),
 "m2_le": ("claude_dual.py", 'num(out.get("archiveSetAtMs")) < num(out.get("lastActivityAt"))', 'num(out.get("archiveSetAtMs")) <= num(out.get("lastActivityAt"))'),
 "float_zero": ("claude_dual.py", 'isinstance(v, (int, float))', 'isinstance(v, int)'),
 "bool_counts": ("claude_dual.py", ' and not isinstance(v, bool)', ''),
 "no_late_check": ("claude_dual.py", '        if expect is not None and changed(dst, expect):', '        if False:'),
 "changed_mtime_only": ("claude_dual.py", 'return (now.st_mtime_ns, now.st_size, now.st_ino) != (st.st_mtime_ns, st.st_size, st.st_ino)', 'return now.st_mtime_ns != st.st_mtime_ns'),
 "no_ino": ("claude_dual.py", 'return (now.st_mtime_ns, now.st_size, now.st_ino) != (st.st_mtime_ns, st.st_size, st.st_ino)', 'return (now.st_mtime_ns, now.st_size) != (st.st_mtime_ns, st.st_size)'),
 "create_replaces": ("claude_dual.py", '        if create:\n', '        if False:\n'),
 "title_no_source": ("claude_dual.py", 'TITLE = ("title", "titleSetAtMs", "titleSource", "previousTitles")', 'TITLE = ("title", "titleSetAtMs")'),
 "tie_to_a": ("claude_dual.py", 'w = "a" if (pa, a_mtime) >= (pb, b_mtime) else "b"', 'w = "a" if pa >= pb else "b"'),
 "turns_first": ("claude_dual.py", 'PROGRESS = ("lastActivityAt", "lastTurnEdgeAt", "completedTurns")', 'PROGRESS = ("completedTurns", "lastActivityAt", "lastTurnEdgeAt")'),
 "ignore_tombstone": ("claude_dual.py", '            if name[len("local_"):-len(".json")] in deleted:\n                continue\n', ''),
 "dup_merged": ("claude_dual.py", '            out["dups"].append(name)\n            continue\n', '            out["dups"].append(name)\n'),
 "no_mode_0600": ("claude_dual.py", 'allow_nan=False).encode(), 0o600, expect=r[2])', 'allow_nan=False).encode(), 0o644, expect=r[2])'),
 "ascii_json": ("claude_dual.py", 'json.dumps(m, ensure_ascii=False', 'json.dumps(m, ensure_ascii=True'),
 "no_fork_name": ("claude_dual.py", '            out["forks"].append(name)', '            pass'),
 "copy_not_other_bytes": ("claude_dual.py", '                if same(m, other[1]):', '                if False:'),
 "archive_tie_other": ("claude_dual.py", 'src = a if ka > kb else b if kb > ka else side[w]', 'src = a if ka >= kb else b'),
 "nan_ok": ("claude_dual.py", 'parse_constant=bad_number, parse_float=finite', 'parse_float=float'),
 "no_utf8": ("claude_dual.py", 'json.loads(data.decode("utf-8"),', 'json.loads(data,'),
 "py_equal": ("claude_dual.py", '    return json.dumps(x, sort_keys=True) == json.dumps(y, sort_keys=True)', '    return x == y'),
 "m2_no_archived_check": ("claude_dual.py", '    if out.get("isArchived") is True and num', '    if num'),
 "fork_le": ("claude_dual.py", 'if num(win[1].get("completedTurns")) < num(lose[1].get("completedTurns")):', 'if num(win[1].get("completedTurns")) <= num(lose[1].get("completedTurns")):'),
 "link_errors_as_exists": ("claude_dual.py", '            except FileExistsError:\n                return False', '            except OSError:\n                return False'),
 "allow_nan": ("claude_dual.py", '                                                     allow_nan=False).encode()', '                                                     allow_nan=True).encode()'),
}


def run(n):
    f, o, w = M[n]
    d = tempfile.mkdtemp(prefix=f"mutant-{n}-")
    try:
        v = os.path.join(d, "repo")
        os.makedirs(os.path.join(v, "tests"))
        for rel in ("claude_dual.py", "badge_icon.js", "tests/test_claude_b.py", "tests/test_d8.py"):
            shutil.copy2(os.path.join(ROOT, rel), os.path.join(v, rel))
        src = open(os.path.join(v, f)).read()
        open(os.path.join(v, f), "w").write(src.replace(o, w))
        p = subprocess.Popen(["/usr/bin/python3", "-IB", "-W", "ignore", os.path.join(v, "tests", "test_d8.py")],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                             env=dict(os.environ))
        try:
            text, _ = p.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            return n, "UNDETERMINED", "timeout"
        first = next((l for l in text.splitlines() if l.startswith(("FAIL:", "ERROR:"))), "")
        if p.returncode == 0:
            return n, "SURVIVED", ""
        if p.returncode == 1 and "FAILED" in text:
            return n, "KILLED", first
        return n, "UNDETERMINED", f"exit {p.returncode}: " + (text.strip().splitlines() or [""])[-1]
    except Exception as e:  # one broken mutant must not lose the whole table
        return n, "UNDETERMINED", repr(e)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    names = a.names or list(M)
    bad = [n for n in names if n not in M or open(os.path.join(ROOT, M[n][0])).read().count(M[n][1]) != 1]
    if bad:
        sys.exit(f"unknown mutants, or their line is not found exactly once: {bad}")
    res = {}
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for n, verdict, why in ex.map(run, names):
            res[n] = verdict
            print(f"{verdict:12} {n:24} {why}", flush=True)
    ok = res.get("none", "SURVIVED") == "SURVIVED" and all(v == "KILLED" for n, v in res.items() if n != "none")
    if res.get("none") not in (None, "SURVIVED"):
        print("control failed: this run is void")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
