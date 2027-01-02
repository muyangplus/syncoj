# 算衡 AlgoGauge 文档地图

**中文** | [English](en/README.md)

| 我是 | 想做的 | 看这里 |
|---|---|---|
| 教师 | 第一次用：建场次、导名单、配对机器、下发、开考 | [`quickstart.md`](quickstart.md) |
| 教师 | 考前准备、考中出状况、考后收尾 | [`exam-day.md`](exam-day.md) |
| 教师 | 用自带评测出成绩、导入题目包 | [`judge.md`](judge.md) |
| 装机人员 | 给考试机装 Agent、做镜像、卸载、排障 | [`install-agent.md`](install-agent.md) |
| 运维 | 部署服务端、更新、备份、排障 | [`operate.md`](operate.md) |
| 对接程序的人 | 稳定接口、成绩文件格式、题目包格式 | [`reference/`](reference/) |
| 遇到问题的人 | 报告 Bug：取诊断信息与日志、报到哪 | [`report-bug.md`](report-bug.md) |
| 参与开发 | 提 PR、起开发环境、跑检查、硬规则、提交约定 | [`../CONTRIBUTING.md`](../CONTRIBUTING.md) |
| 改设计 | 现状与已否决的方案 | [`design/`](design/)、[`decisions/`](decisions/) |
| 维护者 | 发布新版本 | [`release.md`](release.md) |
| 写文档 | 放哪、怎么写、用什么词 | [`style.md`](style.md) |

## 全量文件清单

`docs/**` 下每个文件都须列在此处，且此处每个文件都须存在（`server/tests/test_docs.py` 检查）。

### 操作手册

| 文件 | 内容 |
|---|---|
| [`README.md`](README.md) | 文档地图与全量清单 |
| [`quickstart.md`](quickstart.md) | 教师第一次用：管理端导航、开考流程、配对与多份名单、两个端口、目录约定、考生页 |
| [`exam-day.md`](exam-day.md) | 考前（复制场次、题面加密、开考前检查）、考中（延时、换机器、补交代码、座位图）、考后（公布成绩、打印、统计、清理考试机、归档） |
| [`judge.md`](judge.md) | 自带评测：第一次评测、标程验题、自动评测与版本、评测机管理、风险筛选、题型与数据包、评测状态、导入导出、OI 工作台 |
| [`install-agent.md`](install-agent.md) | 安装入口与参数、注册单元、运行身份、目录与下发、打包、卸载、排障 |
| [`operate.md`](operate.md) | 服务端部署（内网、公网）与环境变量、`.key/`、对外地址与通告、发 Agent 版本、系统更新、备份与恢复、磁盘、异常通知、访问令牌、命令行、心跳排障 |
| [`report-bug.md`](report-bug.md) | 报告 Bug：报到哪、报之前查什么、各处日志、贴出去之前去掉什么 |
| [`release.md`](release.md) | 发布算衡到 GitHub Release、更新的签名密钥、systemd 冒烟 |
| [`style.md`](style.md) | 文档规范：放哪、结构、用词、标点、自动检查 |
| [`site-kit.md`](site-kit.md) | 项目介绍与素材：图标、功能与截图对照、中英文功能介绍 |

### 英文版（`docs/en/`）

与同名中文版逐节对应，中文为准；其余文档只有中文。

| 文件 | 内容 |
|---|---|
| [`en/README.md`](en/README.md) | 英文文档入口、术语、界面文字对照 |
| [`en/quickstart.md`](en/quickstart.md) | 快速上手 |
| [`en/exam-day.md`](en/exam-day.md) | 考前、考中、考后 |
| [`en/judge.md`](en/judge.md) | 自带评测 |
| [`en/install-agent.md`](en/install-agent.md) | 装 Agent |
| [`en/operate.md`](en/operate.md) | 服务端运维 |
| [`en/report-bug.md`](en/report-bug.md) | 报告 Bug |
| [`en/reference/integration-api.md`](en/reference/integration-api.md) | 对外接口 |

### 参考

