# 12. 系统自带沙箱评测

> **状态**：已实现（2026-11），与外部评测器对接**并存、按题选择**。操作步骤见 `docs/judge.md`，格式与接口见 `reference/judge-result.md` 第 6 节，取舍见 ADR-0016。
> 代码：`server/syncoj_server/judging/`（`testdata` / `sandbox` / `runner` / `worker`，只用标准库、兼容 3.8）、`services/builtin_judge.py`、`api/judge.py`、`api/admin_judge.py`。

## 12.1 目标与边界

- **要**：教师对一个场次（或一道题、一个选手）发起评测，按 NOI 惯例编译、运行、比对，成绩进成绩矩阵；能重测；能看每个测试点。
- **不要**：在线 OJ 那一套（题库、提交队列、实时排行榜）；通信题（manager + 多进程；交互题、函数交互、提交答案见 §12.13）；Windows 上的网络隔离（`winjob` 限资源 + 低完整性级别，不隔离网络）。
- **硬约束**：选手代码**不可信**；服务端进程持有数据库、发布私钥（`.key/`）、统一注册密钥，**不在服务端进程内、不以服务端账号**运行选手程序。

## 12.2 关键决定：产物写进现有的 `judge_result/`

- 决定：评测机像 LemonLime 一样写 `judge_result/<场次>/<选手>/<题目>/result.json`，由现有 `ResultScanner` 收进来。否决直接写 `judge_run` 表：需另建一套成绩入口。
- 结果：成绩矩阵、`ok/unparsed/manual/missing` 四态、“手工录入永不被自动扫描覆盖”、导出 CSV 原样生效；同一场可混用自带评测与外部评测器。
- `result.json` 用 `judge-result.md` 已支持的 JSON 形状，外加 `cases` 数组放测试点细节（扫描器只读 `score` / `max_score` / `status`，其余原样进 `raw_json`，「成绩」格子点开可看）。

## 12.3 进程与信任边界

```text
algogauge-server（服务端账号）      algogauge-judge worker（专用账号，可在另一台机器）
  评测任务表 judge_task  ──HTTP──>  领任务（带 worker 令牌，只能领任务、取代码与数据、交结果）
  source/、测试数据       <──HTTP──  编译 → 沙箱运行 → 比对 → 交回 result.json
  ResultScanner 收结果
```

- worker（`algogauge-judge --server … --token-file … --backend isolate|rlimit|winjob`）是**独立进程、独立账号**，经 HTTP 领任务（服务端持有全部状态），碰不到 `.key/`、数据库与 `source/` 目录，只拿到任务所需的代码与数据包。可与服务端同机；条件允许时放另一台（评测时 CPU 满载，避免与收代码的服务端争用）。
- worker 令牌在「评测」→「评测机」签发，只存哈希（`judge_worker`），只授权评测相关端点；吊销 = 删行（需输评测机名称确认）。状态上报、远程动作与一键安装见 §12.10。
- 任务表 `judge_task(contest, player, problem, status, attempt, worker, lease_until, source_path, source_sha256, outcome, error, …)`：状态 `queued → running → done / failed`；领任务带 15 分钟租约（worker 崩了租约过期自动回队列；评测中每次 poll 用 `running` 报手上的任务 id 续租，评得久的任务不会被改派；在它名下却没报的是派发响应丢了，约 1 分钟后退回队列；交结果时连不上或 5xx 退避重试约 5 分钟），最多尝试 3 次。任务即历史（§12.9）：重测只替换同一对**还在排队**的任务，跑完的留着。没交代码的选手直接 `done`、不写 `result.json`（矩阵照旧显示未交）。
- 数据包按 sha256 缓存在 worker 的 `--cache-dir`，同题几十个选手只下载一次；缓存总量超过 5 GB 时先删最久没用的。

## 12.4 沙箱：可插拔后端，按安全程度排

| 后端 | 实现 | 前提 | 定位 |
|---|---|---|---|
| `isolate` | 调用 IOI 的 isolate（命名空间 + 可选 cgroup） | 机器装了 isolate（setuid root）；同机多个 worker 用不同 `--box-id` | **推荐**，正式考试用 |
| `rlimit` | `fork` + `setrlimit`（CPU / 内存 / 输出 / 进程数）+ 另一账号运行 + 每点前清空工作目录 | 无；worker 以 root 跑时必须给 `--run-as`，否则拒绝 | **只给开发与自测**，无网络与文件系统隔离，界面标红“不隔离” |
| `winjob` | Windows Job Object（CPU / 内存 / 活动进程数 1 / UI 限制 / 关 Job 即杀）+ 选手程序与 checker 以受限令牌、低完整性级别运行 + 每次运行独立临时目录 | Windows，Python ≥ 3.8，MinGW-w64 `g++` 在系统 `PATH`；不支持 `--run-as` | Windows 上的评测机；以 LOCAL SERVICE 运行；不隔离网络（`isolated: false`） |

- isolate 用 `execve` 起程序、不查 `PATH`，沙箱里也没有 `/etc`：编译器名（`g++` / `gcc`）由 `sandbox.resolve_program` 解析成完整路径再交给它。沿符号链接走到第一个“从此全程都在 `/usr`、`/bin`、`/lib` 里”的路径（Ubuntu 的 `/usr/bin/g++` 经 `/etc/alternatives`，落到 `/usr/bin/g++-13`）；不直接取终点，否则 `g++ → ccache` 这类按名字分派的程序会跑错。选手代码、checker、interactor、grader 与链接共用这一处。找不到编译器记 SE，不记 CE。
- `--cgroups` 时每次清空工作目录都重建 box（`--cleanup` + `--init`）：cgroup 的 CPU 与内存峰值从 `--init` 起累计，不重建就会把编译和前面测试点的用量算到下一次运行头上。
- isolate 是**调用**不是链接（它是 GPL-2），不影响本仓库许可证。
- 否决自研 `unshare` + seccomp：安全边界，自研维护成本与出错代价过高；`rlimit` 覆盖无更好选择时的情形。
- 否决 `systemd-run` 后端：统计单次运行的 CPU 时间与峰值内存需绕路；有 root 的机器直接装 isolate。
- 工作目录里的文件一律先删同名条目再 `O_CREAT|O_EXCL|O_NOFOLLOW` 新建、属主与权限经 fd 设置，读输出 `O_NOFOLLOW|O_NONBLOCK` 且只读普通文件：选手程序换成符号链接 / FIFO 也带不走评测机（可能是 root）的权限。rlimit 以 `--run-as` 运行时，每次运行后杀掉该账号在本次运行开始之后起的全部进程（`setsid` 逃出进程组的也算）。
- 计时：**CPU 时间**判 TLE；墙钟只作硬上限（时限的 2 倍 + 1 秒），防 sleep 卡死。内存取峰值常驻集，isolate 开 `--cgroups` 时取 cgroup 峰值。`rlimit` 后端经一层 shim 取选手程序自己的 rusage（Linux 的 `ru_maxrss` 跨 exec 保留，直接从 worker fork 会把 worker 的内存算到选手头上）。
- **超限判定的顺序**：OLE > TLE > MLE > RE，取第一个符合的；isolate 开 `--cgroups` 时因内存不足被系统结束的先判 MLE。
  - OLE：收到 `SIGXFSZ`；或者有输出文件写到了上限，并且超时或没有正常跑完。后一条管忽略这个信号的程序，Python 默认就忽略。isolate 对超时后因信号结束的程序只报超时、不报信号，也靠它认出来。标准错误不算输出。rlimit 的中间层在 exec 前恢复 `SIGXFSZ` 的默认处理，否则选手程序会继承 Python 的“忽略”。
  - MLE：峰值超过限制。C++ 申请内存失败而中止的仍是 RE。
  - Windows 另有一条：崩溃且峰值达到限制的 90% 时记 MLE（见下面的 `winjob`）。Linux 没有，所以同一份代码在两个平台上显示的错误类型可能不同。
  - isolate 后端上，C / C++ 的标准错误走管道，由评测机读空，只留开头 4 KB。不写文件：文件受输出上限约束，调试输出多的程序会被误判 OLE。rlimit 后端直接丢弃。
