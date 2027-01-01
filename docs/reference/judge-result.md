# 评测器对接：成绩怎么进算衡

三条路，同一场内可按题混用：

| 方式 | 触发 | 结果来源 |
|---|---|---|
| 外部评测器（默认） | 教师在 LemonLime / Arbiter 界面里评测 | 评测器写入 `judge_result/` 的文件（第 1–5 节） |
| 导入成绩表 | 教师在别的评测系统里评完，导出成绩表，在「成绩」→「导入成绩」上传 | CSV / Excel / HTML / LemonLime `.cdf`（第 9 节） |
| 自带评测 | 题目设为“自带评测”并上传数据包 | 算衡评测机写入同一目录的 `result.json`，走同一套扫描（第 6 节） |

→ 不接管外部评测器的触发：见 `docs/design/00-decisions.md`；自带评测设计：见 `docs/design/10-builtin-judge.md`、[ADR-0016](../decisions/ADR-0016-builtin-judge.md)。

## 1. 唯一要配的东西：输出目录

```text
<数据目录>/judge_result/<场次 slug>/<选手编号>/<题目标识>/
```

例：场次 `mock-1`、选手 `S001`、题目 `p1`：

```text
judge_result/mock-1/S001/p1/
├── result.json
└── ...其他文件
```

- `<场次 slug>`：创建场次时的短标识。
- `<选手编号>`：与导入的 `player_no` 完全一致。
- `<题目标识>`：自定（`p1` / `t1` / `A`），即成绩矩阵列名；未在题目清单登记的显示为 `declared=false`。
- 题目目录下文件格式不限（第 2 节）。

扫描：

- 服务端每 10 秒扫描一次（`judge_scan_interval`）。
- 每个（选手, 题目）目录最多看 40 个文件；按后缀 `.json .xml .txt .result .log .csv .ini .out .res`、其余后缀的顺序，同序按修改时间新到旧尝试。
- 跳过：空文件、超过 4 MiB 的文件、含 NUL 字节的二进制文件。
- 编码依次尝试 UTF-8、GB18030、UTF-16、Latin-1；去掉 BOM。

手工触发：

```bash
curl -X POST -H "Authorization: Bearer <管理员令牌>" \
  http://127.0.0.1:8000/api/v1/admin/contests/1/judge/rescan
```

响应字段：`parsed`、`unparsed`、`unchanged`、`skipped`、`manual`（因手工录入保留的条数）、`errors`。

## 2. 支持的成绩格式

依次尝试 JSON → XML → key=value 文本，第一个解析成功的生效（`PARSERS` 顺序）。

### JSON

```json
{"score": 100, "max_score": 100, "status": "AC"}
```

键名规范化：去掉空白、`_`、`-`，转小写后比较。

| 含义 | 认得的键 |
|---|---|
| 得分 | `score` `totalscore` `total` `points` `got` `sum` `scoresum` `scoretotal` `得分` `分数` `总分` `成绩` |
| 满分 | `maxscore` `fullscore` `full` `max` `totalmax` `maxpoints` `满分` `总分上限` |
| 状态 | `status` `result` `verdict` `state` `outcome` `结果` `状态` `评测结果` |
| 测试点容器 | `cases` `case` `tasks` `task` `results` `result` `testcases` `testcase` `tests` `subtasks` `subtask` `details` `case_results` `caseresults` `测试点` `子任务` |

示例（均可识别）：

```json
{"total_score": 88}    {"totalScore": 88}    {"总分": 88}    {"得分": 88}
```

分值：

| 写法 | 读作 |
|---|---|
| `100`、`"100"`、`100.0` | 100 |
| `"100/100"` | 100 |
| `"100分`、`100 分"` | 100 |
| 布尔值、非整数小数 | 不认 |

逐测试点结果求和：

```json
{"cases": [
  {"score": 10, "max_score": 10, "status": "AC"},
  {"score": 0,  "max_score": 10, "status": "WA"}
]}
```

→ 10 分，状态 `WA`。顶层为数组时同样求和。

整题状态取最严重的测试点状态：

| 严重度 | 状态（规范化后） |
|---|---|
| 0 | `ac` `ok` `passed` `pass` `correct` `accepted` `skipped` `judging` `pending` 空 |
| 1 | `pe` `presentationerror` `format` |
| 2 | `wa` `wrong` `wronganswer` `fail` `failed` |
| 3 | `tle` `timeout` `timelimitexceeded` `mle` `memorylimitexceeded` `ole` `outputlimitexceeded` |
| 4 | `re` `runtimeerror` `crash` `abort` |
| 5 | `ce` `compileerror` `compilefailed` |
| 6 | `se` `systemerror` `internalerror` |
| 7 | 其他未知状态 |

### XML

```xml
<result score="100" max_score="100" status="AC"/>
```

```xml
<tests>
  <test score="10" status="AC"/>
  <test score="0"  status="WA"/>
</tests>
```

### key = value 文本

```text
题目: p1
得分: 88
满分: 100
状态: WA
```

分隔符 `=` 与 `:` 均可。

## 3. 三条保守规则

### 规则一：看不懂就说看不懂，绝不猜

- 没有解析器认得的文件 → `parse_status="unparsed"`，界面标出，等待手工录入。

### 规则二：一个测试点读不出来，整题就不给分

```json
[{"score": 10}, {"verdict": "WA"}, {"score": 30}]
```

- 任一测试点读不出分数 → 整份拒绝解析（不返回 40）。

### 规则三：不会盲目全树搜数字

```json
{"meta": {"time_limit": 1000}, "config": {"score": 999}}
```

- 只沿已知结果容器键取分 → 上例拒绝解析。

## 4. 解析不出来怎么办

**A. 手工录入**

```bash
curl -X PUT -H "Authorization: Bearer <管理员令牌>" \
     -H "Content-Type: application/json" \
     -d '{"player_id": 1, "problem": "p1", "score": 88, "max_score": 100, "status": "WA"}' \
     http://127.0.0.1:8000/api/v1/admin/contests/1/judge/score
```

| 字段 | 类型 | 必填 | 限制 |
|---|---|---|---|
| `player_id` | int | 是 | |
| `problem` | string | 是 | 1–64 |
| `score` | int | 否 | ≥0 |
| `max_score` | int | 否 | ≥0 |
| `status` | string | 否 | ≤32 |

- 手工录入 → `parse_status="manual"`；自动扫描与“重新扫描”都不覆盖。
- 清除手工录入（恢复自动扫描），`confirm` = 该选手考号：

```bash
curl -X DELETE -H "Authorization: Bearer <管理员令牌>" \
  "http://127.0.0.1:8000/api/v1/admin/contests/1/judge/score?player_id=1&problem=p1&confirm=S001"
```

**B. 加一个解析器**

在 `server/syncoj_server/services/judge.py` 里加函数并注册到 `PARSERS`：

```python
def parse_lemonlime(text: str) -> Optional[ParsedScore]:
    # 按 LemonLime 的真实格式解析
    ...
    return ParsedScore(score=..., max_score=..., status=..., detail="LemonLime")

PARSERS = (
    ("lemonlime", parse_lemonlime),   # 放在最前，优先于通用解析器
    ("json", parse_json_text),
    ("xml", parse_xml_text),
    ("keyvalue", parse_keyvalue_text),
)
```

- 评测系统能导出整场成绩表时，用第 9 节的导入，不用写解析器。
- 私有二进制格式只能手工录入。

