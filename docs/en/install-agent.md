# Installing the agent

[中文](../install-agent.md) | **English**

Operating systems for contestant machines:

| System | Status |
|---|---|
| NOI Linux 2.0 (Ubuntu 20.04) | The target system; every change is tested in a container of the same version |
| Ubuntu 22.04 / 24.04 / 26.04 | Every change is tested in containers; not tested on real machines or with a desktop session |
| Other Linux with systemd and Python 3.8+ | Not tested |
| 64-bit Windows 10 / 11 | Every change is tested on Windows Server; not tested on real machines → see "Windows contestant machines" |
| Systems that ship a Python older than 3.8, such as UOS 20 | Cannot be installed |

## Enrolment and pairing

```text
Install (root, once)        First boot                    Teacher
bootstrap.key ─credential─▶ 配对码.txt on the desktop ─code─▶ bound to a roster entry
```

| Item | Value |
|---|---|
| Shared enrolment key | `/etc/algogauge/bootstrap.key`, mode 0600, owned by root. Never put it in `agent.ini`, which contestants can read |
| Issue it | `algogauge-server bootstrap-key issue --out /etc/algogauge/bootstrap.key` (shown only once) |
| Machine credential (token) | Obtained at enrolment; used from then on to collect code, receive files, record scores and receive upgrades |
| Pairing code | Six digits, valid for 30 minutes, single use. Not a credential, and not used again after pairing |
| Paired with | A roster entry (a person). Afterwards the machine is recognised by `machine_uuid` |
| No need to pair again | Changing contests, reinstalling the system, restoring a snapshot, upgrading the agent |
| Pair again | Another person (reassigned or unbound), or the roster entry was deleted |

→ See [`../design/04-server.md`](../design/04-server.md) §4.6 and [ADR-0002](../decisions/ADR-0002-communication-and-identity.md) (Chinese).

### Machine states

| State | On the machine | What to do |
|---|---|---|
| Not paired | 「配对码.txt」 (pairing code) on the desktop | 「机器配对」 (Machine pairing) → 「配对」 (Pair) in that row, or 「按码配对」 (Pair by code) and enter the six digits |
| Paired, no contest | 「等待场次.txt」 (waiting for a contest) on the desktop | 「名单库」 (Rosters) → select the roster → 「应用到「<current contest>」」 (Apply to …) |
| Normal | Both files are gone and code is collected | — |

To read the pairing code:

```bash
python3 /opt/algogauge/current/run_agent.py --config /etc/algogauge/agent.ini --pair-code
```

### Restored snapshots and clones

| Situation | What the server does |
|---|---|
| The state directory was restored, `machine_uuid` is still there | Recognises the machine by `machine_uuid` and keeps the pairing. The machine must have been silent for the offline threshold (90 seconds by default); the enrolment unit retries by itself |
| `machine_uuid` is gone too, and the original machine is offline | Recognises it by hardware fingerprint (SMBIOS UUID) and keeps the pairing |
| Same fingerprint, but the original machine still sends heartbeats | Lists it as unpaired and shows a clone warning on the 「机器配对」 page |

## Installing (four entry points, one implementation)

The install page `http://<server>/install` gives you commands that already contain the server address. 「快捷操作」 (Quick actions) → 「装机命令」 (Install command) in the admin interface opens the same page.

```bash
# 1. Straight from the server (empty machine or small image)
sudo python3 install.py \
    --from-server --server http://10.0.0.1:8000 \
    --bootstrap-key <issued key> \
    --user student

# 2. Offline bundle inside an image
sudo python3 install.py \
    --bundle ./algogauge-agent-<version>.tar.gz \
    --sha256 <checksum> \
    --server http://10.0.0.1:8000 \
    --bootstrap-key <issued key> \
    --user student

# 3. Online bootstrap (the first command on an empty machine; without --server, uses the server that sent the script)
curl -fsSL http://10.0.0.1:8000/api/v1/agent/install/bootstrap.sh | sudo sh -s -- \
    --server http://10.0.0.1:8000 --bootstrap-key <issued key> --user student

# 4. Download from any URL
sudo python3 install.py \
    --download-url http://10.0.0.1/x/algogauge-agent-bundle.tar.gz \
    --sha256 <checksum copied from the admin interface> \
    --server http://10.0.0.1:8000 --user student

# Preview (no root, no changes, no network)
python3 install.py --from-server --server http://x --dry-run
```