- 一个 worker 默认一次评一个任务；`--slots N` 并发评 N 个（各占一个 box，§12.10），或起多个 worker（各用不同 `--box-id`；rlimit 下要各用不同的 `--run-as` 账号）。
- 平台守卫：Linux 只认 `isolate` / `rlimit`，Windows 只认 `winjob`（默认），其余组合启动即报错。
- `winjob`：自己调 `CreateProcessW`（`CREATE_SUSPENDED`）→ `AssignProcessToJobObject` → `ResumeThread`，程序进 Job 前不执行任何指令；否决 `subprocess.Popen` + 未公开的 `NtResumeProcess`（Popen 不给主线程句柄）。继承句柄用 `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` 限定为标准输入输出三个；限进程数时以 `DETACHED_PROCESS` 启动（否则 conhost.exe 占掉 Job 的活动进程名额），编译用不限进程数、限整个 Job CPU 与内存的 Job。CPU 取 Job 记账的用户 + 内核时间；内存取峰值提交量；墙钟超限 `TerminateJobObject`；运行中轮询工作目录增长判 OLE。崩溃（NTSTATUS / `abort()`）且峰值已达内存限制 90% 记 MLE（Job 挡住的分配不计入峰值）。编译加 `-static`（不依赖 MinGW 的 DLL）、`-Wl,--stack=<内存限制>`（对齐 Linux 栈不限）与 `-pipe`。
  - 降权：选手程序与 checker 用本进程令牌派生的受限令牌（`CreateRestrictedToken` 去掉全部特权）、完整性级别 Low，经 `CreateProcessAsUserW` 启动（同样挂起 → 进 Job → 恢复）；编译器用普通令牌，也在 Job 里。工作目录标 Low（`S:(ML;OICI;NW;;;LW)`），输入输出照常读写；目录以外写不了（no-write-up），评测机进程内存读不了（进程默认 no-read-up）。降权失败时退回评测机令牌并告警，不静默。
  - 令牌文件与数据包缓存（含评测中的选手代码）标 `NO_READ_UP`（Medium，`NRNWNX`），低完整性进程读不了；install.ps1 设，worker 启动时再确认（失败只告警）。
  - 工作目录的根必须是纯 ASCII（MinGW 的 as / ld 用 ANSI API，中文用户名的 `%TEMP%` 会编译失败）：否则依次换到 `ALGOGAUGE_JUDGE_BOXES`、`%ProgramData%\AlgoGauge\judge\boxes`、`%SystemDrive%\algogauge-judge-boxes`。
  - 不隔离网络；选手程序仍能读 LOCAL SERVICE 与低完整性可读的文件（系统文件等）。

## 12.5 评测语义（NOI 惯例）

- **语言**（Python 3 / Java / Kotlin 见 §12.19）：C++ `g++ -O2 -std=c++14 -lm`（`.cpp/.cc/.cxx`，编译参数可按题改）；C `gcc -O2 -std=c99 -lm`。编译也在沙箱里跑（防模板递归、`#include </dev/random>` 这类编译器炸弹），限 CPU 10 秒、墙钟 30 秒、输出 64 MB。
- **IO**：按题配置文件 IO（默认读 `<题目>.in` 写 `<题目>.out`，文件名可按题改）、标准 IO（默认）或 `auto`（两者都能评，§12.16）；文件 IO 下没有输出文件判 WA 并写明原因（多半忘了 `freopen`）。默认时限 1000 ms、内存 256 MB；栈默认不单独限制，可按题另设（`stack_limit_mb`，只限选手程序，ADR-0021）。
- **数据包**：每题一个 zip（与下发资产同一套上传与 blob 存储），**上传时校验结构**。测试点 `<名字>.in` + `<名字>.ans`（或 `.out`），可在任意子目录，名字唯一、按自然序；可选 `config.json` 写每点分值与子任务（子任务全 AC 才得分，捆绑）；未写分值时 100 分按点均分。LemonLime 的数据目录直接打 zip 即可；整场题目配置的导入导出见 §12.8。
- **比对**：默认逐行比较，按题的比较方式忽略行末空白与 / 或文末空行（默认两者都忽略，§12.16）；数据包含 `checker.cpp` 时用它做 special judge（testlib 风格 `checker <in> <out> <ans>`，按 stderr 前缀判定，支持部分分与 Lemon / exitcode 协议，§12.14），在评测侧工作目录里编译运行（§12.15）。
- **源码预检**：编译前对选手源码做文本检查（先按 C 翻译阶段规范化再匹配）；`#pragma`、内联汇编、系统调用、禁用头文件、题目以外的文件等直接拦截记 CE（不编译），疑似混淆只预警、写进结果的 `precheck_warnings`。规则与按题开关见 `docs/reference/judge-result.md` 第 7 节。
- 每次运行前清空工作目录，从评测机内存重新放入编译产物（选手 box 里只有选手程序；checker 在评测侧工作目录，只在自己运行时在场），程序不能跨点留东西，也改不了 checker。
- **结果状态**：AC / PA（部分正确）/ PE（格式错误）/ WA / TLE / MLE / RE（带信号）/ OLE / CE（编译信息截断保存）/ SE（评测系统自己的错，**不算选手的分**，界面提示重测）。整题取最严重者（SE > CE > RE > MLE > TLE > OLE > WA > PE > PA > AC）；词表与任务过程状态见 §12.16。

## 12.6 界面与触发

- 「评测」页「题目」卡片：每题「设置」——上传数据包、设时空限制与 IO 方式、选择「自带评测 / 外部评测器」。
- 「评测」页「任务」卡片：题目（全部 / 单题）× 选手（全部 / 单人）「评测 / 重测」，可勾「不复用已有结果」；自动评测开关与去抖秒数；失败行「重测本题」；进度沿用已有聚合进度接口形状。顶栏「快捷操作」→「评测全部题目」等价。「评测记录」卡片列出每次评测（含复用的）。
- 「评测」页「评测机」卡片：签发令牌（附一行安装命令）、状态与正在评的任务、暂停 / 停止 / 重启 / 改名 / 卸载 / 吊销、本机评测机启停（§12.10）。
- 「成绩」：格子点开看每个测试点明细，可重测、看版本；选手列「版本与分数」看这位选手全部题目的分数变化。
- 评测用**领任务时 `source/` 里按题目模式选定的那份代码**（记下路径与 sha256）。场次仍在进行（`is_active` 或未到结束时间）时排任务回 409 `contest_in_progress`（评的是考到一半的代码）；教师确认后带 `force` 再排。

## 12.7 落地顺序（已完成）

1. 数据包与题目评测配置（模型 + 迁移 + 管理接口），上传即校验数据包结构。
2. worker + `rlimit` 后端 + C++ 编译与比对 + 写 `result.json`；端到端用例：A+B、TLE、RE、CE、文件 IO 忘写 `freopen`。
3. `isolate` 后端（假 isolate 脚本覆盖命令行与 meta 解析；CI 的 isolate 那一路装真 isolate 评一遍）。
4. 任务表、租约、重测、进度与界面。
5. special judge、子任务。

取舍（为何不自研 seccomp 沙箱、为何经 `judge_result/` 而不直接写表）记在 ADR-0016。

## 12.8 题目配置导入导出

