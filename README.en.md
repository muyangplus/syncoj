<h1 align="center"><img alt="" src="web/src/assets/logo.svg" width="96"><br>AlgoGauge (算衡)</h1>

<p align="center"><a href="https://github.com/muyangplus/algogauge/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/muyangplus/algogauge?label=release&color=2F80ED"></a> <a href="https://github.com/muyangplus/algogauge/actions/workflows/check.yml?query=branch%3Adev"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/muyangplus/algogauge/check.yml?branch=dev&label=CI"></a> <a href="LICENSE"><img alt="License" src="https://img.shields.io/github/license/muyangplus/algogauge?label=license"></a></p>

<p align="center"><a href="README.md">中文</a> | <b>English</b> | <a href="https://www.muyangplus.top/projects/algogauge/">Project page (Chinese)</a></p>

AlgoGauge, formerly SyncOJ, runs programming contests in an exam room: it collects code from the contestant machines, sends files to them, then judges the code and gathers the scores. The user interface is in Chinese only; the English docs [explain each label](docs/en/README.md#interface-labels).<br><br><picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png"><img alt="Dashboard: how far a contest has got in eight steps" src="docs/images/dashboard-light.png" width="900"></picture>

## Components

| Component | What it does | Where it runs |
|---|---|---|
| Server `algogauge-server` | Contests, rosters, file transfer and scores; the admin interface and the contestant page | One machine on the exam room network, Python 3.8+ |
| Contestant machine agent | Uploads code and receives files in the background; does not judge | Every contestant machine: NOI Linux 2.0, Ubuntu 22.04 / 24.04 / 26.04, or 64-bit Windows 10 and later |
| Judge worker `algogauge-judge` (optional) | Compiles and runs the code, and returns the results to the server | One or more Linux / Windows machines; can share the server's machine (Linux) |

Without a judge worker, use LemonLime or Arbiter to judge the code the server has collected. The server reads those scores back as well.

## Installation

Download `algogauge-<version>.tar.gz` from [Releases](https://github.com/muyangplus/algogauge/releases/latest) and run on the server machine:

```bash
tar -xzf algogauge-<version>.tar.gz && cd algogauge-<version>
python3 -m venv .venv && .venv/bin/pip install -e server
.venv/bin/algogauge-server init
.venv/bin/algogauge-server serve --host 0.0.0.0
```

Open `http://<server IP>:8000`, sign in as `admin` with the password printed by `init`, then install the other components:

- **Contestant machines**: 「快捷操作」 (Quick actions) → 「装机命令」 (Install command); copy the command and run it on each machine.
- **Judge workers**: 「评测」 (Judging) → 「评测机」 (Judge workers) → 「添加评测机」 (Add worker); copy the command and run it on the judge machine.
- Windows servers, installing from source, starting at boot → see [Deployment](docs/en/operate.md#deployment).

## Documentation

Teachers: [quick start](docs/en/quickstart.md) · [exam day](docs/en/exam-day.md) · [judging](docs/en/judge.md). Setup and operations: [contestant machines](docs/en/install-agent.md) · [server](docs/en/operate.md). Connecting another program: [integration API](docs/en/reference/integration-api.md). Everything else: [docs index](docs/en/README.md).

[Report a bug](docs/en/report-bug.md) · [Contributing](CONTRIBUTING.md) (Chinese) · [Security](SECURITY.md) (Chinese) · [Changelog](CHANGELOG.md) (Chinese) · License: [Apache-2.0](LICENSE) · If AlgoGauge helps you run an exam, a star is welcome.