### `install.py` options

| Option | Default | Description |
|---|---|---|
| `--bundle` / `--download-url` / `--from-server` / `--from-dir` | — | Where the package comes from: local tar.gz / URL / the version currently rolled out on the server / an unpacked directory |
| `--sha256` | empty | Checksum of the package |
| `--server` | `server.json` in the package, otherwise LAN discovery | If given, only this address is used. Discovery needs `--public-key` to verify the reply |
| `--no-discover` | off | No LAN discovery |
| `--discover-address` | broadcast | Ask this address directly instead |
| `--discover-timeout` | `1.5` seconds | How long to wait for a discovery reply |
| `--bootstrap-key` / `--bootstrap-key-file` | — | Shared enrolment key; order of precedence below |
| `--user` | `SUDO_USER`, otherwise the current user | Account the agent runs as; required when you run it directly as root |
| `--scan-root` | `{desktop}/{player_no}` | Directories to collect, separated by commas |
| `--scan-prefix` | `none` | Prefix for reported paths: `none` / `auto` / literal text |
| `--deploy-root` | `{desktop}` | Root directory for delivered files |
| `--ca-file` / `--insecure` | empty / off | Self-signed CA. `--insecure` skips certificate checks, so credentials can be read by someone in the middle |
| `--force-config` | off | Overwrite an existing `agent.ini`, losing manual changes |
| `--upgrade-mode` | policy in the package, otherwise `apply` | `off` / `stage` / `apply` |
| `--public-key` | — | Path of the release signing public key; signatures are checked only if given |
| `--prefix` / `--config-dir` / `--state-dir` / `--unit-dir` | `/opt/algogauge` / `/etc/algogauge` / `/var/lib/algogauge` / `/etc/systemd/system` | Layout |
| `--dry-run` / `--quiet` / `--skip-user` / `--skip-service` / `--skip-python-check` | off | Behaviour switches |
| `--uninstall` / `--yes` / `--keep-user` / `--keep-state` | off | Uninstalling, see “Uninstalling the agent” |

Where the shared enrolment key comes from, in order: `--bootstrap-key` > `--bootstrap-key-file` > `<repository>/.key/bootstrap.key` (if it exists) > the key already on the machine > the key inside the package. Leaving out `--bootstrap-key` when you install again does not affect the existing key or the enrolment unit.

`bootstrap.sh` knows `--server`, `--bootstrap-key`, `--scan-root`, `--deploy-root`, `--sha256`, `--uninstall`, `--yes`, `--dry-run`, `--keep-state` and `--keep-user`, and passes everything else to `install.py`.

### What is verified when installing from the server

The endpoints under `/api/v1/agent/install/*` need no authentication and serve only versions that have been **rolled out** → see [`../design/07-ops-and-install.md`](../design/07-ops-and-install.md) (Chinese).

| Release public key on the machine | What is checked |
|---|---|
| Yes (`--public-key`, or an installed machine) | sha256 and signature |
| No | Only sha256, against the server's record. The installer reports that no signature was checked and prints the checksum for you to compare with the admin interface |

Bootstrap with signature checking:

```bash
curl -fsSL http://10.0.0.1:8000/api/v1/agent/install/bootstrap.sh \
  | sudo RELEASE_PUBLIC_KEY=/path/to/release-key.pub.json sh -s -- \
    --server http://10.0.0.1:8000 --bootstrap-key <issued key> --user student
```

⚠️ With sha256 alone, a malicious server is not detected.

### Building an image

⚠️ If the agent has run on the master machine before you make the image, every clone shares one identity (`credential.json` and `machine_uuid`) and scores end up with the wrong person. The installer warns about leftover identity files and prints the command to remove them.

1. Install the agent. Do not start the service, and do not run `--once` or `--provision`.
2. If the agent has already run on the master, delete `credential.json` and `machine_uuid` from the state directory.
3. Make the image.
4. Deploy it to the machines.
5. On first boot, `algogauge-agent-enroll.service` creates a separate credential and `machine_uuid` for each machine.

## Windows contestant machines

64-bit Windows 10 or 11. The agent brings its own Python; it is not registered, does not change PATH, and contestants do not see it.

