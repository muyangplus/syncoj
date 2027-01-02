# 算衡 AlgoGauge 技术方案

本文件只有「§ 编号 → 设计文档」映射表；正文在 [`docs/design/`](docs/design/)。

| 写法 | 指向 |
|---|---|
| `DESIGN.md §X.Y` | 下表 §X.Y 所在的设计文档，编号与 `docs/design/<文件> §X.Y` 相同 |
| 改某一节之前 | 先读对应 ADR（[`docs/decisions/`](docs/decisions/)） |

## 顶层章节

| § | 文件 |
|---|---|
| §0 已锁定决策 | [`docs/design/00-decisions.md`](docs/design/00-decisions.md) |
| §1 架构总览 | [`docs/design/01-architecture.md`](docs/design/01-architecture.md) |
| §2 核心协议 `tick` | [`docs/design/02-tick-protocol.md`](docs/design/02-tick-protocol.md) |
| §3 客户端 Agent | [`docs/design/03-agent.md`](docs/design/03-agent.md) |
| §4 服务端 | [`docs/design/04-server.md`](docs/design/04-server.md) |
| §5 接口约定与前端 | [`docs/design/05-api-and-frontend.md`](docs/design/05-api-and-frontend.md) |
| §6 安全 | [`docs/design/06-security.md`](docs/design/06-security.md) |
| §7 运维与装机 | [`docs/design/07-ops-and-install.md`](docs/design/07-ops-and-install.md) |
| §8 里程碑 / §9 待补信息 / §10 待办 | [`docs/design/08-milestones-and-open.md`](docs/design/08-milestones-and-open.md) |
| §11 服务端主动通告 | [`docs/design/09-server-announce.md`](docs/design/09-server-announce.md) |
| §12 自带沙箱评测 | [`docs/design/10-builtin-judge.md`](docs/design/10-builtin-judge.md) |
| §13 成绩分析（统计与排名、代码相似度比对、公布与汇总） | [`docs/design/11-score-analysis.md`](docs/design/11-score-analysis.md) |

## 小节（代码与注释中有引用的）

| § | 文件 |
|---|---|
| §3.1 零第三方依赖 | [`docs/design/03-agent.md`](docs/design/03-agent.md) |
| §3.2 主循环 | [`docs/design/03-agent.md`](docs/design/03-agent.md) |
| §3.3 扫描与上传 | [`docs/design/03-agent.md`](docs/design/03-agent.md) |
| §3.4 注册、“永久配对”与“快照还原自愈” | [`docs/design/03-agent.md`](docs/design/03-agent.md) |
| §3.5 systemd unit | [`docs/design/03-agent.md`](docs/design/03-agent.md) |
| §3.6 Python 3.8 兼容清单 / §3.7 诊断回传 | [`docs/design/03-agent.md`](docs/design/03-agent.md) |
| §4.1 目录布局 / §4.2 数据模型 / §4.3 写入策略 / §4.4 评测结果回写 | [`docs/design/04-server.md`](docs/design/04-server.md) |
| §4.5 代码归题与目录约定 / §4.6 注册与配对 / §4.7 名单 / §4.8 库结构演进 / §4.9 场次归档 / §4.10 个别选手延时 / §4.11 换机恢复代码 / §4.12 复制场次 / §4.13 开考前检查 / §4.14 手工补交代码 / §4.15 座位图 / §4.16 从其他场次选题 / §4.17 考后清理考试机 / §4.18 选手删掉的代码 / §4.19 导入其他评测系统的成绩表 | [`docs/design/04-server.md`](docs/design/04-server.md) |
| §5.1 契约测试 / §5.2 信封与错误体 / §5.3 前端架构 / §5.4 删除语义 | [`docs/design/05-api-and-frontend.md`](docs/design/05-api-and-frontend.md) |
| §5.5 下发资产不解压 / §5.6 两个免登录页面 / §5.7 公开端口 / §5.8 定时下发 | [`docs/design/05-api-and-frontend.md`](docs/design/05-api-and-frontend.md) |
| §6.1 签名算法 / §6.2 信任边界的现状 / §6.3 管理端登录 / §6.4 对外访问令牌 / §6.5 禁止嵌入 | [`docs/design/06-security.md`](docs/design/06-security.md) |
| §7.1 密钥从哪来 / §7.2 发布当前版本 / §7.2.1 安装策略 | [`docs/design/07-ops-and-install.md`](docs/design/07-ops-and-install.md) |
| §7.3 机器怎么知道服务端在哪 / §7.4 远程卸载 / §7.5 发布（CD） / §7.6 服务端自更新 / §7.7 整站备份与恢复 / §7.8 服务端磁盘余量 / §7.9 异常通知 / §7.10 Windows 考试机 / §7.11 部署到公网 / §7.12 远程操作考试机 | [`docs/design/07-ops-and-install.md`](docs/design/07-ops-and-install.md) |
| §10.4 被明确否决的想法 / §10.5 推迟的事 | [`docs/design/08-milestones-and-open.md`](docs/design/08-milestones-and-open.md) |
| §12.5 评测语义 / §12.8 题目配置导入导出 / §12.9 版本历史、自动评测与分数变化 / §12.10 评测机管理 / §12.11 风险标注与筛选 / §12.12 智能自动评测 / §12.13 题型 / §12.14 部分分与 checker 协议 / §12.15 评测侧工作目录与双进程交互 / §12.16 评测状态 / §12.17 代码版本对比 / §12.18 标程验题 / §12.19 Python 3、Java、Kotlin / §12.20 评测提速 / §12.21 按题调语言设置 / §12.22 评测环境管理 / §12.23 略微超时自动重测 / §12.24 服务端换了地址时评测机怎么找回来 | [`docs/design/10-builtin-judge.md`](docs/design/10-builtin-judge.md) |
| §13.1 成绩统计与排名 / §13.2 代码相似度比对 / §13.3 考生查成绩 / §13.4 跨场次汇总 / §13.5 打印成绩单 | [`docs/design/11-score-analysis.md`](docs/design/11-score-analysis.md) |

`design/` 记现状，ADR 记否决的方案与代价；§0 每行指向对应 ADR。
操作步骤：[`docs/quickstart.md`](docs/quickstart.md)、[`docs/exam-day.md`](docs/exam-day.md)、[`docs/install-agent.md`](docs/install-agent.md)、[`docs/judge.md`](docs/judge.md)、[`docs/operate.md`](docs/operate.md)。文档总入口：[`docs/README.md`](docs/README.md)。
