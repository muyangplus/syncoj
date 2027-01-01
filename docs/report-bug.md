# 报告 Bug

给用算衡时遇到问题的人：报之前看什么、怎么取信息、报到哪。想改代码 → 见 [`../CONTRIBUTING.md`](../CONTRIBUTING.md)。

考试正在进行时先保住考试：换机器、延时、补交代码 → 见 [`exam-day.md`](exam-day.md)；结束后再报。

## 报到哪

| 情况 | 去处 |
|---|---|
| 功能不工作、结果不对、文档写错 | [报告 Bug](https://github.com/muyangplus/algogauge/issues/new?template=bug.yml) |
| 缺一个功能、某处不顺手 | [提建议](https://github.com/muyangplus/algogauge/issues/new?template=feature.yml) |
| 能绕过登录、读到别人的代码或密钥等安全问题 | [私密报告](https://github.com/muyangplus/algogauge/security/advisories/new)，不开公开 issue → 见 [`../SECURITY.md`](../SECURITY.md) |

## 报之前

1. 查排障表：机器连不上、没心跳看 [`operate.md`](operate.md)「心跳停了怎么排查」，装 Agent 看 [`install-agent.md`](install-agent.md)，评测看 [`judge.md`](judge.md)。
2. 看 [`../CHANGELOG.md`](../CHANGELOG.md)：比你新的版本里可能已经修好。
3. 搜[已有的 issue](https://github.com/muyangplus/algogauge/issues?q=is%3Aissue)，有同样的就在下面补充你的情况。

## 取信息

1. 管理端右上角头像 →「复制诊断信息」。内容是版本、环境、更新设置与各类计数，不含人名、场次名与地址。管理端打不开时，写算衡版本、操作系统与 Python 版本。
2. 按出问题的地方取日志，截出事前后的几十行：

   | 哪里出问题 | 日志 |
   |---|---|
   | 服务端 | 运行 `algogauge-server serve` 的窗口；装成 systemd 服务的用 `journalctl -u algogauge-server -n 100 --no-pager` |
   | 考试机 | `journalctl -u algogauge-agent -n 100 --no-pager` 与 `/var/lib/algogauge/agent.log` |
   | 考试机注册不上 | `journalctl -u algogauge-agent-enroll.service -n 100 --no-pager` |
   | 本机评测机 | 数据目录下的 `logs/judge-local.log` |
   | Linux 评测机 | `journalctl -u algogauge-judge -n 100 --no-pager` |
   | Windows 评测机 | `%ProgramData%\AlgoGauge\judge\judge.log` |
   | 管理端或考生页的界面 | 浏览器按 F12，「Console」里的红色报错 |

3. 写下从哪个页面开始、依次点了什么、期望什么、实际看到什么。能重复出现的写清每次都有还是偶尔有。

## 贴出去之前

⚠️ issue 是公开的，发出后就算删掉也可能已经被别人看到。先去掉这些：

- 选手的姓名、考号、代码；截图里的名单与成绩。
- 密码、访问令牌、配对码、注册密钥，以及 `.key/` 里的任何文件。
- 还没考的题面与数据。
- 不想公开的服务器地址与机器名。

复现要用到数据的，另造一份小的，不传考场上的原件。
