<h1 align="center"><img alt="" src="web/src/assets/logo.svg" width="96"><br>算衡 AlgoGauge</h1>

<p align="center"><a href="https://github.com/muyangplus/algogauge/releases/latest"><img alt="正式版" src="https://img.shields.io/github/v/release/muyangplus/algogauge?label=%E6%AD%A3%E5%BC%8F%E7%89%88&color=2F80ED"></a> <a href="https://github.com/muyangplus/algogauge/actions/workflows/check.yml?query=branch%3Adev"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/muyangplus/algogauge/check.yml?branch=dev&label=CI"></a> <a href="LICENSE"><img alt="许可证" src="https://img.shields.io/github/license/muyangplus/algogauge?label=%E8%AE%B8%E5%8F%AF%E8%AF%81"></a></p>

<p align="center"><b>中文</b> | <a href="README.en.md">English</a> | <a href="https://www.muyangplus.top/projects/algogauge/">项目主页</a></p>

考场用的在线同步评测系统（原名 SyncOJ）：自动回收考试机上的代码、下发文件，考完评测并汇总成绩。<br><br><picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png"><img alt="工作台：一场考试的八步各到哪了" src="docs/images/dashboard-light.png" width="900"></picture>

## 组成

| 组件 | 负责 | 装在哪 |
|---|---|---|
| 服务端 `algogauge-server` | 场次、名单、收发文件、成绩；教师用的管理端和考生页 | 考场内网的一台机器，Python 3.8+ |
| 考试机 Agent | 在后台上传代码、接收下发的文件；不评测 | 每台考试机，NOI Linux 2.0、Ubuntu 22.04 / 24.04 / 26.04 或 Windows 10 及以后（64 位） |
| 评测机 `algogauge-judge`（可选） | 编译、运行代码并把结果交回服务端 | 一台或多台 Linux / Windows 机器，可以与服务端同机（Linux） |

不装评测机时，用 LemonLime 或 Arbiter 评测服务端收到的代码，成绩同样由服务端读回。

## 安装

从 [Releases](https://github.com/muyangplus/algogauge/releases/latest) 下载 `algogauge-<版本>.tar.gz`，在服务端机器上执行：

```bash
tar -xzf algogauge-<版本>.tar.gz && cd algogauge-<版本>
python3 -m venv .venv && .venv/bin/pip install -e server
.venv/bin/algogauge-server init
.venv/bin/algogauge-server serve --host 0.0.0.0
```

浏览器打开 `http://<服务端IP>:8000`，用 `admin` 和 `init` 打印的密码登录，再装其余组件：

- **考试机**：「快捷操作」→「装机命令」，复制命令到考试机上执行。
- **评测机**：「评测」→「评测机」→「添加评测机」，复制命令到评测机上执行。
- Windows 服务端、从源码安装、开机自启 → 见 [`docs/operate.md`](docs/operate.md)「部署」。

## 文档

教师：[快速上手](docs/quickstart.md) · [考试当天](docs/exam-day.md) · [评测](docs/judge.md)。装机与运维：[考试机](docs/install-agent.md) · [服务端](docs/operate.md)。其余 → 见[文档地图](docs/README.md)。

[报告 Bug](docs/report-bug.md) · [参与开发](CONTRIBUTING.md) · [安全](SECURITY.md) · [更新日志](CHANGELOG.md) · 许可证 [Apache-2.0](LICENSE) · 考场上帮到你的话，欢迎点个 Star。
