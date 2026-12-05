#!/usr/bin/python3 -I
# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""Install or remove Claude Dual Instance for the current user.

  /usr/bin/python3 install.py [--b-account ID] [--lang en|zh] [--no-activate]
  /usr/bin/python3 install.py --uninstall [--no-activate]

Install writes:
  ~/.config/claude-dual/config.json                 account B and the message language
  ~/Library/Application Support/claude-dual/        claude_dual.py and badge_icon.js
  ~/Library/Application Support/Claude-B/           B's data folder, with the session symlink
  ~/Applications/Claude A.app, Claude B.app and Claude Auto-Relaunch.app
  ~/Library/LaunchAgents/com.user.claude-dual.plist the daemon
Then (unless --no-activate) it copies B's saved login into B's data folder when B is not signed
in yet, and loads the daemon with launchctl.

Uninstall unloads the daemon and removes the files above that install made. It keeps B's data
folder (B's login and settings), the session store and B's copies of Claude.app; it prints where
they are.

--no-activate: write or remove files only; no launchctl, no login copy. Use it to try the
installer with a temporary HOME.
"""
import argparse
import importlib.util
import json
import os
import plistlib
import pwd
import re
import shlex
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
HOME = os.path.expanduser("~")
PREFIX = f"{HOME}/Library/Application Support/claude-dual"
APPS = f"{HOME}/Applications"
LABEL = "com.user.claude-dual"
PLIST = f"{HOME}/Library/LaunchAgents/{LABEL}.plist"
LOG = f"{HOME}/Library/Logs/claude-dual.log"
PROFILES = f"{HOME}/Library/Application Support/Claude Account Switcher/profiles"
BUNDLE_ID = "local.claude-dual."  # + a / b / toggle; uninstall removes only apps with these ids
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# (id, executable, English name, Chinese name, badge letter, badge colour)
ENTRY_APPS = (
    ("a", "claude-a", "Claude A", "Claude A", "A", "C05621"),
    ("b", "claude-b", "Claude B", "Claude B", "B", "2B6CB0"),
    ("toggle", "claude-dual-toggle", "Claude Auto-Relaunch", "Claude 自动重开 开关", "↻", "4A5568"),
)


def load_core():
    """claude_dual.py next to this file, as a module (paths, config, language)."""
    spec = importlib.util.spec_from_file_location("claude_dual", os.path.join(HERE, "claude_dual.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def die(msg):
    sys.exit(f"install.py: {msg}")


def real_home():
    """launchctl acts on this user's real session whatever HOME says: refuse it with a fake HOME."""
    if os.path.realpath(HOME) != os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir):
        die("HOME is not your home folder; use --no-activate with a temporary HOME")


def resolve_account(core, given):
    """Account B as a full UUID: `given` is a UUID or its first 8 characters, matched against the
    logins saved by Claude Accounts."""
    saved = sorted(p for p in os.listdir(PROFILES) if not p.startswith(".")) if os.path.isdir(PROFILES) else []
    if not given:
        print("Saved logins in Claude Accounts (run `claude-accounts` to see which is which):")
        for s in saved:
            print("  " + s)
        given = input("Account B (full ID or its first 8 characters): ").strip()
    hits = [s for s in saved if s == given or (len(given) >= 8 and s.startswith(given))]
    if len(hits) == 1:
        return hits[0]
    if UUID.match(given):
        return given  # no saved login: allowed with --no-activate only (install() checks)
    die(f"no single saved login matches {given!r}; saved: {saved}")


def info_plist(app_id, exe, name):
    return {"CFBundleExecutable": exe, "CFBundleIdentifier": BUNDLE_ID + app_id, "CFBundleName": name,
            "CFBundlePackageType": "APPL", "CFBundleShortVersionString": "1.0", "LSUIElement": True}


def launcher(app_id, core_path):
    """The shell script inside an entry app."""
    cmd = {"a": "open-a", "b": "open-b", "toggle": "toggle"}[app_id]
    return f"#!/bin/bash\nexec /usr/bin/python3 -I {shlex.quote(core_path)} {cmd}\n"


def make_app(app_id, exe, name, letter, colour, core_path, icon_js):
    """A minimal .app: Info.plist plus a shell script; the badge icon is best effort.
    Replaces only an app this installer made (checked again here, just before it deletes)."""
    app = os.path.join(APPS, name + ".app")
    owner = app_owner(app, app_id)
    if owner == "foreign":
        die(f"{app} appeared and was not made by install.py; move it, then run install.py again")
    if owner == "ours":
        shutil.rmtree(app)
    macos = os.path.join(app, "Contents", "MacOS")
    os.makedirs(macos)
    with open(os.path.join(app, "Contents", "Info.plist"), "wb") as f:
        plistlib.dump(info_plist(app_id, exe, name), f)
    script = os.path.join(macos, exe)
    with open(script, "w") as f:
        f.write(launcher(app_id, core_path))
    os.chmod(script, 0o755)
    icns = "/Applications/Claude.app/Contents/Resources/electron.icns"
    png = os.path.join(PREFIX, f"icon-{app_id}.png")
    try:
        subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", icon_js, icns, letter, colour, png, app],
                       check=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"note: no icon for {name}.app ({e!r})")
    return app


