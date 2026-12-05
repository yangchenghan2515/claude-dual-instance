# Claude Dual Instance

**English** | [简体中文](README.zh-CN.md)

[![macOS](https://img.shields.io/badge/macOS-only-000000?logo=apple)](#requirements)
[![Python 3.9+, stdlib only](https://img.shields.io/badge/Python-3.9%2B_stdlib_only-3776ab?logo=python&logoColor=white)](#requirements)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Unofficial](https://img.shields.io/badge/Anthropic-unofficial-lightgrey)](#terms-of-service)

> **Two Claude accounts, two windows, one Mac: side by side, with one shared sidebar.**  
> Press Cmd-Q in either window and both session lists sync; the window relaunches by itself within seconds.

Run two Claude desktop app windows on one Mac at the same time, each signed in to a different
account that you own. The session lists of the two accounts stay in sync, and scheduled tasks
run in one account only.

> [!WARNING]
> This is an unofficial tool. It is not made, endorsed or supported by Anthropic. It starts the
> Claude app with an undocumented Chromium flag and edits the app's local session files. A Claude
> update can break it at any time. Read [Known risks](#known-risks) and
> [Terms of service](#terms-of-service) before you install it.

## Quick Start

You need [Claude Accounts](https://github.com/jomonkj/claude-accounts) with the logins of both
accounts saved, and account B marked as not yours (details in [Install](#install)). Then:

```bash
git clone https://github.com/yangchenghan2515/claude-dual-instance.git
cd claude-dual-instance && /usr/bin/python3 install.py
```

Open **Claude B** from `~/Applications` for account B, and **Claude A** (or the normal Claude app)
for account A.

## Why this exists

I use two Claude accounts of my own and wanted to work in both at the same time, on one Mac.
The desktop app made that painful:

| Pain | What this tool does |
|------|---------------------|
| **One account at a time.** Switching means signing out and in, or letting an account switcher quit and relaunch Claude. Whatever was running in the other account stops. | Two windows, two accounts, open side by side. No signing out, no switching. |
| **Each account has its own sidebar.** A conversation that you started in one account does not exist in the other. | One shared session store. Press Cmd-Q in either window: the daemon merges both session lists and relaunches it, now with the other side's sessions. |
| **Scheduled tasks belong to an account.** Switch accounts and your daily tasks silently stop; give both accounts the tasks and they run twice. | Only account A runs them. Every hour the daemon checks that account B cannot run any, and warns you if it can. |
| **"Newest file wins" loses work.** A window that quits often writes its old in-memory state back with the newest timestamp, so your latest progress rolls back. | Merge by content: progress, archive state and title each come from the copy that really changed last. |
| **Refreshing means relaunching the app by hand.** An instance reads its sidebar only at start. | Cmd-Q is the refresh button: the daemon relaunches the app within seconds and tells you how many sessions arrived. |
| **Two identical icons.** You cannot tell the windows apart in the Dock. | Instance B gets a "B" badge, and each instance gets its own launcher. |

## What it does

- **Instance A** is the normal Claude app with its default data folder, signed in to account A.
  Only account A runs the scheduled tasks of the Code tab.
- **Instance B** is a second Claude process with its own data folder
  (`--user-data-dir=~/Library/Application Support/Claude-B`), signed in to account B.
  Its `claude-code-sessions` folder is a symlink to A's, so both instances use one session store.
- **A small daemon** (a launchd agent) watches both instances. When you quit one with Cmd-Q, the
  daemon backs up the session store, merges the session lists of the two accounts, and relaunches
  the instance. An instance reads its session list only when it starts, so Cmd-Q is how you
  refresh its sidebar.
- **Three small apps** in `~/Applications`: **Claude A**, **Claude B**, and
  **Claude Auto-Relaunch** (click it to pause or resume relaunching).
- Notifications and app names are in English, or in Simplified Chinese when that is the first
  language of macOS at install time. The installer writes the language into the config file; to
  change it later, run `install.py --lang en` or `--lang zh` again.

### How the sync merges

Both accounts can hold a copy of the same session file. The daemon does not keep the newest file
as a whole, because a quitting instance often writes its old in-memory state back with the newest
modification time. It merges the copies by field group:

| Group | Taken from the copy with the later |
|-------|-------------------------------------|
| Progress (all other fields) | `lastActivityAt`, then `lastTurnEdgeAt`, then `completedTurns` |
| Archive state | `archiveSetAtMs` (an archive older than the merged last activity is dropped) |
| Title | `titleSetAtMs` |

A session that exists on one side only is copied to the other side, unless it was deleted on
either side. Nothing is deleted. A copy that changes while the daemon merges is left for the next
sync.

## Requirements

- macOS with `/usr/bin/python3` (Xcode Command Line Tools). No other packages.
- The Claude desktop app in `/Applications/Claude.app`. Tested with version 18.x.
- [Claude Accounts](https://github.com/jomonkj/claude-accounts) (MIT), tested with v1.3.0.
  This tool uses its saved logins, its lock, its backup and its session index
  (`claude-switch` in `~/.local/bin`). Claude Accounts is not included here.
- Two Claude accounts that are yours.

## Install

1. Install Claude Accounts and save the login of both accounts in it: sign in to account B
   with **Add account**, then switch back to account A.
2. Mark account B as not yours in Claude Accounts, so that its own sync never touches B:

   ```bash
   claude-switch not-mine <account B ID>
   ```

3. Make sure that account B has no scheduled tasks (Code tab → Scheduled). Only account A
   may run them; the daemon warns once a day when B has any.
4. Clone this repository and run the installer. It asks which saved login is account B.

   ```bash
   /usr/bin/python3 install.py
   ```

   Options: `--b-account <ID or first 8 characters>`, `--lang en|zh`, and `--no-activate`
   (write the files only; no launchctl, no login copy).
5. Open **Claude B** from `~/Applications`. Keep using the normal Claude app (or **Claude A**)
   for account A.

The installer writes these files:

| Path | What |
|------|------|
| `~/.config/claude-dual/config.json` | `b_account` and `lang` |
| `~/Library/Application Support/claude-dual/` | `claude_dual.py`, `badge_icon.js` |
| `~/Library/Application Support/Claude-B/` | B's data folder and the session symlink |
| `~/Applications/Claude A.app`, `Claude B.app`, `Claude Auto-Relaunch.app` | the launchers |
| `~/Library/LaunchAgents/com.user.claude-dual.plist` | the daemon |
| `~/Library/Logs/claude-dual.log` | the daemon log |

The scripts live under `~/Library` because macOS does not let a launchd agent read `~/Downloads`,
`~/Documents` or `~/Desktop`.

## Daily use

- **See the other side's new sessions:** press Cmd-Q in this instance and wait a few seconds.
  It syncs and relaunches, and a notification says how many sessions arrived.
- **Continue one conversation in the other instance:** press Cmd-Q in the other instance first.
  If both instances go on with the same session, the conversation forks (see below).
- **Really close an instance, or use Claude Accounts to switch accounts:** click
  **Claude Auto-Relaunch** to pause, then quit. Click it again to resume.
- **Do not pin B's icon in the Dock.** The Dock starts it without the data-folder flag, so it
  runs as A with B's icon. The daemon warns when this happens.
- **Check the setup:**

  ```bash
  /usr/bin/python3 ~/Library/Application\ Support/claude-dual/claude_dual.py check
  /usr/bin/python3 ~/Library/Application\ Support/claude-dual/claude_dual.py dry-run
  ```

### When B's login expires

Do not sign in through the web page inside instance B: the login callback can land in instance A.
Instead:

1. Pause with **Claude Auto-Relaunch** and quit Claude B.
2. In Claude Accounts, switch instance A to account B (sign in if asked), then switch back to A.
   This saves a fresh login of B.
3. Run `/usr/bin/python3 ~/Library/Application\ Support/claude-dual/claude_dual.py install-login`.
4. Resume with **Claude Auto-Relaunch** and open Claude B.

## Uninstall

```bash
/usr/bin/python3 install.py --uninstall
```

This unloads the daemon and removes the files that the installer made. It keeps B's data folder
(B's login and settings), the session store and B's copies of Claude.app, and prints where they
are. Your sessions are not touched.

## Known risks

- **`--user-data-dir` is not a documented Claude option.** It is a Chromium flag that the app
  accepts today. An update can remove it or change where the app keeps its sessions.
- **Two processes on one data folder remove each other's login keys.** Recent Claude versions
  let a second process start on a data folder that is already in use. The **Claude A** and
  **Claude B** launchers check first: if the instance already runs, they bring its window to the
  front (a window that you closed comes back) and start nothing. Do not start Claude with the B data folder by other means. If Claude Accounts shows
  an account as signed out while its window still works, press Cmd-Q in that window once.
- **Forks.** If both instances go on with the same session, each side writes its own copy. The
  merge keeps the copy with the later progress; the other branch disappears from the sidebar
  (its transcript file stays on disk). Each sync writes a `claude-dual: sync` line to Claude
  Accounts' log (`~/Library/Application Support/Claude Account Switcher/switch.log`); it names
  the sessions where the kept copy has fewer turns. Press Cmd-Q in the other instance before you
  switch sides.
- **Do not open the same session in both instances at the same time.**
- **The sync edits session files.** A backup is made before each sync (Claude Accounts keeps them
  in `~/Backups/claude-sessions`). The sync stops at the first session file that is not valid
  JSON; the sessions before it are already synced.
- **While B runs, the daemon holds the Claude Accounts lock**, because Claude Accounts quits Claude
  by bundle ID and cannot tell A from B. Its switch and **Sync now** then say that another switch
  is running, and its periodic job (which auto-saves logins) skips its turn. The daemon makes the
  daily backup itself.
- **A new account B has no folder in the session store** until Claude makes one for it. Until
  then every sync fails with `sync did not cover both accounts`. Use the Code tab once in Claude B,
  then press Cmd-Q.
- **Uninstall while B runs:** quit Claude B too. Without the daemon, a switch in Claude Accounts
  quits both instances.
- **Not synced:** deletions, groups, pins and other per-account preferences.
- **Claude Accounts updates.** This tool imports `claude-switch` as a module. After an update of
  Claude Accounts, run the tests (below) before you trust the daemon.

## File Layout

```text
claude-dual-instance/
├── claude_dual.py          # the daemon, the sync, and the commands the launchers call
├── install.py              # install / uninstall: config, launchers, launchd agent
├── badge_icon.js           # draws the letter badges on the app icons (JXA)
├── tests/
│   ├── test_claude_b.py    # main regression tests, installer runs in a temporary HOME
│   ├── test_d8.py          # merge-by-content rules
│   ├── test_robustness.py  # edge-case probes
│   ├── test_round2.py      # more edge-case probes
│   └── mutants.py          # mutation check of the merge code
├── LICENSE                 # Apache License 2.0
├── NOTICE                  # attribution that redistributions must keep
├── README.md
└── README.zh-CN.md
```

## Tests

The tests copy your installed `claude-switch` into a temporary HOME; they do not read or write
your Claude data. Set `CLAUDE_SWITCH_SRC` to test with another copy, such as
`engine/claude-switch` from a Claude Accounts checkout.

```bash
/usr/bin/python3 -IB tests/test_claude_b.py
/usr/bin/python3 -IB tests/test_d8.py
/usr/bin/python3 -IB tests/test_robustness.py
/usr/bin/python3 -IB tests/test_round2.py
/usr/bin/python3 -I tests/mutants.py --jobs 4   # mutation check of the merge code
```

## Terms of service

You are responsible for using Claude within Anthropic's
[Consumer Terms](https://www.anthropic.com/legal/consumer-terms) and
[Usage Policy](https://www.anthropic.com/legal/aup). Use only accounts that are yours, and do not
share an account with another person. This tool does not send anything to Anthropic: you still
type every message yourself in the official app. It is not meant to get around the usage limits
of a plan.

## License

Copyright 2026 yangchenghan2515. Licensed under the Apache License, Version 2.0: see
[LICENSE](LICENSE) and [NOTICE](NOTICE). If you redistribute this work or a modified version,
keep the copyright and license headers in each file and include the NOTICE file.

Original repository: <https://github.com/yangchenghan2515/claude-dual-instance>

Not affiliated with Anthropic. "Claude" is a trademark of Anthropic.