## 5. 成绩矩阵怎么看

```bash
curl -H "Authorization: Bearer <管理员令牌>" \
  http://127.0.0.1:8000/api/v1/admin/contests/1/scores
```

```json
{
  "contest_id": 1,
  "columns": [
    {"ident": "p1", "title": null, "declared": false},
    {"ident": "p2", "title": null, "declared": false}
  ],
  "rows": [
    {"player_id": 1, "player_no": "S001", "player_name": "张三", "total": 100,
     "cells": [
       {"problem": "p1", "score": 100, "max_score": 100, "status": "AC",
        "parse_status": "ok", "submitted": false, "detail": "json：JSON 直接字段",
        "updated_at": "2026-10-07T09:58:45Z"},
       {"problem": "p2", "score": null, "max_score": null, "status": null,
        "parse_status": "unparsed", "submitted": false,
        "detail": "没有解析器认得这个格式", "updated_at": "2026-10-07T09:58:45Z"}
     ]}
  ],
  "unparsed": 1,
  "complete": false
}
```

| 字段 | 含义 |
|---|---|
| `columns[].declared` | `false` = 只在评测结果里出现、未在题目清单登记 |
| `cells[].parse_status` | `ok` / `unparsed` / `manual` / `missing`（从未收到结果） |
| `cells[].submitted` | 该题是否收到过代码；`missing` 时区分“已交未评测”与“未交” |
| `unparsed` | 尚未解析出成绩的单元格数 |
| `complete` | `unparsed == 0` |

巡场进度（只数题目清单里登记的题）：`GET /api/v1/admin/contests/{id}/scores/progress`，每行 `submitted` / `pending` / `missing` / `total`。

## 6. 自带评测（§12）

操作步骤 → 见 [`../judge.md`](../judge.md)；本节是字段、格式与接口。

### 题目怎么配

`PUT /api/v1/admin/problems/{id}/judge`：

| 字段 | 取值 | 默认 |
|---|---|---|
| `judge_mode` | `external` / `builtin` | `external` |
| `time_limit_ms` | 100–60000 | 1000 |
| `memory_limit_mb` | 16–4096 | 256 |
| `stack_limit_mb` | 4–4096；只限选手程序，超出记 RE。只派给报了 `stack_limit` 能力的评测机 | 空 = 不单独限制，只受内存限制 |
| `problem_type` | `traditional` / `grader`（函数交互）/ `answer_only`（提交答案）/ `interactive`（交互）；不传 = 不改。已有数据包按新题型重新校验，不合格 `422 testdata_invalid_for_type`；交互题配 `file` / `auto` `422 io_mode_conflict`；提交答案题不存时限、内存与编译参数（§12.13） | `traditional` |
| `io_mode` | `stdio` / `file`（读输入文件、写输出文件）/ `auto`（输入同时是 stdin 与输入文件，输出优先取输出文件、否则取标准输出） | `stdio` |
| `compare_mode` | 默认比较器的空白处理：`strict` / `trailing_spaces` / `trailing_newlines` / `both`；不传 = 不改；有 checker、交互题时不适用（§12.16） | `both` |
| `input_file` / `output_file` | 文件 IO 的文件名，≤64 字符：字母或数字开头，只含字母、数字、`.` `_` `-`；不能用评测机自己的文件名（`prog`、`main.cpp`、`main.py`、`chk`、`in.txt` 等）；两者生效名不能相同；空 = `<题目>.in` / `<题目>.out`。`PUT` 整体覆盖，不传即回到默认名 | 空 |
| `time_factors` | `{python, java, kotlin}`，各 1–10：这种语言的时限是 `time_limit_ms` 的几倍；C / C++ 固定 1 倍；不传 = 不改（§12.21） | 各 2 |
| `retest_percent` | 0–50：测试点用时超过时限不到百分之几时自动重测，最多 10 次；0 = 不重测；不传 = 不改（§12.23） | 10 |
| `compile_flags` | ≤200 字符；只收 `-std=` / `-O` / `-D` / `-W` / `-f…`（不含 `-fplugin`）/ `-g` / `-static` / `-m…`；界面的「C++ 标准」「优化级别」就是其中的 `-std=` 与 `-O` | 空 = `-std=c++14 -O2` |

数据包：`POST /api/v1/admin/problems/{id}/testdata` 上传，`DELETE` 同路径删除。上传按题目的题型校验；`config.json` 的 `type` 与题型不一致 `422 testdata_type_mismatch`（`details`：`problem_type` / `declared`）；带 `?problem_type=X` = 按 X 校验、通过后把题目改成 X（界面「改为 X 并上传」）。题目返回的 `testdata` 多带 `declared_type` / `detected_type` / `checker_protocol` / `checker_points` / `has_interactor` / `grader_files` / `answer_count` / `answer_exts` / `warnings[{code, message}]`。

### 数据包

zip，结构同 LemonLime 数据目录，上传时校验：

```text
1.in  1.ans          # 答案也可以叫 .out；可放在子目录里
2.in  2.ans
config.json          # 可选
checker.cpp          # 可选：special judge；testlib.h 评测时注入，不用放
interactor.cpp       # 交互题必有（testlib registerInteraction）；交互题的 .ans 可缺
grader.cpp  sum.h    # 函数交互题必有 grader；同目录头文件是 grader_files
```

| 规则 | 值 |
|---|---|
| 大小上限 | 上传 512 MiB；解压后 2 GiB |
| 测试点数上限 | 500 |
| 测试点名 | 去掉扩展名的相对路径，唯一；按自然序排列 |
| 答案后缀 | `.ans` 优先于 `.out` |
| checker 文件名 | `checker.cpp` / `spj.cpp` / `chk.cpp`（或 `config.json` 的 `checker`）；调用 `checker <in> <out> <ans>`，按 stderr 首行前缀判定（§12.14） |
| 出题人文件名 | 字母或数字开头，只含字母、数字、`.` `_` `-`，≤64 字符；不能用评测机自己的名字（`prog`、`chk`、`interactor`、`main.cpp`、`user.o`、`grader.o`、`in.txt` 等） |
| 结构错误 | `400 validation_error` |
| 超大 | `413 payload_too_large` |

`config.json`（全部可选）：

```json
{"cases": [{"name": "1", "score": 10, "full_score": 10}], "subtasks": [{"score": 40, "cases": ["1", "2"], "scoring": "min", "depends": []}],
 "precheck": {"mode": "block", "disabled": ["file_access"]},
 "type": "traditional", "checker": "checker.cpp", "checker_protocol": "testlib", "checker_points": "ratio",
 "testlib": "builtin", "interactor": "interactor.cpp", "interactor_time_factor": 2, "interactor_memory_mb": 512,
 "grader": "grader.cpp", "grader_files": ["sum.h"], "answer_pattern": "{ident}{input_stem}.out",
 "answer_files": {"1": "sum1.out"}}
```