1. Sign in with the account contestants use in the exam (or note its name).
2. Open `http://<server>/install` in a browser, choose 「Windows」 and copy the install command.
3. Right-click Start, open PowerShell as administrator, paste and run:

   ```powershell
   $p = Join-Path $env:TEMP algogauge-agent.ps1; iwr -UseBasicParsing http://<server>/api/v1/agent/install/bootstrap.ps1 -OutFile $p; powershell -ExecutionPolicy Bypass -File $p
   ```

4. Check that 「Agent 以 … 运行」 (the agent runs as …) in the output names the contestant account; if not, run it again with `-User <account>`. Expected: 「配对码.txt」 (pairing code) appears on the contestant's desktop.

| Parameter | Default | Description |
|---|---|---|
| `-User` | The account signed in at the console | The account contestants sign in with; it must already exist |
| `-BootstrapKey` | — | Shared enrolment key; not needed when the release carries one |
| `-ScanRoot` | `{desktop}/{player_no}` | Directory to scan, such as `'D:\{player_no}'`; after installation change it for all machines under 「机器配对」 (Machine pairing) → 「云控配置」 (Remote configuration) |
| `-DeployRoot` | `{desktop}` | Root directory for delivered files |
| `-Server` | The server that sent the script | — |
| `-Bundle` / `-Installer` / `-PythonZip` | — | Offline installation: give all three files, the bundle, `install.py` and `python-3.13.7-embed-amd64.zip` |
| `-Uninstall` / `-Yes` / `-KeepState` | off | Uninstall / skip the confirmation / keep the credential and logs |

The server downloads Python the first time a machine asks for it and then passes it on. If the server has no internet access, put `python-3.13.7-embed-amd64.zip` (the Windows embeddable package from python.org) into `<data directory>/cache/python/` on the server.