| 文件 | 内容 |
|---|---|
| [`reference/protocol.md`](reference/protocol.md) | Agent ⇄ Server 协议：`enroll` / `tick` / `files` / `assets` / `events` 字段与三态 |
| [`reference/api-conventions.md`](reference/api-conventions.md) | 管理端 API 约定：列表信封、错误体、命名、删除语义 |
| [`reference/judge-result.md`](reference/judge-result.md) | 成绩目录与格式、三条解析规则、自带评测数据包与评测机接口 |
| [`reference/config-keys.md`](reference/config-keys.md) | `agent.ini` 逐键说明（与 `agent/config.example.ini` 对账） |
| [`reference/player-api.md`](reference/player-api.md) | 考生页接口：降级预览、准考证号 + 密码登录与令牌、本人上下文、网页下载 |
| [`reference/integration-api.md`](reference/integration-api.md) | 对外接口（出题工作台、成绩分析）：访问令牌与权限、场次列表、导入、先预演再确认、`/healthz`、错误码 |
| [`reference/token-endpoints.md`](reference/token-endpoints.md) | 访问令牌每项权限能调的接口、哪些要确认（由代码生成） |
| [`reference/problem-formats.md`](reference/problem-formats.md) | 题目配置导入导出：识别顺序、各格式映射、原生格式、提示代码、上限 |

### 设计（原 `DESIGN.md` 拆分，编号不变）

| 文件 | 内容 |
|---|---|
| [`design/00-decisions.md`](design/00-decisions.md) | 已锁定决策表（原 §0） |
| [`design/01-architecture.md`](design/01-architecture.md) | 架构总览（原 §1） |
| [`design/02-tick-protocol.md`](design/02-tick-protocol.md) | `tick` 协议取舍（原 §2） |
| [`design/03-agent.md`](design/03-agent.md) | Agent：主循环、扫描、注册、systemd unit、py38 清单（原 §3） |
| [`design/04-server.md`](design/04-server.md) | 服务端：数据模型、写入、成绩回写、代码归题、注册配对、名单、迁移、归档；延时、换机恢复、复制场次、开考前检查、补交、座位图、选题、考后清理、删掉的代码（原 §4） |
| [`design/05-api-and-frontend.md`](design/05-api-and-frontend.md) | 接口与前端：契约测试、信封、文案口径、删除语义、公开端口、定时下发（原 §5） |
| [`design/06-security.md`](design/06-security.md) | 安全面、签名算法、信任边界、管理端登录、访问令牌（原 §6） |
| [`design/07-ops-and-install.md`](design/07-ops-and-install.md) | 运维与装机：`.key/`、发布、安装策略、服务端发现、远程卸载、服务端自更新、整站备份、磁盘余量、异常通知（原 §7） |
| [`design/08-milestones-and-open.md`](design/08-milestones-and-open.md) | 里程碑、待补信息、已知限制、否决的想法、推迟的事（原 §8 / §9 / §10） |
| [`design/09-server-announce.md`](design/09-server-announce.md) | 服务端主动通告与挑战应答（§11） |
| [`design/10-builtin-judge.md`](design/10-builtin-judge.md) | 自带沙箱评测、题目配置导入导出、自动评测、题型、代码版本对比、标程验题、支持的语言（§12） |
| [`design/11-score-analysis.md`](design/11-score-analysis.md) | 成绩分析：统计与排名、代码相似度比对、考生查成绩、跨场次汇总、打印（§13） |

### 界面截图（`docs/images/`）

README、操作手册与项目主页用，发布包里不带（离线看文档时不显示）。名单、题目、机器名与网址都是模拟数据；每个画面有 `-light.png`（浅色）与 `-dark.png`（深色）两张。