| 键 | 说明 |
|---|---|
| `type` | 必须等于题目的题型；不写时按文件名猜，只作提示 |
| `checker_protocol` | `testlib`（默认）/ `lemon`（`spj in out ans <满分> score.txt msg.txt`，满分取 `full_score`，缺省本点分值，再缺省 100）/ `exitcode`（0 AC、1 WA、其余 SE） |
| `checker_points` | `points X` 的口径：`ratio`（默认，0..1）/ `percent`（0..100）/ `auto`（≤1 当比例）；越界记 SE |
| `testlib` | `builtin`（默认，评测时注入随服务端带的 testlib.h，包里的版本不同给 `testlib_overridden` 提醒）/ `bundled`（用包里的） |
| `interactor` / `interactor_time_factor` / `interactor_memory_mb` | 交互题：interactor 源文件（默认 `interactor.cpp` / `interactor.cc` / `interact.cpp`）；CPU = 因子（1..10，默认 2）× 时限、至少 1 秒；内存默认 max(2 × 内存限制, 256) MB（16..4096） |
| `grader` / `grader_files` | 函数交互题：`"grader.cpp"` 或 `{"cpp": …, "c": …}`（默认 `grader.cpp` / `grader.c`）；附带文件默认是 grader 同目录的头文件，`.h` / `.hpp` 放进选手编译目录，`.c` / `.cpp` 一起编进 grader |
| `answer_pattern` / `answer_files` | 提交答案题：答案文件名模板（占位符 `{ident}` `{input_stem}` `{case}` `{index}`，默认输入名全是数字时 `{ident}{input_stem}.out`，否则 `{input_stem}.out`）；`answer_files` 逐点指定，优先 |

- 不认识的键只提醒（`unknown_config_key`），不报错。
- 提交答案题：最大的答案超过服务端 `max_file_size`（考试机单文件上限）时提醒 `answer_too_large`，摘要带 `max_answer_bytes`。
- 未写分值：总分 100 按测试点平均，余数给最后几个点。
- `precheck`：源码预检配置（第 7 节）；不合法时上传报 `400 validation_error`。
- 子任务：得分 = floor(子任务分 × 子任务的比例)，不是 AC / PA 的点比例为 0；子任务内的点不单独计分。
  - `scoring`：比例怎么取。`min`（默认，各点最低，即捆绑）/ `max`（各点最高）/ `sum`（各点平均）。
  - `depends`：依赖的子任务序号数组，从 1 起，如 `[1, 2]`。有一个没得满，这个子任务记 0 分；各点照常评测。依赖自己、不存在的序号或成环时上传报 `400 validation_error`。
  - 用到这两个键的题只派给报了 `subtask_rules` 能力的评测机；旧评测机要重跑安装命令，否则任务停在排队，「任务」卡片显示「子任务依赖或计分方式 N 待评·无评测机」。

### 评测机

「评测」→「评测机」卡片 →「添加评测机」→ 输入名称 →「签发令牌」。令牌只显示一次（`POST /api/v1/admin/judge-workers`，响应带 `token` 与三条命令 `linux_command` / `windows_command` / `manual_command`）。

一行安装（命令里的地址是打开管理界面用的那个；脚本与程序只在管理端口提供）：

```bash
# Linux（systemd）：root 运行
curl -fsSL http://10.0.0.5:8000/judge/install.sh | sudo bash -s -- <令牌>
```

```powershell
# Windows：在「以管理员身份运行」的 PowerShell 里
$p = Join-Path $env:TEMP algogauge-judge-install.ps1; iwr -UseBasicParsing http://10.0.0.5:8000/judge/install.ps1 -OutFile $p; & $p -Token '<令牌>'
```

