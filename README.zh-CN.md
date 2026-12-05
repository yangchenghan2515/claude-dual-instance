# Claude Dual Instance（Claude 桌面版双实例）

[English](README.md) | **简体中文**

[![macOS](https://img.shields.io/badge/macOS-only-000000?logo=apple)](#前提)
[![Python 3.9+, stdlib only](https://img.shields.io/badge/Python-3.9%2B_stdlib_only-3776ab?logo=python&logoColor=white)](#前提)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Unofficial](https://img.shields.io/badge/Anthropic-unofficial-lightgrey)](#服务条款)

> **两个 Claude 账号、两个窗口、一台 Mac：并排开着，共用一个侧栏。**  
> 在任一窗口按 Cmd-Q，两边的会话列表就会同步；窗口几秒后自己重开。

在一台 Mac 上同时开两个 Claude 桌面版窗口，各登录一个属于你自己的账号。两个账号的会话列表保持同步，定时任务只在其中一个账号运行。

> [!WARNING]
> 这是非官方工具，不是 Anthropic 制作，也不受 Anthropic 认可或支持。它用一个没有公开文档的 Chromium 参数启动 Claude，并改写 App 的本地会话文件。Claude 一更新就可能失效。安装前请先读[已知风险](#已知风险)和[服务条款](#服务条款)。

## 快速上手

先装好 [Claude Accounts](https://github.com/jomonkj/claude-accounts)，在里面存好两个账号的登录，并把账号 B 标为不是自己的（细节见[安装](#安装)）。然后：

```bash
git clone https://github.com/yangchenghan2515/claude-dual-instance.git
cd claude-dual-instance && /usr/bin/python3 install.py
```

账号 B 从 `~/Applications` 里的 **Claude B** 打开，账号 A 用 **Claude A**（或原来的 Claude）。

## 为什么做这个

我有两个自己的 Claude 账号，想在一台 Mac 上同时用两个账号干活。桌面版让这件事很麻烦：

| 痛点 | 这个工具怎么解决 |
|------|------------------|
| **同一时间只能用一个账号。** 切换账号要登出再登录，或者让切换工具退出再重开 Claude。另一个账号里正在跑的事情会停下。 | 两个窗口、两个账号，并排开着。不用登出，也不用切换。 |
| **每个账号有自己的侧栏。** 在一个账号里开的对话，另一个账号里看不到。 | 两边共用一个会话库。在任一窗口按 Cmd-Q，后台进程合并两边的会话列表再把它重开，重开后就能看到另一边的会话。 |
| **定时任务跟着账号走。** 切了账号，每日任务悄悄停掉；两个账号都配上任务，又会跑两遍。 | 只有账号 A 跑定时任务。后台进程每小时检查一次账号 B 能不能跑任务，能跑就提醒你。 |
| **「最新文件为准」的同步会丢进度。** 窗口退出时常把内存里的旧状态写回文件，而且文件时间最新，于是最新的进度被退回。 | 按内容合并：进度、归档状态、标题分别取真正最后改过的那一份。 |
| **刷新侧栏要手动重开 App。** 实例只在启动时读侧栏。 | Cmd-Q 就是刷新键：后台进程几秒内把窗口重开，并通知你收到了几个会话。 |
| **两个窗口图标一模一样。** 在程序坞里分不清。 | 实例 B 带「B」徽标，两个实例各有自己的入口。 |

## 它做什么

- **实例 A** 是平常的 Claude，用默认数据目录，登录账号 A。只有账号 A 运行 Code 标签的定时任务。
- **实例 B** 是第二个 Claude 进程，用自己的数据目录（`--user-data-dir=~/Library/Application Support/Claude-B`），登录账号 B。它的 `claude-code-sessions` 文件夹是指向 A 的软链，两个实例共用一个会话库。
- **一个后台进程**（launchd agent）盯着两个实例。你在某个实例按 Cmd-Q，后台进程先备份会话库，再合并两个账号的会话列表，然后把这个实例重新打开。实例只在启动时读会话列表，所以按 Cmd-Q 就是刷新侧栏。
- **三个小 App**，放在 `~/Applications`：**Claude A**、**Claude B**、开关（暂停或恢复自动重开；中文安装时叫 **Claude 自动重开 开关**，英文安装时叫 **Claude Auto-Relaunch**）。
- 通知和 App 名称默认英文。安装时 macOS 首选语言是简体中文，就改用简体中文。安装脚本把语言写进配置文件；以后要换，带 `--lang en` 或 `--lang zh` 再跑一次 `install.py`。

### 同步怎样合并

同一个会话文件在两个账号里可能各有一份。后台进程不按「修改时间最新的整份为准」，因为实例退出时常把内存里的旧状态写回，而且修改时间最新。它按字段组合并：

| 字段组 | 取哪一份 |
|--------|----------|
| 进度（其余所有字段） | `lastActivityAt` 较晚的一份，平局再比 `lastTurnEdgeAt`、`completedTurns` |
| 归档状态 | `archiveSetAtMs` 较晚的一份（归档早于合并后的最后活动时，归档作废） |
| 标题 | `titleSetAtMs` 较晚的一份 |

只有一边有的会话复制到另一边；任一边删过的不复制。同步不删除任何东西。合并过程中某一份被改动，这一份留到下次同步。

## 前提

- macOS，带 `/usr/bin/python3`（Xcode Command Line Tools）。不需要别的包。
- Claude 桌面版装在 `/Applications/Claude.app`。在 18.x 上测过。
- [Claude Accounts](https://github.com/jomonkj/claude-accounts)（MIT），在 v1.3.0 上测过。本工具用它保存的登录、它的锁、备份和会话索引（`~/.local/bin` 里的 `claude-switch`）。本仓库不包含 Claude Accounts。
- 两个属于你自己的 Claude 账号。

## 安装

1. 安装 Claude Accounts，把两个账号的登录都存进去：用 **Add account** 登录账号 B，再切回账号 A。
2. 在 Claude Accounts 里把账号 B 标为不是自己的（not mine），让它自带的同步永远不碰 B：

   ```bash
   claude-switch not-mine <账号 B 的 ID>
   ```

3. 确认账号 B 没有定时任务（Code 标签 → Scheduled）。只有账号 A 可以跑定时任务；B 有任务时，后台进程每天提醒一次。
4. 克隆本仓库，运行安装脚本。它会问哪个已保存的登录是账号 B。

   ```bash
   /usr/bin/python3 install.py
   ```

   选项：`--b-account <ID 或前 8 位>`、`--lang en|zh`、`--no-activate`（只写文件，不调 launchctl，不复制登录）。
5. 从 `~/Applications` 打开 **Claude B**。账号 A 照常用原来的 Claude（或 **Claude A**）。

安装脚本写这些文件：

| 路径 | 内容 |
|------|------|
| `~/.config/claude-dual/config.json` | `b_account` 和 `lang` |
| `~/Library/Application Support/claude-dual/` | `claude_dual.py`、`badge_icon.js` |
| `~/Library/Application Support/Claude-B/` | B 的数据目录和会话软链 |
| `~/Applications/Claude A.app`、`Claude B.app`、开关 App（中文安装时叫 `Claude 自动重开 开关.app`） | 入口 |
| `~/Library/LaunchAgents/com.user.claude-dual.plist` | 后台进程 |
| `~/Library/Logs/claude-dual.log` | 后台进程日志 |

脚本放在 `~/Library` 下，因为 macOS 不让 launchd agent 读 `~/Downloads`、`~/Documents`、`~/Desktop`。

## 日常使用

- **看另一边的新会话**：在这边按 Cmd-Q，等几秒。它同步后自动重开，通知里写着收到几个会话。
- **到另一个实例接着聊同一个会话**：先在那个实例按一次 Cmd-Q。两边都往同一个会话里接着聊，对话会分叉（见下文）。
- **真的要关掉某个实例，或要用 Claude Accounts 切换账号**：先点 **Claude 自动重开 开关** 暂停，再退出。再点一次恢复。
- **不要把 B 的图标固定在程序坞。** 程序坞启动它时不带数据目录参数，它会以 A 的身份运行、却顶着 B 的图标。出现这种情况时后台进程会提醒。
- **检查配置：**

  ```bash
  /usr/bin/python3 ~/Library/Application\ Support/claude-dual/claude_dual.py check
  /usr/bin/python3 ~/Library/Application\ Support/claude-dual/claude_dual.py dry-run
  ```

### B 的登录过期时

不要在实例 B 里走网页登录：登录回调可能落到实例 A。改为：

1. 用开关暂停，退出 Claude B。
2. 在 Claude Accounts 里把实例 A 切到账号 B（要求登录就登录），再切回 A。这样会存下一份新的 B 登录。
3. 运行 `/usr/bin/python3 ~/Library/Application\ Support/claude-dual/claude_dual.py install-login`。
4. 用开关恢复，打开 Claude B。

## 卸载

```bash
/usr/bin/python3 install.py --uninstall
```

卸载会停掉后台进程，删除安装脚本生成的文件。它保留 B 的数据目录（B 的登录和设置）、会话库和 B 的 Claude.app 副本，并打印它们的位置。你的会话不受影响。

## 已知风险

- **`--user-data-dir` 不是 Claude 公开的选项。** 它是 App 目前接受的 Chromium 参数。更新可能删掉它，或改变会话的存放位置。
- **两个进程用同一个数据目录时会互删登录键。** 新版 Claude 允许在已被占用的数据目录上再起一个进程。**Claude A** 和 **Claude B** 两个入口会先检查：实例已在运行，就把它的窗口调到前台（关掉的窗口会重新出现），不会再启动一个。不要用别的方式带 B 的数据目录启动 Claude。Claude Accounts 显示某个账号已登出、它的窗口其实还能用时，在那个窗口里按一次 Cmd-Q。
- **分叉。** 两个实例都往同一个会话接着聊，两边各写一份。合并保留进度较新的一份，另一支从侧栏消失（对话记录文件还在磁盘上）。每次同步都往 Claude Accounts 的日志（`~/Library/Application Support/Claude Account Switcher/switch.log`）写一行 `claude-dual: sync`，其中点名「保留的一份轮数更少」的会话。换边之前，先在另一个实例按 Cmd-Q。
- **不要在两个实例里同时打开同一个会话。**
- **同步会改写会话文件。** 每次同步前先备份（Claude Accounts 存在 `~/Backups/claude-sessions`）。同步遇到第一个无效 JSON 的会话文件就停下，在它之前的会话已经同步。
- **B 运行时，后台进程一直持有 Claude Accounts 的锁**，因为 Claude Accounts 按 bundle ID 退出 Claude，分不清 A 和 B。这期间它的切换和 **Sync now** 会提示另一次切换正在进行，它的定时作业（自动保存登录）也跳过。每日备份由后台进程代做。
- **新的账号 B 在会话库里还没有文件夹**，要等 Claude 为它建。在那之前每次同步都报 `sync did not cover both accounts`。在 Claude B 里用一次 Code 标签，再按 Cmd-Q。
- **B 开着时卸载**：把 Claude B 也退出。没有后台进程时，Claude Accounts 切换账号会把两个实例一起退出。
- **不同步的内容：** 删除、分组、置顶等按账号保存的偏好。
- **Claude Accounts 更新。** 本工具把 `claude-switch` 当模块导入。Claude Accounts 更新后，先跑下面的测试，再信任后台进程。

## 文件结构

```text
claude-dual-instance/
├── claude_dual.py          # 后台进程、同步，以及入口 App 调用的命令
├── install.py              # 安装 / 卸载：配置、入口 App、launchd 后台进程
├── badge_icon.js           # 给 App 图标画字母徽标（JXA）
├── tests/
│   ├── test_claude_b.py    # 主回归测试，安装脚本在临时 HOME 里跑
│   ├── test_d8.py          # 按内容合并的规则
│   ├── test_robustness.py  # 边界情况探针
│   ├── test_round2.py      # 更多边界情况探针
│   └── mutants.py          # 合并代码的变异测试
├── LICENSE                 # Apache License 2.0
├── NOTICE                  # 再分发时必须保留的署名
├── README.md
└── README.zh-CN.md
```

## 测试

测试把你已安装的 `claude-switch` 复制到临时 HOME 里，不读写你的 Claude 数据。要换一份测，设 `CLAUDE_SWITCH_SRC`，例如 Claude Accounts 仓库里的 `engine/claude-switch`。

```bash
/usr/bin/python3 -IB tests/test_claude_b.py
/usr/bin/python3 -IB tests/test_d8.py
/usr/bin/python3 -IB tests/test_robustness.py
/usr/bin/python3 -IB tests/test_round2.py
/usr/bin/python3 -I tests/mutants.py --jobs 4   # 合并代码的变异测试
```

## 服务条款

使用 Claude 时遵守 Anthropic 的[消费者条款](https://www.anthropic.com/legal/consumer-terms)和[使用政策](https://www.anthropic.com/legal/aup)是你自己的责任。只用属于你自己的账号，不要和别人共用账号。本工具不向 Anthropic 发送任何内容：每条消息仍由你在官方 App 里亲手输入。它不是用来绕开套餐用量限制的。

## 许可证

Copyright 2026 yangchenghan2515。按 Apache License 2.0 授权，见 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。再分发本项目或修改后的版本时，保留每个文件开头的版权与许可声明，并附上 NOTICE 文件。

原始仓库：<https://github.com/yangchenghan2515/claude-dual-instance>

与 Anthropic 无关联。「Claude」是 Anthropic 的商标。
