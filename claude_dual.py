#!/usr/bin/python3 -I
# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""Two Claude desktop instances side by side on one Mac, one per account, with equal roles.

- Instance A: the default data folder, signed in to account A. Only account A runs scheduled tasks.
- Instance B: data folder APP_B (`--user-data-dir`), signed in to account B (B_ACC, from CONFIG).
  APP_B/claude-code-sessions is a symlink to A's session store. Account B must be "not mine" in
  Claude Accounts, so that Claude Accounts never reads or writes it; this script syncs
  account A <-> account B itself.
- `daemon` (launchd, always on): Cmd-Q on either instance means "sync and relaunch it" (an instance
  reads its session folder only at start, so Cmd-Q refreshes its sidebar). While B runs, the daemon
  holds the claude-switch lock: claude-switch quits Claude by bundle id and cannot tell A from B.
- `toggle` pauses / resumes the relaunching; `open-b` opens B (the "Claude B" app).

Needs Claude Accounts (https://github.com/jomonkj/claude-accounts, tested with v1.3.0).

Usage:  claude_dual.py daemon | open-a | open-b | toggle | install-login | check | dry-run | selftest
"""
import datetime
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
CONFIG = f"{HOME}/.config/claude-dual/config.json"


def load_config():
    """The config file as a dict; {} when it is missing or not a JSON object."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def system_lang():
    """"zh" when the first macOS preferred language is Simplified Chinese, else "en"."""
    try:
        with open(f"{HOME}/Library/Preferences/.GlobalPreferences.plist", "rb") as f:
            first = plistlib.load(f)["AppleLanguages"][0]
    except Exception:
        return "en"
    if not isinstance(first, str):
        return "en"
    return "zh" if first == "zh" or first.startswith(("zh-Hans", "zh-CN", "zh-SG")) else "en"


CONF = load_config()
B_ACC = CONF.get("b_account") if isinstance(CONF.get("b_account"), str) else ""
LANG = CONF.get("lang") if CONF.get("lang") in ("en", "zh") else system_lang()
APP_A = f"{HOME}/Library/Application Support/Claude"
APP_B = f"{HOME}/Library/Application Support/Claude-B"
BUNDLE = "/Applications/Claude.app"
BIN = BUNDLE + "/Contents/MacOS/Claude"
CLONES = f"{HOME}/Library/Application Support/Claude-B-app"  # B's copies of Claude.app, with the "B" icon
ICON_JS = os.path.join(os.path.dirname(os.path.realpath(__file__)), "badge_icon.js")
SWITCH = f"{HOME}/.local/bin/claude-switch"
FLAG = f"--user-data-dir={APP_B}"
POLL = 1  # seconds between process samples
GRACE = 6  # seconds gone before an instance counts as quit; Claude can restart itself (update)
START_WAIT = 120  # seconds for a reopened instance to appear
CHECK_EVERY = 3600  # seconds between checks that B cannot run scheduled tasks
STUCK = 300  # seconds an instance may wait for the lock before the daemon says so
PAUSED = os.path.join(APP_B, ".dual-paused")  # exists = Cmd-Q syncs but does not reopen
OPEN_A_LOCK = os.path.join(HOME, "Library", "Caches", "claude-dual-open-a.lock")  # per user, not a shared /tmp
NAMES = {"A": "A", "B": "Claude B"}

# Every user-facing message: key -> (English, Simplified Chinese). str.format placeholders.
MSG = {
    "title": ("Claude Dual", "Claude 双开"),
    "sep": (", ", "、"),
    "why_sep": ("; ", "；"),
    "no_b_account": ("account B is not set (b_account in {path})",
                     "没有设置 B 账号（{path} 里的 b_account）"),
    "tasks_not_empty": ("account B's scheduled task list is not empty ({p})",
                        "B 账号的定时任务表不是空的（{p}）"),
    "settings_unreadable": ("cannot read the Claude Accounts settings, so cannot confirm that account B "
                            "is not marked mine: {e!r}",
                            "读不到 Claude Accounts 的设置，无法确认 B 账号不是 mine：{e!r}"),
    "b_marked_mine": ("account B is marked mine in Claude Accounts",
                      "B 账号在 Claude Accounts 里被标成了 mine"),
    "a_is_b": ("A is signed in to account B (scheduled tasks must run only in account A)",
               "A 登录的是 B 账号（定时任务只该在 A 的账号跑）"),
    "a_unknown": ("cannot read which account A is signed in to", "读不到 A 登录的账号"),
    "bad_link": ("{link} is not a symlink to A's session folder", "{link} 不是指向 A 会话目录的软链"),
    "b_wrong_login": ("Claude B is not signed in to account B (run claude_dual.py install-login first)",
                      "Claude B 登录的不是 B 账号（先跑 claude_dual.py install-login）"),
    "switch_pending": ("Claude Accounts has an unfinished switch", "Claude Accounts 有一次没做完的切换"),
    "bad_json": ("a session file is not valid JSON; the sync stops here: {path}",
                 "会话文件不是有效的 JSON，同步在这里停下：{path}"),
    "backup_failed": ("backup failed, so no sync this time: {e!r}", "备份失败，这次没有同步：{e!r}"),
    "sync_failed": ("sync failed: {e!r}", "同步失败：{e!r}"),
    "dups": ("these sessions are in two org folders of one account and were not synced: {names}",
             "这些会话在同一账号的两个组织文件夹里都有，没有同步：{names}"),
    "no_version": ("cannot read the version of {app} (it may be updating)",
                   "读不到 {app} 的版本（可能正在更新）"),
    "copy_changed": ("Claude.app changed while it was copied (it may be updating)",
                     "复制期间 Claude.app 变了（可能正在更新）"),
    "icon_not_set": ("the icon was not set: {app}", "图标没有设上：{app}"),
    "icon_failed": ("osascript could not set the icon (exit code {code}): {err}",
                    "osascript 设图标失败（退出码 {code}）：{err}"),
    "clone_failed": ("could not prepare the Claude copy with the \"B\" icon; opening Claude B from the "
                     "original app this time (same icon as A): {e!r}",
                     "没能准备带「B」图标的 Claude，这次用原版打开 Claude B（图标和 A 一样）：{e!r}"),
    "a_pending": ("Claude Accounts has an unfinished switch; A was not relaunched",
                  "Claude Accounts 有一次没做完的切换，没有重开 A"),
    "b_not_opened": ("Claude B was not opened: {why}", "没有打开 Claude B：{why}"),
    "start_timeout": ("{name} did not start within {secs} seconds; please open it yourself",
                      "{name} {secs} 秒内没有启动起来，请手动打开"),
    "reopened": ("Relaunched {name}. ", "已重开 {name}。"),
    "paused_head": ("Paused: {name} was not relaunched. ", "暂停中，没有重开 {name}。"),
    "not_reopened": ("{name} was not relaunched. ", "没有重开 {name}。"),
    "sync_incomplete": ("The sync did not finish (see the previous notification; if it stopped half way, "
                        "part of it may be synced).",
                        "同步没有完成（原因见上一条通知；中途停下时可能已同步了一部分）。"),
    "sync_counts": ("Sync: new sessions for A: {a}, for Claude B: {b}. ",
                    "同步：A 收到 {a} 个新会话，Claude B 收到 {b} 个。"),
    "needs_cmdq": ("{name} shows the new ones ({n}) only after one Cmd-Q.", "{name} 要按一次 Cmd-Q 才会显示这 {n} 个。"),
    "a_back_fast": ("A was running again soon after it quit, so the daemon did not sync this time. "
                    "To refresh the sidebar, press Cmd-Q once more and wait for it to relaunch",
                    "A 关掉后很快又在运行了，后台进程这次没有同步。要刷新侧栏，请再按一次 Cmd-Q，然后等它自动重开"),
    "copy_as_a": ("The Claude with the \"B\" icon runs as A (not as Claude B). Press Cmd-Q in it; open "
                  "the instances with Claude A / Claude B, and do not keep B's icon in the Dock",
                  "带「B」图标的 Claude 正以 A 的身份在运行（不是 B 账号那个 B）。"
                  "请在它里面按 Cmd-Q；以后用 Claude A / Claude B 打开，不要把 B 的图标固定在程序坞"),
    "lock_stuck": ("{name} quit more than 5 minutes ago, but the claude-switch lock is still taken; "
                   "not synced or relaunched yet",
                   "{name} 关掉后等了 5 分钟以上，claude-switch 的锁一直被占，还没同步和重开"),
    "lock_error": ("cannot take the claude-switch lock; {name} was not synced or relaunched: {e!r}",
                   "拿不到 claude-switch 的锁，没有同步和重开 {name}：{e!r}"),
    "handle_error": ("error while handling {name}; it was not relaunched: {e!r}",
                     "处理 {name} 时出错，没有重开它：{e!r}"),
    "b_lock_stuck": ("Claude B is open, but the claude-switch lock has been taken for more than 5 minutes: "
                     "a switch or sync in Claude Accounts meanwhile can quit the wrong instance",
                     "Claude B 开着，但 5 分钟以上拿不到 claude-switch 的锁："
                     "这期间在 Claude Accounts 里切换或同步会退出错的实例"),
    "daily_backup_failed": ("daily backup failed; no retry today: {e!r}", "每日备份失败，今天不再重试：{e!r}"),
    "check_failed": ("scheduled-task exclusion check failed: {p}", "定时任务排除检查不通过：{p}"),
    "daemon_error": ("Claude Dual daemon error: {e!r}", "Claude 双开后台进程出错：{e!r}"),
    "ps_failed": ("cannot read the process list, so cannot tell whether {name} runs; nothing done",
                  "无法读取进程列表，判断不了 {name} 是否在运行，没有动作"),
    "front_failed": ("could not bring {name} to the front", "没能把 {name} 调到前台"),
    "busy": ("Claude Accounts or the daemon is switching or syncing; open Claude B again later",
             "Claude Accounts 或后台进程正在切换、同步，稍后再打开 Claude B"),
    "resumed": ("Resumed: Cmd-Q syncs and relaunches the instance.", "已恢复：按 Cmd-Q 后会同步并自动重开。"),
    "paused": ("Paused: Cmd-Q syncs but does not relaunch. Once B is closed, Claude Accounts works again. "
               "Open Claude Auto-Relaunch again to resume.",
               "已暂停：按 Cmd-Q 后会同步，但不再自动重开。B 关掉后 Claude Accounts 恢复可用。要恢复请再点一次开关。"),
    "no_log": (" (not written to switch.log: {e!r})", "（没写进 switch.log：{e!r}）"),
    "cmd_error": ("claude_dual.py {cmd} failed: {e!r}", "claude_dual.py {cmd} 出错：{e!r}"),
}


def t(key, **kw):
    """The message `key` in LANG."""
    return MSG[key][LANG == "zh"].format(**kw)


def load_cs():
    """claude-switch as a module. Its APP comes from CLAUDE_APP_DIR at load time."""
    path = os.path.realpath(SWITCH)
    loader = importlib.machinery.SourceFileLoader("claude_switch", path)
    spec = importlib.util.spec_from_loader("claude_switch", loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def notify(msg, cs=None):
    """Log first, then the banner; a failing banner must not take the daemon down."""
    print(msg, file=sys.stderr, flush=True)
    if cs:
        cs.log(f"claude-dual: {msg}")
    try:
        subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                        "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run",
                        msg, t("title")],
                       capture_output=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as e:  # CalledProcessError included
        print(f"notification failed: {e!r}", file=sys.stderr, flush=True)


MARK = ".app/Contents/MacOS/Claude"


def main_args(line):
    """For a `ps -axo args` line of a Claude main process (Claude.app in /Applications or one of
    B's copies in CLONES; not a helper): (" args..." or "", from a copy?). Otherwise None.
    The data folder, not the binary, decides A or B."""
    i = line.find(MARK)
    if i < 0:
        return None
    exe, rest = line[:i + len(MARK)], line[i + len(MARK):]
    if rest[:1] not in ("", " ") or "--type=" in rest:
        return None
    if exe == BIN:
        return rest, False
    if exe.startswith(CLONES + "/") and exe.endswith("/Claude" + MARK):
        return rest, True
    return None


def has_arg(rest, arg):
    i = rest.find(" " + arg)
    return i >= 0 and rest[i + 1 + len(arg):i + 2 + len(arg)] in ("", " ")


def is_b_line(line):
    """The main process of instance B (not a helper, not instance A)."""
    m = main_args(line)
    return m is not None and has_arg(m[0], FLAG)


def is_a_line(line):
    """The main process of instance A: default data folder (no --user-data-dir, or one naming APP_A)."""
    m = main_args(line)
    if m is None:
        return False
    return " --user-data-dir=" not in m[0] or has_arg(m[0], f"--user-data-dir={APP_A}")


IS_LINE = {"A": is_a_line, "B": is_b_line}


def ps_lines():
    """`ps -axo args` lines, or None when ps fails or hangs."""
    try:
        r = subprocess.run(["/bin/ps", "-axo", "args"], capture_output=True, text=True, errors="replace",
                           timeout=10)  # ps escapes some bytes of non-ASCII args, leaving invalid UTF-8
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    return r.stdout.splitlines()


def state(is_line):
    """Whether a process matching `is_line` runs: True, False, or None when `ps` fails (unknown).
    Every caller says what unknown means for it."""
    lines = ps_lines()
    return None if lines is None else any(is_line(l) for l in lines)


def states():
    """A and B from one ps snapshot, plus "copyAsA": one of B's copies runs with A's data folder,
    so A wears the "B" icon. No guard for ShipIt (Claude's updater): it waits for hours for the app
    to quit before it installs, which would block every Cmd-Q meanwhile."""
    lines = ps_lines()
    if lines is None:
        return {"A": None, "B": None, "copyAsA": False}
    out = {x: any(IS_LINE[x](l) for l in lines) for x in ("A", "B")}
    out["copyAsA"] = any(is_a_line(l) and main_args(l)[1] for l in lines)
    return out


def pid_lines():
    """[(pid, args)] from `ps -axo pid=,args=`, or None when ps fails."""
    try:
        r = subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True, errors="replace",
                           timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    out = []
    for line in r.stdout.splitlines():
        pid, _, args = line.strip().partition(" ")
        if pid.isdigit():
            out.append((int(pid), args.lstrip()))
    return out


def main_pid(is_line):
    """PID of the main process that `is_line` matches: an int, 0 when none runs, None when ps fails."""
    lines = pid_lines()
    if lines is None:
        return None
    return next((pid for pid, args in lines if is_line(args)), 0)


def app_of(args):
    """The .app folder a Claude main process runs from (its `ps` args)."""
    return args[:args.find(MARK) + len(".app")]


ACTIVATE_JS = ("ObjC.import('AppKit'); function run(argv) { const a = $.NSRunningApplication"
               ".runningApplicationWithProcessIdentifier(Number(argv[0])); "
               "return (!a.isNil() && a.activateWithOptions(3)) ? 'ok' : 'no'; }")


def activate(pid):
    """Bring the app process `pid` to the front; starts nothing. Two Claude processes on one data
    folder remove each other's login keys, so a running instance is activated, never opened again."""
    try:
        r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", ACTIVATE_JS, str(pid)],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and r.stdout.strip() == "ok"


def b_running():
    """For callers that only need the safe side: unknown counts as running."""
    return state(is_b_line) is not False


def wait_for(pred, seconds, step=1):
    """Poll `pred` every `step` seconds; the last check is at the deadline, never after a blind sleep."""
    for _ in range(int(seconds // step)):
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def account_of(app):
    try:
        d = json.load(open(os.path.join(app, "config.json")))
    except (OSError, ValueError):
        return ""
    return (d.get("lastKnownAccountUuid") or "") if isinstance(d, dict) else ""


def b_task_lists(cs):
    """Task lists of B_ACC: [(path, tasks or None if unreadable)]."""
    out = []
    for d in cs.account_dirs().get(B_ACC, []):
        p = os.path.join(d, "scheduled-tasks.json")
        if os.path.exists(p):
            try:
                out.append((p, json.load(open(p)).get("scheduledTasks")))
            except (OSError, ValueError, AttributeError):
                out.append((p, None))
    return out


def switch_pending(cs):
    """A half-done Claude Accounts switch. cs.pending() returns None for an unreadable journal too,
    so a journal file that exists counts."""
    return bool(cs.pending()) or os.path.lexists(cs.JOURNAL)


def exclusion_problems(cs):
    """Reasons B_ACC could run scheduled tasks, or A could run them under the wrong account."""
    if not B_ACC:
        return [t("no_b_account", path=CONFIG)]
    bad = []
    for p, tasks in b_task_lists(cs):
        if tasks != []:
            bad.append(t("tasks_not_empty", p=p))
    try:  # strict: cs.settings() falls back to defaults (owned = []) when the file is unreadable
        owned = json.load(open(cs.SETTINGS))["owned"]
        if not isinstance(owned, list) or not all(isinstance(a, str) for a in owned):
            raise ValueError(owned)
    except (OSError, ValueError, KeyError, TypeError) as e:
        bad.append(t("settings_unreadable", e=e))
    else:
        if B_ACC in owned:
            bad.append(t("b_marked_mine"))
    a = account_of(APP_A)
    if a == B_ACC:
        bad.append(t("a_is_b"))
    elif not a:
        bad.append(t("a_unknown"))
    return bad


def problems(cs):
    """Reasons not to open B. Empty list = fine."""
    bad = []
    link = os.path.join(APP_B, "claude-code-sessions")
    if not (os.path.islink(link) and os.path.realpath(link) == os.path.realpath(cs.SESS)):
        bad.append(t("bad_link", link=link))
    bad += exclusion_problems(cs)
    if B_ACC and account_of(APP_B) != B_ACC:
        bad.append(t("b_wrong_login"))
    if switch_pending(cs):
        bad.append(t("switch_pending"))
    return bad


PROGRESS = ("lastActivityAt", "lastTurnEdgeAt", "completedTurns")
ARCHIVE = ("isArchived", "archiveSetAtMs", "archivedInTerminalAtMs")
TITLE = ("title", "titleSetAtMs", "titleSource", "previousTitles")


def num(v):
    """A timestamp or count: missing or not a number counts 0; floats count (the app writes some
    titleSetAtMs as floats), booleans do not."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def merge(a, b, a_mtime, b_mtime):
    """Merge two copies (dicts) of one session by content. Returns (merged, progress winner "a"
    or "b"). Progress group (all fields but the two below) from the copy with the later
    (lastActivityAt, lastTurnEdgeAt, completedTurns), a tie by the newer file; archive group by
    archiveSetAtMs, title group by titleSetAtMs, a tie in either following the progress winner.
    An archive older than the merged lastActivityAt follows the progress winner."""
    pa, pb = tuple(num(a.get(k)) for k in PROGRESS), tuple(num(b.get(k)) for k in PROGRESS)
    w = "a" if (pa, a_mtime) >= (pb, b_mtime) else "b"
    side = {"a": a, "b": b}
    out = dict(side[w])

    def take(group, key):
        ka, kb = num(a.get(key)), num(b.get(key))
        src = a if ka > kb else b if kb > ka else side[w]
        for k in group:
            if k in src:
                out[k] = src[k]
            else:
                out.pop(k, None)

    take(ARCHIVE, "archiveSetAtMs")
    if out.get("isArchived") is True and num(out.get("archiveSetAtMs")) < num(out.get("lastActivityAt")):
        for k in ARCHIVE:  # new activity after the archive: the app itself unarchives then
            if k in side[w]:
                out[k] = side[w][k]
            else:
                out.pop(k, None)
    take(TITLE, "titleSetAtMs")
    return out, w


def read_session(path):
    """(bytes, dict, fstat) of a session file. The file must hold a JSON object: a bad file stops
    the sync."""
    with open(path, "rb") as f:
        data = f.read()
        st = os.fstat(f.fileno())  # the stat of the bytes read
    try:  # strict: UTF-8 only, no NaN / Infinity / 1e999
        d = json.loads(data.decode("utf-8"), parse_constant=bad_number, parse_float=finite)
    except ValueError:  # UnicodeDecodeError included
        d = None
    if not isinstance(d, dict):
        raise RuntimeError(t("bad_json", path=path))
    return data, d, st


def bad_number(s):
    raise ValueError(f"not a finite number: {s}")


def finite(s):
    v = float(s)
    if v != v or v in (float("inf"), float("-inf")):
        bad_number(s)
    return v


def same(x, y):
    """Equal as JSON (in Python True == 1)."""
    return json.dumps(x, sort_keys=True) == json.dumps(y, sort_keys=True)


def write_session(dst, data, mode, mtime_ns=None, expect=None, create=False):
    """Write dst whole through a temp file, so a half-written file is never left behind.
    mtime_ns None = now. expect: the stat dst was read with; dst changed since = do not write.
    create: only if dst does not exist (hard link, atomic). Returns False when it did not write.
    A write between the last check and os.replace is still possible."""
    tmp = dst + ".claude-b-tmp"  # not *.json: Claude does not read it
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        if mtime_ns is not None:
            os.utime(tmp, ns=(mtime_ns, mtime_ns))
        if create:
            try:
                os.link(tmp, dst)
            except FileExistsError:
                return False
            return True
        if expect is not None and changed(dst, expect):  # checked as late as possible
            return False
        os.replace(tmp, dst)
        return True
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def checked_copy(src, dst, create=False):
    """Copy a session file whole: the source must be a JSON object; mode and mtime of the bytes read.
    create: only if dst does not exist. Returns whether it wrote."""
    data, _, st = read_session(src)
    return write_session(dst, data, st.st_mode & 0o7777, st.st_mtime_ns, create=create)


def changed(path, st):
    """True when path is no longer the file read with stat st: a running instance wrote it meanwhile."""
    try:
        now = os.stat(path)
    except FileNotFoundError:
        return True
    return (now.st_mtime_ns, now.st_size, now.st_ino) != (st.st_mtime_ns, st.st_size, st.st_ino)  # the app writes a new inode each time


def sync(cs, dry=False):
    """Sync session files between A's current account and B_ACC only, by content;
    other accounts and schedules are not touched; nothing is deleted.
    Both sides have a session: merge() per field group, then write each side whose content differs
    (the other side's bytes when the result equals it, else compact JSON as the app writes it);
    a side changed since it was read is skipped until the next sync. One side only: copy it to the
    other side unless either side has a deleted_<id> tombstone. A session twice in one account
    (two org folders) is left alone and named in out["dups"].
    out["new"] = {"A": sessions A's account did not have before, "B": same for B_ACC}."""
    if switch_pending(cs):  # a half-done switch: A's config.json may name the wrong account
        raise RuntimeError(t("switch_pending"))
    if not B_ACC:
        raise RuntimeError(t("no_b_account", path=CONFIG))
    a = account_of(APP_A)
    if not a or a == B_ACC:
        raise RuntimeError(f"instance A account is {a or 'unknown'}")
    accs = {"A": a, "B": B_ACC}
    dirs = cs.account_dirs()
    if not all(dirs.get(acc) for acc in accs.values()):
        raise RuntimeError(f"sync did not cover both accounts: {sorted(dirs)}")
    idx = {k: cs.session_index(acc, dirs) for k, acc in accs.items()}
    deleted = idx["A"][1] | idx["B"][1]
    target = {k: max(dirs[acc], key=lambda d: (len(os.listdir(d)), d)) for k, acc in accs.items()}
    out = {"accounts": {a: 0, B_ACC: 0}, "new": {"A": 0, "B": 0}, "dryRun": dry,
           "mtime": [], "forks": [], "busy": [], "dups": []}
    for name in sorted(set(idx["A"][0]) | set(idx["B"][0])):
        paths = {k: idx[k][0].get(name, []) for k in ("A", "B")}
        if any(len(p) > 1 for p in paths.values()):
            out["dups"].append(name)
            continue
        if not paths["A"] or not paths["B"]:
            src_k = "A" if paths["A"] else "B"
            dst_k = "B" if src_k == "A" else "A"
            if name[len("local_"):-len(".json")] in deleted:
                continue
            if not dry and not checked_copy(paths[src_k][0], os.path.join(target[dst_k], name), create=True):
                out["busy"].append(name)  # the other side created it meanwhile: merge next time
                continue
            out["accounts"][accs[dst_k]] += 1
            out["new"][dst_k] += 1
            continue
        pa, pb = paths["A"][0], paths["B"][0]
        ra, rb = read_session(pa), read_session(pb)
        if ra[0] == rb[0]:
            continue
        m, w = merge(ra[1], rb[1], ra[2].st_mtime_ns, rb[2].st_mtime_ns)
        newer = ra if ra[2].st_mtime_ns >= rb[2].st_mtime_ns else rb
        if not same(m, newer[1]):  # what the old rule (newest file wins) would have kept
            out["mtime"].append(name)
        win, lose = (ra, rb) if w == "a" else (rb, ra)
        if num(win[1].get("completedTurns")) < num(lose[1].get("completedTurns")):
            out["forks"].append(name)  # each side went on by itself: the conversation forked
        todo = [(k, p, r) for k, p, r in (("A", pa, ra), ("B", pb, rb)) if not same(m, r[1])]
        for k, p, r in todo:
            if not dry:
                other = rb if k == "A" else ra
                if same(m, other[1]):
                    ok = write_session(p, other[0], other[2].st_mode & 0o7777, other[2].st_mtime_ns, expect=r[2])
                else:
                    ok = write_session(p, json.dumps(m, ensure_ascii=False, separators=(",", ":"),
                                                     allow_nan=False).encode(), 0o600, expect=r[2])
                if not ok:  # changed after the early check: the next sync merges again
                    out["busy"].append(name)
                    break
            out["accounts"][accs[k]] += 1
    out["changes"] = sum(out["accounts"].values())
    return out


def today():
    return f"{datetime.date.today():%Y-%m-%d}"


def backup_sync(cs):
    """Back up, then sync. {"A": n, "B": n} new sessions, or None when either step failed
    (notified). No backup = no rollback point = no sync (as claude-switch's own sync does)."""
    try:
        cs.backup(cs.settings()["backupKeep"])
    except Exception as e:
        notify(t("backup_failed", e=e), cs)
        return None
    try:
        out = sync(cs)
    except Exception as e:
        notify(t("sync_failed", e=e), cs)
        return None
    cs.log(f"claude-dual: sync {out['accounts']}, new {out['new']}; content != newest file: {out['mtime']}; "
           f"winner has fewer turns: {out['forks']}; changed while syncing, next time: {out['busy']}")
    if out["dups"]:
        notify(t("dups", names=t("sep").join(out["dups"])), cs)
    return out["new"]


def bundle_version(app):
    """CFBundleVersion of a Claude.app as an int tuple, or None when unreadable or not numeric
    (never compare as strings; an app being replaced by an update has no Info.plist)."""
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            v = plistlib.load(f)["CFBundleVersion"]
        return tuple(int(p) for p in v.split("."))
    except Exception:
        return None


def has_icon(app):
    return os.path.exists(os.path.join(app, "Icon\r"))


def set_icon(app):
    """The "B" badge on B's copy (Finder custom icon; the signed contents stay untouched)."""
    icns = os.path.join(app, "Contents", "Resources", "electron.icns")
    try:
        subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", ICON_JS, icns, "B", "2B6CB0",
                        os.path.join(CLONES, "icon-b.png"), app], check=True, capture_output=True, timeout=60)
    except subprocess.CalledProcessError as e:  # keep osascript's message: the repr alone hides the cause
        err = (e.stderr or b"").decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(t("icon_failed", code=e.returncode, err=err)) from e
    if not has_icon(app):
        raise RuntimeError(t("icon_not_set", app=app))


def in_use(path, lines):
    return any(l.startswith(path + "/") for l in lines)


def ensure_b_app(cs):
    """The Claude.app to open B from: B's own copy with the "B" icon. Call only while B does not
    run. An existing copy is never modified (once it has run, macOS protects it); a new Claude
    version, or a same-version copy without the icon (B's updater replaced it in place), gets a
    new copy in a new folder. On any failure: notify and use BUNDLE."""
    try:
        want = bundle_version(BUNDLE)
        if want is None:
            raise RuntimeError(t("no_version", app=BUNDLE))
        os.makedirs(CLONES, exist_ok=True)
        have = sorted(((v, os.path.join(CLONES, n, "Claude.app")) for n in os.listdir(CLONES)
                       if not n.endswith(".partial")  # an unfinished copy from a failed run
                       for v in [bundle_version(os.path.join(CLONES, n, "Claude.app"))] if v),
                      key=lambda c: (c[0], has_icon(c[1])), reverse=True)  # same version: the one with the icon
        # Never modify an existing copy. A copy without the icon was updated in place by B's own updater
        # (ShipIt replaces the bundle and drops the icon) and has run, so macOS App Management refuses
        # to let this process change it (setIcon -2700). Same version: build a fresh copy below.
        if have and (have[0][0] > want or (have[0][0] == want and has_icon(have[0][1]))):
            return have[0][1]  # with the icon, or newer than BUNDLE (never downgrade: opened as it is)
        name = ".".join(map(str, want))
        dest = os.path.join(CLONES, name if not os.path.exists(os.path.join(CLONES, name)) else f"{name}-{int(time.time())}")
        tmp = dest + ".partial"  # not *.app: LaunchServices ignores it until it is complete
        for n in os.listdir(CLONES):  # leftovers of failed runs (each try may get a new name)
            if n.endswith(".partial"):
                shutil.rmtree(os.path.join(CLONES, n), ignore_errors=True)
        os.makedirs(tmp)
        app = os.path.join(tmp, "Claude.app")
        subprocess.run(["/bin/cp", "-c", "-R", BUNDLE, app], check=True, capture_output=True, timeout=300)
        if bundle_version(app) != want:
            raise RuntimeError(t("copy_changed"))
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", app], check=True, capture_output=True, timeout=300)
        set_icon(app)
        os.rename(tmp, dest)
        cs.log(f"claude-dual: new copy of Claude.app for B: {dest}")
        lines = ps_lines()
        for n in os.listdir(CLONES) if lines is not None else []:  # ps failed: cannot tell what is in use
            old = os.path.join(CLONES, n)
            if old != dest and os.path.isdir(old) and not in_use(old, lines):
                try:
                    shutil.rmtree(old)
                except OSError as e:
                    cs.log(f"claude-dual: could not remove old copy {old}: {e!r}")
        return os.path.join(dest, "Claude.app")
    except Exception as e:
        notify(t("clone_failed", e=e), cs)
        return BUNDLE


def reopen(cs, x):
    """Checks, then open instance x and wait for it. True when it runs."""
    if x == "A":
        if switch_pending(cs):
            notify(t("a_pending"), cs)
            return False
        if state(is_a_line) is True:  # opened by hand while backing up and syncing: never a second A
            return True
        subprocess.run(["/usr/bin/open", "-n", "-a", BUNDLE], check=True, timeout=60)  # no args = default data folder
    else:
        bad = problems(cs)
        if bad:
            notify(t("b_not_opened", why=t("why_sep").join(bad)), cs)
            return False
        subprocess.run(["/usr/bin/open", "-n", "-a", ensure_b_app(cs), "--args", FLAG], check=True, timeout=60)
    if wait_for(lambda: state(IS_LINE[x]) is True, START_WAIT):
        return True
    notify(t("start_timeout", name=NAMES[x], secs=START_WAIT), cs)
    return False


def summary(x, counts, ok, paused):
    if ok:
        head = t("reopened", name=NAMES[x])
    elif paused:
        head = t("paused_head", name=NAMES[x])
    else:
        head = t("not_reopened", name=NAMES[x])
    if counts is None:
        return head + t("sync_incomplete")
    msg = head + t("sync_counts", a=counts["A"], b=counts["B"])
    y = "B" if x == "A" else "A"
    if counts[y] and state(IS_LINE[y]) is True:  # the one that keeps running reads them only at start
        msg += t("needs_cmdq", name=NAMES[y], n=counts[y])
    return msg.rstrip()


def decide(obs, mem):
    """One process sample. obs: {"A"|"B": True / False / None (ps failed)}.
    mem: {x: (seen since the daemon started, seconds gone or None)}.
    Returns (new mem, instances gone for GRACE seconds), A before B.
    The first sample that sees x gone counts 0, each later one adds POLL; a sample that sees it,
    or cannot tell, starts the count again."""
    new, due = {}, []
    for x in ("A", "B"):
        seen, gone = mem[x]
        if obs[x] is True:
            seen, gone = True, None
        elif obs[x] is None:
            gone = None
        elif seen:
            gone = 0 if gone is None else gone + POLL
        new[x] = (seen, gone)
        if gone is not None and gone >= GRACE:
            due.append(x)
    return new, due


def handle(cs, x, paused):
    """x was gone for GRACE seconds and the lock is held: back up, sync, reopen x unless paused.
    Returns x's new mem entry, or None to leave it as is (ps failed: decide again next sample)."""
    s = state(IS_LINE[x])
    if s is None:
        return None
    if s:  # back: Claude restarted itself, or Claude Accounts reopened it
        return True, None
    counts = backup_sync(cs)
    ok = False if paused else reopen(cs, x)
    notify(summary(x, counts, ok, paused), cs)
    return ok, None  # seen stays True after a reopen: a quit before the next sample still counts


class Daemon:
    def __init__(self):
        self.cs = None  # claude-switch, loaded inside the loop so a load error is notified
        self.mem = {"A": (False, None), "B": (False, None)}
        self.lock = None  # the entered cs.lock() while held
        self.backup_day = ""  # day of the last daily backup attempt
        self.checked = None  # time.time() of the last exclusion check
        self.told = set()  # (day, problem) already notified
        self.alerted = {}  # message -> time.time() of its last notification
        self.b_busy = 0  # seconds B has run without this daemon getting the lock

    def alert(self, msg):
        """Notify at most once an hour per message (the daemon samples every POLL seconds)."""
        now = time.time()
        if now - self.alerted.get(msg, -1e9) >= 3600:  # silent otherwise: the log must not grow every POLL
            self.alerted[msg] = now
            notify(msg, self.cs)

    def hold(self):
        """Take the claude-switch lock unless held. Raises cs.Busy."""
        if self.lock is None:
            cm = self.cs.lock()
            cm.__enter__()
            self.lock = cm

    def release(self):
        if self.lock is not None:
            cm, self.lock = self.lock, None
            cm.__exit__(None, None, None)

    def step(self):
        if self.cs is None:
            self.cs = load_cs()
        cs = self.cs
        obs = states()
        old = self.mem
        self.mem, due = decide(obs, self.mem)
        gone = old["A"][1]  # A opened by hand before GRACE: no sync
        if obs["A"] is True and gone is not None and gone < GRACE:  # B has no such entry: open-b syncs
            notify(t("a_back_fast"), cs)
        if obs.get("copyAsA"):  # e.g. B's copy restarted by an update, or pinned in the Dock
            self.alert(t("copy_as_a"))
        for x in due:
            try:
                self.hold()
            except cs.Busy:  # Claude Accounts is switching or syncing; it reopens what it quit
                if self.mem[x][1] >= GRACE + STUCK:
                    self.alert(t("lock_stuck", name=NAMES[x]))
                break
            except Exception as e:  # not Busy: waiting will not help
                notify(t("lock_error", name=NAMES[x], e=e), cs)
                self.mem[x] = (False, None)
                continue
            try:
                entry = handle(cs, x, os.path.exists(PAUSED))
            except Exception as e:  # treat as "did not come up": no retry every POLL seconds
                notify(t("handle_error", name=NAMES[x], e=e), cs)
                entry = (False, None)
            if entry is not None:
                self.mem[x] = entry
        if obs["B"] is False:
            self.b_busy = 0
        if obs["B"] is True:
            try:
                self.hold()
                self.b_busy = 0
            except cs.Busy:  # try again next sample; say so if it lasts
                self.b_busy += POLL
                if self.b_busy >= STUCK:
                    self.alert(t("b_lock_stuck"))
        if self.lock is not None:
            self.daily_backup()
            if state(is_b_line) is False:
                self.release()
        self.check()

    def daily_backup(self):
        """Claude Accounts skips its daily backup while the lock is held (B runs nearly always)."""
        day = today()
        if self.backup_day == day or os.path.isdir(os.path.join(self.cs.BACKUPS, day)):
            return
        self.backup_day = day  # one attempt a day, failed or not
        try:
            self.cs.backup(self.cs.settings()["backupKeep"])
        except Exception as e:
            notify(t("daily_backup_failed", e=e), self.cs)

    def check(self):
        """Every CHECK_EVERY seconds: B_ACC must not be able to run scheduled tasks."""
        now = time.time()
        if self.checked is not None and now - self.checked < CHECK_EVERY:
            return
        bad = exclusion_problems(self.cs)  # an exception here retries next sample
        self.checked = now
        day = today()
        for p in bad:
            if (day, p) not in self.told:
                self.told.add((day, p))
                notify(t("check_failed", p=p), self.cs)


def daemon():
    d = Daemon()
    while True:
        try:
            d.step()
        except Exception as e:  # launchd would restart a dead daemon with nothing remembered
            d.alert(t("daemon_error", e=e))
        time.sleep(POLL)


def bring_to_front(x, cs=None):
    """x runs: show its window. Returns the exit code for the launcher.
    `open -a <its .app>` without -n reaches the running process and also brings back a window that
    was closed; activation alone does not. Only when A and B run from the same .app (B's copy could
    not be made) would that be ambiguous: then the process is only activated."""
    lines = pid_lines()
    me = [(pid, args) for pid, args in lines or [] if IS_LINE[x](args)]
    if me:
        pid, args = me[0]
        app = app_of(args)
        shared = sum(1 for _, a in lines if main_args(a) is not None and app_of(a) == app) > 1
        if not shared:
            # B: if B quit meanwhile, `open` starts a new process; with the flag it is B, not a second A
            extra = ["--args", FLAG] if x == "B" else []
            r = subprocess.run(["/usr/bin/open", "-a", app, *extra], capture_output=True, timeout=60)
            if r.returncode == 0:
                return 0
        elif activate(pid):
            return 0
    notify(t("front_failed", name=NAMES[x]), cs)
    return 1


def cmd_open_a():
    """The Claude A app: bring A to the front, or open it with the default data folder. A second
    click while A is still starting does nothing: the lock is held until A shows up in ps."""
    os.makedirs(os.path.dirname(OPEN_A_LOCK), exist_ok=True)
    with open(OPEN_A_LOCK, "w") as lockf:
        try:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # another click is opening A right now
        a = state(is_a_line)
        if a is None:
            notify(t("ps_failed", name=NAMES["A"]))
            return 1
        if a:
            return bring_to_front("A")
        subprocess.run(["/usr/bin/open", "-n", "-a", BUNDLE], check=True, timeout=60)  # -n: B may hold the bundle
        if wait_for(lambda: state(is_a_line) is True, START_WAIT):
            return 0
        notify(t("start_timeout", name=NAMES["A"], secs=START_WAIT))
        return 1


def cmd_open_b():
    """The Claude B app: bring B to the front, or back up, sync and open it."""
    cs = load_cs()
    b = state(is_b_line)
    if b is None:
        notify(t("ps_failed", name=NAMES["B"]), cs)
        return 1
    if b:
        return bring_to_front("B", cs)
    try:
        with cs.lock():
            bad = problems(cs)  # before any write
            if bad:
                notify(t("b_not_opened", why=t("why_sep").join(bad)), cs)
                return 1
            backup_sync(cs)
            ok = reopen(cs, "B")  # checks again: the sync may have changed what problems() reads
    except cs.Busy:
        notify(t("busy"), cs)
        return 1
    return 0 if ok else 1


def toggle():
    if os.path.exists(PAUSED):
        os.remove(PAUSED)
        msg = t("resumed")
    else:
        open(PAUSED, "w").close()
        msg = t("paused")
    try:  # switch.log only; the switch itself must not depend on claude-switch loading
        cs = load_cs()
    except Exception as e:
        cs = None
        msg += t("no_log", e=e)
    notify(msg, cs)
    return 0


def install_login():
    """Copy the saved login of B_ACC into APP_B. Run only while B is closed."""
    assert B_ACC, f"set b_account in {CONFIG} first"
    os.environ["CLAUDE_APP_DIR"] = APP_B
    cs = load_cs()
    assert cs.APP == APP_B and os.path.realpath(APP_B) != os.path.realpath(APP_A), cs.APP
    assert os.path.exists(PAUSED), "pause first (open the Claude Auto-Relaunch app), or the daemon relaunches B meanwhile"
    assert not b_running(), "quit Claude B first"
    prof = os.path.join(cs.PROFILES, B_ACC)
    assert os.path.isfile(os.path.join(prof, "Cookies")), f"no saved login in {prof}"
    saved = json.load(open(os.path.join(prof, "config-keys.json"))).get("lastKnownAccountUuid")
    assert saved == B_ACC, f"the saved login in {prof} belongs to {saved}"  # check before overwriting B
    os.makedirs(APP_B, mode=0o700, exist_ok=True)
    cs.load_login(prof)
    assert account_of(APP_B) == B_ACC, account_of(APP_B)
    cs.log("claude-dual: installed the saved login of account B into Claude-B")
    print("ok")


def selftest():
    b = f"{BIN} {FLAG}"
    assert is_b_line(b) and is_b_line(b + " --foo")
    assert not is_b_line(BIN)  # instance A
    assert not is_b_line(f"{BIN} --user-data-dir={APP_A}")
    assert not is_b_line(b + "2")  # Claude-B2 is another folder
    assert not is_b_line(f"{BIN} --x={FLAG}")  # the flag must be its own argument
    assert is_a_line(BIN) and is_a_line(f"{BIN} --startup") and not is_a_line(b)
    assert not is_a_line(f"{BIN} --type=gpu-process")
    assert not is_a_line(f"{BIN} --user-data-dir={APP_B}2") and is_a_line(f"{BIN} --user-data-dir={APP_A}")
    assert not is_a_line(f"{BIN} --user-data-dir={APP_A}-x")
    assert not is_b_line(f"{BIN} --type=renderer {FLAG}")
    assert not is_b_line(f"/Applications/Claude.app/Contents/Frameworks/Claude Helper.app/x {FLAG}")
    mem = {"A": (False, None), "B": (False, None)}
    mem, due = decide({"A": True, "B": True}, mem)
    for _ in range(GRACE // POLL):  # GRACE // POLL samples gone: 0 .. GRACE - POLL
        mem, due = decide({"A": False, "B": True}, mem)
        assert not due, mem
    mem, due = decide({"A": False, "B": True}, mem)  # the next one reaches GRACE
    assert due == ["A"] and mem["B"] == (True, None), mem
    assert decide({"A": None, "B": True}, mem)[0]["A"] == (True, None)  # unknown starts again
    print("selftest ok")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "daemon":
        daemon()
    elif cmd in ("open-a", "open-b", "toggle"):
        try:
            sys.exit({"open-a": cmd_open_a, "open-b": cmd_open_b, "toggle": toggle}[cmd]())
        except Exception as e:  # the .app shows no output: a notification is the only error channel
            notify(t("cmd_error", cmd=cmd, e=e))
            raise
    elif cmd == "install-login":
        install_login()
    elif cmd == "check":
        cs = load_cs()
        print(json.dumps({"bRunning": b_running(), "paused": os.path.exists(PAUSED),
                          "problems": problems(cs)}, ensure_ascii=False, indent=1))
    elif cmd == "dry-run":
        print(json.dumps(sync(load_cs(), dry=True)))
    elif cmd == "selftest":
        selftest()
    else:
        sys.exit(__doc__)