- **入口**：「评测」页「题目」卡片「导入题目配置」/「导出」；导入先预览（逐题改标识、选新建 / 覆盖 / 跳过）再应用。格式、映射、提示代码、上限 → [`../reference/problem-formats.md`](../reference/problem-formats.md)。
- **格式**：导入算衡原生、HOJ、LemonLime（`.cdf` JSON）、Hydro（含旧 `config.ini`、SYZOJ `data.yml`）、QDUOJ、FPS；导出算衡原生、HOJ、LemonLime、Hydro。
- **数据包不变**：外来题目规整成 §12.5 的数据包（`<名字>.in/.ans` + `config.json` + `checker.cpp`），走与上传数据包相同的校验与 blob 存储；评测机与计分不改。
- **模型只加两列**：`input_file`、`output_file`（文件 IO 文件名，NULL = `<题目>.in/.out`）。逐点限制、子任务依赖、非捆绑子任务、小数分、栈限制折算成现有语义并逐题给警告。
- **原生格式无损**：`syncoj-problems.json` + 原样的 `testdata.zip`，导出再导入各列与 `testdata_sha256` 不变。
- **题型**（§12.13）：LemonLime 提交答案 / 交互（= 函数交互）、Hydro `interactive` / `submit_answer` / `user_extra_files`、HOJ `interactive` 映射成对应题型，QDUOJ 的两参数 spj 走 exitcode 协议，严格比较映射成 `compare_mode: strict`；通信题仍报错。导出反向映射，目标格式没有的题型跳过并提示。原生格式有新列时写 `version: 2`。
- **checker**：随仓库带 testlib.h，checker 用了而包里没有时补上；实数比较与 HUSTOJ spj 由服务端生成不依赖 testlib 的 checker。
- **YAML** 用自带的受限子集解析器，不引入 PyYAML；XML 流式解析并拒绝 DOCTYPE / ENTITY。
- **只信服务端解析**：应用导入时重新解析暂存包，只采用客户端回传的标识与动作。

取舍记在 ADR-0017。

## 12.9 版本历史、自动评测与分数变化

- **版本**：`source_version(player, rel_path, sha256, size, received_at, problem)`，Agent 每传上来一份新内容（指纹变了）记一条；`source_file` 仍只记当前版本。版本内容列入 blob 引用清单，被替换的旧版本不回收；删选手、删场次、删台账行 / 清空台账（含已消失的）时历史随之删除并回收内容。`problem` 是收到时归的题；读的一侧按**当前**题目模式现算。迁移 020 用 `source_file` 里已存下的当前版本补一条初始版本。
- **任务按版本记**：`judge_task` 加 `source_version_id`、`trigger`（`auto` / `manual` / `rejudge`）、`requested_by`、`score` / `max_score` / `result_json`、`applied_at`、`judge_key`、`reused_from`、`rerun`、`not_before`；去掉“每 (选手, 题目) 一条”的唯一约束（迁移 020 重建表）。
  - `auto` / `manual` 评最新版：领任务时才选代码（规则同上一节）。结果写 `result.json`；乱序（旧版本的任务比新版本晚交回）时只进历史。
  - `rejudge` 评指定的历史版本：排任务时钉死版本，结果只进历史与分数变化，教师「采用此版本成绩」才写 `result.json`（手工录入的格子拒绝采用）。不受“场次还在进行”的限制。
- **复用**：`judge_key` = (数据包 sha, 评测配置, 代码 sha) 的指纹；已有同 key 的完成结果（`SE` 除外）时领任务就地抄结果、不占评测机，任务标 `reused_from`。教师勾「不复用已有结果」（`rerun`）时真跑。就地了结的任务（复用、没交、配置不对）**每个一个短事务**，单次 poll 最多做 10 秒，剩下的留给下一次：全场重评能连着复用上千个，放在一个事务里会一直占着写锁，心跳与上传等过 `busy_timeout` 就失败。
- **自动入队**：场次 `auto_judge = off | on_change | smart`（默认 `off`；`smart` 见 §12.12）、`auto_judge_delay`（默认 60 秒）。开启后上传某题新版本 → 对 (选手, 题目) 排 `auto` 任务，带 `not_before = 收到时刻 + 去抖`；同一对已有排队中的自动任务时只把它往后推（领任务时才选代码，评的总是最后一版）。只对自带评测且有数据包、语言后缀认得的题；场次进行中也排（这是它的意义）。
- **分数变化**：`GET …/judge/versions?player_id=&problem=` 每版带最近一次评测；界面画「版本 × 分数」阶梯线（内联 SVG），点的颜色是状态、状态变化处标状态字，矩阵采用的那一版加外环，未评的版本画在基线下方。
- **进度**：排队 / 在评全数；完成 / 失败只数每 (选手, 题目) 最新的那条。

## 12.10 评测机管理：状态、远程动作与一键接入