| 安装脚本 | 装到 | 后端 | 可选参数 |
|---|---|---|---|
| `install.sh` | `/opt/algogauge-judge/algogauge-judge.pyz`、`/opt/algogauge-judge/uninstall.sh`（root 所有，0755）、`/opt/algogauge-judge/install.json`、`/etc/algogauge-judge/token`（0600）、systemd 单元 `algogauge-judge`（`ExecStopPost=+/opt/algogauge-judge/uninstall.sh --if-requested`）、`algogauge-judge-setup.path` / `.service`（root，环境管理） | 有 isolate 用 isolate（服务以账号 `syncoj-judge` 运行）；没有则询问后用 rlimit（服务以 root 运行，选手程序用账号 `syncoj-judge-run`） | `--server` / `--backend` / `--run-as` / `--slots` / `--yes`（没有 isolate 不询问） |
| `install.ps1` | `%ProgramData%\AlgoGauge\judge\`（`algogauge-judge.pyz`、`token`、`cache\`、`boxes\`、`judge.log`、`install.json`、`uninstall.ps1`（只有 SYSTEM / Administrators 可改）；目录不继承上级权限，令牌与 `cache\` 标 `NO_READ_UP`）、计划任务「AlgoGauge Judge」（开机启动、以 LOCAL SERVICE 运行、失败每分钟重启）、计划任务「AlgoGauge Judge Cleanup」（以 SYSTEM 运行，开机与每 2 分钟：`cache\.uninstall-requested` 在才执行 `uninstall.ps1 -IfRequested`）、计划任务「AlgoGauge Judge Setup」（SYSTEM，每分钟：`cache\.setup-requested` 在才执行环境操作；Python 不在 `Program Files` 下时用复制到 `python\` 的一份） | `winjob` | `-Server` / `-Backend` / `-Slots` / `-Python` / `-InstallPython`（没有 Python 时不询问，直接装官方安装包）/ `-InstallDir` |

- 两个脚本都幂等：重跑 = 换令牌 / 换参数 / 升级评测机程序并重启（并清掉上次没卸完留下的卸载标记）。
- 手动卸载（幂等）：Linux `sudo /opt/algogauge-judge/uninstall.sh`；Windows 以管理员运行 `%ProgramData%\AlgoGauge\judge\uninstall.ps1`。

| 卸载脚本 | 删除 | 不动 |
|---|---|---|
| `uninstall.sh` | 停止并禁用 `algogauge-judge`、单元文件（`daemon-reload`）、`/opt/algogauge-judge`、`/etc/algogauge-judge`、`/var/cache/algogauge-judge`、账号 `syncoj-judge` / `syncoj-judge-run`、单元 `algogauge-judge-setup`、`/usr/local/lib/algogauge-judge`（「环境管理」装的 Kotlin） | isolate、包管理器装的 Python、g++、JDK |
| `uninstall.ps1` | 计划任务「AlgoGauge Judge」（连同进程）「AlgoGauge Judge Setup」「AlgoGauge Judge Cleanup」、整个安装目录（含「环境管理」装的 `env\`）（`rmdir /s`，不跟随目录联接） | Python、自己装的编译器 |

- `uninstall.sh --if-requested`（单元的 `ExecStopPost=+`，root）：`/var/cache/algogauge-judge/.uninstall-requested` 不在时直接退出；在时 `systemd-run --unit=algogauge-judge-uninstall --on-active=2 … uninstall.sh --now` 脱离本单元再卸。
- 卸载标记只判断在不在，内容不被读取或执行。
- 前提：Python ≥ 3.8；脚本检查并提示。g++、JDK、Kotlin 装好评测机后在「环境管理」里装（见 [`../judge.md`](../judge.md)「管理评测环境」）；自己装的，Windows 上要在**系统** PATH 里。
- `GET /judge/worker.pyz`：评测机程序（zipapp，只用标准库），`python3 algogauge-judge.pyz --server … --token-file …` 直接运行；装了 `server/` 包的机器上等价命令是 `algogauge-judge`。

手动运行：

```bash
algogauge-judge --server http://10.0.0.5:8000 --token-file token --backend isolate
```

| 参数 | 含义 |
|---|---|
| `--server` | 服务端管理端口地址（必填）。连着 2 次连不上时自动找回换了 IP 的服务端，见 [`../operate.md`](../operate.md)「服务端换了 IP」 |
| `--token-file` | 令牌文件（必填） |
| `--backend` | `isolate`（Linux 默认，需先装 [isolate](https://github.com/ioi/isolate)）/ `rlimit`（只用 `setrlimit`，不隔离网络与文件系统，仅开发自测；结果 `isolated: false`）/ `winjob`（Windows 默认，Job Object 限 CPU / 内存 / 进程数，选手程序低完整性级别运行；不隔离网络，结果 `isolated: false`） |
| `--box-id` | isolate box 编号，同机多 worker 各不相同（默认 0） |
| `--trusted-box-id` | isolate 评测侧 box 的起始编号（默认 `--box-id` + 500，并发位依次 +1）；0..999、不与选手 box 号段重叠，同机各 worker 的号段不能重叠 |
| `--slots` | 同时评几个任务（默认 1）；只有 isolate 可大于 1（box 编号从 `--box-id` 起依次占用）。rlimit / winjob 的并发任务共用一个运行账号、能互相读写工作目录，启动即拒绝 |
| `--cgroups` | isolate 用 cgroup 记内存 |
| `--isolate` | isolate 可执行文件路径（默认 `isolate`） |
| `--run-as` | rlimit 后端以 root 运行时必填：选手程序的运行账号；`winjob` 不支持 |
| `--cache-dir` | 数据包缓存目录（默认 `~/.cache/algogauge-judge`） |
| `--box-dir` | `rlimit` / `winjob` 工作目录所在（默认系统临时目录；`winjob` 遇非 ASCII 路径自动换） |
| `--poll` | 轮询间隔（默认 5 秒）；评测中也按它报状态 |
| `--log-file` | 日志写到文件（默认 stderr） |
| `--install-manifest` | 安装脚本写的 `install.json`（`{kind, service, marker, setup_marker, paths, accounts}`，`kind` = `systemd` / `schtask` / `local`），远程卸载时据此清理；默认找 pyz 同目录的 `install.json`，没有 = 手动运行 |
| `--once` | 评一个任务后退出 |
| `--verbose` / `-v` | 调试日志 |

- 评测机令牌只能报状态、领任务、取本任务的代码与数据包、交结果。

卡片表格（`GET /api/v1/admin/judge-workers`）：

| 列 | 来自 |
|---|---|
| 状态 | `online`（最近联系 ≤ 3 × 自报的轮询间隔，下限 15 秒）/ `enabled = false` 为「暂停」/ `running[]` 非空为忙碌并列出任务（考号 · 题目）；`desired` 为 `stop` / `restart` / `setup` / `uninstall` 时另标「停止中」/「重启中」/「环境操作中」/「卸载中」 |
| 后端 | `backend`；`isolated = false` 标警告色 |
| 领任务 | `enabled`；开关即暂停 / 恢复 |
| 主机 / 平台 | `hostname` / `platform`（`sys.platform`） |
| 并发 | `slots`（评测机当前的 `--slots`）；`desired_slots` 与它不同 = 等评测机评完手上的任务后重启生效。只有 `slots_control = true` 且后端是 isolate 时可改，其余后端显示「仅 isolate」 |
| 版本 | `version`；为空 = 旧评测机，收不到停止 / 重启（`remote_control = false`）；`uninstall_control = false` = 不支持远程卸载 |
| IP、最近心跳 | `last_seen_ip`、`last_seen_at` |

| 管理动作 | 接口 | 效果 |
|---|---|---|
| 暂停 / 恢复 | `PATCH /api/v1/admin/judge-workers/{id}` `{enabled}` | 暂停后领不到新任务，照常心跳，手上的评完照常交 |
| 改名 | 同上 `{name}` | — |
| 改并发数 | 同上 `{slots}`（1–64） | 记进 `desired_slots`，随下一次 poll 下发；评测机评完手上的任务后把 `--slots` 换成新值重启（pyz 与 `-m` 两种启动方式都改命令行）。旧评测机（没报 `features: ["slots"]`）`409 judge_worker_unsupported`；后端不是 isolate 而 `slots` > 1 时 `409 judge_worker_slots` |
| 停止 | `POST /api/v1/admin/judge-workers/{id}/stop` | 下一次 poll 时送达；评完手上的任务后退出，不会被 systemd / 计划任务再拉起。不在线或旧评测机 `409 judge_worker_offline` / `judge_worker_unsupported` |
| 重启 | `POST /api/v1/admin/judge-workers/{id}/restart` | 同上；评完手上的任务后以同样的参数重启（换上磁盘上的新程序） |
| 卸载 | `POST /api/v1/admin/judge-workers/{id}/uninstall?confirm=<名称>` | `desired = uninstall`（状态列「卸载中」），一直下发到评测机告别为止（换了进程也照发）；评测机不再领任务，评完手上的、交完结果后 `POST /api/v1/judge/goodbye`，服务端删行（令牌失效、名下在评的任务退回队列、审计 `judge_worker_uninstall`），评测机再按 `install.json` 清理自己（见下表）。不在线 `409 judge_worker_offline`；没报 `features: ["uninstall"]` `409 judge_worker_unsupported`；卸载中再停止 / 重启 `409 judge_worker_uninstalling`。本机评测机没在跑时直接删行并删 `<数据目录>/judge-local`。评测机一直不回来时可直接吊销 |
| 环境管理 | `POST /api/v1/admin/judge-workers/{id}/environment` `{action, components}` | `action`：`install` / `update` / `remove`；`components`：`gxx` / `python` / `java` / `kotlin`。`desired = setup`，评完手上的任务后开始，现状与进度在 `environment`（`components.<名字>` = `{version, managed, updatable}`，`setup` = `idle` / `running` / `failed`，`message`）。没报 `features: ["setup"]` `409 judge_worker_unsupported`；上一次没做完 `409 judge_worker_setting_up`；更新、卸载系统原有的 `409 judge_environment_system`；有比赛 `409 contest_in_progress`；审计 `judge_environment` |
| 吊销 | `DELETE /api/v1/admin/judge-workers/{id}?confirm=<名称>` | 令牌立即失效，它名下在评的任务立即退回队列；本机评测机一并停止 |

评测机告别后的清理（`install.json` 的 `kind`）：

| `kind` | 评测机做的 | 之后谁来删 |
|---|---|---|
| `systemd` | 写 `/var/cache/algogauge-judge/.uninstall-requested`，退出码 0 | 单元的 `ExecStopPost=+uninstall.sh --if-requested`（root）→ `systemd-run` 临时单元 `algogauge-judge-uninstall` 2 秒后执行 `uninstall.sh --now` |
| `schtask` | 写 `cache\.uninstall-requested`，退出码 0 | 计划任务「AlgoGauge Judge Cleanup」（SYSTEM）2 分钟内执行 `uninstall.ps1` |
| `local` | 不删 | 服务端告别时删 `<数据目录>/judge-local` |
| 无 `install.json` | 删令牌文件（删得掉时）与缓存目录里自己写的文件，日志提示程序文件需手动删 | — |

- 告别返回 `200` 或 `401`（已吊销 / 已告别）都继续清理；连不上重试 4 次仍失败则**不清理**、退出码 1（systemd / 计划任务拉起后新进程照样收到卸载命令）；`409 judge_worker_not_uninstalling` 不清理。
- 标记已在时评测机启动即以 0 退出（不读令牌、不 poll）。


「评测服务」总开关（卡片头，旁边是全部场次的排队数）：

| 接口 | 说明 |
|---|---|
| `GET /api/v1/admin/judge-service` | `{enabled, queued, delayed, running}`；`queued` 含还在去抖的（`delayed`），跨全部场次 |
| `PUT /api/v1/admin/judge-service` | `{enabled}`。关 = 所有评测机领不到新任务（`/poll` 与 `/lease` 都遵守，poll 响应 `service: false`）；手上的照常评完交回；排队的任务留着，打开后接着发。存在 `runtime_setting` 的 `judge_service` 键（没有 = 开） |

- 自动入队（`auto_judge = on_change` / `smart`）在评测服务关闭时**照常入队**，只是不发给评测机。

本机评测机（只在 Linux 服务端上）：卡片头「本机评测机」启动 / 停止。已设过并发数（`desired_slots` > 1）且用 isolate 时直接带 `--slots` 启动。

| 接口 | 说明 |
|---|---|
| `GET /api/v1/admin/judge-local` | `supported`（非 Linux 为 `false`，`reason` = `仅 Linux`）/ `running` / `pid` / `backend` / `worker_id` / `started_at` / `exit_code` |
| `POST /api/v1/admin/judge-local/start` | 以子进程运行 worker（连 `127.0.0.1:<管理端口>`）；有 isolate 用 isolate，否则 rlimit（服务端是 root 时选手程序以 `ALGOGAUGE_JUDGE_LOCAL_RUN_AS` 运行，默认 `nobody`）。令牌每次换新，写 `<数据目录>/judge-local/token`；日志 `<数据目录>/logs/judge-local.log`。已在运行则不动 |
| `POST /api/v1/admin/judge-local/stop` | SIGTERM：评完手上的任务后退出。服务端退出时一并停止 |

- 平台与后端不匹配（如 Windows 上 `--backend isolate`）时启动即报错退出（退出码 2）。

**Windows（`winjob`）**

- 前置：Python ≥ 3.8；MinGW-w64 的 `g++` 在 `PATH` 里（找不到记 SE「评测机上找不到 g++（MinGW-w64）」）。
- 评测机以 LOCAL SERVICE 运行（install.ps1）；选手程序与 checker 以受限令牌（无特权）+ 低完整性级别运行：只能写工作目录，读不了令牌文件与数据包缓存（`NO_READ_UP`）与评测机进程内存；**能联网**，能读低完整性可读的文件。降权失败时退回评测机权限并在日志告警。
- 工作目录的根须为纯 ASCII 路径（MinGW 限制），否则依次换到 `ALGOGAUGE_JUDGE_BOXES`、`%ProgramData%\AlgoGauge\judge\boxes`、`%SystemDrive%\algogauge-judge-boxes`。
- 编译追加 `-pipe -static -Wl,--stack=<栈限制，没设就是内存限制>`，产物 `prog.exe`；checker 同样处理。
- 与 Linux 评测环境的差异：

| 项 | Linux | Windows（`winjob`） |
|---|---|---|
| 栈 | 不限；设了 `stack_limit_mb` 就按它限 | 主线程栈保留到 `stack_limit_mb`，没设就是内存限制 |
| 内存 | 峰值常驻集 | 峰值提交量（未触碰的大全局数组也计入） |
| `long double` | 80 位，`printf("%Lf")` 正常 | 80 位，但 MinGW 的 `printf("%Lf")` 可能输出错误（视运行库） |
| 计时 | CPU 时间 | CPU 时间（Job 记账，粒度为系统时钟中断，通常约 15.6 ms） |
| RE 说明 | 信号 / 退出码 | NTSTATUS 退出码与名称（如 `0xC00000FD（栈溢出）`）；崩溃时峰值内存已达限制的 90% 记 MLE |

### 怎么评、结果长什么样

| 项 | 规则 |
|---|---|
| 编译 | `.cpp` / `.cc` / `.cxx`：`g++ -O2 -std=c++14 -lm`（可按题改）；`.c`：`gcc -O2 -std=c99 -lm`；编译在沙箱内；`.py` / `.java` / `.kt` 见 §12.19 |
| 语言 | 结果的 `language`：`cpp` / `c` / `python` / `java` / `kotlin`。后三种要题目的代码路径里有写明后缀的模式，且评测机报了 `lang:<语言>` |
| 运行 | 每个测试点前清空工作目录；TLE 按 CPU 时间判；只超时限一点点的自动重测，有一次没超时就用那次，测试点带 `retests` 与 `first_time_ms`（§12.23） |
| 比对 | 默认逐行比较，按 `compare_mode` 忽略行末空白与 / 或文末空行（默认都忽略，`\r\n` 一律当 `\n`）；不相等但按空白切词后相同 → PE；有 checker 时用 checker |
| checker | 在评测侧工作目录编译（`g++ -O2 -std=gnu++17 -lm`）运行；stderr 首行 `ok` AC、`wrong answer` / `unexpected eof` WA、`wrong output format` PE、`FAIL` SE、`points X` / `partially correct (k)` 按比例；无前缀按退出码 0 / 1 / 2 / 其余 = AC / WA / PE / SE |
| 部分分 | 每点 floor(比例 × 分值)；比例在 0 与 1 之间记 `PA`，结果里带 `ratio` 与 `max_score` |
| 文件 IO 无输出文件 | WA |
| 状态 | `AC` / `PA` / `PE` / `WA` / `TLE` / `MLE` / `RE` / `OLE` / `CE` / `SE`；整题取最严重（`SE` > `CE` > `RE` > `MLE` > `TLE` > `OLE` > `WA` > `PE` > `PA` > `AC`）；词表见 §12.16 |
| 函数交互 | grader 在评测侧编成目标文件（`-DEVAL`，失败 SE）；选手代码只和头文件一起编（失败 CE），再与 grader 链接（失败 CE） |
| 提交答案 | 不编译不运行；缺答案文件的点判 WA 并写明文件名；测试点带 `file` |
| 交互 | 选手与 interactor 双向管道，判定表见 §12.15；测试点带 `interactor_time_ms` |

写出的 `result.json`（原子写入）：

```json
{"score": 70, "max_score": 100, "status": "WA", "judge": "syncoj-builtin", "isolated": true,
 "language": "cpp", "compile_message": "", "source_path": "ab/ab.cpp",
 "cases": [{"name": "1", "status": "AC", "score": 10, "time_ms": 3, "memory_kb": 1540, "message": ""}],
 "subtasks": [{"index": 1, "score": 0, "max_score": 40, "cases": ["2", "3"]}]}