| 文件 | 画面 | 版本 |
|---|---|---|
| `dashboard-*.png` | 工作台：一场考试的八步各到哪了 | 0.16.0 |
| `seats-*.png` | 座位图：离线、磁盘不足与没交齐的座位 | 0.16.0 |
| `files-*.png` | 代码台账：自动收上来的代码，按题归好 | 0.16.0 |
| `judge-*.png` | 评测：自带评测的题目与进度 | 0.16.0 |
| `scores-*.png` | 成绩：每人每题的得分与评测状态 | 0.16.0 |
| `score-stats-*.png` | 统计与排名：平均分与各题得分分布 | 0.16.0 |
| `player-*.png` | 考生页：倒计时、公告、下发文件与已收到的代码（后一项默认不显示） | 0.16.0 |
| `phone-player-*.png` | 手机上的考生页 | 0.16.0 |
| `machine-actions-*.png` | 远程操作：在考试机上打开考生页、启动程序（原名 `beta-machine-actions-*.png`） | 0.16.0 |
| `deploys-*.png` | 文件下发：可下发的文件与每次下发的进度 | 0.16.0 |
| `preflight-*.png` | 开考前检查：离线与磁盘不足的机器 | 0.16.0 |
| `judge-environment-*.png` | 环境管理：每台评测机的编译器与版本 | 0.16.0 |
| `access-tokens-*.png` | 签发访问令牌：按只读、写入、高风险勾选权限 | 0.16.0 |
| `player-settings-*.png` | 考生页设置：开关、显示内容与顺序 | 0.16.0 |

### 决策记录（ADR）

格式：状态 / 背景 / 决定 / 后果 / 被否决的替代方案。

| 文件 | 内容 |
|---|---|
| [`decisions/README.md`](decisions/README.md) | ADR 清单与写法 |
| [`decisions/ADR-0001-tech-stack-and-dependencies.md`](decisions/ADR-0001-tech-stack-and-dependencies.md) | 技术栈：Python 3.8 零依赖、INI |
| [`decisions/ADR-0002-communication-and-identity.md`](decisions/ADR-0002-communication-and-identity.md) | 通信与身份：轮询、机器识别、配对绑人 |
| [`decisions/ADR-0003-delete-semantics.md`](decisions/ADR-0003-delete-semantics.md) | 删除语义：硬删 + 名称确认；代码 / 资产硬删 |
| [`decisions/ADR-0004-ui-copy-and-notice.md`](decisions/ADR-0004-ui-copy-and-notice.md) | 界面文案口径、`NOTICE.md` 公告 |
| [`decisions/ADR-0005-public-port.md`](decisions/ADR-0005-public-port.md) | 公开端口：默认 80、黑名单、404 |
| [`decisions/ADR-0006-delete-nothing-of-the-verifier.md`](decisions/ADR-0006-delete-nothing-of-the-verifier.md) | 验收信任锚取包内副本、交叉验证 |
| [`decisions/ADR-0007-unit-path-whitelist.md`](decisions/ADR-0007-unit-path-whitelist.md) | `ReadWritePaths` 每条带 `-` |
| [`decisions/ADR-0008-systemd-unit-hardening.md`](decisions/ADR-0008-systemd-unit-hardening.md) | 单元加固例外：`Restart=` / `Group=` |
| [`decisions/ADR-0009-registration-is-a-root-unit.md`](decisions/ADR-0009-registration-is-a-root-unit.md) | 注册由 root 一次性单元执行 |
| [`decisions/ADR-0010-run-user-owns-path-templates.md`](decisions/ADR-0010-run-user-owns-path-templates.md) | `{home}` / `{desktop}` 按运行账号展开 |
| [`decisions/ADR-0011-zipcrypto-not-aes.md`](decisions/ADR-0011-zipcrypto-not-aes.md) | zip 密码用 ZipCrypto |
| [`decisions/ADR-0012-remote-uninstall-authorization.md`](decisions/ADR-0012-remote-uninstall-authorization.md) | 远程卸载授权模型 |
| [`decisions/ADR-0013-install-policy-defaults.md`](decisions/ADR-0013-install-policy-defaults.md) | 安装策略三条的默认值 |
| [`decisions/ADR-0014-config-must-prove-it-is-read.md`](decisions/ADR-0014-config-must-prove-it-is-read.md) | 配置项须有测试证明被读取 |
| [`decisions/ADR-0015-server-announce.md`](decisions/ADR-0015-server-announce.md) | 主动通告只作线索，切换前挑战应答 |
| [`decisions/ADR-0016-builtin-judge.md`](decisions/ADR-0016-builtin-judge.md) | 自带评测：写 `judge_result/`、独立评测机、isolate 沙箱 |
| [`decisions/ADR-0017-problem-format-import.md`](decisions/ADR-0017-problem-format-import.md) | 题目配置导入导出：折算成现有数据包、只加 IO 文件名两列 |
| [`decisions/ADR-0018-multi-roster-binding.md`](decisions/ADR-0018-multi-roster-binding.md) | 一机绑多份名单：按场次名单取人、同名建议 |
| [`decisions/ADR-0019-cloud-machine-config.md`](decisions/ADR-0019-cloud-machine-config.md) | 机器配置由管理端云控：随心跳下发、不随包更新 |
| [`decisions/ADR-0020-server-self-update.md`](decisions/ADR-0020-server-self-update.md) | 服务端自更新：默认开启、比赛过程中暂停、来源与镜像 |
| [`decisions/ADR-0021-native-format-v3.md`](decisions/ADR-0021-native-format-v3.md) | 原生格式版本 3：子任务依赖、计分方式、栈限制与题面附件 |
| [`decisions/ADR-0022-site-backup.md`](decisions/ADR-0022-site-backup.md) | 整站备份：内容共用一份、含密钥、恢复只走命令行 |
| [`decisions/ADR-0023-windows-contestant-machines.md`](decisions/ADR-0023-windows-contestant-machines.md) | Windows 考试机：自带 Python、选手账号运行、计划任务代替 systemd |
| [`decisions/ADR-0024-admin-login.md`](decisions/ADR-0024-admin-login.md) | 管理端登录：本机免密、记住设备、过网前加密，不做手机验证码 |
| [`decisions/ADR-0025-rename-algogauge.md`](decisions/ADR-0025-rename-algogauge.md) | 改名“算衡 AlgoGauge”，包名与协议标识保留 `syncoj` |
| [`decisions/ADR-0026-rename-config-env-token.md`](decisions/ADR-0026-rename-config-env-token.md) | 配置目录、环境变量、令牌前缀改名，旧的怎么接 |
| [`decisions/ADR-0027-rename-directories.md`](decisions/ADR-0027-rename-directories.md) | 程序与数据目录改名，怎么搬、搬不成怎么退回 |