- **一个循环**：评测机每个轮询间隔 `POST /api/v1/judge/poll` 一次，自报 `version` / `backend` / `isolated` / `hostname` / `platform` / `slots` / `poll_seconds`，有空位时 `want = 1` 顺带领一个任务；评测中照样 poll（`want = 0`）。服务端记进 `judge_worker` 的新列（迁移 023），在线 = 最近联系不超过 3 × 轮询间隔（下限 15 秒）。正在评什么不靠自报，直接看任务表里租约在它名下的 `running` 任务。旧评测机只调 `/lease`：照常领任务、算心跳，自报列为空，收不到命令。
- **管理动作**：暂停（`enabled = false`：领不到新任务、照常心跳、手上的评完照常交）；停止 / 重启记进 `desired`，在下一次 poll 的响应 `command` 里带走并复位成 `run`（一次性，评测机日后被重新拉起不会再停一次）。评测机收到后不再领任务，评完手上的：停止 = 退出码 0（systemd 的 `Restart=on-failure` 不再拉起）；重启 = 以同样的参数重启自己（Linux 原地 exec，进程号不变；Windows 起新进程后退出）。只对在线、报过状态的评测机下命令（否则 409），免得命令在库里放到下次开机才生效。吊销 = 删行，它名下在评的任务**立刻**退回队列（令牌已失效，交不回结果，不必等 15 分钟租约）。
- **远程卸载**：`POST /admin/judge-workers/{id}/uninstall`（输名称确认）把 `desired` 记成 `uninstall`。与停止 / 重启不同，它**不复位**：一直下发到评测机告别、这一行被删为止，中途崩溃被拉起的新进程照样收到；也不能被停止 / 重启盖掉（409）。只对在线且报了 `features: ["uninstall"]` 的评测机下。评测机不再领任务，评完手上的、交完结果，`POST /judge/goodbye` → 服务端删行（令牌失效、名下任务回队列、记审计），然后按安装脚本写在 pyz 旁的 `install.json`（`--install-manifest`）清理自己：
  - systemd：服务可能以非 root 账号运行，删不了单元。评测机只在缓存目录写标记、以 0 退出；单元的 `ExecStopPost=+/opt/algogauge-judge/uninstall.sh --if-requested`（`+` = root，systemd ≥ 231）看到标记，用 `systemd-run --on-active=2` 起临时单元去停服务、删单元、目录与账号（本单元此刻正在停止，不能在 ExecStopPost 里停它自己）。uninstall.sh 由 install.sh 写出、root 所有 0755，也供手动运行。
  - Windows：计划任务以 LOCAL SERVICE 运行，删不了任务。评测机在它可写的 `cache\` 写标记后退出；install.ps1 另注册以 SYSTEM 运行的「AlgoGauge Judge Cleanup」，开机与每 2 分钟用 `cmd /c if exist` 看标记（平常不起 PowerShell），在才执行 `uninstall.ps1`（只有 SYSTEM / Administrators 可改，安装目录 = 脚本所在目录，不收参数）。标记只看在不在，内容不被执行；删目录用 `rmdir /s`（不跟随 LOCAL SERVICE 可能放的目录联接）。
  - 本机评测机：服务端告别时删 `<数据目录>/judge-local`；没在跑时管理端直接删。没有 `install.json`（手动运行）：删自己的令牌与缓存里自己写的文件，程序文件留给人删。
  - 告别失败（连不上）不清理、以 1 退出，等被拉起重来；告别得到 401（已吊销）照样清理，不陷入循环。评测机一直不回来时仍可直接吊销。
- **并发**：`--slots N` 起 N 个评测线程，各领各的任务；isolate 的 box 编号从 `--box-id` 起依次占用。只有 isolate 可以大于 1（每个 box 一个账号）；rlimit / winjob 共用一个运行账号，并发任务能互相读写工作目录，启动即拒绝。
  - **管理端改并发数**：`PATCH /admin/judge-workers/{id}` 带 `slots`（1–64），存进 `judge_worker.desired_slots`（迁移 024），随每次 poll 响应的 `slots` 下发。评测机发现与自己的 `--slots` 不同时不再领新任务，评完手上的、把命令行里的 `--slots` 换成新值重启（复用上面的重启路径；pyz 与 `-m` 两种启动方式都改 argv）。只有报了 `features: ["slots"]` 的评测机能改（旧评测机 409 `judge_worker_unsupported`）；后端不是 isolate 的只能是 1（409 `judge_worker_slots`），服务端也不给它下发大于 1 的值。本机评测机直接以设定的并发数启动。
- **「评测服务」开关**：全局一个（`runtime_setting` 里的 `judge_service`，没有这一行 = 开），`GET / PUT /admin/judge-service`。关 = 所有评测机都领不到新任务（`/poll` 与 `/lease` 都遵守，poll 响应 `service = false`），手上的照常评完交回，排队的任务留着；自动入队照常入队、只是不发出去，打开后按原顺序接着发。
- **一键接入**：服务端（只在管理端口）发 `GET /judge/worker.pyz`、`/judge/install.sh`、`/judge/install.ps1`。pyz 把 `syncoj_server/judging/`（只用标准库，测试用 AST 守着）连同只有版本号的包根打成 zipapp，按「版本号 + 源码指纹」缓存在 `<数据目录>/cache/judge-worker/`；另一台机器只要有 Python 3.8+ 与编译器，不必装服务端包。安装脚本嵌入请求的 Host 头（形状不安全就不嵌）与 pyz 的 sha256，令牌由教师在命令行给。签发令牌的响应直接带 Linux / Windows 两条一行命令。
  - Linux：`/opt/algogauge-judge/algogauge-judge.pyz`、`/etc/algogauge-judge/token`（0600）、systemd 单元 `algogauge-judge`。有 isolate 用 isolate、服务以专用账号 `syncoj-judge` 运行；没有 isolate 先询问（`--yes` 跳过），用 rlimit、服务以 root 运行、选手程序换成 `syncoj-judge-run` 跑。幂等，重跑 = 换令牌 / 升级；旧名字的目录也在这时搬，起不来退回（[ADR-0027](../decisions/ADR-0027-rename-directories.md)）。
  - Windows：`%ProgramData%\AlgoGauge\judge\`（不继承上级权限），令牌只给 SYSTEM、Administrators 读写与 LOCAL SERVICE 读（按 SID 授权）并标 `NO_READ_UP`，`cache\` / `boxes\` / 日志给 LOCAL SERVICE 修改；计划任务「AlgoGauge Judge」开机启动、以 LOCAL SERVICE 运行（不是 SYSTEM）、失败每分钟重启，`--backend winjob`。检查 Python ≥ 3.8 与 g++ 是否在**系统** PATH、LOCAL SERVICE 能否读到（Python 装在用户目录下时提示改为「为所有用户安装」）。脚本是 UTF-8 BOM（PowerShell 5.1 无 BOM 按 ANSI 读），所以一行命令先下载到文件再执行，而不是 `iwr | iex`。
- **本机评测机**：Linux 服务端可在界面一键启停一个子进程评测机（`python -m syncoj_server.judging.worker`，连 `127.0.0.1:<管理端口>`）。它是 `judge_worker` 里 `is_local = 1` 的那一行，每次启动换一枚令牌（写 `<数据目录>/judge-local/token`，0600）；有 isolate 用 isolate，否则 rlimit（服务端是 root 时选手程序以 `ALGOGAUGE_JUDGE_LOCAL_RUN_AS`，默认 `nobody` 运行）。日志 `<数据目录>/logs/judge-local.log`。服务端退出时一并停掉（SIGTERM，10 秒后 SIGKILL）；不随服务端启动自动拉起。非 Linux 服务端不提供。

## 12.11 风险标注与筛选

- **风险事件**：runner 每次运行选手程序后检查工作目录与沙箱的报告，记进结果的 `risk_events`（`{code, case, message}`，预检拦截还带 `line` / `rule` / `excerpt`）：`workdir_symlink`（符号链接、FIFO、设备、套接字、硬链接计数 > 1 的文件）、`tamper_checker`（出现 `chk` / `chk.exe` / `checker` 同名文件，或 `prog` 运行前后 sha256 不同）、`escaped_process`（rlimit 下运行结束后按账号 + 启动时刻清掉的、不在本次进程组里的进程；winjob 的 Job 拒绝建子进程不发通知、要另开完成端口才拿得到，不做；isolate 自己收拾）、`precheck_blocked`（源码预检的每个拦截项）。**只标注，不改变判分**（拦截照旧 CE）。
- **分级放服务端一处**（`judging/precheck.py` 的 `level_of`）：风险 = `risk_events` 全部 + 拦截类规则 code（题目配成 `warn` 时它们出现在预警里，级别不降）；疑似违规 = 预警类规则。明细接口给每条带 `level`，前端不维护 code 表。
- **计数入库**：`judge_task` / `judge_run` 加 `warning_count` / `risk_count`（迁移 024，老数据解析一次 `result_json` / `raw_json` 回填），交结果、扫描入库时算好；列表据此筛选（`flag = any | warning | risk`），不在每次请求里解析结果文档。
- **界面**：评测记录（成绩页、评测页）可筛「有疑似违规 / 有风险」，行上黄 / 红左边框与计数（风险优先）；成绩矩阵格子最新结果有风险加红细边框、有疑似违规加黄细边框，分数颜色不变；明细对话框风险条目在上（红框）、疑似违规在下（黄框），「源码」折叠区按行显示该次评测的代码（`GET …/judge/tasks/{id}/source`，≤ 1 MB），标注的行高亮，点条目滚到对应行。

## 12.12 智能自动评测

`auto_judge = smart`：判断某人某题「可能已经写完」才排评测，考试中评测机不必为每次保存跑一遍。代码：`services/smart_judge.py`（判定是纯函数 `decide`）、`tasks/smart_judge.py`。

- **触发信号**（满足任一即对该 (选手, 题目) 排一次；阈值按场次配，括号内为默认值）：

  | 信号 `reason` | 界面 | 条件 |
  |---|---|---|
  | `moved_on` | 换题 | 该题最新版本已稳定 ≥ `smart_stable_seconds`（180），且此后该选手别的题（含不评测的题）收到过新版本 |
  | `long_stable` | 空闲 | 该题最新版本已稳定 ≥ `smart_idle_seconds`（600） |
  | `near_end` | 将结束 | 距 `ends_at` ≤ `smart_near_end_seconds`（900；0 = 不用）：每对未评的最新版本各排一次，之后再改按冷却 |
  | `offline` | 掉线 | 选手有这一场的机器、且全都离线（内存注册表；服务端刚重启、注册表里没有的不算），最新版本未评 |
  | `contest_end` | 已结束 | 场次已结束（状态 `closed` 或到了 `ends_at`）：全员每题未评的最新版本各排一次。做完记 `contest.smart_end_done_at`，不再重复；场次重新开放时清空 |

- **未评**：该 (选手, 题目) 最新版本（按当前题目模式归题、语言后缀认得、题目自带评测且有数据包）没有任何任务评过它或为它排过（`judge_task.source_version_id` / `target_version_id`，任意状态，失败的也算，免得反复排），且没有还在排队的「评最新版」任务。
- **减压**：相同 `judge_key` 照旧复用结果；同一对两次换题 / 空闲至少隔 `smart_cooldown_seconds`（300）；全局排队任务数 > 在线且没暂停的评测机 `slots` 之和（至少 1）× `smart_queue_factor`（20）时只接受将结束 / 掉线 / 已结束，其余下一轮再判。
- **优先级**：`judge_task.priority`（迁移 025，老任务回填手动 / 重测 100、自动 10），领任务按它降序、同级按 id：手动 100 > 已结束 60 > 掉线 50 > 将结束 40 > 换题 30 > 空闲 20 > 收到新版本即评 10。智能任务 `trigger = smart`，信号记在 `reason`。
- **考后结果进矩阵**：后台成绩扫描平时跳过 `closed` 场次；评测机交回结果时把场次记进 `ctx.judge_dirty_contests`，下一轮扫描照扫它一次（已归档仍不扫）。
- **节奏**：后台每 `smart_tick_seconds`（服务端配置，默认 30 秒）评估一轮，每场一个短事务；归档场次不评；评测服务关着照常入队、只是不发。
- **界面**：「任务」卡片的自动评测三态（关闭 / 每次改动 / 智能），选智能时展开阈值（稳定 / 空闲 / 结束前 / 冷却 / 队列倍数）；评测记录的触发方式显示与筛选带上各信号。

## 12.13 题型

`problem.problem_type`（迁移 026，NULL = 传统题）是题型的唯一来源：`traditional`（传统）/ `grader`（函数交互）/ `answer_only`（提交答案）/ `interactive`（交互，testlib 双向管道）。通信题（manager + 多进程）不做。

- **以列为准**：题型决定 Agent 收哪些文件，所以不随数据包静默改。数据包 `config.json` 可写 `type`，与列不一致时上传 422 `testdata_type_mismatch`（`details`：`problem_type` / `declared`），界面给「改为 X 并上传」（同一请求带 `?problem_type=X`，校验通过才改列）。包里没写 `type` 时按文件名猜（有 `interactor.cpp` → 交互，有 `grader.cpp` → 函数交互），只作提示（`detected_type`）。改题型时已有数据包按新题型重新校验，不合格 422 `testdata_invalid_for_type`；交互题只能标准 IO（422 `io_mode_conflict`）；提交答案题不存时限、内存、编译参数。
- **能力协商**：评测机在 `/poll` 的 `features` 里报 `type:grader` / `type:answer_only` / `type:interactive`；领任务只派它报了的题型（题目已删的任务照样领出来就地了结），不能评的任务留在队列、不消耗次数。没报（旧评测机、`/lease`）= 只评传统题。只有 isolate 报 `type:interactive`：rlimit 的评测侧目录与选手同一账号，交互时选手能读到答案；winjob 没有双进程管道。进度里 `unservable` 按题型数「排队中、但没有在线评测机能评」的任务；评测机卡片显示它能评的题型。
- **函数交互（grader）**：数据包带 `grader.cpp`（或 `grader.c`、`{"cpp": …, "c": …}`）与附带文件 `grader_files`（默认 grader 同目录的头文件）。grader 在评测侧工作目录单独编成目标文件（`-c -O2 <题目语言标准> -DEVAL`，失败记 SE）；选手代码在选手 box 里只和**头文件**一起编（看不到 grader 源码，`#include "grader.cpp"` 编不过；失败记 CE）；最后链接 `grader.o user.o`（grader 在前；自己写了 `main` 等链接失败记 CE，原样给出链接器信息）。grader 不支持选手的语言 → CE。选手源码照常预检，grader 是出题人代码不预检；选手目录里与 grader 同名的文件不当选手代码。grader 与选手同进程，选手的全局构造可以抢先读输入 —— 出题时让 grader 先读完输入、关键数据放 `static`。
- **提交答案（answer_only）**：不编译、不运行选手的东西。每个测试点的答案文件名：`answer_files`（逐点）> `answer_pattern`（占位符 `{ident}` `{input_stem}` `{case}` `{index}`）> 默认（输入名全是数字时 `{ident}{input_stem}.out`，否则 `{input_stem}.out`）；文件名必须带扩展名。没配代码路径模式时默认 `{ident}/<答案名公共前缀>*<扩展名>`（每种扩展名一条；用公共前缀免得把 `a.out` 收进来；还没数据包时 `{ident}/{ident}*.out`）。场次里有提交答案题时，下发给 Agent 的 `extensions` 追加答案扩展名（协议字段不变，仍按题目模式过滤回收）。领任务时按文件名在归到这道题的文件里找（同名取路径最浅，深度相同如实报错）；一个都没有 = 没交（不写成绩），缺的点判 WA 并写明文件名。清单记 `judge_task.sources_json`，`source_sha256` 是规范化清单的 sha256（结果复用照旧），评测机按清单逐个取（只放行清单里的 sha）。有 checker 时用它判（`.ans` 可缺），否则默认比较器。不能重测单个文件的历史版本（SF）。
- **交互（interactive）**：数据包带 `interactor.cpp`（testlib `registerInteraction`），`.ans` 可缺（按空文件）。见 §12.15。

