# Built-in judge

[中文](../judge.md) | **English**

Producing scores with AlgoGauge's own judge worker, `algogauge-judge`. For another system such as LemonLime, Arbiter or Hydro → see [Importing scores from another judge](exam-day.md#importing-scores-from-another-judge).

⚠️ Judging during the exam scores unfinished code.

| Looking for | Document (Chinese) |
|---|---|
| Data package format, `config.json`, result format, worker API and options | [`../reference/judge-result.md`](../reference/judge-result.md), section 6 |
| Source pre-check and risk levels | Same file, sections 7 and 8 |
| How problem package formats are mapped | [`../reference/problem-formats.md`](../reference/problem-formats.md) |
| Why it is designed this way | [`../design/10-builtin-judge.md`](../design/10-builtin-judge.md), [ADR-0016](../decisions/ADR-0016-builtin-judge.md) |

## Judging for the first time

1. 「场次管理」 (Contests) → 「题目」 (Problems) in that row → register the problems, unless they already exist.
2. 「评测」 (Judging) → 「题目」 card → 「设置」 (Settings) of a problem. Set the judging method to 「自带评测」 (Built-in judge); fill in the time limit (ms), memory (MB), stack (MB; empty = no separate limit) and input/output; upload the data package. Expected: the package is checked during the upload, and a wrong structure is reported at once.
3. 「评测」 → 「评测机」 (Judge workers) card → 「添加评测机」 (Add worker) → enter a name → 「签发令牌」 (Issue token). Expected: the dialog shows the token, only this once, and install commands for Linux and Windows, each with a 「复制」 (Copy) button.
4. Run the matching command on the judge machine:

   ```bash
   # Linux: uses isolate if present; otherwise asks whether to use rlimit (--yes skips the question)
   curl -fsSL http://10.0.0.5:8000/judge/install.sh | sudo bash -s -- <token>
   ```

   ```powershell
   # Windows: PowerShell started with "Run as administrator"; first install Python 3.8+ and MinGW-w64 g++ (on the system PATH)
   $p = Join-Path $env:TEMP algogauge-judge-install.ps1; iwr -UseBasicParsing http://10.0.0.5:8000/judge/install.ps1 -OutFile $p; & $p -Token '<token>'
   ```

   Expected: the script ends with 「评测机已启动」 (Worker started), and the 「评测机」 card shows the worker online with its backend, host and version. If `algogauge-judge` is already installed, you can use the 「手动运行」 (Run by hand) command from the dialog instead.

   If the server is your only Linux machine: 「本机评测机」 (Local worker) at the top of the card → 「启动」 (Start). Expected: a row 「本机评测机」 appears, online. After 「停止」 (Stop) it finishes its current tasks and exits. On a server that is not Linux the button is disabled and marked 「仅 Linux」 (Linux only).
5. 「评测」 → 「任务」 (Tasks) card → choose 「全部自带评测题目」 (All built-in problems) or one problem → 「评测 / 重测」 (Judge / rejudge), or 「快捷操作」 (Quick actions) → 「评测全部题目」 (Judge all problems) in the top bar. If the contest has not ended, 「仍要评测？」 (Judge anyway?) asks first. Expected: the progress bar counts queued, running, finished and failed tasks. Failed rows show the player number, problem, reason and 「重测本题」 (Rejudge).
6. 「成绩」 (Scores): the matrix fills with scores. Click a cell for the individual test cases.

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/scores-dark.png"><img alt="Score matrix: score and verdict for each contestant and problem" src="../images/scores-light.png" width="800"></picture>

## Choosing the C++ standard and optimization level

「评测」 (Judging) → 「题目」 (Problems) card → 「设置」 (Settings) of the problem → 「C++ 标准」 (C++ standard) / 「优化级别」 (Optimization level) → 「保存」 (Save). Expected: code judged from now on is compiled with the new settings; code already judged has to be rejudged.

- The defaults are C++14 and O2. The optimization level can be 「不开优化」 (No optimization), O2 or O3.
- The worker's g++ must support the standard: C++20 needs g++ 10 or later, C++23 needs g++ 11 or later. Otherwise all C++ code gets a compile error. After choosing, test with a reference solution first.
- Macros, warnings and so on go in 「其他参数」 (Other options).

## Accepting Python, Java and Kotlin

C and C++ need no setup on the worker. The other three need two things:

1. Install the environment on the workers: 「评测」 → 「环境管理」 (Environments); see [Managing judging environments](#managing-judging-environments). Expected: `Python · Java · Kotlin` is listed below 「后端」 (Backend) in the worker's row of the 「评测机」 card.
2. 「场次管理」 → 「题目」 in that row → 「编辑」 (Edit) for the problem → click the languages to accept below 「代码路径」 (Code path) → 「保存」 (Save). Expected: a line such as `{ident}/{ident}.py` is added. `{ident}/**` alone does not collect these three languages.

- By default the time limit is twice the problem's limit for these three languages, and unchanged for C and C++. The memory limit is the same for all. To change it, fill in 「时限倍数」 (Time limit multiplier), 1–10, in the 「设置」 of the problem. When unsure, test with a Python reference solution.
- If a contestant submits files of the same name in two languages for one problem, the system does not guess. It records a submission failure and names the files.
- A Java class may have any name, as long as it has `public static void main`.
- Function-style problems support only C and C++.
- Only the standard library is guaranteed. A worker checks itself when it starts and judges a language only if the check passes.

## Automatic retests of slight timeouts

On by default: when a test case exceeds the time limit by less than 10%, it is run again, up to 10 times. The first run within the limit becomes the result. Infinite loops and larger overruns are not retested.

To turn it off or change the margin: 「评测」 → 「题目」 card → 「设置」 of the problem → 「略超时重测」 (Retest slight timeouts) → 「保存」. Expected: code judged from now on follows the new setting.

- For retested cases, the 「重测」 (Retests) column of the details shows the number of retests and the time of the first run.
- Each slightly slow case runs up to 10 more times, so judging takes longer. Turn it off when time is short.
- Workers must be updated to the same version. Older workers still run each case once.
- To judge earlier code by the new rule, tick 「不复用已有结果」 (Do not reuse results) in 「评测 / 重测」.

## Managing judging environments

「评测」 → 「环境管理」 (Environments) lists g++, Python 3, JDK and Kotlin, with versions, for all workers on one page.

1. Tick the cells marked 「未装」 (Not installed) → 「安装选中」 (Install selected) → confirm. Expected: the status goes through 「等待开始」 (Waiting) and 「进行中」 (In progress), with the current item below it. The worker then restarts and checks itself, and the cell shows the version. Ticking Kotlin also ticks JDK.
2. To update or remove: 「更新」 (Update) / 「卸载」 (Remove) in the cell. Only items installed here have these buttons. Those marked 「系统」 (System) were already on the machine and are never changed.
3. If you installed something on the machine yourself, or the cell shows 「自检未通过」 (Self-check failed): fix it, then click 「重新检测」 (Check again) in the row. The reason is in the worker's log, in a line such as 「不评 Java：…」 (Not judging Java: …).

- Work starts after the worker finishes its current tasks. It takes no tasks until it is done.
- Environments cannot be changed while a contest is running or due to start within 2 hours.
- A worker without g++ takes no tasks at all.
- Python cannot be removed, because the worker itself runs on it.
- On Windows, Python may be installed outside `C:\Program Files`: the install command copies it into the worker's directory, and only environment installs use that copy. After changing Python, run the install command again.
- On Windows with several JDKs, the worker uses the one whose `javac` comes first on the system PATH.

| Status | What to do |
|---|---|
| 「失败」 (Failed) | Read the reason below it, fix it, then tick and install again |
| 「版本太旧」 (Too old) / 「只能查看」 (View only) | Run the install command again on that machine. The local worker can install only if the server runs as root |

Where each item comes from:

| | Linux | Windows |
|---|---|---|
| g++, JDK | The system's package sources (`apt` / `dnf`) | Official archives, unpacked in the worker's folder; the system PATH is not changed |
| Kotlin | Official archive | Official archive, as above |
| Python | The system's package sources | Installed together with the worker; see [adding a worker](../reference/judge-result.md#评测机) (Chinese) |

Official archives are downloaded from mirrors in China first, then directly from GitHub, and their content is verified. If none can be reached, download the file named in the log on another computer, copy it to a folder on the worker, then run:

```bash
sudo python3 /opt/algogauge-judge/algogauge-judge.pyz setup-env install kotlin --from <folder>
```

On Windows, run `python "$env:ProgramData\AlgoGauge\judge\algogauge-judge.pyz" setup-env install java --from <folder>` as administrator. Then click 「重新检测」.

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/judge-environment-dark.png"><img alt="Environment page: compilers and versions on each judge worker" src="../images/judge-environment-light.png" width="800"></picture>

## Testing the data with a reference solution

1. 「评测」 → 「题目」 card → 「设置」 of the problem → 「标程」 (Reference solution) → 「上传源文件」 (Upload source; `.cpp` / `.cc` / `.cxx` / `.c` / `.py` / `.java` / `.kt`, at most 1 MB). Expected: if the problem has a data package, the check starts by itself. It also runs again when you change the package, the limits and so on, except during a contest.
2. Look at the 「标程」 column. Click the score below it to see each test case.

   | Shown | What to do |
   |---|---|
   | 通过 (passed) | Nothing |
   | 时限偏紧 (tight limit) | The slowest case takes more than half the time limit: relax the limit, or check the complexity of the solution |
   | 未得满分 (not full marks) | Open it to see which case is wrong. Usually it is the answer file, the time limit or the input/output method |
   | 题目已改 (problem changed) | The problem changed after the check: click 「验题」 (Check) |
   | 排队中，无评测机 (queued, no worker) | No online worker can judge this type of problem: start one first |
3. To check everything again: 「标程验题」 (Check with reference solutions) at the top right of the card. 「开考前检查」 (Pre-exam check) lists the problems that fail.

These results never count as scores. Contestants cannot see the reference solution, and exported packages do not include it. Output-only problems are not supported.

## Auto-judging and versions

1. 「评测」 → 「任务」 card → set 「自动评测」 (Auto-judging) to 「每次改动」 (Every change), and adjust 「合并 N 秒内的连续改动」 (Merge changes within N seconds, default 60) if needed. Expected: after a contestant saves, the progress shows 「等待改动停止」 (Waiting for changes to stop) and then judging starts. Going back to code that was already judged reuses the result without using a worker.

   With few workers and many contestants, choose 「智能」 (Smart), which judges only when a problem is probably finished:

   | Trigger in 「评测记录」 (Judging records) | When it judges |
   |---|---|
   | 智能·换题 (switched problem) | About 3 minutes after the contestant finishes one problem and moves to another |
   | 智能·空闲 (idle) | After 10 minutes without changes |
   | 智能·将结束 (ending soon) | Within 15 minutes of the end, once for each latest version not judged yet |
   | 智能·掉线 (disconnected) | When a machine goes offline, its latest version |
   | 智能·已结束 (ended) | After the contest, the latest version of every problem for everyone; results already known are reused |

   When the queue is longer than the total worker concurrency × the queue factor, only the last three are judged.

   Suggested thresholds, in seconds (expand them below the mode):

   | Label | Default | Suggestion |
   |---|---|---|
   | 稳定 (stable) | 180 | 120 for short problems with frequent small edits; 300 to judge less |
   | 空闲 (idle) | 600 | More than 「稳定」; 900–1200 for problems that take long thought |
   | 结束前 (before the end) | 900 | 1200–1800 with slow workers and many contestants; 0 turns it off |
   | 冷却 (cooldown) | 300 | 600 when workers are short |
   | 队列倍数 (queue factor) | 20 | 5–10 with a single one-slot worker and more than 50 contestants |
2. To judge one person or one problem: choose the problem and the contestant in the 「任务」 card → 「评测 / 重测」. To really run it instead of reusing a result, tick 「不复用已有结果」 (Do not reuse results).
3. To see how a score changed: 「成绩」 → the 「版本与分数」 (Versions and scores) icon in the contestant column (small charts for all problems), or a cell's details → 「版本」 (Versions), or 「版本」 in a row of 「评测」 → 「评测记录」. Click a point or a table row to select a version. 「下载」 (Download) saves the code of that version, judged or not.
4. To rejudge an old version: 「重测」 (Rejudge) in its row. Expected: the result appears in the chart and in 「评测记录」 with the trigger “old version”. The score matrix does not change.
5. To use the score of a particular version: 「采用」 (Use) in its row → confirm. Expected: the cell in the matrix takes that version's score, and the version table marks it 「计入成绩」 (Counts). If the score in the cell was entered by hand, clear it in 「成绩」 first.

## Managing judge workers

Command-line options of `algogauge-judge` → see section 6 of [`../reference/judge-result.md`](../reference/judge-result.md) (Chinese). If the server's IP changes, workers find it again by themselves; no reinstall is needed → see “When the server's IP changes” in [`operate.md`](operate.md). Everything below is done in the worker's row of the 「评测机」 card:

1. The 「领任务」 (Take tasks) switch: off = paused. The worker takes no new tasks but still finishes and returns those it has.
2. Concurrency: change the number in the 「并发」 (Slots) column to N (1–64). Expected: it is submitted after 0.6 seconds and reaches the worker at its next poll (within 5 seconds by default). The worker finishes its tasks, restarts with `--slots N`, and 「当前」 (Current) disappears from the column. Only the isolate backend allows this; rlimit and winjob show 「仅 isolate」 (isolate only). Old workers show just the number: change `--slots` on that machine and restart, or upgrade first.
3. 「更多」 (More) → 「停止」 (Stop) / 「重启」 (Restart): reaches the worker at its next poll (within 5 seconds by default). It finishes its tasks, then exits, or restarts with the same options. Not available for offline or old workers: run `systemctl stop|restart algogauge-judge` on that machine (on Windows, the scheduled task 「AlgoGauge Judge」).
4. 「更多」 → 「改名」 (Rename).
5. 「更多」 → 「卸载」 (Uninstall) → type the name to confirm. Expected: the status shows 「卸载中」 (Uninstalling); after finishing its tasks the worker disappears from the table, and the audit log records 「评测机卸载」 (Worker uninstalled).

   | Machine | After | What is removed |
   |---|---|---|
   | Linux | A few seconds | The units `algogauge-judge` and `algogauge-judge-setup`; Kotlin installed from 「环境管理」; `/opt/algogauge-judge`, `/etc/algogauge-judge`, `/var/cache/algogauge-judge`; the accounts `syncoj-judge` and `syncoj-judge-run` |
   | Windows | Up to 2 minutes | The scheduled tasks 「AlgoGauge Judge」, 「AlgoGauge Judge Setup」 and 「AlgoGauge Judge Cleanup」; `%ProgramData%\AlgoGauge\judge`, including everything installed from 「环境管理」 |
   | Local worker, not running | At once | This row and `<data directory>/judge-local` |

   Not available for offline or old workers: uninstall by hand on that machine (Linux `sudo /opt/algogauge-judge/uninstall.sh`; Windows, as administrator, `%ProgramData%\AlgoGauge\judge\uninstall.ps1`), then come back and click 「吊销」 (Revoke).
6. 「更多」 → 「吊销」 (Revoke) → type the name to confirm. Expected: the token stops working at once and the worker's current tasks go back to the queue. The program stays on that machine; it can no longer connect, and its log keeps reporting 401.

### Moving from the old directories

Workers installed before 0.17.0 use directories named `syncoj-judge` (`%ProgramData%\SyncOJ\judge` on Windows) and keep working without a move. Run the install command again outside a contest to move them: the compilers and the cache go along, and if the new one does not start, the worker goes back to the old directories. Nothing moves while a contest is running or when disk space is short.

### Pausing all judging

For example, to free the CPU for something else during an exam: the 「评测服务」 (Judging service) switch at the top of the 「评测机」 card → off → confirm. Expected: no worker takes new tasks, and those in progress are finished and returned. 「排队 N」 (N queued) stays as it is, and auto-judging keeps adding to the queue. Switch it on again to continue in the same order.

## Finding risky submissions

1. 「成绩」 → 「评测记录」 card, or 「评测」 → 「评测记录」 card → choose 「有风险」 (Risky) or 「有疑似违规」 (Suspicious) in the first filter. Expected: only rows with a red or yellow left border and a tag 「风险 N」 (N risks) or 「疑似 N」 (N suspicious) remain. The matching cells of the score matrix have a thin red or yellow border; the colour of the score does not change.
2. 「明细」 (Details) in the row. Expected: red boxes are risks (escaping the process group, tampering with the checker, symbolic links in the working directory, blocked by the pre-check); yellow boxes are suspicious. Risks come first.
3. Expand 「源码」 (Source), or click an entry with a line number. Expected: the code is shown line by line with the marked lines in yellow or red, and clicking an entry scrolls to its line. Code over 1 MB is not shown.
4. These are only marks; scores do not change. To act on one, enter a score by hand (「手工录分」) or use another version. Levels and conditions → see section 8 of [`../reference/judge-result.md`](../reference/judge-result.md) (Chinese).

## Problem types and data packages

「设置」 (Settings) → 「题型」 (Problem type): traditional (传统), function-style (函数交互), output-only (提交答案) or interactive (交互). Then upload the matching package. If `type` in the package's `config.json` differs from the type you chose, 「题型不一致」 (Type mismatch) offers 「改为 X 并上传」 (Change to X and upload).

| Type | Smallest data package | What contestants submit |
|---|---|---|
| Traditional with a partial-score checker | `1.in 1.ans checker.cpp` (testlib: `quitp(0.5, …)` or `quitf(_pc(50), …)` gives half the points; you need not include testlib.h) | `<problem>/<problem>.cpp` |
| Traditional with an old Lemon checker | `1.in 1.ans spj.cpp config.json`, where `config.json` contains `{"checker_protocol": "lemon"}` (the checker writes 0 up to the full score to the file named by its 5th argument) | As above |
| Function-style | `1.in 1.ans grader.cpp sum.h` (the grader has `main`, includes `sum.h` and calls the contestant's function) | `<problem>/<problem>.cpp`: only the function, with `#include "sum.h"` and no `main` |
| Output-only | `1.in 1.ans 2.in 2.ans` (contestants receive the inputs; answer files are named `<problem>1.out`, `<problem>2.out` by default; change this with `answer_pattern` / `answer_files` in `config.json`) | `<problem>/<problem>1.out` and so on |
| Interactive | `1.in interactor.cpp` (testlib `registerInteraction`; `.ans` is optional; add `checker.cpp` for a second verdict, which reads the `tout` written by the interactor) | `<problem>/<problem>.cpp`, using standard input and output, with `fflush` after every output |

- Output-only problems: the agent also collects files with the answer extensions, but only inside the problem directory and with a matching name prefix, so a compiled `a.out` is not collected. A case whose file is missing gets WA, and the file name is reported.
- Interactive problems use standard input and output only, and only isolate workers can judge them. With rlimit, the contestant's program runs under the same account as the judge and could read the answers; winjob does not take them either. The types a worker can judge are listed below its backend in the 「评测机」 card. If no worker can, the 「任务」 card shows 「交互 N 待评·无评测机」 (N interactive waiting, no worker).
- An isolate worker uses a second range of box numbers for checkers and interactors (`--trusted-box-id`, +500 by default).

## Judging status

Tags show a code; hover for the name and an explanation.

| Code | Meaning | What you can do |
|---|---|---|
| PD / CP / JG | Queued / compiling / running | 「取消」 (Cancel) in the row of 「评测记录」; for the whole contest, 「取消评测」 (Cancel judging) in the 「任务」 card |
| CE | Compile error | Click the tag for the compiler output |
| SF | Submission failure: choosing the code or the problem settings went wrong | 「重新评测」 (Judge again) at the end of the row |
| SE | System error: the worker failed repeatedly | Read the reason, fix it, then 「重测本题」 (Rejudge) |
| CA | Cancelled | Rejudge if you need the result |

## Importing and exporting problems

Import accepts LemonLime contest directories, exports from HOJ, Hydro and QDUOJ, FPS XML, and AlgoGauge's own packages:

1. 「评测」 → 「题目」 card → 「导入题目配置」 (Import problems) → drop in a `.zip` or `.xml`. Leave the format at 「自动识别」 (Detect) or choose one. For LemonLime, zip the whole contest directory (`.cdf` and `data/`).
2. Go through the preview. You can change identifiers in the 「题目」 column and choose create, overwrite or skip under 「动作」 (Action); a problem with errors can only be skipped. Click 「提示」 (Notes) for every error and warning.
3. 「设为自带评测」 (Use the built-in judge) is on by default and also switches problems you overwrite → 「导入 N 道」 (Import N). Expected: a message 「新建 a · 覆盖 b」 (a created, b overwritten), and the problem list refreshes. Rows with a conflicting identifier turn red. Overwriting during a contest first asks 「仍要覆盖？」 (Overwrite anyway?) and lists the problems that would be replaced.

Export: 「评测」 → 「题目」 card → 「导出」 (Export) → choose a format (AlgoGauge, HOJ, LemonLime or Hydro) → tick the problems and read the warnings below each → 「下载 N 道」 (Download N). For a single problem: 「设置」 → 「导出」 next to the data package. 「下载」 (Download) gives you the package as it was uploaded.

⚠️ An import preview expires after 2 hours; upload again after that. Mappings, warnings and limits → see [`../reference/problem-formats.md`](../reference/problem-formats.md) (Chinese).

## Publishing problems from OI Workbench

1. 「评测」 → 「题目」 card → 「用 OI 工作台出题」 (Set problems with OI Workbench) → choose how long the token is valid (7 days by default) → 「签发令牌」 (Issue token).
2. Copy the start command, the server address and the token, and use them on **your own computer**. The token is not shown again after you close the dialog.
3. No longer needed, or leaked: 「题目」 card → 「访问令牌」 (Access tokens) → 「吊销」 (Revoke) in that row. It stops working at once.

⚠️ The workbench runs local code without a sandbox. Do not install it on the exam server.

- A token issued here can only list contests and import problems. For several contests or another program, see [Access tokens for other programs](operate.md#access-tokens-for-other-programs).
- You can edit the start command in the dialog; leave it empty to restore the default.