## 文档之间的关系

```text
README.md                 入口 + 启动命令
DESIGN.md                 § 编号 → docs/design/*.md 映射表
CHANGELOG.md              各版本更新内容
docs/README.md            本页
├── quickstart.md         教师：第一次用
├── exam-day.md           教师：考前、考中、考后
├── judge.md              自带评测
├── install-agent.md      装机
├── operate.md            运维
├── report-bug.md         报告 Bug
├── release.md            维护者：发布
├── style.md              文档规范
├── site-kit.md           项目介绍与素材
├── images/               界面截图（模拟数据）
├── en/                   英文版（根目录另有 README.en.md）
├── reference/            字段与约定（改代码同步改）
├── design/               现状设计
└── decisions/            ADR
```

## 仓库结构

```text
algogauge/
├── DESIGN.md                 § 编号映射表
├── CHANGELOG.md              各版本更新内容（Release 说明与「系统更新」界面都用它）
├── docs/                     见上
├── server/                   服务端（FastAPI + SQLite WAL）
│   ├── syncoj_server/        含 judging/（algogauge-judge 评测机）
│   ├── tools/                dump_openapi.py、parallel_tests.py
│   └── tests/
├── agent/                    Agent（Python 3.8 零依赖）
│   ├── syncoj_agent/
│   ├── packaging/            install.py（入口）/ syncoj_install/（安装器）/ build_bundle.py / bootstrap.sh / bootstrap.ps1
│   ├── tools/                py38 门禁、协议 fixture 生成
│   └── tests/
├── scripts/                  check.py（检查步骤）、check.sh / check.ps1、release.py、rehearse_update.py（升级演练）、collect_licenses.py、smoke_systemd245.py
└── web/                      管理界面（Vue3 + TS + Vite + Element Plus）
    ├── src/api/              client、资源声明、生成的类型
    ├── src/composables/      useList / useMutation
    ├── src/components/       页面外壳、表格、确认对话框
    ├── src/views/            页面
    └── openapi.json          由 server/tools/dump_openapi.py 导出（入库）
```

开发环境、检查与硬规则 → 见 [`../CONTRIBUTING.md`](../CONTRIBUTING.md)；里程碑与推迟的事 → 见 [`design/08-milestones-and-open.md`](design/08-milestones-and-open.md)。