## 12.14 部分分与 checker 协议

- **判定只看 stderr 首行前缀**（`judging/verdict.py`，按 testlib 的输出约定独立实现）：`ok` → AC；`wrong answer` / `unexpected eof` → WA；`wrong output format` → PE；`FAIL` → SE；`points X` → 按 `checker_points` 换成比例；`partially correct (k)` → k/100（k > 100 记 SE）；`quitpi` 记 SE。没有可认前缀时退出码兜底：0 AC、1 WA、2 PE、其余 SE。调用只传三个参数（`chk in out ans`），不传 report 文件。
- **`checker_points`**：`ratio`（默认，X 是 0..1）/ `percent`（0..100）/ `auto`（≤ 1 当比例，否则百分数）。越界记 SE，不悄悄截断；导入器按来源格式设置口径。
- **`checker_protocol`**：`testlib`（默认）/ `lemon`（`spj in out ans <满分> score.txt msg.txt`，满分取 `cases[].full_score`，缺省用本点分值，再缺省 100；分数文件缺失、读不懂、为负或超过满分记 SE）/ `exitcode`（0 AC、1 WA、其余 SE，stderr 只当说明）。
- **计分**：每点得分 `floor(比例 × 分值)`；子任务得分 `floor(子任务分 × 子任务的比例)`，不是 AC / PA 的点比例是 0。子任务的比例默认取各点最小（捆绑），`scoring` 可改成最大（`max`）或平均（`sum`）；`depends` 里的子任务没有全部得满就记 0 分，各点照常评（[ADR-0021](../decisions/ADR-0021-native-format-v3.md)）。用到这两个键的题只派给报了 `subtask_rules` 能力的评测机，`unservable` 里也按这个名字计数。比例在 0 与 1 之间的点状态为 **PA**（Partial Accepted），结果里带 `ratio` 与 `max_score`。
- **testlib.h 评测时注入**：`"testlib": "builtin"`（默认）把随服务端带的 `judging/vendor/testlib.h` 放进编译目录（覆盖包里的那份，版本不同给 `testlib_overridden` 提醒）；`"bundled"` 用包里的。出题人程序统一 `g++ -O2 -std=gnu++17 -lm`。
- 未知 config 键只给提醒（`unknown_config_key`），不报错。已有 SPJ 题重测后分数可能变（以前 `quitp` / `_pc` 判 WA 或 SE）：有 checker 的题 `judge_key` 带判定口径版本，不复用旧结果。

## 12.15 评测侧工作目录与双进程交互

