# SyncOJ — Online Sync Judge

[中文](README.md) | **English**

SyncOJ runs programming contests in an exam room. A silent agent on each contestant machine collects source code and receives files. The server stores the code in `source/<contest>/<player number>/`, where LemonLime, Arbiter or the built-in sandboxed judge (`syncoj-judge`) scores it, and then reads the scores back.

| Part | Runs on |
|---|---|
| Contestant machines | NOI Linux 2.0 (Ubuntu 20.04, systemd 245, Python 3.8.10) |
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
| Connect another program | [`docs/en/reference/integration-api.md`](docs/en/reference/integration-api.md) |

The remaining documents are in Chinese: protocol and formats in [`docs/reference/`](docs/reference/), design in [`docs/design/`](docs/design/), decisions in [`docs/decisions/`](docs/decisions/), [contributing](CONTRIBUTING.md) and [security](SECURITY.md).

License: [Apache-2.0](LICENSE).
