# SyncOJ — Online Sync Judge

<p align="center"><a href="https://github.com/muyangplus/syncoj/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/muyangplus/syncoj?label=release&color=2F80ED"></a> <a href="https://github.com/muyangplus/syncoj/releases"><img alt="Pre-release" src="https://img.shields.io/github/v/release/muyangplus/syncoj?include_prereleases&label=pre-release&color=6C5CE7"></a> <a href="https://github.com/muyangplus/syncoj/releases"><img alt="Downloads" src="https://img.shields.io/github/downloads/muyangplus/syncoj/total?label=downloads"></a></p>
<p align="center"><a href="https://github.com/muyangplus/syncoj/actions/workflows/check.yml?query=branch%3Adev"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/muyangplus/syncoj/check.yml?branch=dev&label=CI"></a> <a href="https://github.com/muyangplus/syncoj/actions/workflows/release.yml"><img alt="Release build" src="https://img.shields.io/github/actions/workflow/status/muyangplus/syncoj/release.yml?label=release%20build"></a> <a href="LICENSE"><img alt="License" src="https://img.shields.io/github/license/muyangplus/syncoj?label=license"></a> <a href="https://github.com/muyangplus/syncoj/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/muyangplus/syncoj/main?label=last%20commit"></a></p>
<p align="center"><img alt="NOI Linux" src="https://img.shields.io/badge/NOI_Linux-2.0-E95420?logo=ubuntu&logoColor=white"> <img alt="systemd" src="https://img.shields.io/badge/systemd-245-30D475?logo=linux&logoColor=white"> <img alt="Python" src="https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white"> <a href="docs/en/judge.md"><img alt="Judge workers" src="https://img.shields.io/badge/judge_workers-Linux_%7C_Windows-2F80ED"></a> <a href="docs/en/judge.md"><img alt="Sandbox" src="https://img.shields.io/badge/sandbox-isolate_%7C_rlimit_%7C_winjob-6C5CE7"></a> <a href="docs/en/judge.md"><img alt="Languages" src="https://img.shields.io/badge/languages-C%2FC%2B%2B_%7C_Python_%7C_Java_%7C_Kotlin-00599C"></a> <a href="docs/en/README.md"><img alt="Docs" src="https://img.shields.io/badge/docs-%E4%B8%AD%E6%96%87_%7C_English-30A46C"></a></p>
<p align="center"><img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-0.100%2B-009688?logo=fastapi&logoColor=white"> <img alt="SQLAlchemy" src="https://img.shields.io/badge/SQLAlchemy-2-D71F00?logo=sqlalchemy&logoColor=white"> <img alt="SQLite" src="https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white"> <img alt="Vue" src="https://img.shields.io/badge/Vue-3-4FC08D?logo=vuedotjs&logoColor=white"> <img alt="TypeScript" src="https://img.shields.io/badge/TypeScript-5-3178C6?logo=typescript&logoColor=white"> <img alt="Vite" src="https://img.shields.io/badge/Vite-5-646CFF?logo=vite&logoColor=white"> <img alt="Element Plus" src="https://img.shields.io/badge/Element_Plus-2-409EFF?logo=element&logoColor=white"></p>

[中文](README.md) | **English**

SyncOJ runs programming contests in an exam room. A silent agent on each contestant machine collects source code and receives files. The server stores the code in `source/<contest>/<player number>/`, where LemonLime, Arbiter or the built-in sandboxed judge (`syncoj-judge`) scores it, and then reads the scores back.

| Part | Runs on |
|---|---|
| Contestant machines | NOI Linux 2.0 (Ubuntu 20.04, systemd 245, Python 3.8.10), Ubuntu 22.04 / 24.04 / 26.04, or 64-bit Windows 10 / 11 |
| Server | One machine on the same network, Python 3.8+. Admin port 8000; public port 80 (install page and contestant page) |

The user interface is in Chinese only. These docs quote each label as it appears on screen and add an English gloss; the full list is in [the English docs index](docs/en/README.md#interface-labels).

## Start the server

1. Get the code. Either download `syncoj-<version>.tar.gz` from [Releases](https://github.com/muyangplus/syncoj/releases) and unpack it (the web interface is already built), or `git clone` this repository and build the interface with `syncoj-server build-web`. The server checks at startup whether the build is out of date and tells you.
2. Install. The `-e` is required, because the server finds `web/dist` and `agent/` by directory:
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -e server
   ```
3. Initialise. This creates the database, the admin account, and the release signing key and shared enrolment key under `.key/`. Without a password, a random one is generated and printed:
   ```bash
   .venv/bin/syncoj-server init --admin-password <password>
   ```
4. Start. Set `--public-url` to an address the contestant machines can reach:
   ```bash
   .venv/bin/syncoj-server serve --host 0.0.0.0 --public-url http://<server IP>:8000
   ```
5. Open `http://<server IP>:8000` and sign in as `admin`. On Windows, use `.venv/Scripts/` instead of `.venv/bin/`. Data is stored in `runtime/server` by default; change it with `SYNCOJ_DATA_ROOT` or `--data-root`.

## Next steps

| To do | Document |
|---|---|
| First contest: create it, import the roster, pair machines, start | [`docs/en/quickstart.md`](docs/en/quickstart.md) |
| Prepare a contest, replace a machine, submit code by hand, clean up | [`docs/en/exam-day.md`](docs/en/exam-day.md) |
| Install the agent on contestant machines | [`docs/en/install-agent.md`](docs/en/install-agent.md) |
| Built-in judge, judge workers, importing problem packages | [`docs/en/judge.md`](docs/en/judge.md) |
| Deploy, update, back up, troubleshoot | [`docs/en/operate.md`](docs/en/operate.md) |
| Report a bug | [`docs/en/report-bug.md`](docs/en/report-bug.md) |
| Connect another program | [`docs/en/reference/integration-api.md`](docs/en/reference/integration-api.md) |

The remaining documents are in Chinese: protocol and formats in [`docs/reference/`](docs/reference/), design in [`docs/design/`](docs/design/), decisions in [`docs/decisions/`](docs/decisions/), [contributing](CONTRIBUTING.md) and [security](SECURITY.md).

License: [Apache-2.0](LICENSE).