- **评测侧工作目录（trusted box）**：checker、interactor、grader 在它里面编译与运行，选手 box 里只有 `prog`。出题人程序的编译产物读进评测机内存，每次运行前清空、放入，运行完再清空。isolate：另一个 box（`--trusted-box-id`，默认 `--box-id + 500`，并发位依次 +1；启动时校验在 0..999 且与选手 box 号段不重叠，同机各 worker 的号段不能重叠）；rlimit：再建一个 0700 目录，**同一运行账号**（只给开发自测，交互题运行期间选手程序理论上能读到它）；winjob：另一个目录，标 Medium + 禁止读上 / 写上，出题人程序以评测机令牌运行，低完整性的选手程序打不开。
- **双向管道**（`judging/interact.py`）：选手 stdout → interactor stdin，interactor stdout → 选手 stdin；父进程两边都起来后关掉自己手上的四个管道端。interactor 以 `interactor in.txt tout.txt ans.txt` 运行，stderr 写进评测侧文件。rlimit 的中间层在 exec 前恢复 SIGPIPE 默认处理（Python 启动时忽略了它）。isolate 不加 `--stdin/--stdout`（直接继承管道）、选手程序的标准错误与 isolate 自己的输出一起进管道，由后台线程读空；Python / JVM 与 interactor 加 `--stderr` 写文件；墙钟 + 10 秒仍没结束由宿主侧杀掉记 SE。winjob 不支持（不报能力）。
- **限制**：选手 CPU = 时限、墙钟 = 2 × 时限 + 1 秒、单进程；interactor CPU = `interactor_time_factor`（默认 2，1..10）× 时限（至少 1 秒）、墙钟 = 选手墙钟 + 2 秒、内存 `interactor_memory_mb`（默认 max(2 × 内存限制, 256) MB）。选手结束后给 interactor 2 秒收尾，到时杀掉。时间、内存只报选手的，interactor 用时另记 `interactor_time_ms`。
- **判定表**（`interact.decide`，自上而下取第一条；U = 选手，I = interactor，V = I 的 testlib 判定；“I 先结束”要比 U 早 0.2 秒以上，选手被杀后 interactor 读到 EOF 不算先判；“U 先结束”不留余量，比沙箱自己记的结束时刻，它记在管道关闭之前，所以因为对方退出才退出的一定排在后面）：

  | # | 条件 | 结果 |
  |---|---|---|
  | 1 | 任一方沙箱出错 | SE |
  | 2 | U 先结束、退出码非 0 且没有信号 | RE |
  | 3 | U 正常结束或退出码非 0，I 超限 / 被 SIGPIPE 以外的信号杀 / 收尾超时 | SE |
  | 4 | I 先结束且 V 为 WA / PE / PA，U 是 TLE / MLE / OLE / RE / SIGPIPE | 按 V |
  | 5 | U TLE | TLE（CPU 没用满写「空闲超时，检查 fflush」） |
  | 6 | U MLE / OLE | 同 |
  | 7 | U 被 SIGPIPE 以外的信号杀 | RE |
  | 8 | U 收到 SIGPIPE | V = ok 判 RE「交互结束后仍在输出」；V 为 WA / PE / PA 按 V；否则 SE |
  | 9 | U 正常结束或退出码非 0，I 被 SIGPIPE 杀 | WA「程序提前结束」 |
  | 10 | V 是 FAIL 或读不出 | SE |
  | 11 | V 为 ok / PA 且数据包有 checker | 在评测侧再跑 `chk in tout ans`，比例取两者较小 |
  | 12 | 其余 | 按 V（U 退出码非 0 而 V = ok 判 RE） |

- 第 2 条是先发生的先判：选手程序出错退出后，interactor 读到 EOF 判错、给部分分或自己出错，都是后果，不再看它的结论。反过来，interactor 先出错、选手随后以非 0 退出的仍是 SE，不算到选手头上。
- isolate 下两个 box 同时开 `--cg`、box 继承管道 fd 由 CI 的 isolate 那一路用真 isolate 验证（`tests/test_sandbox_isolate.py`）。交互题评测时 CPU 负载翻倍，worker 并发建议不超过核数的一半。

## 12.16 评测状态

| 代号 | 名称 | 说明文案（界面原样使用） |
|---|---|---|
| PD | Pending | 您的解答正在排队等待评测中，请等待结果... |
| SF | Submitted Failed | 您的此次提交失败，请点击按钮重新提交... |
| CP | Compiling | 正在对您的源代码进行编译中，请等待结果... |
| JG | Judging | 正在使用测试数据运行您的程序中，请等待结果... |
| CE | Compile Error | 无法编译您的源代码，点击链接查看编译器的输出。 |
| PE | Presentation Error | 您提交的代码已经很接近正确答案，请检查代码格式输出是否有多余空格，换行等空白符。 |
| PA | Partial Accepted | 加油！您提交的代码通过了部分测试点，请考虑其他可能性。 |
| AC | Accepted | 恭喜! 您的解题方法是正确的。 |
| WA | Wrong Answer | 您的程序输出结果与判题程序的答案不符。 |
| RE | Runtime Error | 您的程序异常终止，可能的原因是：段错误，被零除或用非0的代码退出程序。 |
| TLE | Time Limit Exceeded | 您的程序运行时间已超出题目限制。 |
| MLE | Memory Limit Exceeded | 您的程序实际使用的内存已超出题目限制。 |
| OLE | Output Limit Exceeded | 您的程序输出超出限制。 |
| SE | System Error | 糟糕，判题机系统出了问题。请报告给管理员。 |
| CA | Cancelled | 您的此次提交被取消！ |

- 说明文案是用户给定的词表，界面原样使用（优先于 ADR-0004 的「不写解释句」）；集中在 `web/src/utils/judgeStatus.ts`，标签显示代号、悬停显示「名称：说明」。
- 测试点与整题：整题取最严重 `SE > CE > RE > MLE > TLE > OLE > WA > PE > PA > AC`。PE：默认比较器按比较方式不相等、但按空白切词后相同；testlib `wrong output format` / 无前缀退出码 2。Lemon / exitcode 协议没有 PE。
- 任务过程：`queued` → PD；`running` 按评测机上报的阶段（`POST /judge/tasks/{id}/phase`，`judge_task.phase`，旧评测机不报）→ CP / JG；失败分 SF（选代码、题目配置失败，`outcome = SF`，旁边给「重新评测」）与 SE（评测机连续出错，`outcome = SE`）；教师取消 → `cancelled`（`outcome = CA`，不写成绩，正在评的评测机交结果被丢掉）。被取消的任务不算「评过」，智能模式照样会为同一版本再排。
- **比较方式**（`problem.compare_mode`，NULL = `both`）：所有方式先把 `\r\n` 当 `\n`；`strict` 逐字节、`trailing_spaces` 忽略行末空格与制表、`trailing_newlines` 忽略文末空行、`both` 两者都忽略。只作用于默认比较器（有 checker、交互题时不适用）。
- **IO 方式 `auto`**：输入同时写成输入文件与 stdin，stdout 写到 `stdout.txt`；运行后优先取输出文件（存在且是普通文件），否则取 `stdout.txt`。交互题不允许 `file` / `auto`。
- 外部评测器结果的状态别名：`PC` / `Partially Correct` / `Partial Accepted` 规整为 PA，`Presentation Error` 规整为 PE；整题取最严重时 PA 比 PE、WA 轻。

## 12.17 代码版本对比

- 入口：「代码台账」行内的「对比」、版本历史（§12.9）每一版的「对比」。默认与上一版比，两边都可以换。
- `GET …/judge/versions/diff?base=&target=`：给两版全文与不同的行段，界面并排显示，未改动的长段折叠。只读。
- 两版必须是同一名选手的；比两个人的代码用代码相似度（§13.2）。
- 换行符统一后再比，只差 CRLF / LF 的显示「只有换行符不同」。
- 文字编码先按 UTF-8 读，不行再按 GB18030，都不是就回 422 `encoding_unknown`，界面提示下载后查看；不用替换字符代替，否则乱码看不出是谁的问题。评测明细的源码、代码相似度对照、「代码台账」的查看同一口径（`services/code_text.py`、前端 `fetchText`）。
- 单个文件超过 512 KB 或 10000 行不比（413）：在服务端用标准库 `difflib` 现算，要保证时间有界。

## 12.18 标程验题

考前用标程在评测机上跑一遍数据包，提前发现数据错误与时限过紧。代码：`services/std_verify.py`、`api/admin_std.py`。