def daemon_plist(core_path):
    return {"Label": LABEL, "ProgramArguments": ["/usr/bin/python3", "-I", core_path, "daemon"],
            "RunAtLoad": True, "KeepAlive": True, "LimitLoadToSessionType": "Aqua",
            "ProcessType": "Interactive", "StandardOutPath": LOG, "StandardErrorPath": LOG}


def launchctl(*args, check=True):
    r = subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        die(f"launchctl {' '.join(args)} failed ({r.returncode}): {r.stderr.strip()}")
    return r


def app_owner(app, app_id):
    """"absent", "ours" (a real folder whose bundle id is exactly ours for this entry), or "foreign"."""
    if not os.path.lexists(app):
        return "absent"
    if os.path.islink(app) or not os.path.isdir(app):
        return "foreign"
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            plist = plistlib.load(f)
    except Exception:  # OSError, InvalidFileException, ExpatError for truncated XML, ...
        return "foreign"
    ours = isinstance(plist, dict) and plist.get("CFBundleIdentifier") == BUNDLE_ID + app_id
    return "ours" if ours else "foreign"


def app_paths():
    """[(entry id, path)] of every entry app name in both languages."""
    return [(i, os.path.join(APPS, n + ".app")) for i, _, en, zh, _, _ in ENTRY_APPS for n in dict.fromkeys((en, zh))]


def our_apps():
    """Entry apps in ~/Applications that this installer made (either language)."""
    return [p for i, p in app_paths() if app_owner(p, i) == "ours"]


def read_config(path):
    """The existing config as a dict; {} when there is none. Stops on a config it cannot read,
    so that a hand-edited file is never replaced."""
    if not os.path.lexists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        die(f"cannot read {path} ({e!r}); fix or remove it first")
    if not isinstance(d, dict):
        die(f"{path} is not a JSON object; fix or remove it first")
    return d


def redirected(folder):
    """True when `folder` (under HOME) resolves somewhere else: a symlink on the way."""
    rel = os.path.relpath(os.path.abspath(folder), HOME)
    return os.path.realpath(folder) != os.path.join(os.path.realpath(HOME), rel)


def remove_file(path):
    """Remove a file or symlink this installer made; never a folder, never through a redirected folder."""
    if os.path.lexists(path) and redirected(os.path.dirname(path)):
        print(f"kept {path} (its folder is a symlink to elsewhere)")
    elif os.path.islink(path) or os.path.isfile(path):
        os.remove(path)
        print(f"removed {path}")
    elif os.path.lexists(path):
        print(f"skipped {path} (not a file)")


def remove_dir_if_empty(path):
    if os.path.islink(path):
        print(f"kept {path} (a symlink)")
        return
    try:
        os.rmdir(path)
        print(f"removed {path}")
    except FileNotFoundError:
        pass
    except OSError:
        print(f"kept {path} (it holds files that install.py did not make)")


