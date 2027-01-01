# AlgoGauge documentation (English)

[中文](../README.md) | **English**

| I am | I want to | Read |
|---|---|---|
| A teacher | Run a first contest from start to finish | [`quickstart.md`](quickstart.md) |
| A teacher | Prepare a contest, deal with problems during it, wrap up afterwards | [`exam-day.md`](exam-day.md) |
| A teacher | Score with the built-in judge, import problem packages | [`judge.md`](judge.md) |
| Setting up machines | Install the agent, build an image, uninstall, troubleshoot | [`install-agent.md`](install-agent.md) |
| Running the server | Deploy, update, back up, troubleshoot | [`operate.md`](operate.md) |
| Anyone with a problem | Report a bug: what to collect and where to send it | [`report-bug.md`](report-bug.md) |
| Connecting a program | Use the stable API with an access token | [`reference/integration-api.md`](reference/integration-api.md) |

The Chinese documents are the source; the English ones follow them section by section. If the two disagree, the Chinese one is right. Please report it.

Only in Chinese: the agent protocol, score and problem package formats ([`../reference/`](../reference/)), the design ([`../design/`](../design/)), decision records ([`../decisions/`](../decisions/)), releasing AlgoGauge ([`../release.md`](../release.md)) and the writing guide ([`../style.md`](../style.md)).

## Terms

| Term | Chinese | Meaning |
|---|---|---|
| Contest | 场次 | One exam in the system |
| Contestant | 选手 / 考生 | A person taking the exam |
| Player number | 考号 / 准考证号 / 选手编号 | The number that identifies a contestant in a roster. All three Chinese names mean the same thing |
| Roster | 名单 | A reusable list of people |
| Contestant machine | 考试机 | A computer in the exam room, running the agent |
| Judge worker | 评测机 | A machine running `algogauge-judge` |
| Data package | 数据包 | A zip of test cases for one problem |
| Reference solution | 标程 | The setter's own correct program |
| Pairing | 配对 | Linking a machine to a person in a roster |
| Contestant page | 考生页 | The page contestants open in their browser |

## Interface labels

The interface is in Chinese. The documents write a label as 「评测」 (Judging): the exact text on screen, then its meaning.

| Label | Meaning | Label | Meaning |
|---|---|---|---|
| 工作台 | Dashboard | 场次管理 | Contests |
| 名单库 | Rosters | 机器配对 | Machine pairing |
| 文件下发 | File delivery | 开考前检查 | Pre-exam check |
| 选手状态 | Contestant status | 座位图 | Seat map |
| 代码台账 | Collected code | 评测 | Judging |
| 成绩 | Scores | 考后清理 | Post-exam cleanup |
| Agent 发布 | Agent releases | 审计日志 | Audit log |
| 快捷操作 | Quick actions | 系统更新 | System update |
| 设置 | Settings | 更多 | More |
| 保存 | Save | 取消 | Cancel |
| 删除 | Delete | 重试 | Retry |
| 筹备中 | Draft | 进行中 | Running |
| 已封榜 | Frozen | 已结束 | Ended |
| 已归档 | Archived | 复制 | Copy |
| 远程操作 | Remote actions | 考生页设置 | Contestant page settings |
| 访问令牌 | Access tokens | 环境管理 | Judge environments |