| Location (under `C:\Program Files\AlgoGauge\agent\`) | Contents |
|---|---|
| `state\agent.log`, `state\crash.log` | Agent log; the reason when it fails to start |
| `log\enroll.log`, `log\admin.log`, `log\guard.log` | Last enrolment; upgrade and uninstall; rollback |
| `etc\` | `agent.ini` and the shared enrolment key (readable by administrators only) |

| Symptom | What to do |
|---|---|
| No pairing code on the desktop | The contestant account must be signed in; read `state\agent.log` and `state\crash.log` |
| The machine is not listed under 「机器配对」 | Read `log\enroll.log`; it retries every 5 minutes, or run `schtasks /run /tn "AlgoGauge Agent Enroll"` as administrator |
| `agent.ini` was edited by hand | Run `schtasks /end /tn "AlgoGauge Agent"` as administrator; the agent starts again within a minute |
| Antivirus software blocks it | Add `C:\Program Files\AlgoGauge` to the trusted locations |

⚠️ A contestant signed in as an administrator can change or stop the agent. Use a standard account for the exam.

⚠️ Before making an image, delete `state\credential.json`, `state\machine_uuid` and `etc\machine_uuid` as administrator; otherwise all clones share one identity. After deployment, run the install command once on every machine.

Installation, upgrade, rollback of a broken version and uninstallation are tested on Windows Server for every change. Real machines, starting at desktop sign-in and lab restore software have not been tested.

## Enrolment unit and service

| Unit | Runs as | Purpose |
|---|---|---|
| `algogauge-agent-enroll.service` | root, oneshot; enabled and run once during installation | Runs `/usr/lib/algogauge/install.py --provision` (the agent code shipped with the installer, not the code in the release directory): exchanges `/etc/algogauge/bootstrap.key` for a machine credential, writes it to the state directory and gives it to the agent's account. Retries up to 5 times, 30 seconds apart |
| `algogauge-agent.service` | the agent's account | Reads only the credential; waits if there is none; never reads the key |
| `algogauge-agent-admin.path` / `.service` | root | Handles upgrade switches and remote uninstall requests |

On machines installed before 0.15.0 the units are named `syncoj-agent*` (「SyncOJ Agent*」 on Windows). Run the install command again to switch to the names above; automatic upgrades do not rename them.

→ See [ADR-0009](../decisions/ADR-0009-registration-is-a-root-unit.md) (Chinese).

### The machine does not show up, or the service keeps restarting

1. Look at the status and the logs:

   ```bash
   systemctl status algogauge-agent-enroll.service --no-pager -l
   journalctl -u algogauge-agent-enroll.service -n 30 --no-pager
   journalctl -u algogauge-agent -n 30 --no-pager
   sudo tail -n 40 /var/lib/algogauge/agent.log
   ```

2. Fix the cause using the table below.
3. If you see `Start request repeated too quickly`, clear the limit:

   ```bash
   sudo systemctl reset-failed algogauge-agent
   sudo systemctl start algogauge-agent-enroll.service
   sudo systemctl start algogauge-agent
   ```

| Log | Cause | What to do |
|---|---|---|
| `HTTP 403 bootstrap_key_revoked` / `bootstrap_key_invalid` | The server does not accept the key on the machine (revoked, new database, another server) | 「机器配对」 → 「装机设置」 (Install settings): issue a new key → overwrite `/etc/algogauge/bootstrap.key` (0600, owned by root; the installer does not replace an existing key by default) → run the enrolment unit again |
| `HTTP 403 pairing_required` | The credential is valid but bound to nobody | 「机器配对」 → 「配对」 in that row |
| `Permission denied: '/etc/algogauge/agent.ini'` | A 0600 file left by an old installation and owned by another account | Run the installer again (it sets root:root 0644) → clear the limit |
| `注册被限速（… 秒后可重试）` | Many machines enrolling at once hit the server's rate limit | Wait the number of seconds shown |
| `扫描目录的父目录不存在: /root/...` | An old enrolment unit expanded paths with root's home directory | Upgrade. Workaround: `sudo HOME=/home/<agent account> … run_agent.py --provision` |
| Service running, quiet log, no ticks on the server | No credential, waiting for enrolment | Check `algogauge-agent-enroll.service` |

## Account

The agent runs as the contestant's login account, given with `--user` → see [`../design/03-agent.md`](../design/03-agent.md) (Chinese).

| Unit setting | Value |
|---|---|
| `ProtectHome` | Not set |
| `ReadWritePaths=` | `-/home/<agent account> <state directory> …`; every path starts with `-`, and the home directory is resolved to an absolute path during installation → see [ADR-0007](../decisions/ADR-0007-unit-path-whitelist.md) (Chinese) |
| `ProtectSystem` | `strict` |
| `agent.ini` | root:root, 0644: the agent's account can read but not change it |
| Files in the state directory | Owned by the agent's account, 0600; the installer checks this and warns |

## Directory layout

```text
Desktop/                       ← deploy_root = {desktop}
├── statements.pdf             ← empty target directory = the desktop itself
└── <player number>/           ← scan.roots = {desktop}/{player_no}
    ├── p1/p1.cpp              ← per-problem deliveries: target {player_no}/<problem>
    └── p2/p2.cpp
```

After changing paths, restart the service; no need to install again:

```bash
sudo systemctl restart algogauge-agent
journalctl -u algogauge-agent -n 30     # the first line shows the directories actually scanned
```

Placeholders, how `{desktop}` is detected and how to write `agent.ini` → see [`../design/04-server.md`](../design/04-server.md) §4.5 and [ADR-0010](../decisions/ADR-0010-run-user-owns-path-templates.md) (Chinese).

### Delivering files

| What | Target directory | Lands at |
|---|---|---|
| Statements, samples, instructions | Empty | `<Desktop>/statements.zip` |
| Attachments, extra data or templates for one problem | `{player_no}/<problem>` | `<Desktop>/<player number>/<problem>/data.zip` |
| Announcement | Any | As above, and shown on the contestant page |

| Action | Result |
|---|---|
| 「落点」 (Lands at) in a new delivery | A preview with the first contestant filled into the template |
| 「写考场公告」 (Write an announcement) → deliver | Creates `NOTICE.md`. The file name is not case-sensitive; with several, the last one delivered counts; without a delivery there is no announcement |
| 「编辑」 (Edit; `.txt`, `.md` and so on, at most 1 MB) | Copies already delivered are queued again and replaced at the next heartbeat. ⚠️ Editing during an exam replaces test data on the machines |
| Setting an 「结束时间」 (End time) for the contest | At that time it becomes 「已结束」 (Ended) and refuses uploads. The start is not automatic; leave it empty for no automatic end |
| Delivering a zip | Stored as it is, not unpacked. Send the password as an ordinary file, `password.txt` |

## Layout after installation

```text
/opt/algogauge/
├── releases/
│   ├── 0.1.0/                   one directory per version
│   │   ├── run_agent.py         ← systemd ExecStart
│   │   └── syncoj_agent/...
│   └── 0.1.1/...
└── current -> releases/0.1.1    symbolic link, switched atomically

/etc/algogauge/agent.ini            configuration (never overwritten if present)
/etc/algogauge/bootstrap.key        shared enrolment key
/etc/algogauge/release-key.pub.json trust anchor for upgrades
/var/lib/algogauge/                 credential, hash cache, log, partial downloads
/usr/lib/algogauge/                 code of the root admin unit
/etc/xdg/autostart/algogauge-desktop.desktop
                                 desktop helper: opens the contestant page and programs after login
```

⚠️ With a manual installation in a single directory, `upgrade.mode = apply` fails.

### Moving from the old directories

Machines installed before 0.17.0 use directories named `syncoj` (`/opt/syncoj`, `/etc/syncoj`, `/var/lib/syncoj`, `/usr/lib/syncoj`; on Windows `C:\Program Files\SyncOJ\agent`). They keep working and upgrading without a move. To switch to the new names, first build and roll out 0.17.0 or later under 「Agent 发布」 (Agent releases), then run the install command again outside a contest:

- The credential, pairing, key, log and your edits to `agent.ini` move along; no new pairing is needed.
- The old directories are deleted only after the agent runs steadily in the new ones. If it does not start, the machine goes back to the old directories, keeps running, and the install command reports an error. After a power cut, the next boot goes back by itself.
- Nothing moves while a contest is running, when disk space is short, or with `--skip-service`; the machine stays in the old directories and the command says why.
- Old paths in your own scripts, monitoring or antivirus exceptions are yours to change.

## Running the installer again

| Guarantee | Exception |
|---|---|
| An existing `agent.ini` is not overwritten | `--force-config` |
| The same version is not unpacked twice | — |
| The service is not restarted if program, configuration, units and key are unchanged | — |

## Building a bundle

```bash
python3 build_bundle.py                                             # creates dist/algogauge-agent-<version>.tar.gz
python3 build_bundle.py --verify-signature /etc/algogauge/release-key.pem   # also creates .sig
```

| Option | Description |
|---|---|
| `--out` | Output path |
| `--public-key` | Public key to include; `.key/release-key.pub.json` by default, if it exists |
| `--no-public-key` | Include no public key |
| `--server-url` | Written to `server.json` in the package |
| `--print-sha256-only` | Print only the sha256 |

The same content always produces a byte-identical package.

## Including the enrolment key in a release (optional)

「Agent 发布」 (Agent releases) → tick 「附带统一注册密钥」 (Include the shared enrolment key) when building. Off by default.

| Effect | Details |
|---|---|
| A new key is issued during the build | It is stored as `bootstrap.key` (0600) at the root of the package; the database keeps only its hash. The release entry shows it and lets you revoke it, which affects only machines not yet enrolled |
| Online installation needs no key | Once rolled out, `/api/v1/agent/install/*` serves it, and `bootstrap.sh` enrols without `--bootstrap-key` |
| Offline bundle or image | Sign in to the admin interface and download it |

⚠️ The install endpoints need no authentication. While such a version is rolled out, anyone who can reach the public port can obtain the key and enrol any number of machines. As soon as the machines are installed, revoke the key in the release entry or roll out a version without one.

## Advanced options when releasing

They travel with the package and are recorded in the installation log:

| Option | Default | Values |
|---|---|---|
| Overwrite the enrolment key already on the machine | Yes when 「附带统一注册密钥」 is ticked | The old key is backed up as `bootstrap.key.replaced-<timestamp>`, and the report shows the path |
| Upgrade mode | `apply` | `apply`: download, verify, switch, restart; `stage`: only download and verify; `off`: do not upgrade |

| Limit | What to do |
|---|---|
| Self-upgrade replaces only the program, not the configuration or the enrolment key | Change configuration under 「机器配对」 → 「云控配置」 (Central configuration); to change the key, run the installer again |
| The image has no release public key | The default `apply` falls back to `off` and says so. An explicit `apply` without a public key is an error → include `.key/release-key.pub.json` in the image |

## Reinstalling and uninstalling

To reinstall, run the installer again. It keeps `agent.ini`, the credential, the pairing and the key, and restarts the service only if the program, configuration, units or key changed:

```bash
curl -fsSL http://<server>/api/v1/agent/install/bootstrap.sh \
  | sudo sh -s -- --server http://<server> --user <agent account>
```

| Option | Description |
|---|---|
| `--user` | Always give it. Under `sudo` the default is `SUDO_USER`, which is usually the administrator and not the contestant |
| `--force-config` | Recreates `agent.ini` with the new defaults. ⚠️ Loses scan directories a teacher changed |

### Reinstalling everywhere after an incompatible protocol change

When the server's protocol changes incompatibly (for example `scanned_for` was added to the tick, `scan_complete` became required, and delivery progress moved to `deploy_progress` / `deploy_done` / `deploy_failed` by `target_id`), every tick of an old agent returns 422: no code is collected, no files are delivered, and upgrades do not arrive. Such versions are announced under 「升级须知」 (Upgrade notes) in `CHANGELOG.md`.

1. Build and roll out the new version under 「Agent 发布」 (Agent releases).
2. Run the reinstall command above on every contestant machine.
3. Rebuild the image: replace the old offline bundle in it (build one or download it from 「Agent 发布」). If the agent is installed in the image or on a master with a restore card, reinstall it and make the image again, after deleting the identity files as described under “Building an image”.
4. Check the agent versions and the latest heartbeats under 「机器配对」.

## Uninstalling the agent

```bash
# One command on the machine (with a copy button on the install page; server address and installer sha256 are in the script)
curl -fsSL http://<server>/api/v1/agent/install/bootstrap.sh \
  | sudo sh -s -- --uninstall --yes

# With install.py at hand
sudo python3 install.py --uninstall --dry-run   # only list what would be deleted
sudo python3 install.py --uninstall --yes       # uninstall
```

| Option | Description |
|---|---|
| `--yes` | Required without a terminal; otherwise you can type `algogauge-agent` to confirm |
| `--dry-run` | Preview; `--yes` not needed |
| `--keep-state` | Keep the state directory and the log |
| `--keep-user` | Keep the system account the installer created with `--user` |

⚠️ This deletes `/etc/algogauge/bootstrap.key`, `release-key.pub.json`, and the machine identity and token in the state directory. It does not delete files delivered to the desktop, temporary directories in `/tmp`, or the agent's account and its home directory.

The offline bundle does not contain the installer. If the server is already gone, uninstall by hand:

```bash
sudo systemctl disable --now algogauge-agent algogauge-agent-enroll
sudo rm -f /etc/systemd/system/algogauge-agent.service \
           /etc/systemd/system/algogauge-agent-enroll.service
sudo systemctl daemon-reload
sudo systemctl disable --now algogauge-agent-admin.path
sudo rm -f /etc/systemd/system/algogauge-agent-admin.path /etc/systemd/system/algogauge-agent-admin.service
sudo rm -rf /usr/lib/algogauge                     # code of the root admin unit
sudo rm -f /etc/sudoers.d/syncoj-uninstall      # sudoers rule of old versions
sudo rm -rf /usr/local/lib/syncoj               # remote uninstall script of old versions
sudo rm -rf /opt/algogauge /etc/algogauge             # program, configuration, enrolment key, trust anchor
sudo rm -rf /var/lib/algogauge                     # ⚠️ credential and log; delete only if you need no record
```

On a machine whose directories have not moved yet, use `syncoj` in place of `algogauge` in these directories.

Do not delete the agent's account: by default it is the contestant's login account.

## Troubleshooting

```bash
systemctl status algogauge-agent          # process state
journalctl -u algogauge-agent -n 100      # output during systemd startup
tail -f /var/lib/algogauge/agent.log      # agent log (rotated)
/usr/bin/python3 -E -s /opt/algogauge/current/run_agent.py \
    --config /etc/algogauge/agent.ini --check      # only check the configuration
/usr/bin/python3 -E -s /opt/algogauge/current/run_agent.py \
    --config /etc/algogauge/agent.ini --once       # run one cycle in the foreground
```

| Rule | Otherwise |
|---|---|
| Start through `run_agent.py`, never `syncoj_agent/main.py` directly | `ImportError: attempted relative import with no known parent package` |
| Use `-E -s` when debugging by hand, the same command as systemd | It behaves differently from production, because `PYTHON*` variables and user site-packages apply |

Checking from the server side, and more symptoms → see [When heartbeats stop](operate.md#when-heartbeats-stop).