def install(args):
    core = load_core()
    if not args.no_activate:
        real_home()
        for need in ("/Applications/Claude.app", core.SWITCH):
            if not os.path.exists(need):
                die(f"{need} not found (install Claude and Claude Accounts first)")
    old = read_config(core.CONFIG)
    lang = args.lang or (old.get("lang") if old.get("lang") in ("en", "zh") else None) or core.system_lang()
    acc = resolve_account(core, args.b_account or (old.get("b_account") if isinstance(old.get("b_account"), str) else ""))
    if not UUID.match(acc):
        die(f"not an account ID: {acc!r}")
    if acc == core.account_of(core.APP_A):
        die(f"{acc} is the account instance A is signed in to; account B must be the other one")
    if not args.no_activate and core.account_of(core.APP_B) != acc:  # the login must be copied
        prof = os.path.join(PROFILES, acc)
        try:
            with open(os.path.join(prof, "config-keys.json")) as f:
                saved = json.load(f).get("lastKnownAccountUuid")
        except (OSError, ValueError, AttributeError):
            saved = None
        if not os.path.isfile(os.path.join(prof, "Cookies")) or saved != acc:
            die(f"Claude Accounts has no usable saved login of {acc}; save it first (switch to it, then back)")
        if core.b_running():
            die("quit Claude B first, then run install.py again")

    # every check before the first write: a refused install leaves nothing behind
    link, store = os.path.join(core.APP_B, "claude-code-sessions"), os.path.join(core.APP_A, "claude-code-sessions")
    if os.path.islink(link):
        if os.path.realpath(link) != os.path.realpath(store):
            die(f"{link} points somewhere else ({os.readlink(link)}); move it away first")
    elif os.path.lexists(link):
        die(f"{link} exists and is not a symlink; move it away first (B's own sessions would be hidden)")
    names = {i: (zh if lang == "zh" else en) for i, _, en, zh, _, _ in ENTRY_APPS}
    foreign = [p for i, p in app_paths() if os.path.basename(p) == names[i] + ".app" and app_owner(p, i) == "foreign"]
    if foreign:
        die("these apps exist and were not made by install.py; rename or move them first: " + ", ".join(foreign))

    os.makedirs(PREFIX, exist_ok=True)
    for name in ("claude_dual.py", "badge_icon.js"):
        shutil.copy2(os.path.join(HERE, name), os.path.join(PREFIX, name))
    core_path, icon_js = os.path.join(PREFIX, "claude_dual.py"), os.path.join(PREFIX, "badge_icon.js")

    os.makedirs(core.APP_B, mode=0o700, exist_ok=True)
    if not os.path.islink(link):
        os.symlink(store, link)

    os.makedirs(APPS, exist_ok=True)
    for app in our_apps():  # the other language's names from an earlier install
        shutil.rmtree(app)
    for app_id, exe, _, _, letter, colour in ENTRY_APPS:
        made = make_app(app_id, exe, names[app_id], letter, colour, core_path, icon_js)
        print(f"made {made}")

    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump(daemon_plist(core_path), f)
    print(f"made {PLIST}")

    # the config last: if a step above failed, the old config still matches what runs
    tmp = core.CONFIG + ".tmp"
    os.makedirs(os.path.dirname(core.CONFIG), mode=0o700, exist_ok=True)
    if os.path.lexists(tmp):
        os.remove(tmp)  # a leftover, maybe a symlink: never write through it
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(dict(old, b_account=acc, lang=lang), f, indent=1)
    os.replace(tmp, core.CONFIG)
    print(f"made {core.CONFIG}")
    if args.no_activate:
        print("--no-activate: daemon not loaded, login not copied")
        return 0

    if core.account_of(core.APP_B) != acc:
        made_pause = not os.path.exists(core.PAUSED)
        open(core.PAUSED, "a").close()
        try:
            subprocess.run(["/usr/bin/python3", "-I", core_path, "install-login"], check=True)
        finally:
            if made_pause:
                os.remove(core.PAUSED)
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{LABEL}", check=False)  # an older version of the daemon
    launchctl("bootstrap", domain, PLIST)
    print(f"loaded {LABEL}")
    subprocess.run(["/usr/bin/python3", "-I", core_path, "check"])
    return 0


def uninstall(args):
    core = load_core()
    if not args.no_activate:
        real_home()
        r = launchctl("bootout", f"gui/{os.getuid()}/{LABEL}", check=False)
        print(f"launchctl bootout: {r.returncode} {r.stderr.strip()}")
        if core.b_running():
            print("note: Claude B is still running. Quit it now: without the daemon, a switch in "
                  "Claude Accounts quits both instances.")
    for app in our_apps():
        shutil.rmtree(app)
        print(f"removed {app}")
    for path in (PLIST, LOG, core.PAUSED, core.OPEN_A_LOCK, core.CONFIG, core.CONFIG + ".tmp",
                 *(os.path.join(PREFIX, n) for n in ("claude_dual.py", "badge_icon.js")),
                 *(os.path.join(PREFIX, f"icon-{i}.png") for i, *_ in ENTRY_APPS)):
        remove_file(path)
    for path in (PREFIX, os.path.dirname(core.CONFIG)):
        remove_dir_if_empty(path)
    print("kept (remove by hand if you no longer need them):\n"
          f"  {core.APP_B}  (Claude B's login, settings and the session symlink)\n"
          f"  {core.CLONES}  (B's copies of Claude.app)\n"
          f"  {core.APP_A}/claude-code-sessions  (the sessions of both accounts)")
    return 0


def main():
    p = argparse.ArgumentParser(description="Install or remove Claude Dual Instance.")
    p.add_argument("--b-account", help="account B: full ID or its first 8 characters")
    p.add_argument("--lang", choices=("en", "zh"), help="language of notifications and app names")
    p.add_argument("--no-activate", action="store_true", help="files only: no launchctl, no login copy")
    p.add_argument("--uninstall", action="store_true")
    args = p.parse_args()
    return uninstall(args) if args.uninstall else install(args)


if __name__ == "__main__":
    sys.exit(main())
