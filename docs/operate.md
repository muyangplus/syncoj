# 服务端运维

**中文** | [English](en/operate.md)

部署、更新、备份与排障。装 Agent → 见 [`install-agent.md`](install-agent.md)；评测机 → 见 [`judge.md`](judge.md)；考试当天的操作（换机器、补交、清理）→ 见 [`exam-day.md`](exam-day.md)；发布算衡本身 → 见 [`release.md`](release.md)。

| 要做的 | 章节 |
|---|---|
| 装服务端 | [部署](#部署) · [部署到公网](#部署到公网) · [密钥](#密钥从哪来key) |
| 登录 | [登录管理端与忘记密码](#登录管理端与忘记密码) · [重置管理员密码](#重置管理员密码) |
| 让机器连上 | [机器怎么知道服务端在哪](#机器怎么知道服务端在哪) · [服务端换了 IP](#服务端换了-ip) · [心跳停了怎么排查](#心跳停了怎么排查) |
| 换新版本 | [发一个 Agent 版本](#发一个-agent-版本) · [系统更新](#系统更新) |
| 防丢数据 | [备份与恢复](#备份与恢复) · [服务端磁盘空间](#服务端磁盘空间) · [异常通知](#异常通知) |
| 接别的程序 | [给外部程序签发访问令牌](#给外部程序签发访问令牌) |
| 不用界面 | [命令行等价流程](#命令行等价流程) |

## 部署

```bash
python3 -m venv .venv && .venv/bin/pip install -e server
.venv/bin/algogauge-server init                    # 建库 + 管理员 + .key/ 下的密钥
.venv/bin/algogauge-server serve --host 0.0.0.0    # 管理端 :8000，公开端口 :80
```

- 在解压 `algogauge-<版本>.tar.gz` 得到的目录里执行。发布包自带前端。
- 从源码装：`git clone` 仓库后同样执行，另外要用 `.venv/bin/algogauge-server build-web` 构建前端（需要 npm）。以后更新了代码而前端过期时，启动会提示。
- `-e` 不能省：服务端按目录找 `web/dist` 与 `agent/`。
- `init` 随机生成并打印管理员密码；要自己定就加 `--admin-password <密码>`。
- Windows 上把 `.venv/bin/` 换成 `.venv/Scripts/`，`python3` 换成 `python`。

| `serve` 参数 | 默认 | 说明 |
|---|---|---|
| `--host` | `127.0.0.1` | 监听地址 |
| `--port` | `8000` | 管理端端口 |
| `--public-url` | 空 | 一般不用填。考试机要经域名、端口映射或反向代理访问时才填，同 `ALGOGAUGE_PUBLIC_URL` |
| `--log-level` | `info` | `critical` / `error` / `warning` / `info` / `debug` / `trace` |
| `--quiet-access` | 关 | 关闭访问日志 |
| `--rebuild-web` | 关 | 前端构建过期时先重新构建再启动（需要 npm） |

全局参数：`--data-root`（默认 `runtime/server`）、`--verbose`。`algogauge-server info` 打印配置与统计。

### 开机自启（systemd）

`/etc/systemd/system/algogauge-server.service`，路径与账号换成自己的：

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

- `AmbientCapabilities`：普通账号绑 80 端口要它；没有时只是公开端口关闭，管理端照常。
- 程序目录与数据目录都要归这个账号，否则「系统更新」装不了新版本。
- 环境变量写成 `Environment=ALGOGAUGE_DATA_ROOT=/srv/algogauge`，每个一行。

### 部署到公网

服务端装在云服务器上，考试机、评测机和教师经互联网用域名访问。HTTPS 由同一台机器上的反向代理负责，算衡只监听本机。

| 域名（换成自己的） | 转到 | 谁用 |
|---|---|---|
| `exam.example.com` | 公开端口 `8080` | 考试机、考生页、装机页；管理端在这里打不开 |
| `admin.example.com` | 管理端口 `8000` | 教师、评测机 |

1. 把两个域名解析到服务器。中国大陆的云服务器上，域名要先备案才能用 80 / 443。
2. 防火墙与云厂商的安全组只放行 80、443 和自己用的 SSH 端口。
3. systemd 单元里换成下面几行，重启服务端：

```ini
ExecStart=/opt/algogauge-server/.venv/bin/algogauge-server serve --host 127.0.0.1 --public-url https://exam.example.com
Environment=ALGOGAUGE_PUBLIC_PORT=8080
Environment=ALGOGAUGE_DISCOVERY=false
Environment=ALGOGAUGE_ANNOUNCE=false
```

4. 装 [Caddy](https://caddyserver.com/docs/install)，`/etc/caddy/Caddyfile` 写成下面这样，再 `sudo systemctl reload caddy`。证书由它自动申请、续期。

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

5. 打开 `https://admin.example.com` 登录。预期：「Agent 发布」里的安装命令以 `https://exam.example.com` 开头。
6. 给每个场次设考生页密码：考试机共用一个出口 IP 时，考生页认不出是哪一台，要用准考证号加密码登录。
7. 重新「发布当前版本」并铺开，再装考试机。以前装在内网服务端上的，重跑安装命令并加 `--force-config`（⚠️ 丢失手工改过的扫描目录）。

已经有 Nginx 的，用下面这段代替第 4 步，证书自己准备；`admin.example.com` 照抄一份，端口换成 `8000`：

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

⚠️ 发布 Agent 时不要勾「附带统一注册密钥」：装机入口不用登录，公网上任何人都能下载到密钥。装机时用 `--bootstrap-key` 给。

⚠️ 不要把 8000 端口直接开到公网：没有 HTTPS，管理员口令、机器凭据和选手代码都会明文经过公网。

| 现象 | 处理 |
|---|---|
| 安装命令里是 `http://` 或内网 IP | 没有设 `--public-url`，或写的不是 `https://` 开头的地址 |
| 所有机器显示同一个 IP `127.0.0.1` | 代理没有传 `X-Forwarded-For` |
| 所有机器显示代理的内网 IP | 代理不在本机（例如在另一个容器里）：给服务端设 `FORWARDED_ALLOW_IPS=<代理的 IP>`。⚠️ 不要写 `*`，那样谁都能伪造来源 IP |
| 上传数据包时 `413` | Nginx 少了 `client_max_body_size 0` |
| 「召集机器」没有反应 | 正常：通告只在局域网内有效。服务器换了 IP 就改域名解析，考试机与评测机不用动 |

### 环境变量

0.17.0 之前的名字以 `SYNCOJ_` 开头，照样生效，启动时提示改名；新旧都设了以新的为准。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `ALGOGAUGE_DATA_ROOT` | `runtime/server` | 数据目录 |
| `ALGOGAUGE_BACKUP_DIR` | 数据目录下的 `backups/` | 备份放到这个目录下的 `algogauge-backups/`；目录要已存在且服务端账号可写 → 见「备份与恢复」 |
| `ALGOGAUGE_KEY_DIR` | 源码仓库内为 `.key/` | 密钥目录 |
| `ALGOGAUGE_RELEASE_KEY` | `<密钥目录>/release-key.pem`（存在才用） | 发布签名私钥，优先于密钥目录 |
| `ALGOGAUGE_PUBLIC_URL` | 空 | 同 `--public-url`，一般不用设 |
| `ALGOGAUGE_PUBLIC_PORT` | `80` | 公开端口；`0` 关闭 → 见 [`quickstart.md`](quickstart.md)「两个端口」 |
| `ALGOGAUGE_WEB_DIST` | 自动探测 `web/dist` | 前端产物目录；不存在则只提供 API |
| `ALGOGAUGE_DISCOVERY` | `true` | 应答局域网发现探测 |
| `ALGOGAUGE_DISCOVERY_PORT` | `45871` | 发现 UDP 端口 |
| `ALGOGAUGE_DISCOVERY_MIN_PROBE` | `640` | 探测报文最小字节数 |
| `ALGOGAUGE_ANNOUNCE` | `true` | 服务端主动通告 |
| `ALGOGAUGE_ANNOUNCE_PORT` | `45872` | 通告 UDP 端口 |
| `ALGOGAUGE_TZ` | `+08:00` | 界面显示用的时区：固定偏移（`+08:00` / `-05:30` / `+8`）、`UTC`，或 `Asia/Shanghai` 等中国时区别名；库里一律存 UTC |
| `ALGOGAUGE_DEFAULT_FILE_PATTERN` | `{ident}/{ident}.cpp` | 题目未配代码路径时的默认 glob |
| `ALGOGAUGE_JUDGE_LOCAL_RUN_AS` | `nobody` | 本机评测机用 rlimit 后端且服务端以 root 运行时，选手程序的运行账号 |

⚠️ 改 `ALGOGAUGE_DISCOVERY_PORT` / `ALGOGAUGE_ANNOUNCE_PORT` 需整间机房 Agent 同步修改。

### 前端构建是否过期

`serve` 启动时比对 `web/dist/build-info.json`（构建时写入的版本号与前端源码指纹）与当前代码：

| 情况 | 启动日志 |
|---|---|
| 一致 | 无提示 |
| 版本号不同、`web/` 源码改过、或产物里没有 `build-info.json` | `[!] 前端构建已过期（原因），管理界面仍是旧版本。` 并给出命令 |

重新构建（需要 Node.js）：

```bash
.venv/bin/algogauge-server build-web            # 没有 node_modules 或 package-lock.json 更新过时先 npm ci，再 npm run build
.venv/bin/algogauge-server build-web --install  # 强制先 npm ci
```

或启动时加 `--rebuild-web`：过期则先构建再启动，构建失败不启动。发布包自带构建好的前端，版本一致时无提示。

## 密钥从哪来：`.key/`

```text
.key/                         ← 不进版本库（目录内 .gitignore + 根 .gitignore）
├── release-key.pem           发布签名私钥  0600
├── release-key.pub.json      对应公钥（打包 Agent 时内嵌）
└── bootstrap.key             统一注册密钥  0600（哈希同时写进库）
```

| 环节 | 行为 |
|---|---|
| `algogauge-server init` | 缺哪把建哪把；已有的不覆盖、不轮换；输出建了 / 找到了什么 |
| 服务端取私钥 | `ALGOGAUGE_RELEASE_KEY` > `.key/release-key.pem`；都没有则不提供升级 |
| `build_bundle.py` | 默认打入 `.key/release-key.pub.json`（存在才用）；`--public-key` 路径错误时报错退出 |
| `install.py` | 统一密钥：`--bootstrap-key` > `--bootstrap-key-file` > `.key/bootstrap.key`（存在才用）> 无；包内公钥落到机器配置目录，`agent.ini` 指向该副本 |
| `algogauge-server db reset` | 服务端停着才能跑；只删库，不动 `.key/`；之后 `init` 补登记密钥哈希，已吊销的不恢复 |

生产部署：用 `ALGOGAUGE_KEY_DIR` / `ALGOGAUGE_RELEASE_KEY` 指向仅服务端账号可读的目录。

⚠️ 持有 `.key/release-key.pem` 即可签出考试机接受的升级包 → 见 [`design/07-ops-and-install.md`](design/07-ops-and-install.md)。

手工生成发布密钥对：

```bash
algogauge-server genkey --out /etc/algogauge/release-key.pem   # 公钥默认同目录 .pub.json；--bits 默认 2048；--force 覆盖
```

## 登录管理端与忘记密码

在服务端电脑上不用输密码（服务端要在运行，`--data-root` 与 `serve` 用的一致）：

```bash
.venv/bin/algogauge-server login            # Windows：.venv\Scripts\algogauge-server login
```

预期：浏览器打开并直接进入「工作台」。链接 5 分钟内有效，只能用一次。

| 参数 | 含义 |
|---|---|
| `--port` | `serve` 用的端口，默认 8000 |
| `--wait <秒>` | 服务端还没起来时最多等多久，默认不等；写进启动脚本时用 |
| `--no-browser` | 只打印链接；没有图形界面时自动如此 |
| `--url` | 链接里的地址，要在别的电脑上打开时填，如 `http://10.0.0.5:8000` |
| `--user` | 账号，默认 `admin` |

⚠️ 拿到没用过的链接就能登录，不要发给别人。

自己常用的电脑：登录时勾「记住这台设备」，之后不用再输密码；90 天没用过才要重新输。公用电脑不要勾。

忘记密码：

1. 在服务端电脑上运行上面的命令。
2. 右上角头像 →「登录与设备」→「修改密码」，这样登录进来的不用输当前密码。预期：提示「密码已修改」。

电脑丢了或借出去了：头像 →「登录与设备」→ 对那台点「移除」，它立即退出登录。点「退出登录」也会让当前这台不再被记住。

## 重置管理员密码

打不开浏览器或账号被停用时用这个，平时按上一节做。在服务端机器上运行（`--data-root` 与 `serve` 用的一致；服务端不必停）：

```bash
.venv/bin/algogauge-server admin list                                   # 列出账号
.venv/bin/algogauge-server admin reset-password                         # 重置 admin：终端里输两次新密码
.venv/bin/algogauge-server admin reset-password --user <账号> --generate  # 随机生成新密码并打印一次
```

| 参数 | 含义 |
|---|---|
| `--user` | 账号，默认 `admin` |
| `--password` | 直接给新密码（至少 8 个字符；会留在 shell 历史里） |
| `--generate` | 随机生成；不在终端里运行（管道、脚本）时不给参数也是随机生成 |

结果：只改密码，已登录的会话与记住的设备不受影响（要一起退出，在「登录与设备」里移除）；被停用的账号重新启用；审计日志记一条 `admin_password_reset`。

## 机器怎么知道服务端在哪

| 方式 | 触发 | 校验 |
|---|---|---|
| 包内嵌地址 | `build_bundle.py --server-url` 写入包内 `server.json`；界面「发布当前版本」自动写入 | — |
| 服务端主动通告 | 服务端 UDP `45872` 广播：启动后 10 分钟内每 30 秒一次，之后每 5 分钟一次；本机换了 IP 时立即重新开始；「机器配对」→「召集机器」或顶栏「快捷操作」→「召集机器」立即发一次 | Agent 到通告地址做挑战应答（`/api/v1/agent/whoami`），验签后切换 |
| UDP 发现（兜底） | Agent 连不上时每 3 轮（约 90 秒）向 UDP `45871` 广播一次，直到连上 | 应答用发布私钥签名，Agent 用包内公钥验签；无公钥不发现；记着服务端实例 ID 时只认同一台 |
| 评测机找回服务端 | 评测机连着 2 次连不上时，看本机，再向 UDP `45871` 广播，直到连上 | 服务端用评测机令牌的哈希应答，对得上才切换 |

→ 见 [`design/07-ops-and-install.md §7.3`](design/07-ops-and-install.md)、[`design/09-server-announce.md`](design/09-server-announce.md)、[ADR-0015](decisions/ADR-0015-server-announce.md)。

```bash
# 打包时内嵌地址
python3 agent/packaging/build_bundle.py --server-url http://10.0.0.5:8000

# 装机
sudo python3 install.py --bundle ./x.tar.gz --sha256 <校验和>              # 用包内地址
sudo python3 install.py --bundle ./x.tar.gz --server http://1.2.3.4:8000  # 覆盖
sudo python3 install.py --bundle ./x.tar.gz --no-discover                 # 禁止发现
```

### 对外地址

| 优先级 | 来源 |
|---|---|
| 1 | `ALGOGAUGE_PUBLIC_URL` / `serve --public-url` |
| 2 | 请求来源反推的本机地址 |
| 3 | 管理界面访问过的非回环 `Host` |
| 4 | 请求来自服务端本机（用 `localhost` 打开管理界面）时，默认出口网卡的地址 |
| — | 都没有：不内嵌、不应答发现，不退回 `127.0.0.1` |

查看当前值：

- 启动日志：`对外地址: http://…（显式配置）` 或 `对外地址: 还没有`；后者正常，此时向局域网通告本机各网卡的地址；首次从局域网打开管理界面时补打 `对外地址: http://10.0.0.5:8000（来源：…）`。
- `GET /healthz` 的 `public_url`（无则 `null`）。

考试机要经域名、端口映射或反向代理访问服务端时，用 `ALGOGAUGE_PUBLIC_URL` 写明那个地址。⚠️ 不要在里面写会变的 IP：换了 IP 之后，考试机与评测机会一直去连旧地址。

### 服务端换了 IP

服务端监听 `0.0.0.0`、没有设 `ALGOGAUGE_PUBLIC_URL` / `--public-url` 时不用重启，也不用改配置：

| 谁 | 会怎样 |
|---|---|
| 考试机上的 Agent | 听到通告后，下一次心跳时切换，一般一分钟内；收不到广播的，连续 3 轮连不上后自己找 |
| 评测机 | 一般一分钟内自动找回；手上的任务评完后照常交回 |
| 浏览器里打开的考生页、管理页 | ⚠️ 不会自动跳转，要用新地址重新打开；用考号和密码登录的考生要重新登录 |

- 只能在同一个局域网里找回。服务端换到了别的网段，或交换机隔离广播时，要在每台机器上改地址。
- 服务端的防火墙要放行 TCP `8000`、`80` 与 UDP `45871`。Windows 连上新网络后可能把它当成「公用网络」，之前的放行规则不一定适用。
- 想让浏览器地址也不变：在路由器上给服务端固定分配一个 IP。

### 通告收不到

| 现象 | 处理 |
|---|---|
| 机器开 ufw / 交换机隔离广播 | 通告无效，依赖 Agent 主动发现；或装机时 `--discover-address <服务端>` 单播 |
| 不需要通告 | `ALGOGAUGE_ANNOUNCE=false` |

发现应答不大于探测：探测短于 640 字节不应答，地址过长时不应答。

## 发一个 Agent 版本

服务端在源码仓库中运行时：

1. 「Agent 发布」→「发布当前版本」卡片 → 核对版本号 → 构建。预期：版本列表新增一行，状态为未铺开。
2. 该行「铺开」。未铺开的版本机器不可见，装机入口也不发。预期：下一轮心跳后「机器配对」的「Agent 版本」列陆续变为新版本（`upgrade.mode=apply`）。

命令行等价：

```bash
python3 agent/packaging/build_bundle.py --out dist/algogauge-agent-<版本>.tar.gz
```

| 拒绝情况 | 现象 | 处理 |
|---|---|---|
| 提交的版本号 ≠ `agent/syncoj_agent/__init__.py` 的 `__version__` | 409，报出两个版本号 | 改版本号 |
| 缺私钥或公钥 | 拒绝构建 | 补 `.key/` 或设 `ALGOGAUGE_RELEASE_KEY` |
| 服务端无 `agent/` 源码（pip 安装的实例） | 「发布当前版本」不可用 | 用「上传新版本」上传离线包 |

附带密钥与「高级选项」→ 见 [`install-agent.md`](install-agent.md)「发版时附带统一注册密钥（可选）」。

## 系统更新

右上角头像 →「系统更新」。有新版本时头像上有一个点。

| 更新设置 | 默认 | 说明 |
|---|---|---|
| 自动更新 | 自动安装 | 每天检查一次（失败 6 小时后重试），先下载好，空闲时安装并重启；「只下载」等你点安装；「关闭」不联网，仍可手动检查 |
| 更新通道 | 正式版 | 「测试版」也接收 `-beta1` 这类版本，出了正式版照样升上去 |
| 比赛过程中 | 暂停 | 有场次进行中 / 封榜，或草稿场次临近开考、已到考试时间时不检查也不安装 |
| 来源 | 自动 | 自动：官网和 GitHub 的各条线路里挑最快的；GitHub：官方仓库 `muyangplus/algogauge`；官网：`www.muyangplus.top`，只有正式版；其他：自己填 GitHub `所有者/仓库名`，或返回同样 JSON 的 `https://` 发布接口地址 |
| GitHub 镜像 | 自动 | 来源选 GitHub 或别的仓库时才有。自动：直连和各镜像里挑最快的；直连；选一个镜像；其他镜像：自己填地址。来源是别的仓库时，镜像只搬安装包，检查更新仍直连 |
| HTTP 代理 | 不用 | 在「GitHub 镜像」里选，来源是自动或官网时在「代理」里选。检查、下载与装依赖都走它，不再用公共镜像。没填时按 `HTTPS_PROXY` 环境变量 |

能走的线路不止一条时，下载前每条各取安装包开头 256 KB 比速度，从快到慢依次试；断了或太慢就换下一条，从断的地方接着下。结果留一天。指定了一条就只走那一条，连不上会提示改回自动。不管从哪条下，都核对签名与 SHA-256。

镜像名单由官网维护，检查更新时顺便取最新的，取不到就用上次的或随程序带的。

官网、GitHub 和用到的镜像会看到服务端的出口 IP；官网的日志会记下载的 IP。不想连官网，把「来源」改成「GitHub」，「GitHub 镜像」改成「直连」。

「安装并重启」：有场次进行中时要再确认一次。服务端下载、校验、退出、换文件，再用原来的参数启动；页面自动刷新并显示更新内容。失败自动换回原版本，页面显示原因。

| 现象 | 处理 |
|---|---|
| 「不能在这里安装：程序目录是 git 检出」 | `git pull` 后 `pip install -e server` 和 `algogauge-server build-web`，再重启。`main` 上可能是测试版，只要正式版就 `git fetch --tags` 后 `git checkout v<版本号>` |
| 「数据目录在程序目录的 server 里」等 | 把数据或密钥移出会被替换的目录，用 `ALGOGAUGE_DATA_ROOT` / `ALGOGAUGE_KEY_DIR` 指过去 |
| 检查更新失败，直连不通 | 「来源」和「GitHub 镜像」用「自动」，或换一个镜像；来源是别的仓库时用 HTTP 代理 |
| 「发布清单的签名不对」 | 换一个来源或镜像再试；直连 GitHub 也这样就不要安装，到仓库报告 |
| 一直「自动更新已暂停」 | 考完的场次没有结束：在「场次管理」结束它，或填结束时间 |
| 更新后起不来 | 把 `.syncoj-update/old/` 里的目录换回程序目录，`pip install -e server`；库有迁移时一并换回数据目录里迁移前的备份 |

报问题 → 见 [`report-bug.md`](report-bug.md)。

更新只换服务端；机器要升级时照「发一个 Agent 版本」铺开。

## 备份与恢复

默认每天 3 点自动备份一次，保留 7 份；服务端当时没开就在启动一分钟后补。场次进行中（或临近开考）时推迟，结束后马上补一份；最多推迟一天。右上角头像 →「数据备份」可以立即备份、改时间、改保留份数（定时与手动各算各的）。

| 备份里有 | 备份里没有 |
|---|---|
| 数据库（场次、名单、机器配对、成绩、管理员账号） | 日志、缓存、本机评测机的工作目录 |
| 选手代码（含删掉的）与历史版本、下发文件、评测数据包、`judge_result/` | 程序本身：恢复前装好同版本或更新的算衡 |
| 密钥：发布签名密钥对、统一注册密钥、考生页令牌密钥、服务端实例 ID | 环境变量、systemd 单元 |

### 放在哪

默认在 `<数据目录>/backups/`，与数据同一块盘：防误删，不防磁盘损坏。换到另一块盘：

```bash
sudo mkdir -p /mnt/backup/algogauge && sudo chown <服务端账号> /mnt/backup/algogauge
ALGOGAUGE_BACKUP_DIR=/mnt/backup/algogauge algogauge-server serve …     # systemd 用 Environment=
```

⚠️ **备份里有密钥**：拿到发布签名私钥就能签出考试机接受的升级包。

- 备份目录是 0700、只有服务端账号能进；密钥与数据库文件是 0600。
- 盘上收不紧权限时（exFAT / FAT 的 U 盘、部分网络盘）照常备份数据，但不放密钥，界面与审计里会写明。用 ext4、xfs 等有权限位的文件系统。
- 备份没有加密。要带出机房或放到别人管的存储上时，先关掉「包含密钥」，或自己加密。
- 拷走时整个目录一起拷，并保留权限：`rsync -a` 或 `cp -a`。各份备份共用 `objects/`，单独一份不能恢复。
- 0.17.0 之前的备份目录叫 `syncoj-backups/`，照常能列出、能恢复，下次备份时自动改名；自己定时拷走它的脚本要改路径。

### 恢复

```bash
algogauge-server backup create                        # 立即备份一份，服务端不用停
algogauge-server backup list                          # 列出备份
algogauge-server backup restore                       # 校验最近一份，不改动任何文件
algogauge-server backup restore <备份名> --yes         # 停掉服务端后恢复
```

恢复到新服务器：装好算衡（不必 `init`），把备份目录拷过去，再：

```bash
algogauge-server backup restore --from /拷到的位置/algogauge-backups --yes
```

`--data-root`、`ALGOGAUGE_KEY_DIR` / `ALGOGAUGE_RELEASE_KEY` 与 `serve` 用的一致，并用服务端账号运行。

| 恢复之后 | 说明 |
|---|---|
| 原来的数据 | 在 `<数据目录>/before-restore-<时间>/`，被换下的密钥在它的 `keys/`；确认无误后自己删 |
| 考试机 | 照常连接，不用重新配对；备份之后才注册的机器会重新注册，要再配对一次 |
| 备份之后交的代码 | 场次还在进行时，机器下一次心跳会重新传上来 |
| 服务端换了 IP | 不用操作，考试机与评测机自己找回来 → 见「服务端换了 IP」 |

| 现象 | 处理 |
|---|---|
| 「服务端还在运行」 | 停掉用同一数据目录的 `serve` |
| 「备份来自更新的算衡」 | 把程序升级到同一版本或更新 |
| 「有 N 份内容已损坏或缺失」 | 换一份备份；没有更好的就加 `--skip-damaged` 恢复其余的 |
| 「数据目录属于另一个账号」 | 用提示里的账号运行 |
| 「备份目录 … 不存在」 | 磁盘没有挂上 |

## 服务端磁盘空间

管理端顶部出现提醒时：

| 级别 | 剩余空间低于 | 影响 |
|---|---|---|
| 偏低 | 总容量的 10%，最少 1 GB、最多 5 GB | 只提醒 |
| 即将写满 | 总容量的 3%，最少 200 MB、最多 1 GB | 拒收下发文件与数据包（`507 disk_full`），备份失败；选手代码照收 |

腾空间：删掉不要的旧场次与发布版本；减少备份的保留份数，或把备份换到另一块盘（同一块盘上，被备份引用的内容要等那几份备份过期才真正释放）；数据目录里确认不要的 `syncoj.db.bak-*` 与 `before-restore-*`。

## 异常通知

服务端磁盘不足、备份失败、机器大量掉线时发到群里。服务端要能访问外网。

1. 在群里添加机器人，复制 Webhook 地址：
   - 企业微信：群设置 →「群机器人」。
   - 钉钉：群设置 →「机器人」→「自定义」；安全设置选「加签」并记下 `SEC` 开头的密钥，或选「自定义关键词」填 `算衡`。
2. 管理端右上角头像 →「异常通知」，填地址，保存，点「发送测试」。

| 现象 | 处理 |
|---|---|
| 「发送失败：…」 | 服务端上不了外网；要走代理就给 `serve` 设环境变量 `HTTPS_PROXY` |
| 「拒收：…」 | 括号里是对方的错误码：地址失效就重新添加机器人；钉钉的 `310000` 是安全设置没通过（密钥、关键词或 IP） |
| 「返回的不是机器人接口的应答」 | 多半被上网认证页截住了 |

⚠️ 拿到机器人地址的人就能往群里发消息。地址存在数据库里，备份里也有，外泄后在群里删掉这个机器人。

## 给外部程序签发访问令牌

出题工作台、成绩分析这类程序用访问令牌连服务端，不用管理员密码。

1. 「评测」→「题目」卡片 →「访问令牌」→「签发」。
2. 填名称，选场次，在「只读」「写入」「高风险」里逐项勾权限，只勾用得到的。默认只勾「导入题目」、只限当前场次。
3. 选有效期：只含只读权限时默认 30 天，其余默认 7 天。
4. 签发后复制令牌交给那个程序。预期：列表里多出一行「有效」。令牌只显示这一次。
5. 不用了或泄漏了：该行「吊销」，立即失效。

- 管名单库、考试机、评测机和系统设置的权限只能签发给「全部场次」。
- 权限签发后不能改，要换就重新签发一枚。
- 程序改成绩、删数据、公布成绩、操作考试机之前，会先拿到影响范围，再发一次才执行。⚠️ 服务端不知道有没有人看过，由那个程序负责给人确认。
- 用过哪些接口、被拒的调用，都在「审计日志」的「访问令牌」分类里。

每项权限能做什么、接口怎么调 → 见 [`reference/integration-api.md`](reference/integration-api.md)。

<picture><source media="(prefers-color-scheme: dark)" srcset="images/access-tokens-dark.png"><img alt="签发访问令牌：按只读、写入、高风险勾选权限" src="images/access-tokens-light.png" width="800"></picture>

## 命令行等价流程

```bash
# 场次与选手
algogauge-server contest create --name "2025 校内模拟赛"     # 可选 --slug / --status draft|running|frozen|closed（默认 running）/ --note
algogauge-server contest import-players --contest 2025 --file roster.csv
algogauge-server contest list

# 统一注册密钥（明文只显示一次）
algogauge-server bootstrap-key issue --label "2025 机房镜像" --expires-days 30 \
    --out /srv/algogauge/bootstrap.key      # 同时写成 root 只读文件
algogauge-server bootstrap-key list
algogauge-server bootstrap-key pending      # 未配对的机器（含配对码剩余时间）
algogauge-server bootstrap-key revoke --id 1

# 删库重建（⚠️ 删除全部数据；不带 --yes 只打印计划）
algogauge-server db reset --yes [--keep-admin]
```

名单 CSV：列顺序 `选手编号,姓名,座位,分组`，仅编号必填；逗号或制表符分隔；自动跳过表头与 `#` 注释行。

## 心跳停了怎么排查

### 第一步：服务端

1. 「选手状态」或「机器配对」：看「最后心跳」列。离线阈值默认 **90 秒**，在「机器配对」→「运行参数」修改。
2. 「审计日志」筛 `agent_`：`agent_revoke`（凭据作废）、`agent_unbind`（解除配对）、`agent_uninstall`（请求卸载）；`contest_auto_closed`（场次到点自动结束）、`contest_archive`（场次已归档：机器不再进入）。
   机器回报「这台机器在场次所用的名单里没有绑定」：场次默认名单与机器绑定的名单不同 →「名单库」对场次默认名单「按姓名匹配机器」（[`quickstart.md`](quickstart.md)「一台机器绑多份名单」）。
3. 服务端日志搜机器名或 `machine_id`：

| 响应 | 含义 | 心跳 |
|---|---|---|
| `401` | 凭据失效（作废 / 换库），Agent 清本地凭据回到等待注册 | 停止 |
| `403 pairing_required` / `contest_player_missing` | 未绑人，或场次里没有此人 | 继续 |
| `409 contest_ended` | 场次时间窗结束 | 正常安静，不再上传 |
| `404` | `agent.ini` 地址指错 | 停止 |

### 第二步：机器

```bash
systemctl status algogauge-agent --no-pager -l | head -20
systemctl status algogauge-agent-enroll.service --no-pager -l | head -20
journalctl -u algogauge-agent -n 50 --no-pager
journalctl -u algogauge-agent-enroll.service -n 50 --no-pager
sudo tail -n 100 /var/lib/algogauge/agent.log
sudo ls -l /etc/algogauge/ /var/lib/algogauge/
df -h /; systemctl show algogauge-agent -p NRestarts -p ExecMainStatus -p User
```

| 现象 | 原因 | 处理 |
|---|---|---|
| `226/NAMESPACE`，服务反复起不来 | `ReadWritePaths=` 含不存在的目录 | 升级到每条路径带 `-` 的版本 |
| `统一密钥文件 … 读不出来` + exit 1 | 旧版 Agent 自己读 root 只读密钥 | 升级；新版由 `algogauge-agent-enroll.service` 注册 |
| `Start request repeated too quickly` | systemd 重启额度用完 | 修根因后 `systemctl reset-failed algogauge-agent && systemctl start algogauge-agent` |
| 注册单元 `HTTP 403 bootstrap_key_revoked` | 服务端不认机器上的密钥 | 重新签发 → 覆盖 `/etc/algogauge/bootstrap.key`（0600、属主 root）→ 重跑注册单元 |
| 注册单元 `HTTP 409 machine_online` | 同一 `machine_uuid` 的机器还在线 | 原机重装：等它离线，自动重试；离线阈值调到 120 秒以上时要手工重跑注册单元。克隆机：删掉 `/etc/algogauge/machine_uuid` 与状态目录里的 `credential.json`、`machine_uuid` 后重跑安装器 |
| 注册单元 `Permission denied: '/etc/algogauge/agent.ini'` | 老安装留下的 0600 配置，属主不是现在的运行账号 | 重跑安装器，再清限流状态 |
| 服务在跑、日志安静、服务端无 tick | 无凭据，等待注册 | `systemctl status algogauge-agent-enroll` |
| `activating (auto-restart)` | 起不来或起来就崩 | `journalctl -u algogauge-agent -n 50` |
| 机器时间偏差大 | 配对码 / 令牌时效判断错误 | 校时（开 NTP） |
| 服务端换了 IP | 一分钟后机器仍没连回来 | 先看启动命令：带着写了旧 IP 的 `--public-url` 就去掉再启动；没有就点「机器配对」→「召集机器」，再看上面「服务端换了 IP」一节 |
| `agent.log` 出现 `实例 ID 与本机记住的不同` / `不认得这台机器` | 局域网里应答的不是原来那台服务端（数据目录重建过、或隔壁考场），或原来那台已删除这台机器 | 确认要连新服务端：改 `agent.ini` 的地址（连上后实例 ID 自动更新）或重装；实例 ID 在 `<data_root>/server-id`，迁移服务端时连数据目录一起搬 |

前台跑一轮：

```bash
sudo -u <运行账号> /usr/bin/python3 -E -s /opt/algogauge/current/run_agent.py \
    --config /etc/algogauge/agent.ini --verbose --once
```

只校验配置（打印出错的键）：

```bash
sudo -u <运行账号> /usr/bin/python3 -E -s /opt/algogauge/current/run_agent.py \
    --config /etc/algogauge/agent.ini --check
```

### 第三步：非故障的安静

| 情况 | 表现 |
|---|---|
| 场次时间窗结束 | 409 `contest_ended`，Agent 停止上传 |
| 未超离线阈值 | 90 秒内无心跳仍显示在线 |
| 正在升级 | `agent.log` 出现 `upgrade_*`：下载 → 验签 → 切目录 → 重启；新版起不来时启动守卫自动回滚 |
| 大文件下发中 | tick 间隔收紧到 2 秒，列表显示在线 |