```

- 有源码预检预警时多一个 `precheck_warnings`：`[{"code", "line", "message", "excerpt"}]`（第 7 节）；没有预警或旧评测机时不带。
- 有风险事件时多一个 `risk_events`（第 8 节）；没有或旧评测机时不带。
- 子任务用了 `max` / `sum` 时带 `scoring`；有依赖时带 `depends` 与 `blocked`（依赖没全部得满，记 0 分）。
- 非传统题多一个 `problem_type`。
- 扫描外部评测器的结果时，`PC` / `Partially Correct` / `Partial Accepted` 规整为 `PA`，`Presentation Error` 规整为 `PE`。
- 扫描器只读 `score` / `max_score` / `status`，其余进 `raw_json`。
- 评测机自身故障（沙箱起不来、checker 编不过，记 `SE`）：不写成绩，任务退回队列；第 3 次仍失败记失败，进度里显示原因。
- 代码选择：只看仍在机器上、内容已存下的文件，按题目代码路径归题；多份候选时取文件名与题目同名者；仍无法区分 → 记失败。
- 未交代码：不写结果，矩阵显示“未交”。
- 提交答案题：按答案文件名在归到这道题的文件里找（同名取路径最浅，深度相同记失败）；一个都没有 = 未交。
- 失败分两类：选代码 / 题目配置失败 `outcome = SF`（重新评测即可），评测机连续出错 `outcome = SE`。
- 取消：`POST /api/v1/admin/contests/{id}/judge/builtin/cancel`，体 `{problem?, player_id?, task_id?}`（都不填 = 全场），排队中 / 在评的任务改为 `cancelled`（`outcome = CA`），不写成绩；正在评的评测机交结果 `404`、被丢掉；响应 `{cancelled}`。被取消的任务不算评过，智能模式照样会为同一版本再排。
- 场次进行中：`POST /api/v1/admin/contests/{id}/judge/builtin` 返回 `409 contest_in_progress`；带 `"force": true` 后执行。
- 重测 = 再次排任务：同一对还在排队的任务被替换，跑完的留作历史；新结果覆盖 `result.json`（若已写进去的是更新版本的结果则只进历史）；手工录入的成绩不被覆盖。
- 同一 (数据包, 评测配置, 代码) 评过（`SE` 除外）：直接复用结果，不占评测机；`rerun: true` 时真跑。
- 自带评测写的 `result.json` 多带 `task_id`、`source_version_id`（复用的还有 `reused_from`）。

排任务：`POST /api/v1/admin/contests/{id}/judge/builtin`，体 `{problem?, player_id?, force, version_id?, rerun}`，都不填 = 全场所有自带评测题 × 所有选手（评最新版）；`version_id` = 重测那个历史版本（结果只进历史，不受场次进行中限制）；响应 `{queued, problems}`。进度：`GET` 同路径，返回 `total` / `queued` / `running` / `done` / `failed` / `cancelled` / `delayed`（去抖中）/ `compiling` / `judging`（在评里按评测机上报的阶段，旧评测机不报）/ `submit_failed` / `system_error` / `unservable`（题型 → 排队中但没有在线评测机能评的条数）/ `failures[{player_id, player_no, problem, error, code}]`；完成 / 失败 / 取消只数每 (选手, 题目) 最新那条。任务列表每行带 `phase`。

### 版本、自动评测与分数变化（§12.9）

| 接口 | 说明 |
|---|---|
| `PUT /api/v1/admin/contests/{id}/judge/auto` | `{auto_judge: "off"\|"on_change"\|"smart", auto_judge_delay: 0–3600, smart_stable_seconds?: 30–3600, smart_idle_seconds?: 60–7200, smart_near_end_seconds?: 0–7200, smart_cooldown_seconds?: 0–3600, smart_queue_factor?: 1–1000}`；`smart_*` 不传 = 不改；响应与场次列表回显全部七项（没设过的阈值回显默认值 180 / 600 / 900 / 300 / 20）。智能模式见 §12.12 |
| `GET /api/v1/admin/contests/{id}/judge/versions?player_id=&problem=` | 选手的代码版本（旧的在前，列表信封）：`id` / `rel_path` / `sha256` / `size` / `received_at` / `problem`（按当前题目模式）/ `current` / `tasks` / `judge{task_id, status, trigger, reason, score, max_score, outcome, reused, applied, finished_at}` / `in_matrix` |
| `GET /api/v1/admin/contests/{id}/judge/versions/{version_id}/content` | 这一版代码的原文（逐字节、不转码）；内容已不在服务端 → `410` |
| `GET /api/v1/admin/contests/{id}/judge/tasks?player_id=&problem=&status=&trigger=&reason=&flag=` | 评测任务（新的在前，列表信封），含复用的；每行带 `trigger`（`auto` / `smart` / `manual` / `rejudge`）、`reason`（智能模式的信号 `moved_on` / `long_stable` / `near_end` / `offline` / `contest_end`，其余为 `null`）、`priority`（大的先领）、`warning_count` / `risk_count`，`flag` 见第 8 节 |
| `GET /api/v1/admin/contests/{id}/judge/tasks/{task_id}` | 任务与测试点明细（含 `precheck_warnings[].level`、`risk_events`） |
| `GET /api/v1/admin/contests/{id}/judge/tasks/{task_id}/source` | 这次评测的代码 `{task_id, path, sha256, size, content}`（按任务记下的 sha256 取，UTF-8 解码）；还没选定代码或内容已清掉 `404`，超过 1 MB `413 payload_too_large` |
| `POST /api/v1/admin/contests/{id}/judge/tasks/{task_id}/adopt` | 采用此版本成绩：写成当前 `result.json` 并立即重扫；无结果 `409 judge_task_no_result`，手工录入的格子 `409 manual_score` |

### 标程验题（§12.18）

| 接口 | 说明 |
|---|---|
| `POST /api/v1/admin/problems/{id}/std` | 上传标程（multipart `file`），替换原来的；返回题目，`std{name, size, sha256}`。`DELETE` 同路径删除，连同验题结果 |
| `POST /api/v1/admin/contests/{id}/judge/verify` | `{problem?}`，不填 = 全部能验的题；响应 `{queued, problems}`。没有可验的题 `400`，已归档 `409 contest_archived` |
| `GET /api/v1/admin/contests/{id}/judge/verify` | 各题结果（列表信封）：`problem_id` / `ident` / `state`（`none` / `unverified` / `queued` / `running` / `passed` / `tight` / `failed` / `error` / `stale`）/ `task_id` / `score` / `max_score` / `outcome` / `error` / `max_time_ms` / `max_memory_kb` / `time_limit_ms` / `memory_limit_mb` / `finished_at` / `unservable`。只含自带评测的题，提交答案题除外 |

测试点明细与代码用 `judge/tasks/{task_id}` 与 `…/source` 取（`trigger = verify`、`player_id = null`、`player_no = "标程"`）；它不出现在任务列表里，也不能 `adopt`。

### 评测机接口

均带 `Authorization: Bearer <评测机令牌>`：

| 接口 | 说明 |
|---|---|
| `POST /api/v1/judge/poll` | 体 `{version, backend, isolated, hostname, platform, slots, poll_seconds, want, boot_id, features, running}`（自报状态；`running` 是手上在评的任务 id，仍在它名下的续租 15 分钟，不带则租约到期照旧回队列；`want` 1 = 顺带领一个任务；`features` 是能力列表，`slots` = 认下发的并发数，`type:grader` / `type:answer_only` / `type:interactive` = 能评的题型，没报的题型不派，旧评测机只评传统题；`subtask_rules` = 认子任务的依赖与计分方式，没报就不派用到它们的题；`stack_limit` = 认单独的栈限制，同样处理）。返回 `{task, command, enabled, slots, service}`：`task` 形状同 `/lease` 的响应，没领到为 `null`（无任务、已暂停、评测服务关着、`want` 0 或有命令）；`command` 为 `run` / `stop` / `restart` / `uninstall`；`slots` 是管理端设定的并发数（没设、评测机没报 `slots` 能力、或后端不是 isolate 而设定 > 1 时为 `null`），与评测机当前的不同时评测机评完手上的、以它重启；`service` 是「评测服务」开关。评测机遇到旧服务端（多了 `features` / `running` 回 `422`）时去掉被点名的字段重发 |
| `POST /api/v1/judge/goodbye` | `{kind}`（`systemd` / `schtask` / `local` / `manual`，只进审计）。只在管理端下过卸载时认：删掉这台评测机（令牌失效、名下在评的任务退回队列）并返回 `200`；否则 `409 judge_worker_not_uninstalling` |
| `POST /api/v1/judge/lease` | 旧评测机用：领任务（租约 15 分钟，过期回队列）；无任务、已暂停或评测服务关着 `204`。返回 `id`、`contest_slug`、`player_no`、`problem`（`ident` / `time_limit_ms` / `memory_limit_mb` / `io_mode` / `input_file` / `output_file` / `compile_flags`；文件名为 `null` = 用 `<ident>.in` / `<ident>.out`）、`source`（`path` / `sha256`）、`testdata`（`sha256` / `name`）、`attempt`；新字段 `problem.problem_type` / `problem.compare_mode`，提交答案题的 `sources[{case, name, path, sha256}]`（`sha256` 为空 = 这个点没交）。`/lease` 只派传统题 |
| `GET /api/v1/judge/tasks/{id}/blobs/{sha256}` | 取本任务的代码（提交答案题：清单里的答案文件）或数据包；其他内容 `404` |
| `POST /api/v1/judge/tasks/{id}/phase` | `{phase}`（`compiling` / `judging`），报告在评任务的阶段；不是自己领的或已结束 `404`。旧服务端没有这个接口，评测机忽略失败 |
| `POST /api/v1/judge/tasks/{id}/result` | `{score, max_score, status, detail}`（`score` / `max_score` 0–1000000，`status` 1–16 字符），写 `result.json`；`detail` 里认 `judge` / `isolated` / `language` / `compile_message` / `cases` / `subtasks` / `precheck_warnings` / `risk_events` / `problem_type`，其余丢弃 |
| `POST /api/v1/judge/tasks/{id}/fail` | `{message}`（≤2000），退回队列 |

评测机与服务端出自同一个包，需一起升级：旧评测机不认 `input_file` / `output_file`，仍按 `<ident>.in` / `<ident>.out` 读写，设了自定义文件名的题会被评错。

## 7. 源码预检

自带评测编译前检查选手源码（`server/syncoj_server/judging/precheck.py`，只用标准库，评测机与服务端共用）。

- 有拦截项：不编译，记 `CE`；`compile_message` 每项一行 `源码检查未通过：<说明>（第 N 行）`，下一行缩进给原文片段。
- 预警：照常评测，写进 `result.json` 的 `precheck_warnings`（`code` / `line` / `message` / `excerpt`，片段 ≤80 字符）；评测记录详情 `GET .../judge/runs/{run_id}` 同名字段。
- 只查选手代码，不查 checker。

### 规范化

匹配在规范化后的文本上做，按 C 翻译阶段：

1. 换行统一为 `\n`；三字符序列替换（`??=` → `#` 等 9 个）。
2. 反斜杠续行拼接（反斜杠与换行间允许空白）；行号记原始行。
3. 去注释（块注释换成一个空格，可把指令并成一行）；字符串、字符字面量、C++ 原始字符串 `R"x(...)x"` 的内容换成占位符另存，`1'000` 数字分隔符不当字符字面量。原始字符串内部不做 1、2 步，直接取原文。
4. 二合字母替换（`%:` → `#`、`%:%:` → `##`、`<:` `:>` `<%` `%>`；C++ 的 `<::` 除外）；代码里的 `\uXXXX` 解码。

