# Running the server

[中文](../operate.md) | **English**

Deployment, updates, backups and troubleshooting. Installing the agent → see [`install-agent.md`](install-agent.md). Judge workers → see [`judge.md`](judge.md). Operations on exam day (replacing a machine, submitting code by hand, cleaning up) → see [`exam-day.md`](exam-day.md). Releasing AlgoGauge itself → see [`../release.md`](../release.md) (Chinese).

| To do | Section |
|---|---|
| Install the server | [Deployment](#deployment) · [Deploying on the internet](#deploying-on-the-internet) · [Keys](#where-the-keys-live-key) |
| Sign in | [Signing in and forgotten passwords](#signing-in-and-forgotten-passwords) · [Resetting the admin password](#resetting-the-admin-password) |
| Get machines connected | [How machines find the server](#how-machines-find-the-server) · [When the server's IP changes](#when-the-servers-ip-changes) · [When heartbeats stop](#when-heartbeats-stop) |
| Move to a new version | [Releasing an agent version](#releasing-an-agent-version) · [System update](#system-update) |
| Avoid losing data | [Backup and restore](#backup-and-restore) · [Disk space on the server](#disk-space-on-the-server) · [Alerts](#alerts) |
| Connect another program | [Access tokens for other programs](#access-tokens-for-other-programs) |
| Work without the web interface | [Doing it from the command line](#doing-it-from-the-command-line) |

## Deployment

```bash
python3 -m venv .venv && .venv/bin/pip install -e server
.venv/bin/algogauge-server init                    # database, admin account, keys in .key/
.venv/bin/algogauge-server serve --host 0.0.0.0    # admin on :8000, public port on :80
```

- Run these in the directory unpacked from `algogauge-<version>.tar.gz`. The release package includes the built web interface.
- From source: `git clone` the repository and run the same commands, then build the web interface with `.venv/bin/algogauge-server build-web` (needs npm). If the build is out of date after you update the code, the server says so at startup.
- `-e` is required: the server finds `web/dist` and `agent/` by directory.
- `init` generates and prints a random admin password. To choose your own, add `--admin-password <password>`.
- On Windows, use `.venv/Scripts/` instead of `.venv/bin/` and `python` instead of `python3`.

| `serve` option | Default | Description |
|---|---|---|
| `--host` | `127.0.0.1` | Address to listen on |
| `--port` | `8000` | Admin port |
| `--public-url` | empty | Usually not needed. Set it only if contestant machines reach the server through a domain name, port mapping or reverse proxy. Same as `ALGOGAUGE_PUBLIC_URL` |
| `--log-level` | `info` | `critical` / `error` / `warning` / `info` / `debug` / `trace` |
| `--quiet-access` | off | No access log |
| `--rebuild-web` | off | Rebuild the web interface before starting if it is out of date (needs npm) |

Global options: `--data-root` (default `runtime/server`) and `--verbose`. `algogauge-server info` prints the configuration and some statistics.

### Starting at boot (systemd)

`/etc/systemd/system/algogauge-server.service`; replace the paths and the account with your own:

```ini
[Unit]
After=network-online.target
Wants=network-online.target

[Service]
User=syncoj
WorkingDirectory=/opt/algogauge-server
ExecStart=/opt/algogauge-server/.venv/bin/algogauge-server serve --host 0.0.0.0
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now algogauge-server
```

- `AmbientCapabilities` lets an ordinary account bind port 80. Without it only the public port is off; the admin interface works.
- The program directory and the data directory must belong to this account, otherwise 「系统更新」 (System update) cannot install new versions.
- Set environment variables as `Environment=ALGOGAUGE_DATA_ROOT=/srv/algogauge`, one per line.

### Deploying on the internet

The server runs on a cloud machine; exam machines, judge workers and teachers reach it over the internet by domain name. A reverse proxy on the same machine handles HTTPS, and AlgoGauge only listens locally.

| Domain (use your own) | Goes to | Used by |
|---|---|---|
| `exam.example.com` | public port `8080` | Exam machines, the contestant page, the install page; the admin interface does not exist here |
| `admin.example.com` | admin port `8000` | Teachers, judge workers |

1. Point both domains at the server. On cloud servers in mainland China a domain needs an ICP filing before it can use ports 80 / 443.
2. In the firewall and the cloud provider's security group, open only 80, 443 and your own SSH port.
3. Use these lines in the systemd unit, then restart the server:

```ini
ExecStart=/opt/algogauge-server/.venv/bin/algogauge-server serve --host 127.0.0.1 --public-url https://exam.example.com
Environment=ALGOGAUGE_PUBLIC_PORT=8080
Environment=ALGOGAUGE_DISCOVERY=false
Environment=ALGOGAUGE_ANNOUNCE=false
```

4. Install [Caddy](https://caddyserver.com/docs/install), write `/etc/caddy/Caddyfile` as below, then run `sudo systemctl reload caddy`. It obtains and renews the certificates itself.

```text
exam.example.com {
    reverse_proxy 127.0.0.1:8080 {
        transport http {
            keepalive 30s
        }
    }
}

admin.example.com {
    reverse_proxy 127.0.0.1:8000 {
        transport http {
            keepalive 30s
        }
    }
}
```

5. Open `https://admin.example.com` and log in. Expected: the install command under 「Agent 发布」 (Agent releases) starts with `https://exam.example.com`.
6. Set a contestant page password for every contest: when exam machines share one outgoing IP, the contestant page cannot tell them apart, so contestants log in with their number and the password.
7. Run 「发布当前版本」 (Release the current version) again and roll it out, then install the exam machines. On machines installed from a server on the local network, rerun the install command with `--force-config` (⚠️ scan directories edited by hand are lost).

If you already run Nginx, use this instead of step 4, with your own certificates; copy it for `admin.example.com` with port `8000`:

```nginx
server {
    listen 443 ssl;
    server_name exam.example.com;
    ssl_certificate     /etc/nginx/certs/exam.example.com.pem;
    ssl_certificate_key /etc/nginx/certs/exam.example.com.key;
    client_max_body_size 0;
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
    }
}
```

⚠️ Do not tick 「附带统一注册密钥」 (Include the shared enrolment key) when releasing the agent: the install entry needs no login, so anyone on the internet could download the key. Pass it with `--bootstrap-key` when installing.

⚠️ Do not open port 8000 to the internet directly: without HTTPS, the admin password, machine credentials and contestants' code cross the internet in plain text.

| Symptom | What to do |
|---|---|
| The install command shows `http://` or a private IP | `--public-url` is not set, or does not start with `https://` |
| Every machine shows the same IP, `127.0.0.1` | The proxy does not pass `X-Forwarded-For` |
| Every machine shows the proxy's private IP | The proxy is not on this machine (for example, in another container): set `FORWARDED_ALLOW_IPS=<the proxy's IP>` for the server. ⚠️ Do not use `*`; anyone could then forge their source IP |
| `413` when uploading a data package | Nginx lacks `client_max_body_size 0` |
| 「召集机器」 (Call machines) does nothing | Expected: announcements only work on a local network. If the server's IP changes, update the DNS record; exam machines and judge workers need no change |

### Environment variables

Before 0.17.0 the names began with `SYNCOJ_`. Those still work, and a notice at startup asks you to rename them. If both are set, the new one wins.

| Variable | Default | Description |
|---|---|---|
| `ALGOGAUGE_DATA_ROOT` | `runtime/server` | Data directory |
| `ALGOGAUGE_BACKUP_DIR` | `backups/` in the data directory | Backups go to `algogauge-backups/` inside this directory, which must exist and be writable by the server's account → see “Backup and restore” |
| `ALGOGAUGE_KEY_DIR` | `.key/` inside a source checkout | Key directory |
| `ALGOGAUGE_RELEASE_KEY` | `<key directory>/release-key.pem`, if it exists | Private key that signs releases; takes precedence over the key directory |
| `ALGOGAUGE_PUBLIC_URL` | empty | Same as `--public-url`; usually not needed |
| `ALGOGAUGE_PUBLIC_PORT` | `80` | Public port; `0` turns it off → see [Two ports](quickstart.md#two-ports) |
| `ALGOGAUGE_WEB_DIST` | finds `web/dist` | Built web interface; without it only the API is served |
| `ALGOGAUGE_DISCOVERY` | `true` | Answer LAN discovery probes |
| `ALGOGAUGE_DISCOVERY_PORT` | `45871` | UDP port for discovery |
| `ALGOGAUGE_DISCOVERY_MIN_PROBE` | `640` | Smallest probe that gets an answer, in bytes |
| `ALGOGAUGE_ANNOUNCE` | `true` | Announce the server on the LAN |
| `ALGOGAUGE_ANNOUNCE_PORT` | `45872` | UDP port for announcements |
| `ALGOGAUGE_TZ` | `+08:00` | Time zone shown in the interface: a fixed offset (`+08:00` / `-05:30` / `+8`), `UTC`, or an alias of a Chinese time zone such as `Asia/Shanghai`. The database always stores UTC |
| `ALGOGAUGE_DEFAULT_FILE_PATTERN` | `{ident}/{ident}.cpp` | Default glob for problems without a code path |
| `ALGOGAUGE_JUDGE_LOCAL_RUN_AS` | `nobody` | Account that runs contestants' programs when the local worker uses rlimit and the server runs as root |

⚠️ If you change `ALGOGAUGE_DISCOVERY_PORT` or `ALGOGAUGE_ANNOUNCE_PORT`, change it on every agent in the room as well.

### Is the web interface up to date?

At startup, `serve` compares `web/dist/build-info.json` (the version and a fingerprint of the web sources, written during the build) with the current code:

| Situation | Startup log |
|---|---|
| They match | Nothing |
| Different version, changed sources in `web/`, or no `build-info.json` | `[!] 前端构建已过期（原因），管理界面仍是旧版本。` (the build is out of date, with the reason) and the command to run |

To rebuild (needs Node.js):

```bash
.venv/bin/algogauge-server build-web            # runs npm ci first if node_modules is missing or package-lock.json changed, then npm run build
.venv/bin/algogauge-server build-web --install  # always runs npm ci first
```

Or start with `--rebuild-web`: it rebuilds first when out of date, and does not start if the build fails. Release packages contain a finished build, so nothing is reported when the versions match.

## Where the keys live: `.key/`

```text
.key/                         ← not under version control (.gitignore inside it and at the root)
├── release-key.pem           private key that signs releases   0600
├── release-key.pub.json      its public key (included when building the agent)
└── bootstrap.key             shared enrolment key              0600 (its hash is also in the database)
```

| Step | Behaviour |
|---|---|
| `algogauge-server init` | Creates whichever key is missing; never overwrites or rotates one; reports what it created or found |
| Server loads the private key | `ALGOGAUGE_RELEASE_KEY` > `.key/release-key.pem`; with neither, no upgrades are offered |
| `build_bundle.py` | Includes `.key/release-key.pub.json` if it exists; a wrong `--public-key` path is an error |
| `install.py` | Enrolment key: `--bootstrap-key` > `--bootstrap-key-file` > `.key/bootstrap.key` (if it exists) > none. The public key in the package is copied to the configuration directory, and `agent.ini` points to that copy |
| `algogauge-server db reset` | Works only while the server is stopped; deletes the database, not `.key/`. A later `init` registers the key hash again; revoked keys stay revoked |

In production, point `ALGOGAUGE_KEY_DIR` / `ALGOGAUGE_RELEASE_KEY` to a directory that only the server's account can read.

⚠️ Whoever has `.key/release-key.pem` can sign upgrades that every contestant machine accepts → see [`../design/07-ops-and-install.md`](../design/07-ops-and-install.md) (Chinese).

To create a release key pair by hand:

```bash
algogauge-server genkey --out /etc/algogauge/release-key.pem   # public key next to it as .pub.json; --bits default 2048; --force overwrites
```

## Signing in and forgotten passwords

On the server computer you do not need a password. The server must be running; use the same `--data-root` as `serve`:

```bash
.venv/bin/algogauge-server login            # Windows: .venv\Scripts\algogauge-server login
```

Expected: the browser opens and goes straight to 「工作台」 (Dashboard). The link works once, within 5 minutes.

| Option | Meaning |
|---|---|
| `--port` | The port `serve` uses, default 8000 |
| `--wait <seconds>` | How long to wait for a server that is still starting; default is not to wait. Use it in start-up scripts |
| `--no-browser` | Only print the link. This is automatic when there is no desktop |
| `--url` | The address in the link, for opening it on another computer, such as `http://10.0.0.5:8000` |
| `--user` | Account, default `admin` |

⚠️ Anyone with an unused link can sign in. Do not send it to others.

On a computer you use often, tick 「记住这台设备」 (Remember this device) when you sign in. You will not be asked for the password again unless the device goes unused for 90 days. Do not tick it on a shared computer.

If you forgot the password:

1. Run the command above on the server computer.
2. Avatar at the top right → 「登录与设备」 (Sign-in and devices) → 「修改密码」 (Change password). Signed in this way, you are not asked for the current password. Expected: 「密码已修改」 (Password changed).

If a computer is lost or lent out: avatar → 「登录与设备」 → 「移除」 (Remove) next to it. It is signed out at once. 「退出登录」 (Sign out) also makes the current computer forgotten.

## Resetting the admin password

Use this when you cannot open a browser or the account is disabled; otherwise follow the previous section. Run this on the server, with the same `--data-root` as `serve`. The server may keep running.

```bash
.venv/bin/algogauge-server admin list                                   # list accounts
.venv/bin/algogauge-server admin reset-password                         # reset admin; asks for the new password twice
.venv/bin/algogauge-server admin reset-password --user <account> --generate  # create a random password and print it once
```

| Option | Meaning |
|---|---|
| `--user` | Account, default `admin` |
| `--password` | The new password, at least 8 characters; it stays in the shell history |
| `--generate` | Create a random one. This is also what happens without options when there is no terminal (pipes, scripts) |

Result: only the password changes. Sessions that are signed in and remembered devices are not affected (remove them under 「登录与设备」), a disabled account is enabled again, and the audit log records `admin_password_reset`.

## How machines find the server

| Method | When | Verification |
|---|---|---|
| Address in the package | `build_bundle.py --server-url` writes `server.json` into the package; 「发布当前版本」 (Release the current version) does it automatically | — |
| Announcement by the server | UDP broadcast on `45872`: every 30 seconds for 10 minutes after startup, then every 5 minutes. It starts over at once when the server's IP changes. 「机器配对」 (Machine pairing) → 「召集机器」 (Call machines), or the same item under 「快捷操作」 (Quick actions), sends one at once | The agent sends a challenge to the announced address (`/api/v1/agent/whoami`) and switches only if the signature is right |
| UDP discovery (fallback) | An agent that cannot connect broadcasts on UDP `45871` every 3 cycles (about 90 seconds) until it succeeds | The reply is signed with the release key and checked with the public key from the package. Without a public key there is no discovery. An agent that remembers a server instance ID accepts only that server |
| Judge worker finding the server | After 2 failed connections in a row, a worker checks its own machine, then broadcasts on UDP `45871`, until it succeeds | The server answers with a hash of the worker's token; the worker switches only if it matches |

→ See [`../design/07-ops-and-install.md`](../design/07-ops-and-install.md) §7.3, [`../design/09-server-announce.md`](../design/09-server-announce.md) and [ADR-0015](../decisions/ADR-0015-server-announce.md) (Chinese).

```bash
# Put the address into the package
python3 agent/packaging/build_bundle.py --server-url http://10.0.0.5:8000

# Install
sudo python3 install.py --bundle ./x.tar.gz --sha256 <checksum>           # address from the package
sudo python3 install.py --bundle ./x.tar.gz --server http://1.2.3.4:8000  # override it
sudo python3 install.py --bundle ./x.tar.gz --no-discover                 # no discovery
```

### The server's public address

| Order | Source |
|---|---|
| 1 | `ALGOGAUGE_PUBLIC_URL` / `serve --public-url` |
| 2 | The local address worked out from where a request came from |
| 3 | A non-loopback `Host` someone used to open the admin interface |
| 4 | For requests from the server itself (admin interface opened at `localhost`): the address of the default outgoing network interface |
| — | None of these: no address goes into packages and discovery is not answered. It never falls back to `127.0.0.1` |

To see the current value:

- In the startup log: `对外地址: http://…（显式配置）` (set explicitly) or `对外地址: 还没有` (none yet). The latter is normal: the server then announces the address of each of its network interfaces. When the admin interface is first opened from the LAN, `对外地址: http://10.0.0.5:8000（来源：…）` is added with its source.
- `public_url` in `GET /healthz` (`null` if there is none).

If machines reach the server through a domain name, port mapping or reverse proxy, state that address with `ALGOGAUGE_PUBLIC_URL`. ⚠️ Do not put an IP that may change in it: after the IP changes, exam machines and judge workers would keep connecting to the old address.

### When the server's IP changes

If the server listens on `0.0.0.0` and neither `ALGOGAUGE_PUBLIC_URL` nor `--public-url` is set, there is nothing to restart or configure:

| Who | What happens |
|---|---|
| Agents on exam machines | They hear the announcement and switch at their next heartbeat, usually within a minute. Where broadcasts do not arrive, they search after 3 failed cycles in a row |
| Judge workers | They find the server again, usually within a minute. Tasks in progress are finished and returned as usual |
| Player and admin pages open in a browser | ⚠️ They do not follow. Open them again at the new address; players who signed in with a number and password have to sign in again |

- This works only within one local network. If the server moves to another subnet, or the switch blocks broadcasts, change the address on each machine.
- The server's firewall must allow TCP `8000` and `80` and UDP `45871`. After joining a new network, Windows may treat it as a public network, where earlier rules may not apply.
- To keep the browser address the same as well, reserve a fixed IP for the server on the router.

### Announcements do not arrive

| Symptom | What to do |
|---|---|
| ufw is on, or the switch blocks broadcasts | Announcements do not work; rely on discovery by the agent, or install with `--discover-address <server>` to ask directly |
| You do not want announcements | `ALGOGAUGE_ANNOUNCE=false` |

A discovery reply is never larger than the probe: probes under 640 bytes get no answer, and neither do probes when the address is too long.

## Releasing an agent version

If the server runs from a source checkout:

1. 「Agent 发布」 (Agent releases) → 「发布当前版本」 (Release the current version) card → check the version number → build. Expected: a new row in the list, not rolled out yet.
2. 「铺开」 (Roll out) in that row. Until then machines do not see the version and the install page does not offer it. Expected: after the next heartbeats, the 「Agent 版本」 (Agent version) column under 「机器配对」 changes to the new version (with `upgrade.mode=apply`).

From the command line:

```bash
python3 agent/packaging/build_bundle.py --out dist/algogauge-agent-<version>.tar.gz
```

| Refused because | Symptom | What to do |
|---|---|---|
| The version you entered ≠ `__version__` in `agent/syncoj_agent/__init__.py` | 409, showing both versions | Correct the version |
| The private or the public key is missing | It refuses to build | Add the key to `.key/` or set `ALGOGAUGE_RELEASE_KEY` |
| The server has no `agent/` sources (installed with pip) | 「发布当前版本」 is not available | Upload an offline bundle with 「上传新版本」 (Upload a new version) |

Including a key, and the advanced options → see [Including the enrolment key in a release (optional)](install-agent.md#including-the-enrolment-key-in-a-release-optional).

## System update

The avatar at the top right → 「系统更新」 (System update). A dot on the avatar means a new version is available.

| Setting | Default | Description |
|---|---|---|
| 自动更新 (automatic updates) | 自动安装 (install automatically) | Checks once a day (again after 6 hours if that fails), downloads ahead, and installs and restarts when idle. 「只下载」 (Download only) waits for you to click install. 「关闭」 (Off) makes no connection; you can still check by hand |
| 更新通道 (channel) | 正式版 (stable) | 「测试版」 (Beta) also takes versions such as `-beta1`, and moves on to the stable release when it is out |
| 比赛过程中 (during contests) | 暂停 (pause) | No check and no installation while a contest is running or frozen, or while a draft is close to its start time or already within its exam time |
| 来源 (source) | 自动 (automatic) | Automatic: the fastest route among the official website and GitHub. GitHub: the official repository `muyangplus/algogauge`. 官网 (Website): `www.muyangplus.top`, stable releases only. 其他 (Other): enter a GitHub `owner/repository`, or an `https://` release endpoint that returns the same JSON |
| GitHub 镜像 (GitHub mirror) | 自动 (automatic) | Shown only when the source is GitHub or another repository. Automatic: the fastest among a direct connection and the mirrors. Direct. One mirror. 其他镜像 (Other mirror): enter an address. If the source is another repository, mirrors carry only the package and checks still connect directly |
| HTTP 代理 (HTTP proxy) | 不用 (none) | Chosen under 「GitHub 镜像」, or under 「代理」 (Proxy) when the source is automatic or the website. Used for checking, downloading and installing dependencies, and public mirrors are then skipped. Without it, the `HTTPS_PROXY` environment variable applies |

When more than one route is possible, the server fetches the first 256 KB of the package over each before downloading, then tries them from fastest to slowest. If one breaks or is too slow, the next continues from where it stopped. The order is kept for a day. If you pick one route, only that one is used, and an error suggests going back to automatic. The signature and SHA-256 are checked whichever route is used.

The list of mirrors is maintained on the website and refreshed when checking for updates. If it cannot be fetched, the last copy or the one shipped with the program is used.

The website, GitHub and any mirror used see the server's public IP address, and the website's log records the IP address of downloads. To avoid the website, set 「来源」 (Source) to 「GitHub」 and 「GitHub 镜像」 (GitHub mirror) to 「直连」 (Direct).

「安装并重启」 (Install and restart) asks again if a contest is running. The server downloads, verifies, stops, replaces its files and starts again with the same options. The page reloads by itself and shows what changed. If anything fails, the previous version is put back and the page shows why.

| Symptom | What to do |
|---|---|
| 「不能在这里安装：程序目录是 git 检出」 (the program directory is a git checkout) | `git pull`, then `pip install -e server` and `algogauge-server build-web`, then restart. `main` may hold a beta; for stable releases only, run `git fetch --tags` and `git checkout v<version>` instead |
| 「数据目录在程序目录的 server 里」 (the data directory is inside the program's `server` directory) and similar | Move data or keys out of directories that get replaced, and point `ALGOGAUGE_DATA_ROOT` / `ALGOGAUGE_KEY_DIR` there |
| Checking fails because there is no direct connection | Set the source and the GitHub mirror to automatic, or try another mirror; use an HTTP proxy if the source is another repository |
| 「发布清单的签名不对」 (wrong signature on the release manifest) | Try another source or mirror. If it also happens with a direct connection to GitHub, do not install, and report it in the repository |
| It keeps saying 「自动更新已暂停」 (automatic updates paused) | A finished contest was never ended: end it under 「场次管理」 (Contests), or give it an end time |
| The server does not start after an update | Move the directories in `.syncoj-update/old/` back into the program directory and run `pip install -e server`. If the database was migrated, also put back the pre-migration backup from the data directory |

To report a problem, see [`report-bug.md`](report-bug.md).

An update replaces only the server. To upgrade the machines, roll out a version as described under “Releasing an agent version”.

## Backup and restore

By default there is one automatic backup a day at 3:00, and 7 are kept. If the server was not running then, it makes one a minute after starting. While a contest is running or about to start, the backup waits; it is made as soon as the contest ends, and never waits longer than a day. Avatar → 「数据备份」 (Data backup) lets you back up now and change the time and how many to keep (scheduled and manual ones are counted separately).

| In the backup | Not in the backup |
|---|---|
| Database (contests, rosters, pairings, scores, admin accounts) | Logs, caches, the local worker's working directory |
| Contestants' code (including deleted files) and its history, delivered files, data packages, `judge_result/` | The program itself: install the same or a newer AlgoGauge before restoring |
| Keys: release key pair, shared enrolment key, contestant page token key, server instance ID | Environment variables and systemd units |

### Where backups go

By default to `<data directory>/backups/`, on the same disk as the data. That protects against deleting something by mistake, not against a broken disk. To use another disk:

```bash
sudo mkdir -p /mnt/backup/algogauge && sudo chown <server account> /mnt/backup/algogauge
ALGOGAUGE_BACKUP_DIR=/mnt/backup/algogauge algogauge-server serve …     # with systemd use Environment=
```

⚠️ **Backups contain keys.** Whoever has the release private key can sign upgrades that contestant machines accept.

- The backup directory is 0700, so only the server's account can enter it; keys and database files are 0600.
- On a disk that cannot restrict permissions (exFAT or FAT USB drives, some network drives), data is backed up as usual but keys are left out, and the interface and audit log say so. Use a file system with permissions, such as ext4 or xfs.
- Backups are not encrypted. Before taking one out of the room or putting it on storage others manage, turn off 「包含密钥」 (Include keys) or encrypt it yourself.
- Copy the whole directory and keep the permissions: `rsync -a` or `cp -a`. The backups share `objects/`, so one alone cannot be restored.
- Before 0.17.0 the backup directory was named `syncoj-backups/`. It can still be listed and restored from, and the next backup renames it. Change the path in your own copy scripts.

### Restoring

```bash
algogauge-server backup create                        # back up now; the server can keep running
algogauge-server backup list                          # list backups
algogauge-server backup restore                       # verify the latest one without changing anything
algogauge-server backup restore <backup name> --yes   # restore, after stopping the server
```

To restore on a new server, install AlgoGauge (no `init` needed), copy the backup directory over, then:

```bash
algogauge-server backup restore --from /path/to/algogauge-backups --yes
```

Use the same `--data-root` and `ALGOGAUGE_KEY_DIR` / `ALGOGAUGE_RELEASE_KEY` as `serve`, and run it as the server's account.

| After restoring | Details |
|---|---|
| The previous data | In `<data directory>/before-restore-<time>/`, with the replaced keys in its `keys/`. Delete it yourself once everything is fine |
| Contestant machines | Connect as before, without pairing again. Machines enrolled after the backup enrol again and must be paired once more |
| Code submitted after the backup | If the contest is still running, machines upload it again at the next heartbeat |
| The server has a new IP | Nothing to do: machines and judge workers find it again → see “When the server's IP changes” |

| Symptom | What to do |
|---|---|
| 「服务端还在运行」 (the server is still running) | Stop the `serve` that uses this data directory |
| 「备份来自更新的算衡」 (the backup is from a newer AlgoGauge) | Upgrade the program to that version or later |
| 「有 N 份内容已损坏或缺失」 (N items damaged or missing) | Use another backup. If there is none better, add `--skip-damaged` to restore the rest |
| 「数据目录属于另一个账号」 (the data directory belongs to another account) | Run it as the account named in the message |
| 「备份目录 … 不存在」 (the backup directory does not exist) | The disk is not mounted |

## Disk space on the server

When a warning appears at the top of the admin interface:

| Level | Free space below | Effect |
|---|---|---|
| 偏低 (low) | 10% of the disk, at least 1 GB and at most 5 GB | Only a warning |
| 即将写满 (almost full) | 3% of the disk, at least 200 MB and at most 1 GB | Uploads of files to deliver and data packages are refused (`507 disk_full`) and backups fail. Contestants' code is still accepted |

To free space: delete old contests and agent releases you no longer need; keep fewer backups or move them to another disk (on the same disk, content used by a backup is really freed only when that backup expires); and remove `syncoj.db.bak-*` and `before-restore-*` from the data directory once you are sure you do not need them.

## Alerts

Sends a message to a WeCom (企业微信) or DingTalk (钉钉) group when the server runs low on disk space, a backup fails, or many machines go offline. The server needs internet access.

1. Add a bot to the group and copy its webhook address:
   - WeCom: group settings → 「群机器人」 (Group bots).
   - DingTalk: group settings → 「机器人」 (Bots) → 「自定义」 (Custom). Under security settings choose 「加签」 (Signature) and note the secret starting with `SEC`, or choose 「自定义关键词」 (Keyword) and enter `算衡`.
2. In the admin interface: avatar → 「异常通知」 (Alerts). Enter the address, save, and click 「发送测试」 (Send a test).

| Symptom | What to do |
|---|---|
| 「发送失败：…」 (sending failed) | The server has no internet access. To go through a proxy, set the `HTTPS_PROXY` environment variable for `serve` |
| 「拒收：…」 (rejected) | The other side's error code is in brackets. If the address is no longer valid, add the bot again. DingTalk's `310000` means the security setting did not match (secret, keyword or IP) |
| 「返回的不是机器人接口的应答」 (the reply did not come from the bot API) | Most likely a network login page intercepted the request |

⚠️ Anyone with the bot's address can post to the group. It is stored in the database, and therefore in backups too. If it leaks, delete the bot in the group.

## Access tokens for other programs

Programs such as a problem-setting workbench or a score analysis tool connect with an access token instead of the admin password.

1. 「评测」 (Judging) → 「题目」 (Problems) card → 「访问令牌」 (Access tokens) → 「签发」 (Issue).
2. Enter a name, choose the contests, and tick the permissions one by one under 「只读」 (Read only), 「写入」 (Write) and 「高风险」 (High risk). Tick only what the program needs. By default only 「导入题目」 (Import problems) is ticked, for the current contest.
3. Choose how long it is valid: 30 days by default when every permission is read-only, otherwise 7 days.
4. Copy the token and give it to the program. Expected: a new row marked 「有效」 (Valid). The token is shown only once.
5. No longer needed, or leaked: 「吊销」 (Revoke) in that row. It stops working at once.

- Permissions for the roster library, contestant machines, judge workers and system settings can only be issued for 「全部场次」 (All contests).
- Permissions cannot be changed afterwards. Issue a new token instead.
- Before a program changes scores, deletes data, publishes scores or operates machines, it first receives what would be affected and must send the request again. ⚠️ The server cannot tell whether a person has looked at it; that is up to the program.
- Every call, including refused ones, is in 「审计日志」 (Audit log) under 「访问令牌」.

What each permission allows and how to call the API → see [`reference/integration-api.md`](reference/integration-api.md).

<picture><source media="(prefers-color-scheme: dark)" srcset="../images/access-tokens-dark.png"><img alt="Issuing an access token: permissions grouped as read-only, write and high risk" src="../images/access-tokens-light.png" width="800"></picture>

## Doing it from the command line

```bash
# Contests and contestants
algogauge-server contest create --name "2025 mock contest"     # optional: --slug / --status draft|running|frozen|closed (default running) / --note
algogauge-server contest import-players --contest 2025 --file roster.csv
algogauge-server contest list

# Shared enrolment keys (shown only once)
algogauge-server bootstrap-key issue --label "2025 room image" --expires-days 30 \
    --out /srv/algogauge/bootstrap.key      # also writes a file only root can read
algogauge-server bootstrap-key list
algogauge-server bootstrap-key pending      # unpaired machines, with the time left on their codes
algogauge-server bootstrap-key revoke --id 1

# Recreate the database (⚠️ deletes all data; without --yes it only prints the plan)
algogauge-server db reset --yes [--keep-admin]
```

Roster CSV: the columns are number, name, seat and group, in that order; only the number is required. Separate them with commas or tabs. A header row and lines starting with `#` are skipped.

## When heartbeats stop

### Step 1: the server

1. 「选手状态」 (Contestant status) or 「机器配对」 (Machine pairing): look at 「最后心跳」 (Last heartbeat). A machine counts as offline after **90 seconds** by default; change this under 「机器配对」 → 「运行参数」 (Runtime settings).
2. 「审计日志」 (Audit log), filter by `agent_`: `agent_revoke` (credential revoked), `agent_unbind` (unpaired), `agent_uninstall` (uninstall requested). Also `contest_auto_closed` (the contest ended at its end time) and `contest_archive` (the contest is archived, and machines no longer enter it).
   If a machine reports 「这台机器在场次所用的名单里没有绑定」 (this machine has no binding in the contest's roster), the contest's default roster is not the one the machine is bound to → 「名单库」 (Rosters) → 「按姓名匹配机器」 (Match machines by name) for the contest's default roster (see [One machine, several rosters](quickstart.md#one-machine-several-rosters)).
3. Search the server log for the machine's name or `machine_id`:

| Response | Meaning | Heartbeat |
|---|---|---|
| `401` | The credential is no longer valid (revoked, or a new database). The agent deletes it and waits for enrolment | Stops |
| `403 pairing_required` / `contest_player_missing` | Bound to nobody, or that person is not in the contest | Continues |
| `409 contest_ended` | The contest's time is over | Normal silence; no more uploads |
| `404` | Wrong address in `agent.ini` | Stops |

### Step 2: the machine

```bash
systemctl status algogauge-agent --no-pager -l | head -20
systemctl status algogauge-agent-enroll.service --no-pager -l | head -20
journalctl -u algogauge-agent -n 50 --no-pager
journalctl -u algogauge-agent-enroll.service -n 50 --no-pager
sudo tail -n 100 /var/lib/algogauge/agent.log
sudo ls -l /etc/algogauge/ /var/lib/algogauge/
df -h /; systemctl show algogauge-agent -p NRestarts -p ExecMainStatus -p User
```

| Symptom | Cause | What to do |
|---|---|---|
| `226/NAMESPACE`, the service never comes up | `ReadWritePaths=` contains a directory that does not exist | Upgrade to a version where every path starts with `-` |
| `统一密钥文件 … 读不出来` (cannot read the key file) and exit 1 | An old agent reads the root-only key itself | Upgrade; new versions enrol through `algogauge-agent-enroll.service` |
| `Start request repeated too quickly` | systemd's restart limit is used up | Fix the cause, then `systemctl reset-failed algogauge-agent && systemctl start algogauge-agent` |
| Enrolment unit: `HTTP 403 bootstrap_key_revoked` | The server does not accept the key on the machine | Issue a new one → overwrite `/etc/algogauge/bootstrap.key` (0600, owned by root) → run the enrolment unit again |
| Enrolment unit: `HTTP 409 machine_online` | A machine with the same `machine_uuid` is still online | Reinstalled machine: wait until it counts as offline, it retries by itself; if the offline threshold is above 120 seconds, run the enrolment unit again by hand. Cloned machine: delete `/etc/algogauge/machine_uuid` and, in the state directory, `credential.json` and `machine_uuid`, then run the installer again |
| Enrolment unit: `Permission denied: '/etc/algogauge/agent.ini'` | A 0600 file from an old installation, not owned by the current account | Run the installer again, then clear the restart limit |
| Service running, quiet log, no ticks on the server | No credential, waiting for enrolment | `systemctl status algogauge-agent-enroll` |
| `activating (auto-restart)` | It does not start, or crashes right after | `journalctl -u algogauge-agent -n 50` |
| The machine's clock is far off | Pairing codes and tokens are judged expired or valid wrongly | Set the clock (turn on NTP) |
| The server has a new IP | Machines have not reconnected after a minute | Check the start command first: if it has a `--public-url` with the old IP, remove it and start again. Otherwise click 「机器配对」 → 「召集机器」 (Call machines), then see “When the server's IP changes” above |
| `agent.log` shows `实例 ID 与本机记住的不同` (another instance ID) or `不认得这台机器` (does not know this machine) | The server that answered is not the original one (recreated data directory, or the room next door), or the original one deleted this machine | If you do want the new server: change the address in `agent.ini` (the ID is updated once connected) or reinstall. The instance ID is in `<data_root>/server-id`; when you move the server, move the data directory with it |

Run one cycle in the foreground:

```bash
sudo -u <agent account> /usr/bin/python3 -E -s /opt/algogauge/current/run_agent.py \
    --config /etc/algogauge/agent.ini --verbose --once
```

Only check the configuration (prints the keys that are wrong):

```bash
sudo -u <agent account> /usr/bin/python3 -E -s /opt/algogauge/current/run_agent.py \
    --config /etc/algogauge/agent.ini --check
```

### Step 3: silence that is not a fault

| Situation | What you see |
|---|---|
| The contest's time is over | 409 `contest_ended`; the agent stops uploading |
| Below the offline threshold | A machine silent for less than 90 seconds still counts as online |
| Upgrading | `upgrade_*` in `agent.log`: download, verify, switch directory, restart. If the new version does not come up, the startup guard rolls back |
| Receiving a large file | The tick interval drops to 2 seconds and the machine is shown online |
