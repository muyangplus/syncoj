# Before, during and after an exam

[中文](../exam-day.md) | **English**

Operations you need around an exam once the contest exists and the machines are paired. First time → work through [`quickstart.md`](quickstart.md). Producing scores → see [`judge.md`](judge.md).

| When | What |
|---|---|
| Before | [New contest from an earlier one](#new-contest-from-an-earlier-one) · [Encrypting statements and releasing the password at the start](#encrypting-statements-and-releasing-the-password-at-the-start) · [Pre-exam check](#pre-exam-check) |
| During | [Starting and ending](#starting-and-ending) · [Spotting problems](#spotting-problems) · [Extra time for one contestant](#extra-time-for-one-contestant) · [Replacing a machine](#replacing-a-machine) · [Submitting code by hand](#submitting-code-by-hand) · [Opening the contestant page or a program on a machine](#opening-the-contestant-page-or-a-program-on-a-machine) |
| After | [Importing scores from another judge](#importing-scores-from-another-judge) · [Publishing and printing scores](#publishing-and-printing-scores) · [Statistics for reviewing the exam](#statistics-for-reviewing-the-exam) · [Cleaning contestant machines](#cleaning-contestant-machines) · [Archiving a contest](#archiving-a-contest) |

## New contest from an earlier one

1. 「场次管理」 (Contests) → 「更多」 (More) in the row of the earlier contest → 「复制」 (Copy) → enter a name and the start and end times. Expected: the new contest is 「筹备中」 (Draft) and has the problems, data packages, reference solutions, auto-judging settings, default roster and contestants. Click 「开始场次」 (Start contest) before you deliver files.
2. If you only want a few of the problems: in the new contest, 「题目」 (Problems) → 「从其他场次选题」 (Pick from other contests).

Code, scores, delivered files, exam times and the contestant page password are not copied → see [`../design/04-server.md`](../design/04-server.md) §4.12 (Chinese).

## Encrypting statements and releasing the password at the start

1. 「文件下发」 (File delivery) → 「密码」 (Password) next to the `.zip`. Expected: the server encrypts it in place and creates or updates `password.txt`.
2. Deliver the zip ahead of time.
3. Deliver `password.txt` with 「时间」 (Time) set to 「跟随开考」 (At exam start). Expected: 「定时下发」 (Scheduled deliveries) gains an entry with the time it will go out and a countdown.

If the exam is postponed, change only the contest's start time; the password moves with it. It goes out only while the contest is 「进行中」 (Running). While the contest is still 「筹备中」 (Draft), the entry shows 「暂缓」 (On hold).

⚠️ The zip password stops casual peeking. It is not strong encryption → see [ADR-0011](../decisions/ADR-0011-zipcrypto-not-aes.md) (Chinese).

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/deploys-dark.png"><img alt="File delivery: available files, and how many machines each delivery has reached" src="../images/deploys-light.png" width="800"></picture>

## Pre-exam check

「开考前检查」 (Pre-exam check) refreshes every 8 seconds and lists only what is wrong. Work through it until it says 「全部通过」 (All passed).

| Listed as | What to do |
|---|---|
| 没有机器的选手 (contestants without a machine) | Pair one under 「机器配对」 (Machine pairing) |
| 离线 (offline) | Check that the machine is on and connected; still offline → see [When heartbeats stop](operate.md#when-heartbeats-stop) |
| 未配对 (unpaired) | Pair it with the code on its desktop; switch off machines you do not need |
| 磁盘不足 (low disk space) | Free at least 1 GB |
| 版本落后 (old version) | Online machines upgrade themselves; if one does not, run the install command again |
| 缺数据包 / 标程未通过的题 (missing data package, failing reference solution) | 「评测」 (Judging) → 「题目」 (Problems) → see [`judge.md`](judge.md) |

The check only informs you. It never blocks the start.

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/preflight-dark.png"><img alt="Pre-exam check: machines that are offline or short of disk" src="../images/preflight-light.png" width="800"></picture>

## Starting and ending

- 「开始场次」 (Start contest), at the top right of 「工作台」 (Dashboard): machines enter the contest and can receive files. With a start time set, code is collected only from that time on.
- ⚠️ A contest left as 「筹备中」 (Draft) does not start by itself when the start time arrives. Click the button beforehand.
- With an end time set, the contest ends by itself at that time and stops collecting code.
- 「结束场次」 (End contest) stops collection at once. ⚠️ Code that has not been uploaded yet is not collected, so look for offline machines first.

## Spotting problems

- 「选手状态」 (Contestant status) can sort offline or lagging contestants first, or show only those offline.
- 「选手状态」 → 「座位图」 (Seat map) lays out the room from the seat numbers in the roster and marks seats that are offline, unpaired, reporting errors, short of disk space or missing submissions. It understands seats such as `A12`, `3排5座` and `机房1-A12`, and lists those it cannot read separately.
- Rather not watch the screen? Get a chat message when many machines drop out → see [Alerts](operate.md#alerts).

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/seats-dark.png"><img alt="Seat map: seats that are offline, short of disk or missing files" src="../images/seats-light.png" width="800"></picture>

## Extra time for one contestant

1. 「选手状态」 (Contestant status) → 「延时」 (Extra time) in that row. Enter the **total** number of extra minutes, not an increment, and save. Expected: the row shows 「延时 N 分钟」 (N minutes extra) and the countdown on the contestant page changes.
2. To undo it, set it to 0.

- Everyone else stops on time. The contest ends by itself only when the last contestant with extra time is done.
- You can still add time after the contest ended by itself; it goes back to 「进行中」 (Running). If you ended it early by hand, change the status back yourself first.
- Ending the contest by hand also stops collection for contestants who still have extra time.

## Replacing a machine

1. If the old machine is still bound: 「选手状态」 → 「更多」 (More) → 「解除全部绑定」 (Unbind all).
2. Boot the new machine and pair it with the same person by its code. For a spare machine that is already paired, use 「改派机器」 (Reassign machine).
3. The latest collected code is written to the new machine automatically. The 「机器」 (Machine) column in 「选手状态」 shows progress. If it does not start, click 「更多」 → 「恢复代码」 (Restore code).

- Files of the same name that were already written on the new machine are kept. Changes the old machine never uploaded cannot be recovered.
- Delivered files such as statements are sent again automatically, also when you replace a machine before the exam. Cancelled deliveries are not repeated, and scheduled ones still go out at their planned time.
- A delivered file with the same name as a contestant's own file, such as a code template, is not sent again, so that it cannot overwrite their work.
- 「恢复代码无响应」 (No response to restore): the agent on the new machine may be too old. Upgrade it first.

## Submitting code by hand

For a machine that lost its network or broke, when the code can only be copied off with a USB drive:

1. Copy the contestant's directory to the USB drive. On a computer that can open the admin interface, go to 「代码台账」 (Collected code) → 「补交代码」 (Submit code by hand).
2. Choose the contestant, then a file or a whole folder. Check 「放到」 (Place at) and 「题目」 (Problem), and correct 「放到」 where it is wrong.
3. Click 「补交」 (Submit). If auto-judging is off, start judging once from the 「评测」 (Judging) page.

- This also works after the contest has ended. Unarchive an archived contest first.
- When the machine comes back online, its old content does not overwrite what you submitted. Anything the contestant changed after that is collected as usual, and both versions stay in the history.

## Opening the contestant page or a program on a machine

1. 「远程操作」 (Remote actions): tick the machines, or use the buttons in a single row.
2. Click 「打开考生页」 (Open contestant page), or 「启动程序」 (Launch program), choose a program and click 「启动」 (Launch). Expected: at the next heartbeat the window appears on the contestant's desktop and 「最近一次操作」 (Last action) becomes 「已打开」 (Opened).

- If a selected machine is in a running contest you are asked first, because the window appears on the screen the contestant is using.
- The contestant must be logged in to the desktop. An action that has not happened within two minutes is dropped, so nothing pops up when a machine is switched on later.
- Only programs already in the machine's system application menu can be launched. You cannot enter a command, a file or a URL. Install other programs on the machine first.
- The program list comes from the debug information. If it is empty, or you just installed a program, click 「取调试信息」 (Fetch debug information) first.
- 「调试信息」 (Debug information) shows the end of the log, the configuration, disk, memory and whether anyone is logged in to the desktop.
- 「没有选手登录桌面」 (Nobody is logged in to the desktop) although the contestant is logged in: the machine was set up by an older installer. Run the install command again, then log out and back in.
- On Windows, 「已打开」 only means the request was handed to the system. Look at the screen to be sure.

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/machine-actions-dark.png"><img alt="Remote actions page" src="../images/machine-actions-light.png" width="800"></picture>

## Importing scores from another judge

For contests judged without a judge worker, in LemonLime, Arbiter, CCR-Plus or an online judge:

1. Copy the contestant directories under `source/<contest>/` into the judging software. When it is done, export the score table as CSV, Excel or HTML. For LemonLime, just save and use the `.cdf` file.
2. 「成绩」 (Scores) → 「导入成绩」 (Import scores) → 「选择成绩表」 (Choose score table). Expected: it shows how many contestants were matched.
3. Check 「对应题目」 (Problem) and 「满分」 (Full score) for each column. Columns named after a problem's identifier or title are already set; choose the others yourself. Leave total and time columns at 「不导入」 (Skip).
4. Click 「导入」 (Import). Expected: the scores appear in the matrix. Cells that could not be read are listed; click them in the matrix and enter the score by hand.

- Scores entered by hand are never overwritten. For all others, the latest import wins.
- Problems set to the built-in judge cannot be imported. Switch them to an external judge first: 「评测」 (Judging) → 「设置」 (Settings) of that problem.
- An empty cell or `-` means no score, not 0.

Where each system expects the code, and which files are supported → see section 9 of [`../reference/judge-result.md`](../reference/judge-result.md) (Chinese).

## Publishing and printing scores

1. 「成绩」 (Scores) → 「公布成绩」 (Publish scores). If there is no contestant page password yet, set one in the same dialog. Expected: the status changes to 「已公布」 (Published).
2. Contestants open the contestant page, sign in with player number and password, and see their own score for each problem and their total.
3. To take it back, click 「撤回」 (Withdraw) in the same place. It takes effect at once.

- You can publish only after the contest has ended and the last contestant with extra time is done.
- ⚠️ Everyone shares one contestant page password: a contestant who knows it and someone else's player number can see that person's scores too.
- If the dialog warns 「考生页关掉了登录或「我的成绩」，考生查不到成绩」 (sign-in or "My scores" is off, so contestants cannot see scores): in 「场次管理」 (Contests) → 「考生页设置」 (Contestant page settings), turn on 「准考证号登录」 (Player number sign-in) and 「我的成绩」 (My scores).
- If you rejudge or change a score after publishing, contestants see the new one. Reopening the contest withdraws the scores automatically.

To print score sheets: 「成绩」 → 「打印」 (Print). Choose one sheet for everyone or one per person, optionally by group. The print dialog can also save a PDF.

## Statistics for reviewing the exam

All are tabs of the 「成绩」 (Scores) page, and only the admin interface shows them.

| Tab | What it shows |
|---|---|
| 统计与排名 (Statistics and ranking) | Mean, median, score distribution, each problem and the ranking; by group if you like; CSV export |
| 跨场次汇总 (Across contests) | Totals, ranks and changes for one roster over several contests; CSV export |
| 代码相似度 (Code similarity) | Pairs of similar programs for the same problem, side by side. It reports numbers and draws no conclusion |

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/score-stats-dark.png"><img alt="Statistics and ranking: mean score and score distribution per problem" src="../images/score-stats-light.png" width="800"></picture>

## Cleaning contestant machines

Deletes contestant directories and delivered files from the machines, so that the next group cannot see them.

1. End the contest, and open 「考后清理」 (Post-exam cleanup) **before you switch the machines off**.
2. 「清理考试机」 (Clean machines) → type the contest name. Expected: online machines finish within about half a minute; offline ones do it the next time they start with a network connection.
3. A machine marked 「有文件没回收」 (Has uncollected files) has deleted nothing. If you need the files, copy them off, use 「补交代码」 (Submit code by hand), then click 「重试」 (Retry). If not, click 「丢弃并清理」 (Discard and clean).

⚠️ Deleted files cannot be recovered. Everything in the contestant's directory is deleted, not only source code.

- Files a contestant saved elsewhere, and the trash, are not touched.
- If the next contest starts before a machine has finished, its cleanup is cancelled and the files from the earlier contest stay.
- 「可能需要升级」 (May need an upgrade): the agent on that machine is too old. Upgrade it first.

## Archiving a contest

1. Set the contest to 「已结束」 (Ended): 「工作台」 (Dashboard) → 「结束场次」 (End contest), or change the status under 「设置」 (Settings).
2. 「场次管理」 (Contests) → 「更多」 (More) in that row → 「归档」 (Archive). Expected: the contest leaves the list and the menu in the top bar and appears on the 「已归档」 (Archived) tab. Machines no longer enter it, and score scanning and the built-in judge skip it.
3. To view or export it: 「已归档」 → 「选手」 (Contestants), 「代码 / 导出」 (Code / export) or 「成绩 / 导出」 (Scores / export). You can also tick 「显示已归档」 (Show archived) in the top bar menu and switch to it.
4. To bring it back: 「取消归档」 (Unarchive). It returns to 「已结束」.