`#include` 与 `__has_include(` 后面的 `<...>` 整体当一个记号，里面的 `//`、`/*`、引号不算注释或字面量。源码按 UTF-8 解码，失败按 GB18030。

### 拦截

| code | 拦截 |
|---|---|
| `pragma` | `#pragma`（含 `#/**/pragma`、续行、`%:pragma`、`??=pragma`）、`_Pragma`、`__pragma` |
| `attribute_optimize` | `__attribute__((...))` 里的 `optimize` / `target` / `target_clones`；`[[gnu::optimize]]` / `[[gnu::target]]` |
| `inline_asm` | `asm` / `__asm__` / `__asm` |
| `syscall` | `system` `popen` `fork` `vfork` `exec*` `posix_spawn` `ptrace` `syscall` `dlopen` `PROT_EXEC` `CreateProcess*` `ShellExecute*` `WinExec`（作为标识符出现即拦，成员访问除外）；`kill` `socket` `connect` `bind` 只拦调用，源码里有同名函数定义或赋值（lambda）时放行，`std::bind` 放行、`::connect(` 照拦；有 `##` 时，能由源码里的记号拼出上述名字也拦 |
| `forbidden_header` | `<windows.h>` `<winsock2.h>` `<process.h>` `<sys/socket.h>` `<sys/un.h>` `<netdb.h>` `<netinet/…>` `<arpa/…>` `<linux/…>` `<sys/ptrace.h>` `<sys/syscall.h>` `<dlfcn.h>` `<sys/mman.h>` `<sys/shm.h>` `<spawn.h>` `<sys/wait.h>` `<sys/prctl.h>` 等；`#include` / `#include_next` / `#import` 用绝对路径、盘符、`..`、含 `/dev/` `/proc/` `/etc/` `/sys/`，或用宏 |
| `file_access` | `fopen` `freopen` `open` `creat` 与 `ifstream` / `ofstream` / `fstream` 构造的文件名字面量含 `/` `\` `..` 或盘符，或不是 `<题目>.in` / `<题目>.out` / 题目配置的输入输出文件名；`NULL` 与 `/dev/stdin` `/dev/stdout` `/dev/stderr` 放行 |
| `bidi` | U+202A–202E、U+2066–2069、U+200E、U+200F、U+061C |

### 预警

| code | 条件（默认阈值） |
|---|---|
| `macro_heavy` | `#define` 超过 30 个；宏名是关键字或常用标准名（`if` `return` `main` `printf` …）；类型关键字（`#define int long long`）不算 |
| `token_paste` | `#define` 里有 `##` |
| `trigraph_digraph` | 用了三字符序列或二合字母 |
| `line_splice` | 续行拆开标识符 |
| `long_line` | 单行超过 500 字符；非空行 ≥10 时平均行长超过 200 |
| `big_table` | 字符串与数字字面量共超过 64 KiB；单个初始化列表超过 5000 个元素 |
| `encoded_blob` | 字符串里连续 base64 / 十六进制字符或 `\x` 转义超过 200 个 |
| `non_ascii_ident` | 代码（字面量、注释外）里有非 ASCII 标识符字符 |
| `huge_source` | 源码超过 256 KiB |
| `file_dynamic` | 打开文件的文件名不是字面量 |

