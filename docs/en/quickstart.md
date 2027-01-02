# Quick start (for teachers)

[中文](../quickstart.md) | **English**

From an empty server to the first set of scores. Server not installed yet → see [`../../README.en.md`](../../README.en.md). Already ran a contest and looking for one operation → see [`exam-day.md`](exam-day.md).

## Finding your way around

| Sidebar group | Pages |
|---|---|
| 总览 (Overview) | 工作台 (Dashboard) |
| 考前 (Before) | 场次管理 (Contests; tabs: contests / archived), 名单库 (Rosters), 机器配对 (Machine pairing), 文件下发 (File delivery), 开考前检查 (Pre-exam check) |
| 考中 (During) | 选手状态 (Contestant status; tabs: list / seat map), 代码台账 (Collected code), 远程操作 (Remote actions) |
| 考后 (After) | 评测 (Judging; tabs: judging / environments), 成绩 (Scores; tabs: scores / statistics and ranking / across contests / code similarity), 考后清理 (Post-exam cleanup) |
| 系统 (System) | Agent 发布 (Agent releases), 审计日志 (Audit log) |

At the top of 「工作台」 (Dashboard), 「考试流程」 (Exam flow) shows how far the current contest has got in eight steps: problems, contestants, machines, delivery, exam, judging, scores, cleanup. Click a step to go and do it. The buttons that start and end the contest are at the top right of the same page.

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/dashboard-dark.png"><img alt="Dashboard" src="../images/dashboard-light.png" width="800"></picture>

The 「快捷操作」 (Quick actions) menu in the top bar and the Ctrl/⌘+K command palette offer: call machines, pair by code, install command, new contest, contestant page settings, deliver a file, judge all problems, rescan scores, export scores as CSV.

## Running a contest

1. Start the server (if you have not run `init` yet, install it first → see [`../../README.en.md`](../../README.en.md)):

   ```bash
   algogauge-server serve --host 0.0.0.0
   ```

   Expected: it prints `[i] 考试机页面: http://…/   （公开端口 80；管理界面在 8000）`, the page for contestant machines on public port 80 and the admin interface on 8000.