- **标程**：每题一份（`problem.std_sha256 / std_name / std_size`，迁移 032），C / C++ / Python / Java / Kotlin 源文件，≤ 1 MB。只有管理端能看到：不下发、不出现在考生页，也不进题目导出包。提交答案题没有程序可跑，不支持。
- **就是一条没有选手的评测任务**：`judge_task.trigger = verify`、`player_id` 为 NULL（迁移 032 重建表改成可空）。与选手的任务同一个队列、评测机、沙箱与判分，用时才有参考价值；旧评测机不用升级。否决借一个假选手：会混进名单、成绩与统计。
- **与成绩隔离**：不写 `result.json`；不进成绩矩阵、统计、评测记录与进度；「取消评测」不动它；相似度比对只看选手的代码版本，本来就没有它。选手交了一模一样的代码也不抄验题的结果，反过来验题也总是真跑。
- **判定**（`StdVerifyOut.state`）：满分 = `passed`；满分但最慢的点超过时限的一半 = `tight`；其余 = `failed`；评测机出错 = `error`。验过之后标程、数据包或评测设置改了 = `stale`，按 `judge_key` 比对。
- **自动验**：上传标程、上传数据包、改评测设置、改标识、导入题目配置、从其他场次选题之后，结果对不上当前的题就自动排一次。比赛进行中与已归档的场次不自动排，评测机留给选手；进行中仍可手动验。
- 每题只留最近一次。重验时在评的旧任务只标取消、不删行：SQLite 会把删掉的最大 id 发给下一个任务，旧结果可能交到新任务头上。
- 界面：「评测」→「题目」卡片的「标程」列与「标程验题」按钮，点成绩看测试点明细；「开考前检查」列出没通过的题。

## 12.19 Python 3、Java、Kotlin

范围取 ICPC 类比赛通用的五种：C、C++、Java、Python 3、Kotlin。不加 Pascal。代码：`judging/languages.py`、`judging/precheck_script.py`。

- **收不收由题目的代码路径决定**：要有一条写明后缀的模式（如 `{ident}/{ident}.py`）命中。只写 `{ident}/**` 不算：那种题的目录里常有选手自己的 `.py` 对拍脚本，与 `.cpp` 同名时会变成“分不清评哪一份”。所以旧场次升级后行为不变。标程不受此限。
- **评测机自检后上报**：启动时把三种语言各编译、运行一遍 A+B，通过的才报 `lang:python` / `lang:java` / `lang:kotlin`，原因写进日志。只看命令在不在不够：沙箱里看不见 `/etc`，换了账号也可能读不了某个目录。在「环境管理」里装的会自动重启自检，自己装的要点「重新检测」（§12.22）。
- **派任务按题算**：题目收某种语言，或标程是这种语言，这道题的全部任务（含 C++ 代码）只派给报了它的评测机；没有则停在排队，显示「Java N 待评·无评测机」。按选手交的语言算更细，但领任务时才选代码，那时才发现评不了就得来回退。评以前收的版本这类按题筛不出来的，领到后放回队列，30 秒后再发，不消耗次数。
- **时限按语言放宽，内存限制同 C++**：默认都是 2 倍，可按题改（§12.21）。A+B 的启动开销：Python 约 15 ms，Java、Kotlin 约 90 ms CPU。
- **编译**：
  - Python 只查语法，语法错误记 CE；运行 `python3 -I -B -X utf8`，不看环境变量，也不从当前目录导入。
  - Java 按 public 类名存文件，类名、`package` 都不限；`-proc:none` 不跑注解处理器。class 由评测机自己打成 jar，省掉再起一次 JVM。
  - Kotlin 直接调编译器的主类，不经 `kotlinc` 脚本；运行时用编译器自带的标准库。
  - Windows 上 `java` 取自 `javac` 所在的那份 JDK，不看 PATH 里先找到哪个：装过 Oracle Java 8 的机器，PATH 里靠前的是它的转发程序，会另起进程（选手程序只许一个进程），版本也比 `javac` 旧。
  - 编译参数（`compile_flags`）只作用于 C / C++。Java、Kotlin 编译限 CPU 30 秒、墙钟 60 秒。
- **JVM 与限制**：JVM 预留的地址空间远大于实际用量，地址空间上限放宽，超没超内存照旧按峰值常驻集判。堆上限比内存限制小一截（最多 64 MB）留给 JVM 自己，否则堆涨到上限还没回收就被判超内存。`-Xss` 取栈限制，没设就取内存限制，最多 1 GB。
- **线程**：允许最多 64 个，JVM 要用，Python 选手也常开线程加大递归栈。内核把线程与进程一起计数，所以 isolate 下这三种语言能建子进程，仍关在 box 里；时间按 isolate 的口径算。
- **`/etc/java-*`**：Debian / Ubuntu 的 JDK 把 `jvm.cfg` 与安全配置放在这里，isolate 下运行 `java` / `javac` 时只读挂进去。
- **运行错误的说明**取标准错误里的异常那一行（C / C++ 仍是信号或退出码）；`MemoryError`、`OutOfMemoryError` 记 MLE。
- **结果复用**：这三种语言的 `judge_key` 带上语言，先存成 `a.py` 再改名 `a.cpp` 的同一份内容不会复用旧结果。
- 函数交互题的 grader 只有 C / C++，这三种语言交上来记 CE。

## 12.20 评测提速：重复用编译产物

先按环节计时再改。改之前，带 testlib checker 的题每份代码约 5.8 秒，其中 5.1 秒在重新编译同一个 checker；几 MB 的输出，比对比选手程序运行还久。代码：`judging/buildcache.py`。

- **放什么**：checker / interactor / grader 的编译产物，`bits/stdc++.h` 的预编译头，javac 与 Kotlin 编译器的类归档（JDK 13 起的动态 CDS）。按「命令 + 全部输入内容」的 sha256 认，换了 checker、头文件或编译参数就重做。
- **选手代码的产物不进缓存**。缓存在 `--cache-dir` 的 `builds/`，每次复制一份进工作目录，选手程序改得到的只有复制品。
- **只在一次启动之内有效**：启动时清空，编译器升级后不会接着用旧产物。总量上限 1 GB，先删最久没用的。并发位同时要同一份时只做一次；编译失败不记，照旧每次报错。
- **第一次更慢**：每种产物用到时才做。每次启动后第一份用万能头的 C++ 代码多等约 2.5 秒，第一份 Kotlin 多等约 5 秒，第一份 Java 多等约 1 秒。
- **预编译头只给开头就是 `#include <bits/stdc++.h>` 的源码用**：前面有 `#pragma GCC optimize` 或宏定义时，用了可能编出不一样的程序。没编过就不带它重编一次，CE 与编译信息以平常的编译为准。有测试比对两种编法的产物逐字节相同。
- **类归档只给编译器用**，不给选手程序用：A+B 只省约 30 ms，不值得让运行环境多一个变数。归档对不上时 JVM 照常启动，只是不加速。
- **另外三处**：输出与答案逐字节相同时直接判对，不再切行；数据包缓存没变过（inode、大小、修改时刻）就不重算 sha256；评完一份马上领下一份，不会偶尔白等一个轮询间隔。
- **计时口径没变**：选手用时仍是沙箱报的 CPU 时间，测试点仍逐个跑，同一份代码的测试点不并行，免得互相抢 CPU 拉长用时。

实测（4 核 Linux、rlimit 后端、每题 10 个测试点；单位是每份代码的秒数，不含第一份）：

| 题目 | 一次评一份 | 同时评四份 | 选手用时中位（四份，改前 → 改后） |
|---|---|---|---|
| C++，小数据 | 0.42 → 0.29 | 0.14 → 0.11 | 3 → 1 ms |
| C++，万能头，每点输入输出各约 5 MB | 3.34 → 1.56 | 1.63 → 0.55 | 71 → 65 ms |
| C++，testlib checker | 5.79 → 0.50 | 1.66 → 0.19 | 3 → 1 ms |
| Python | 0.50 → 0.41 | 0.17 → 0.14 | 16 → 15 ms |
| Java | 1.41 → 1.24 | 0.58 → 0.53 | 93 → 95 ms |
| Kotlin | 3.93 → 2.39 | 1.55 → 1.02 | 87 → 83 ms |

「同时评四份」一列是总时间除以份数。rlimit 后端每次运行还省了约 10 ms 的中间层启动，isolate 没有这一层。

isolate 与 winjob 在 CI 的机器上量过整份评测（万能头加 testlib checker，1–2 个测试点）：isolate 4.5 → 0.2 秒，winjob 7.4 → 1.4 秒；isolate 下 Java 0.47 → 0.35 秒，Kotlin 2.3 → 1.2 秒。

## 12.21 按题调语言设置