每条规则最多报 20 处。

### Python、Java、Kotlin

`server/syncoj_server/judging/precheck_script.py`；先去注释、把字符串换成占位符，f-string 与 `"${…}"` 里的代码照查。

| code | 拦截或预警 |
|---|---|
| `syscall` | Python：导入 `subprocess` `multiprocessing` `pty` `socket` `socketserver` `ssl` `http` `urllib` `ftplib` `smtplib` `requests` `ctypes` `cffi` `importlib`，`os.system` / `popen` / `fork` / `exec*` / `spawn*` / `kill`，`__import__`。Java / Kotlin：`ProcessBuilder`、`Runtime.exec`、`java.net`、`Socket`、`Unsafe`、`System.load`、`Class.forName`、`ClassLoader`，Java 的 `native` |
| `file_access` | `open`、`File`、`FileReader`、`PrintWriter`、`Paths.get` 等的文件名字面量，规则同上 |
| `file_dynamic` | 上面这些的文件名不是字面量（`PrintWriter` / `PrintStream` 除外） |
| `bidi` `long_line` `big_table` `encoded_blob` `huge_source` | 同上 |

### 配置

数据包 `config.json` 的 `precheck`（可选，缺省按默认）：

| 字段 | 取值 | 默认 |
|---|---|---|
| `mode` | `block`：拦截项拦截、预警项预警；`warn`：拦截项降为预警；`off`：不查 | `block` |
| `disabled` | 关闭的规则 code 数组 | `[]` |