2. Open `http://<server>:8000` and sign in as `admin`. On the server computer itself, run `algogauge-server login` instead; no password needed. Forgot the password → see [Signing in and forgotten passwords](operate.md#signing-in-and-forgotten-passwords). Expected: you land on 「工作台」 (Dashboard).
3. 「场次管理」 (Contests) → 「新建场次」 (New contest), or the same item under 「快捷操作」 (Quick actions). Optional: set start and end times; choose a default roster if you already have one. With 「把名单里的人加为选手」 (Add the people in the roster as contestants) ticked, you can skip steps 4 and 5. Expected: the new contest becomes the current one and 「工作台」 opens.
4. 「名单库」 (Rosters) → 「新建名单」 (New roster) → select it → 「粘贴导入」 (Paste to import). You can paste straight from Excel. Expected: 「共 N 人」 (N people) appears below the roster.
5. Apply the roster to the contest, either way:
   - 「名单库」 → select the roster → 「应用到「<current contest>」」 (Apply to …);
   - 「场次管理」 → 「设置」 (Settings) in that row → choose the roster under 「默认名单」 (Default roster) → 「按名单补人」 (Add missing people; never removes anyone).

   Expected: 「选手状态」 (Contestant status) lists the people in the roster.
6. 「场次管理」 → 「题目」 (Problems) in that row → register the problems. The identifier is used as the directory name and the source file name. Leave 「代码路径」 (Code path) empty if unsure.

   Already have a package from LemonLime, HOJ, Hydro and so on? 「评测」 (Judging) → 「题目」 card → 「导入题目配置」 (Import problems) → see [Importing and exporting problems](judge.md#importing-and-exporting-problems).
7. Install the agent → see [`install-agent.md`](install-agent.md):

   ```bash
   algogauge-server bootstrap-key issue --out /etc/algogauge/bootstrap.key
   ```

   Put the key into the image, readable by root only, and boot the machines. Expected: a file named 「配对码.txt」 (pairing code) appears on every desktop.
8. 「机器配对」 (Machine pairing) → 「配对」 (Pair) in the row of a waiting machine, or 「按码配对」 (Pair by code) and type the six digits shown on its desktop → choose the person. Expected: 「配对码.txt」 disappears from the desktop, and 「最后心跳」 (Last heartbeat) starts updating for that person in 「选手状态」. If other rosters contain someone with the same name, 「同名建议」 (Same-name suggestions) pops up → 「同时绑定」 (Bind these too).
9. 「文件下发」 (File delivery) → upload the problem statements → 「新建下发」 (New delivery). The contest must be 「进行中」 (Running). Expected: the statements appear on the desktops. To keep them unreadable until the start → see [Encrypting statements and releasing the password at the start](exam-day.md#encrypting-statements-and-releasing-the-password-at-the-start).
10. Work through 「开考前检查」 (Pre-exam check) until it says 「全部通过」 (All passed). Expected: no machine is offline, unpaired, short of disk space or behind on version; every contestant has a machine; every problem scored by the built-in judge has a data package; every uploaded reference solution passes.
11. The exam starts. If you created the contest as 「筹备中」 (Draft), first click 「工作台」 → 「开始场次」 (Start contest). With a start time set, code is collected only from that time on. Expected: about 20 seconds after a contestant saves a file, it shows up in 「代码台账」 (Collected code).
12. When the exam is over, click 「结束场次」 (End contest), then produce scores in one of three ways:
    - built-in judge: the 「评测」 page → see [`judge.md`](judge.md);
    - judge in LemonLime, Arbiter, Hydro or similar, then import the score table → see [Importing scores from another judge](exam-day.md#importing-scores-from-another-judge);
    - an external judge that writes to `judge_result/` → see [`../reference/judge-result.md`](../reference/judge-result.md) (Chinese).

    Expected: scores appear in the 「成绩」 (Scores) matrix. With the built-in judge, click a cell for the individual test cases.

Trouble during the exam (extra time, replacing a machine, submitting code by hand) and what comes afterwards (publishing scores, printing, cleaning machines, archiving) → see [`exam-day.md`](exam-day.md).

The same steps from the command line → see [Doing it from the command line](operate.md#doing-it-from-the-command-line).

## Pairing

| Situation | Pair again? |
|---|---|
| Another contest that uses the same roster | No |
| System reinstalled, snapshot restored, agent upgraded | No |
| Another person on the machine (reassigned or unbound), or the roster entry was deleted | Yes, for that roster only |
| Another contest that uses a different roster | Not one by one; see “One machine, several rosters” below |

A machine is paired with a person in a roster, not with a contestant of one contest → see [`../design/04-server.md`](../design/04-server.md) §4.6 (Chinese).

### One machine, several rosters

When a machine enters a contest, it uses its binding in **that contest's default roster** (contest settings → 「默认名单」).

1. 「名单库」 (Rosters) → select the new roster → 「按姓名匹配机器」 (Match machines by name). Expected: a dialog lists the pairs to be bound (player number, name, machine, reason), plus conflicts and skipped entries with the cause.
2. Remove any wrong rows → 「绑定选中的 N 对」 (Bind the N selected pairs). Expected: under 「机器配对」 → 「已配对的机器」 (Paired machines), each machine gains a line with roster, number and name.
3. One more machine: 「再绑一份名单」 (Bind another roster) or 「同名建议」 (Same-name suggestions) in its row under 「已配对的机器」.
4. Unbind a single roster: click × on that binding under 「已配对的机器」, or 「选手状态」 → 「更多」 (More) → 「解除本场名单的绑定」 (Unbind from this contest's roster).

## Two ports

| Port | Serves | Used by |
|---|---|---|
| `serve --port` (default **8000**) | Admin interface, the whole API, `/docs` | Teachers |
| `ALGOGAUGE_PUBLIC_PORT` (default **80**) | Only `/install` and `/player`; the admin interface, `/docs` and `/openapi.json` return 404 | Contestant machines, at `http://<server>/` |

| Setting | Effect |
|---|---|
| `ALGOGAUGE_PUBLIC_PORT=0` | Turns the public port off |
| `ALGOGAUGE_PUBLIC_PORT=` (empty) | Counts as not set: port 80 |
| A service account that may not bind port 80 | The public port is off, the admin port works. Fix it with `AmbientCapabilities=CAP_NET_BIND_SERVICE`, or use an unprivileged port such as `ALGOGAUGE_PUBLIC_PORT=8080` |

→ See [`../design/05-api-and-frontend.md`](../design/05-api-and-frontend.md) §5.7 (Chinese).

## Directory layout

| Item | Default path |
|---|---|
| Code on the machine | `<Desktop>/<player number>/<problem>/<problem>.cpp` |
| Code on the server | `source/<contest>/<player number>/<problem>/<problem>.cpp` |
| Statements and samples | Directly on the desktop. Zip files are stored as they are; nothing unpacks them |

Delivery target, collected directories and the rules that map files to problems can all be changed → see [`../design/04-server.md`](../design/04-server.md) §4.5 (Chinese). On the machine side → see [Directory layout](install-agent.md#directory-layout).

## Contestant page

On a contestant machine, `http://<server>/` (the public port) opens the contestant page.

| Situation | What it shows |
|---|---|
| The machine is paired and in a contest | That person's announcement and delivered files, with downloads |
| The machine is not recognised (agent not running, a teacher's laptop) | Contests in progress, the countdown and announcements for everyone; you can switch between contests |

Signing in with a player number, for machines whose agent is not running or whose IP changed:

1. 「场次管理」 (Contests) → 「设置」 (Settings) in that row → enter a password under 「考生页密码」 (Contestant page password) → save. Expected: open 「设置」 again and the box shows 「已设置 · 留空不改」 (Set; leave empty to keep).
2. Tell the contestants the password: write it on the board or read it out.
3. On the contestant page, under 「以选手身份查看」 (View as a contestant), the contestant enters player number and password → 「查看」 (View). Expected: their own list, with 「下载」 (Download) next to each file and 「退出」 (Sign out) at the top right.
4. To turn sign-in off: 「设置」 → tick 「清除密码」 (Clear password) → save. Anyone signed in is signed out at the next refresh. The same happens when you change the password.

### What the contestant page shows

「场次管理」 (Contests) → 「考生页设置」 (Contestant page settings). The settings apply to all contests:

1. Turn on or off: the whole page, sign-in with a player number, and downloads in the browser.
2. 「显示内容与顺序」 (Content and order): use the switches to choose what is shown and the arrows to change the order. 「已收到的代码」 (Collected code) is hidden by default.
3. Save. Expected: contestants see the change after refreshing the page.

- With the whole page off, contestants only see 「考生页已关闭」 (The contestant page is closed).
- Only the web page is affected: files are still delivered to the desktop and code is still collected.
- With sign-in or 「我的成绩」 (My scores) off, contestants cannot see their scores even after you publish them.

→ API: see [`../reference/player-api.md`](../reference/player-api.md) (Chinese).

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/player-settings-dark.png"><img alt="Contestant page settings: switches, and what appears in what order (everything turned on here)" src="../images/player-settings-light.png" width="800"></picture>

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/player-dark.png"><img alt="Contestant page: countdown, announcement, delivered files, and collected code (shown only when turned on)" src="../images/player-light.png" width="800"></picture>
