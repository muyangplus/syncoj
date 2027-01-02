# 项目介绍与素材

给项目主页和介绍文章用：图标、截图与中英文功能介绍。截图是什么画面、对应哪个版本 → 见 [`README.md`](README.md)的截图清单。

- 引用图片时用带提交号或版本标签的地址，不要用分支名：分支上的文件会改名、重截。
- 界面只有中文，截图没有英文版。

## 图标

[`web/src/assets/logo.svg`](../web/src/assets/logo.svg)：64 画布，圆角蓝底，白色仪表盘，一个黄点。

## 功能与截图

截图都在 `docs/images/`，文件名加 `-light.png`（浅色）或 `-dark.png`（深色）。电脑画面 2560×1600，手机画面 780×1688。

| 功能 | 截图 | 从哪个版本开始有 |
|---|---|---|
| 一场考试的八步进度 | `dashboard` | 0.13.0 及以前 |
| 自动收代码 | `files` | 0.13.0 及以前 |
| 下发文件 | `deploys` | 0.13.0 及以前 |
| 开考前检查 | `preflight` | 0.7.0 |
| 座位图 | `seats` | 0.8.0 |
| 远程操作考试机 | `machine-actions` | 0.14.0 |
| 自带评测 | `judge` | 0.13.0 及以前 |
| 评测机环境管理 | `judge-environment` | 0.10.0 |
| 成绩矩阵 | `scores` | 0.13.0 及以前 |
| 统计与排名 | `score-stats` | 0.7.0 |
| 考生页 | `player`、`phone-player` | 0.13.0 及以前 |
| 考生页设置 | `player-settings` | 0.15.0 |
| 访问令牌的 20 项权限 | `access-tokens` | 0.16.0 |

## 中文介绍

**一句话**：考场用的在线同步评测系统，自动回收考试机上的代码、下发文件，考完评测并汇总成绩。

- **自动收代码**：考试机在后台上传选手保存的代码，按选手和题目归好，保留历史版本。选手不用提交。
- **下发文件**：题面、样例、公告一次发到全场或指定选手，逐台显示进度；题面可以加密，开考再发密码。
- **看得见全场**：开考前检查列出离线、没配对、磁盘不足的机器；考试中用座位图看谁有异常。
- **远程操作**：在一批考试机上打开考生页、启动已安装的程序，取回调试信息。不能执行任意命令。
- **自带评测**：沙箱里评 C、C++、Python 3、Java、Kotlin；评测机的编译环境在网页上安装和更新。也可以用 LemonLime、Arbiter 评测，成绩自动读回。
- **成绩与讲评**：成绩矩阵、统计与排名、代码相似度、跨场次汇总、打印成绩单，可以公布给考生自己查。
- **考生页**：倒计时、公告、下发的文件和成绩，手机也能看；显示什么、按什么顺序由教师定。
- **对外接口**：访问令牌有 20 项权限，按场次限定范围；改成绩、删除这类重要操作要二次确认。
- **装在哪**：服务端 Python 3.8+；考试机 NOI Linux 2.0、Ubuntu 22.04 / 24.04 / 26.04、64 位 Windows 10 及以后；评测机 Linux 或 Windows。Apache-2.0 开源。

## 英文介绍

**In one sentence**: AlgoGauge runs programming contests in an exam room: it collects code from the contestant machines, sends files to them, then judges the code and gathers the scores.

- **Automatic code collection**: each contestant machine uploads saved code in the background, sorted by contestant and problem, with earlier versions kept. Contestants do not submit anything.
- **File delivery**: send statements, samples and announcements to everyone or to chosen contestants, with progress for each machine. Statements can be encrypted and the password released at the start.
- **The whole room at a glance**: the pre-exam check lists machines that are offline, unpaired or short of disk; during the contest, the seat map shows who has a problem.
- **Remote actions**: open the contestant page or an installed program on a group of machines, and fetch diagnostics. Arbitrary commands cannot be run.
- **Built-in judging**: C, C++, Python 3, Java and Kotlin in a sandbox, with compilers installed and updated from the web page. LemonLime and Arbiter also work; their scores are read back automatically.
- **Scores and review**: score matrix, statistics and ranking, code similarity, totals across contests and printed score sheets. Scores can be published for contestants to look up.
- **Contestant page**: countdown, announcements, delivered files and scores, on phones too. The teacher chooses what appears and in what order.
- **API access**: access tokens with 20 permissions, limited to chosen contests; important operations such as changing scores or deleting need a second confirmation.
- **Where it runs**: server on Python 3.8+; contestant machines on NOI Linux 2.0, Ubuntu 22.04 / 24.04 / 26.04 or 64-bit Windows 10 and later; judge workers on Linux or Windows. Open source under Apache-2.0. The interface is in Chinese only.

## 要写明的限制

- 考试机：Ubuntu 在容器里测过，Windows 在 Windows Server 上测过，都没有在机房真机上实测。
- 远程操作：Windows 真机和各种 Linux 桌面环境没有实测。