不认识的字段、模式或 code：上传时报错。

## 8. 风险标注与筛选（§12.11）

评测机每次运行选手程序后检查工作目录与沙箱的报告，把发现记进 `result.json` 的 `risk_events`；源码预检的拦截项也各记一条。**只标注，不改变判分**（拦截照旧 `CE`）。

```json
"risk_events": [
  {"code": "workdir_symlink", "case": "3", "message": "工作目录里出现 y（符号链接）"},
  {"code": "precheck_blocked", "case": null, "line": 2, "rule": "pragma", "message": "禁止使用 #pragma", "excerpt": "#pragma GCC optimize(2)"}
]
```

| code | 条件 |
|---|---|
| `workdir_symlink` | 运行后工作目录（含子目录）里有符号链接、FIFO、设备文件、套接字，或硬链接计数 > 1 的普通文件 |
| `tamper_checker` | 运行后出现名为 `chk` / `chk.exe` / `checker` / `checker.exe` 的文件，或 `prog` 被删除、替换、改写（运行前后 sha256 不同） |
| `escaped_process` | rlimit 后端（以 `--run-as` 运行）在运行结束后按账号 + 启动时刻清掉的、不在本次进程组里的进程数 > 0。isolate 自己收拾进程；winjob 的 Job 拒绝建子进程不发通知（要另开完成端口），不记 |
| `precheck_blocked` | 源码预检的每个拦截项，`line` / `rule`（被拦的规则 code）/ `excerpt` 同第 7 节 |

每个测试点每种至多一条，全部至多 50 条。

**分级**（服务端 `judging/precheck.py` 的 `level_of`；明细接口给每条带 `level`，界面只按它上色）：

| `level` | 包括 |
|---|---|
| `risk`（红） | `risk_events` 全部；`precheck_warnings` 里的拦截类 code：`pragma` `attribute_optimize` `inline_asm` `syscall` `forbidden_header` `file_access` `bidi`（题目 `precheck.mode = warn` 时它们出现在预警里，级别不降） |
| `warning`（黄，疑似违规） | 预警类 code：`macro_heavy` `token_paste` `trigraph_digraph` `line_splice` `long_line` `big_table` `encoded_blob` `non_ascii_ident` `huge_source` `file_dynamic`；不认识的 code 也按它 |

**计数与筛选**：`judge_task` / `judge_run` 存 `warning_count`（`warning` 级条数）与 `risk_count`（`risk` 级条数），交结果、扫描入库时算好（迁移 024 对老数据解析一次回填）。列表行、成绩矩阵格子带这两个数。

| 接口 | `flag` |
|---|---|
| `GET /api/v1/admin/contests/{id}/judge/runs?flag=` | `any` = 两者之一；`warning` = 有疑似违规（`warning_count` > 0，不论有没有风险）；`risk` = 有风险（`risk_count` > 0）；不给 = 不筛；其他值 `422` |
| `GET /api/v1/admin/contests/{id}/judge/tasks?flag=` | 同上 |

明细（`GET …/judge/runs/{run_id}`、`GET …/judge/tasks/{task_id}`）：`precheck_warnings[]` 多 `level`；`risk_events[]` 为 `{code, case, line, message, rule, excerpt, level}`。

## 9. 导入成绩表

操作步骤 → 见 [`../exam-day.md`](../exam-day.md)「导入其他评测系统的成绩」；设计 → 见 [`../design/04-server.md`](../design/04-server.md) §4.19。

表的样子：一人一行、一题一列，有一列是考号（或姓名）。前面有标题行、中间有总分、排名、用时等列都不影响。

| 文件 | 说明 |
|---|---|
| CSV / TSV | 逗号、制表符、分号分隔；UTF-8、UTF-16、GB18030 |
| `.xlsx` | 每张工作表都看，取对得上考号最多的 |
| HTML | 含扩展名是 `.xls`、内容是网页的；同上，取对得上最多的表格。合并单元格按占位展开 |
| LemonLime `.cdf` | 比赛文件本身，评完保存即可。每个测试点取各文件对的最低分再求和，满分取 `fullScore` 之和；没评过的题留空 |

真正的旧版 `.xls`（二进制）读不了，另存为 `.xlsx` 或 CSV。上限 16 MiB、5000 行、300 列。

| 评测系统 | 交过去的代码 | 拿回来的成绩 |
|---|---|---|
| LemonLime | `source/<场次>/` 下的内容放进比赛目录的 `source/` | `.cdf`，或导出的 CSV / HTML |
| Arbiter | 放进比赛目录的 `players/day1/` | 「导出成绩」的 CSV |
| CCR-Plus | 放进比赛目录的 `src/` | 成绩表的 CSV |
| Hydro | 选手在 Hydro 上提交 | 比赛成绩表导出的 CSV / HTML；赛制要有分数（OI、IOI） |
| HUSTOJ、QDUOJ、HOJ 等 | 选手在该系统上提交 | 排名导出的 Excel / HTML / CSV；题目列要是分数，是用时或提交次数的读不出 |

以上按各系统的公开资料整理，没有拿真实导出的文件逐个测过；对不上的列在导入时可以改选。

格子怎么读：

| 写法 | 读作 |
|---|---|
| `80`、`80.0`、`80 分` | 80 |
| `80/100` | 80，满分 100 |
| 空、`-`、`—`、`/`、`无`、`未提交`、`无效`、`Invalid`、`N/A` | 没有成绩，不写，也不当作 0 分 |
| `33.5`、`-5`、`1:20:33`、`80(-2)` | 读不出，列在回执里 |

| 接口 | 说明 |
|---|---|
| `POST /api/v1/admin/contests/{id}/scores/import/preview` | 表单 `file`、`key_column?`（不传 = 自动认考号列）。只读；返回 `format`、`key_column`、`key_kind`（`no` / `name`）、`matched`、`unmatched[]`、`duplicated[]`、`columns[]`、`problems[]` |
| `POST /api/v1/admin/contests/{id}/scores/import` | 表单 `file`、`key_column`、`mapping`（JSON 数组 `[{"column": 3, "problem": "p1", "max_score": 100}]`，列号从 0 起）。返回 `imported`、`empty`、`manual`（手工录入、保留的）、`unreadable[]` |

- 写成 `judge_result/<场次>/<选手编号>/<题目标识>/result.json` 并立即扫描；`judge` 记「导入：<格式>」。同一格再导一次会覆盖。
- 错误码：`400 score_table_invalid`（读不了，原因在 `detail`）、`400 score_table_mapping`（列与题目对应不对，或有分数高于满分；一条都不写）、`409 contest_archived`、`413 payload_too_large`。