- **时限倍数**：C / C++ 固定 1 倍；Python、Java、Kotlin 默认 2 倍，按题可改，1–10。代码：`services/time_factors.py`。
  - 库里（`problem.time_factors`，迁移 034）只存与默认不同的；NULL = 全用默认。
  - 服务端派任务时就乘好，评测机收到的是实际时限，不必认识倍数，也不用为此升级。墙钟上限、标程验题的「时限偏紧」都按乘过的时限算。
  - `judge_key` 里是乘过的时限：改 Python 的倍数，只有 Python 代码的旧结果不再复用。
  - 原生题目包只在改过倍数时才写 `time_factors`；其他格式没有对应，不写。
- **C++ 标准与优化级别**：界面上单独选，存的仍是 `compile_flags` 里的 `-std=` 与 `-O`，所以导入导出、旧评测机与结果复用都不用改。默认仍是 `-std=c++14 -O2`。预编译头（§12.20）按参数区分，每组各做一份。
- **一道题同时收 C 与 C++ 时**，`-std=c++…` 只给 C++，`-std=c…` 只给 C；其余参数两边都用。

## 12.22 评测环境管理

管理端「评测」→「环境管理」一页看全部评测机的 g++、Python 3、JDK、Kotlin，并安装、更新、卸载。代码：`judging/toolchain.py`、`web/src/views/JudgeEnvironmentView.vue`。

- **只动自己装的**：装了什么记在 `env.json`，压缩包记 sha256，包管理器装的记这次新增的包名。系统里原有的只显示。卸载包时先空跑一遍，别的软件还依赖它就不卸，也不跑 `autoremove`。
- **来源**：
  - Linux 的 g++、JDK 用 `apt` / `dnf`，装得进沙箱看得见的 `/usr`，国内镜像也早由机器自己的软件源配好。
  - Kotlin 与 Windows 上的三样用官方压缩包：Temurin JDK 21、WinLibs 的 MinGW-w64、Kotlin 编译器。版本与 sha256 写死在代码里，随评测机程序更新，所以镜像不用可信；清华镜像、几个 GitHub 加速站、GitHub 依次试，低于 200 KB/s 就换。
  - 写死版本还保证各台评测机的编译器一样；代价是要发新版才能换。
- **评测机不提权**：isolate 下它是普通账号，Windows 上是 LOCAL SERVICE，装不了软件。
  - 它只在缓存目录写 `.setup-requested`，内容是操作与组件名；安装脚本配好的 `algogauge-judge-setup.path`（root）或计划任务「AlgoGauge Judge Setup」（SYSTEM，每分钟看一次）来执行 `algogauge-judge.pyz setup-env --requested`。
  - 执行方只认固定的三个操作和四个组件名，不跟随符号链接，其余内容忽略；下载地址、安装位置都不由标记决定。评测机被攻破时，最多能让它装卸这四样。
  - Windows 上 SYSTEM 只运行普通用户改不了的 Python。装在 `Program Files` 下的直接用；别处的不保证（盘符根下新建的目录，普通用户与 LOCAL SERVICE 默认都能改），由安装脚本把解释器与标准库复制到安装目录的 `python\`，那里只有 SYSTEM 与 Administrators 能改，再用 `._pth` 限定只从副本装载模块。复制在管理员运行安装命令时做，它本来就要运行原来那份 Python，信任范围没有变大。评测机本身仍用原来那份。
- **一次操作**：`POST /admin/judge-workers/{id}/environment` 把 `desired` 记成 `setup`。评测机评完手上的再写标记，期间照常 poll（`want = 0`）、转报 `setup.json` 里的进度，做完重启自己，重新自检。换了进程命令才复位，响应丢了会再送。失败原因存在缓存目录，重启后接着报。
- **比赛中不动**：有场次在进行，或草稿场次 2 小时内开考时拒绝（与自动更新同一个判断）。下了命令、评测机还没取走就开考的，在 poll 时收回。
- **没有 g++ 不领任务**：选手的 C++ 与 checker 都编译不了，领了只会连着记三次系统错误。
- **Windows 的 PATH**：评测机启动时把注册表里的系统 PATH、`env\` 下的 `bin` 接到自己进程的 PATH 后面，不改系统设置；教师自己装的优先。
- **本机评测机**由服务端拉起，服务端是 root 时直接起子进程安装，否则只能查看。
- **Windows 上的旧进程**：评测机自己重启时另起进程再退出，从此脱离计划任务，停任务停不掉。安装与卸载脚本按命令行里的程序路径找出来结束，否则重装后两个进程用同一个令牌，服务端会当成换了进程、把没送到的命令复位。
- **安装命令只管 Python**：评测机程序自己要用。Windows 上没有时询问后下载 python.org 的安装包，验过 Python 软件基金会的签名才运行。

## 12.23 略微超时自动重测

同一份程序每次运行的用时会有几个百分点的起伏，刚好卡在时限上的点，评一次是对是错有运气成分。

- **什么时候重测**：测试点判 TLE，程序自己正常跑完，用时超过时限不到一定幅度（`problem.retest_percent`，迁移 036，默认 10%，按题可改 1–50，0 = 关闭）。死循环、空等、超得多的不重测。
- **怎么算**：最多再跑 10 次（`runner.MAX_RETESTS`），有一次没超时就停下，结果、用时、内存都用那一次的（可能是 AC，也可能是 WA）；10 次都超时按第一次的算。时限本身不放宽。
- **结果**：重测过的测试点带 `retests`（重测了几次）与 `first_time_ms`（第一次的用时）。重测中的风险事件每种只记一条。
- **适用范围**：传统、函数交互、交互题，标程验题也一样；提交答案题没有时限。Python / Java / Kotlin 按乘过倍数的时限算（§12.21）。
- **沙箱**：要知道“超了多少”，就不能一到时限就杀。`Limits.cpu_grace` 让程序在时限之后再跑一个幅度的时间，判超时仍按时限。isolate 的 `--extra-time` 手册上说是超时后再给多久，实际（1.8 到 2.2）与总用时比，所以传时限加宽限。
- **代价**：每个略微超时的点最多多跑 10 次。一份代码的点全都略微超时，评测时间约为原来的 11 倍。
- **兼容**：旧评测机不认 `retest_percent`，照旧只评一次；任务照常派给它。幅度是默认值时不进 `judge_key`，升级不会让已有结果与验题结果作废；要让以前略微超时的代码按新规则评，重测时勾「不复用已有结果」。
- 原生题目包只在改过时写 `retest_percent`；其他格式没有对应，不写。

## 12.24 服务端换了地址时评测机怎么找回来

评测机的服务端地址写在启动参数里。服务端的 IP 是自动分配的，换了之后评测机要自己找回来，考试机的做法见 §7.3 与 §11。代码：`judging/relocate.py`、`judging/lan.py`、`api/judge.py` 的 `whoami`。

- **什么时候找**：poll 连着 2 次失败，之后每次失败都找一次。poll 最多等 15 秒，重试间隔最长 30 秒（服务端可能几小时后才开机）。正在评的任务不受影响，交结果的重试自动用新地址。
- **到哪找**：先看本机 `127.0.0.1` 的同一个端口，再从每块网卡广播一次 §7.3 的探测。应答只当线索，最多核实 8 个。启动参数里就是本机地址的不找。
- **怎么核实**：`GET /api/v1/judge/whoami`，不带令牌。服务端用这台评测机的**令牌哈希**（库里存的就是它）对「随机数 + 地址」算 HMAC，只有签发令牌的那台服务端算得出来。评测机改用应答里的地址，不是问的那个。字段见 [`../reference/protocol.md`](../reference/protocol.md) 第 9.2 节。
- **不会切过去的情况**：HMAC 不对（别的考场、冒充的服务端）；别的机器答出 `127.0.0.1`；原来是 https、新地址是 http。
- 新地址只在本进程内生效，不改启动参数；重启后再找一次。
- 否决让评测机验发布公钥的签名：要先把公钥发到每台评测机，已经装好的没有；共用一份 `.key/` 的隔壁考场也签得出。令牌两边本来就有，而且每台服务端不同。
- 服务端没有发布私钥时不应答探测（§7.3），这时只能找回本机的服务端。
