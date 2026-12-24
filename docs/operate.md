# 服务端运维

## 部署

```bash
python -m venv .venv && .venv/bin/pip install -e "server[dev]"
.venv/bin/syncoj-server init                    # 建库 + 管理员 + .key/ 下的密钥
.venv/bin/syncoj-server serve --host 0.0.0.0    # 管理端 :8000，公开端口 :80
```

| `serve` 参数 | 默认 | 说明 |
|---|---|---|
| `--host` | `127.0.0.1` | 监听地址 |
| `--port` | `8000` | 管理端端口 |
| `--public-url` | 空 | 对考试机的地址，同 `SYNCOJ_PUBLIC_URL` |
| `--log-level` | `info` | `critical` / `error` / `warning` / `info` / `debug` / `trace` |
| `--quiet-access` | 关 | 关闭访问日志 |
| `--rebuild-web` | 关 | 前端构建过期时先重新构建再启动（需要 npm） |

全局参数：`--data-root`（默认 `runtime/server`）、`--verbose`。`syncoj-server info` 打印配置与统计。

### 前端构建是否过期

`serve` 启动时比对 `web/dist/build-info.json`（构建时写入的版本号与前端源码指纹）与当前代码：

| 情况 | 启动日志 |
|---|---|
| 一致 | 无提示 |
| 版本号不同、`web/` 源码改过、或产物里没有 `build-info.json` | `[!] 前端构建已过期（原因），管理界面仍是旧版本。` 并给出命令 |

重新构建（需要 Node.js）：

```bash
.venv/bin/syncoj-server build-web            # 没有 node_modules 或 package-lock.json 更新过时先 npm ci，再 npm run build
.venv/bin/syncoj-server build-web --install  # 强制先 npm ci
```

或启动时加 `--rebuild-web`：过期则先构建再启动，构建失败不启动。发布包自带构建好的前端，版本一致时无提示。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `SYNCOJ_DATA_ROOT` | `runtime/server` | 数据目录 |
| `SYNCOJ_BACKUP_DIR` | 数据目录下的 `backups/` | 备份放到这个目录下的 `syncoj-backups/`；目录要已存在且服务端账号可写 → 见「备份与恢复」 |
| `SYNCOJ_KEY_DIR` | 源码仓库内为 `.key/` | 密钥目录 |
| `SYNCOJ_RELEASE_KEY` | `<密钥目录>/release-key.pem`（存在才用） | 发布签名私钥，优先于密钥目录 |
| `SYNCOJ_PUBLIC_URL` | 空 | 对考试机的地址 |
| `SYNCOJ_PUBLIC_PORT` | `80` | 公开端口；`0` 关闭 → 见 [`quickstart.md`](quickstart.md)「两个端口」 |
| `SYNCOJ_WEB_DIST` | 自动探测 `web/dist` | 前端产物目录；不存在则只提供 API |
| `SYNCOJ_DISCOVERY` | `true` | 应答局域网发现探测 |
| `SYNCOJ_DISCOVERY_PORT` | `45871` | 发现 UDP 端口 |
| `SYNCOJ_DISCOVERY_MIN_PROBE` | `640` | 探测报文最小字节数 |
| `SYNCOJ_ANNOUNCE` | `true` | 服务端主动通告 |
| `SYNCOJ_ANNOUNCE_PORT` | `45872` | 通告 UDP 端口 |
| `SYNCOJ_TZ` | `+08:00` | 界面显示用的时区：固定偏移（`+08:00` / `-05:30` / `+8`）、`UTC`，或 `Asia/Shanghai` 等中国时区别名；库里一律存 UTC |
| `SYNCOJ_DEFAULT_FILE_PATTERN` | `{ident}/{ident}.cpp` | 题目未配代码路径时的默认 glob |
| `SYNCOJ_JUDGE_LOCAL_RUN_AS` | `nobody` | 本机评测机用 rlimit 后端且服务端以 root 运行时，选手程序的运行账号 |

⚠️ 改 `SYNCOJ_DISCOVERY_PORT` / `SYNCOJ_ANNOUNCE_PORT` 需整间机房 Agent 同步修改。

Agent 装机 → 见 [`install-agent.md`](install-agent.md)；自带评测与评测机 → 见 [`judge.md`](judge.md)。

## 密钥从哪来：`.key/`

```text
.key/                         ← 不进版本库（目录内 .gitignore + 根 .gitignore）
├── release-key.pem           发布签名私钥  0600
├── release-key.pub.json      对应公钥（打包 Agent 时内嵌）
└── bootstrap.key             统一注册密钥  0600（哈希同时写进库）
```

| 环节 | 行为 |
|---|---|
| `syncoj-server init` | 缺哪把建哪把；已有的不覆盖、不轮换；输出建了 / 找到了什么 |
| 服务端取私钥 | `SYNCOJ_RELEASE_KEY` > `.key/release-key.pem`；都没有则不提供升级 |
| `build_bundle.py` | 默认打入 `.key/release-key.pub.json`（存在才用）；`--public-key` 路径错误时报错退出 |
| `install.py` | 统一密钥：`--bootstrap-key` > `--bootstrap-key-file` > `.key/bootstrap.key`（存在才用）> 无；包内公钥落到机器配置目录，`agent.ini` 指向该副本 |
| `syncoj-server db reset` | 服务端停着才能跑；只删库，不动 `.key/`；之后 `init` 补登记密钥哈希，已吊销的不恢复 |

生产部署：用 `SYNCOJ_KEY_DIR` / `SYNCOJ_RELEASE_KEY` 指向仅服务端账号可读的目录。

⚠️ 持有 `.key/release-key.pem` 即可签出考试机接受的升级包 → 见 [`design/07-ops-and-install.md`](design/07-ops-and-install.md)。

手工生成发布密钥对：

```bash
syncoj-server genkey --out /etc/syncoj/release-key.pem   # 公钥默认同目录 .pub.json；--bits 默认 2048；--force 覆盖
```

## 重置管理员密码

在服务端机器上运行（`--data-root` 与 `serve` 用的一致；服务端不必停）：

```bash
.venv/bin/syncoj-server admin list                                   # 列出账号
.venv/bin/syncoj-server admin reset-password                         # 重置 admin：终端里输两次新密码
.venv/bin/syncoj-server admin reset-password --user <账号> --generate  # 随机生成新密码并打印一次
```

| 参数 | 含义 |
|---|---|
| `--user` | 账号，默认 `admin` |
| `--password` | 直接给新密码（至少 8 个字符；会留在 shell 历史里） |
| `--generate` | 随机生成；不在终端里运行（管道、脚本）时不给参数也是随机生成 |

结果：只改密码，已登录的会话不受影响；被停用的账号重新启用；审计日志记一条 `admin_password_reset`。

## 机器怎么知道服务端在哪

| 方式 | 触发 | 校验 |
|---|---|---|
| 包内嵌地址 | `build_bundle.py --server-url` 写入包内 `server.json`；界面「发布当前版本」自动写入 | — |
| 服务端主动通告 | 服务端 UDP `45872` 广播：启动后 10 分钟内每 30 秒一次，之后每 5 分钟一次；「机器配对」→「召集机器」或顶栏「快捷操作」→「召集机器」立即发一次 | Agent 到通告地址做挑战应答（`/api/v1/agent/whoami`），验签后切换 |
| UDP 发现（兜底） | Agent 连不上时每 3 轮（约 90 秒）向 UDP `45871` 广播一次，直到连上 | 应答用发布私钥签名，Agent 用包内公钥验签；无公钥不发现；记着服务端实例 ID 时只认同一台 |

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
| 1 | `SYNCOJ_PUBLIC_URL` / `serve --public-url` |
| 2 | 请求来源反推的本机地址 |
| 3 | 管理界面访问过的非回环 `Host` |
| — | 都没有：不内嵌、不应答发现，不退回 `127.0.0.1` |

查看当前值：

- 启动日志：`对外地址: http://…（显式配置）` 或 `对外地址: 还没有`；首次从局域网打开管理界面时补打 `对外地址: http://10.0.0.5:8000（来源：…）`。
- `GET /healthz` 的 `public_url`（无则 `null`）。

来源不是显式配置时，用 `SYNCOJ_PUBLIC_URL` 固定。

### 通告收不到

| 现象 | 处理 |
|---|---|
| 机器开 ufw / 交换机隔离广播 | 通告无效，依赖 Agent 主动发现；或装机时 `--discover-address <服务端>` 单播 |
| 不需要通告 | `SYNCOJ_ANNOUNCE=false` |

发现应答不大于探测：探测短于 640 字节不应答，地址过长时不应答。

## 考试中换机器

1. 旧机器还绑着：「选手状态」→「更多」→「解除全部绑定」。
2. 新机器开机后按配对码配给同一个人（或用备用机「改派」）。
3. 已回收的最新代码自动写回新机器的选手目录，进度显示在「选手状态」的「机器」列；没自动开始时点「更多」→「恢复代码」。

- 新机器上已经写过的同名文件保留；旧机器坏掉前没传上来的改动找不回来。
- 新机器的 Agent 要是支持恢复的版本，旧版会显示「无响应」。
- 下发过的题面等文件自动补发，开考前换机也一样；已取消的不补，没到点的定时下发照原定时间发。
- 与选手代码同名的下发文件（如代码模板）不补发，免得盖掉选手写的。

## 机器断网时补交代码

1. 把选手目录拷到 U 盘，在能打开管理端的电脑上进「代码台账」→「补交代码」。
2. 选选手，再选文件或整个文件夹；核对「放到」与「题目」，不对的直接改「放到」。
3. 点「补交」。没开自动评测的场次，到「评测」里排一次。

- 场次结束后也能补；已归档的先取消归档。
- 机器之后重新联网，旧内容不会盖掉补交的；选手又改过的新内容会照常收上来，两版都在版本历史里。

## 考后清理考试机

1. 结束场次，关机之前打开「考后清理」。
2. 「清理考试机」→ 输入场次名称。在线的机器约半分钟内执行，离线的下次开机时执行。
3. 「有文件没回收」的机器什么都没删：需要的先从机器上拷出来「补交代码」，再点「重试」；不需要的点「丢弃并清理」。

- 删除无法恢复。选手目录里的所有文件都会删掉，不只是代码。
- 选手存在别处的文件和回收站不会清理。
- 没执行完就开始下一场的话，相应机器的清理自动取消，上一场的文件还在。
- Agent 要是支持清理的版本，旧版会提示「可能需要升级」。

## 发一个 Agent 版本

服务端在源码仓库中运行时：

1. 「Agent 发布」→「发布当前版本」卡片 → 核对版本号 → 构建。预期：版本列表新增一行，状态为未铺开。
2. 该行「铺开」。未铺开的版本机器不可见，装机入口也不发。预期：下一轮心跳后「机器配对」的「Agent 版本」列陆续变为新版本（`upgrade.mode=apply`）。

命令行等价：

```bash
python3 agent/packaging/build_bundle.py --out dist/syncoj-agent-<版本>.tar.gz
```

| 拒绝情况 | 现象 | 处理 |
|---|---|---|
| 提交的版本号 ≠ `agent/syncoj_agent/__init__.py` 的 `__version__` | 409，报出两个版本号 | 改版本号 |
| 缺私钥或公钥 | 拒绝构建 | 补 `.key/` 或设 `SYNCOJ_RELEASE_KEY` |
| 服务端无 `agent/` 源码（pip 安装的实例） | 「发布当前版本」不可用 | 用「上传新版本」上传离线包 |

附带密钥与「高级选项」→ 见 [`install-agent.md`](install-agent.md)「发版时附带统一注册密钥（可选）」。

## 系统更新

右上角头像 →「系统更新」。有新版本时头像上有一个点。

| 更新设置 | 默认 | 说明 |
|---|---|---|
| 自动更新 | 自动安装 | 每天检查一次（失败 6 小时后重试），先下载好，空闲时安装并重启；「只下载」等你点安装；「关闭」不联网，仍可手动检查 |
| 更新通道 | 正式版 | 「测试版」也接收 `-beta1` 这类版本，出了正式版照样升上去 |
| 比赛过程中 | 暂停 | 有场次进行中 / 封榜，或草稿场次临近开考、已到考试时间时不检查也不安装 |
| 更新来源 | `muyangplus/syncoj` | GitHub `所有者/仓库名`，或返回同样 JSON 的 `https://` 发布接口地址 |
| 代理源 | 自动 | 自动：先直连，失败或 5 分钟没下完就依次换内置的国内镜像；直连：只连更新来源；国内镜像：`gh-proxy.com`、`gh-proxy.org`、`github.ednovas.xyz`、`fastgit.cc` 选一个，或在「其他镜像」里自己填，只对 GitHub 来源有效；HTTP 代理：检查、下载与装依赖都走它。更新来源是别的仓库时，镜像只搬安装包，检查更新仍直连。没用 HTTP 代理时按 `HTTPS_PROXY` 环境变量 |

「安装并重启」：有场次进行中时要再确认一次。服务端下载、校验、退出、换文件，再用原来的参数启动；页面自动刷新并显示更新内容。失败自动换回原版本，页面显示原因。

| 现象 | 处理 |
|---|---|
| 「不能在这里安装：程序目录是 git 检出」 | `git pull` 后 `syncoj-server build-web`，再重启 |
| 「数据目录在程序目录的 server 里」等 | 把数据或密钥移出会被替换的目录，用 `SYNCOJ_DATA_ROOT` / `SYNCOJ_KEY_DIR` 指过去 |
| 检查更新失败，直连不通 | 代理源用「自动」或换一个镜像；更新来源不是官方仓库时用 HTTP 代理 |
| 「发布清单的签名不对」 | 换代理源再试；直连也这样就不要安装，到仓库报告 |
| 一直「自动更新已暂停」 | 考完的场次没有结束：在「场次管理」结束它，或填结束时间 |
| 更新后起不来 | 把 `.syncoj-update/old/` 里的目录换回程序目录，`pip install -e server`；库有迁移时一并换回数据目录里迁移前的备份 |

报问题：右上角头像 →「复制诊断信息」，贴进 issue。

更新只换服务端；机器要升级时照「发一个 Agent 版本」铺开。

## 备份与恢复

默认每天 3 点自动备份一次，保留 7 份；服务端当时没开就在启动一分钟后补。场次进行中（或临近开考）时推迟，结束后马上补一份；最多推迟一天。右上角头像 →「数据备份」可以立即备份、改时间、改保留份数（定时与手动各算各的）。

| 备份里有 | 备份里没有 |
|---|---|
| 数据库（场次、名单、机器配对、成绩、管理员账号） | 日志、缓存、本机评测机的工作目录 |
| 选手代码（含删掉的）与历史版本、下发文件、评测数据包、`judge_result/` | 程序本身：恢复前装好同版本或更新的 SyncOJ |
| 密钥：发布签名密钥对、统一注册密钥、考生页令牌密钥、服务端实例 ID | 环境变量、systemd 单元 |

### 放在哪

默认在 `<数据目录>/backups/`，与数据同一块盘：防误删，不防磁盘损坏。换到另一块盘：

```bash
sudo mkdir -p /mnt/backup/syncoj && sudo chown <服务端账号> /mnt/backup/syncoj
SYNCOJ_BACKUP_DIR=/mnt/backup/syncoj syncoj-server serve …     # systemd 用 Environment=
```

⚠️ **备份里有密钥**：拿到发布签名私钥就能签出考试机接受的升级包。

- 备份目录是 0700、只有服务端账号能进；密钥与数据库文件是 0600。
- 盘上收不紧权限时（exFAT / FAT 的 U 盘、部分网络盘）照常备份数据，但不放密钥，界面与审计里会写明。用 ext4、xfs 等有权限位的文件系统。
- 备份没有加密。要带出机房或放到别人管的存储上时，先关掉「包含密钥」，或自己加密。
- 拷走时整个目录一起拷，并保留权限：`rsync -a` 或 `cp -a`。各份备份共用 `objects/`，单独一份不能恢复。

### 恢复

```bash
syncoj-server backup list                          # 列出备份
syncoj-server backup restore                       # 校验最近一份，不改动任何文件
syncoj-server backup restore <备份名> --yes         # 停掉服务端后恢复
```

恢复到新服务器：装好 SyncOJ（不必 `init`），把备份目录拷过去，再：

```bash
syncoj-server backup restore --from /拷到的位置/syncoj-backups --yes
```

`--data-root`、`SYNCOJ_KEY_DIR` / `SYNCOJ_RELEASE_KEY` 与 `serve` 用的一致，并用服务端账号运行。

| 恢复之后 | 说明 |
|---|---|
| 原来的数据 | 在 `<数据目录>/before-restore-<时间>/`，被换下的密钥在它的 `keys/`；确认无误后自己删 |
| 考试机 | 照常连接，不用重新配对；备份之后才注册的机器会重新注册，要再配对一次 |
| 备份之后交的代码 | 场次还在进行时，机器下一次心跳会重新传上来 |
| 服务端换了 IP | 「机器配对」→「召集机器」 |

| 现象 | 处理 |
|---|---|
| 「服务端还在运行」 | 停掉用同一数据目录的 `serve` |
| 「备份来自更新的 SyncOJ」 | 把程序升级到同一版本或更新 |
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
   - 钉钉：群设置 →「机器人」→「自定义」；安全设置选「加签」并记下 `SEC` 开头的密钥，或选「自定义关键词」填 `SyncOJ`。
2. 管理端右上角头像 →「异常通知」，填地址，保存，点「发送测试」。

| 现象 | 处理 |
|---|---|
| 「发送失败：…」 | 服务端上不了外网；要走代理就给 `serve` 设环境变量 `HTTPS_PROXY` |
| 「拒收：…」 | 括号里是对方的错误码：地址失效就重新添加机器人；钉钉的 `310000` 是安全设置没通过（密钥、关键词或 IP） |
| 「返回的不是机器人接口的应答」 | 多半被上网认证页截住了 |

⚠️ 拿到机器人地址的人就能往群里发消息。地址存在数据库里，备份里也有，外泄后在群里删掉这个机器人。

## 发布 SyncOJ（GitHub Release）

1. 四处版本号改成同一个值：`server/pyproject.toml`、两个 `__init__.py`、`web/package.json`；`CHANGELOG.md` 的「未发布」改成 `## <版本号>（<日期>）`。
2. 检查：

   ```bash
   python scripts/release.py versions
   ./scripts/check.sh
   ```

3. 触发发布，二选一：
   - 推标签：

     ```bash
     git tag v<版本号> && git push origin v<版本号>
     ```

   - GitHub → Actions →「release」→ Run workflow，`version` 填 `<版本号>`（不带 `v`）。在 `main` 当前提交上检查、构建，最后打标签并发布；标签已存在则失败。

`.github/workflows/release.yml` 依次：`release.py versions --tag` 对账 → 复用 `check.yml` 全量检查（含 systemd 245 冒烟）→ `release.py build` → 从上一个正式版升级一次（`rehearse_update.py`）→ `release.py sign` → `gh release create`。版本号带 `-alpha1` / `-beta1` / `-rc1` 后缀发为预发布，只有选了测试版通道的服务端会收到。

| 产物 | 内容 |
|---|---|
| `syncoj-<版本>.tar.gz` | 源码 + 预构建 `web/dist`，解开后 `pip install -e server`；第三方许可证：根目录 `THIRD-PARTY-LICENSES.md`、`web/dist/assets/third-party-licenses.txt`（打包进前端产物的全部第三方包） |
| `syncoj-agent-<版本>.tar.gz` | Agent 离线包，不带公钥、不带服务端地址 |
| `install.py`、`bootstrap.sh` | 独立安装器 |
| `SHA256SUMS` | 校验和 |
| `release.signed.json` | 服务端自更新认的签名清单 |

本地构建：`python scripts/release.py build --out dist [--tag v<版本号>]`。Release 里的 Agent 包需上传到本服务端签名铺开后机器才会升级 → 见 [`design/07-ops-and-install.md`](design/07-ops-and-install.md)「发布（CD）」。

### 更新的签名密钥（一次性）

```bash
python scripts/release.py genkey          # 私钥写到 ~/syncoj-update-signing-key.pem，公钥写进 release_keys.json
gh secret set SYNCOJ_UPDATE_SIGNING_KEY < ~/syncoj-update-signing-key.pem
```

没有 `gh`：仓库 Settings → Secrets and variables → Actions → New repository secret，把整个 PEM 文件的内容贴进去。提交 `server/syncoj_server/release_keys.json`；私钥另存一份离线备份。从带公钥的版本起，服务端只装签过名的官方发布。

## systemd 245 冒烟

```bash
python scripts/smoke_systemd245.py          # 需要 docker 与已安装的服务端（pip install -e server）
python scripts/smoke_systemd245.py --keep   # 失败后保留容器与临时目录
```

覆盖：umask 0 安装、日志与配对码、注册单元不跟随符号链接、升级切换、启动守卫回滚、主动通告切换、授权卸载、评测机一键安装与远程卸载（`ExecStopPost=+` 经 `systemd-run` 卸干净）。CI 同样运行。

## 命令行等价流程

```bash
# 场次与选手
syncoj-server contest create --name "2025 校内模拟赛"     # 可选 --slug / --status draft|running|frozen|closed（默认 running）/ --note
syncoj-server contest import-players --contest 2025 --file roster.csv
syncoj-server contest list

# 统一注册密钥（明文只显示一次）
syncoj-server bootstrap-key issue --label "2025 机房镜像" --expires-days 30 \
    --out /srv/syncoj/bootstrap.key      # 同时写成 root 只读文件
syncoj-server bootstrap-key list
syncoj-server bootstrap-key pending      # 未配对的机器（含配对码剩余时间）
syncoj-server bootstrap-key revoke --id 1

# 删库重建（⚠️ 删除全部数据；不带 --yes 只打印计划）
syncoj-server db reset --yes [--keep-admin]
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
systemctl status syncoj-agent --no-pager -l | head -20
systemctl status syncoj-agent-enroll.service --no-pager -l | head -20
journalctl -u syncoj-agent -n 50 --no-pager
journalctl -u syncoj-agent-enroll.service -n 50 --no-pager
sudo tail -n 100 /var/lib/syncoj/agent.log
sudo ls -l /etc/syncoj/ /var/lib/syncoj/
df -h /; systemctl show syncoj-agent -p NRestarts -p ExecMainStatus -p User
```

| 现象 | 原因 | 处理 |
|---|---|---|
| `226/NAMESPACE`，服务反复起不来 | `ReadWritePaths=` 含不存在的目录 | 升级到每条路径带 `-` 的版本 |
| `统一密钥文件 … 读不出来` + exit 1 | 旧版 Agent 自己读 root 只读密钥 | 升级；新版由 `syncoj-agent-enroll.service` 注册 |
| `Start request repeated too quickly` | systemd 重启额度用完 | 修根因后 `systemctl reset-failed syncoj-agent && systemctl start syncoj-agent` |
| 注册单元 `HTTP 403 bootstrap_key_revoked` | 服务端不认机器上的密钥 | 重新签发 → 覆盖 `/etc/syncoj/bootstrap.key`（0600、属主 root）→ 重跑注册单元 |
| 注册单元 `HTTP 409 machine_online` | 同一 `machine_uuid` 的机器还在线 | 原机重装：等它离线，自动重试；离线阈值调到 120 秒以上时要手工重跑注册单元。克隆机：删掉 `/etc/syncoj/machine_uuid` 与状态目录里的 `credential.json`、`machine_uuid` 后重跑安装器 |
| 注册单元 `Permission denied: '/etc/syncoj/agent.ini'` | 老安装留下的 0600 配置，属主不是现在的运行账号 | 重跑安装器，再清限流状态 |
| 服务在跑、日志安静、服务端无 tick | 无凭据，等待注册 | `systemctl status syncoj-agent-enroll` |
| `activating (auto-restart)` | 起不来或起来就崩 | `journalctl -u syncoj-agent -n 50` |
| 机器时间偏差大 | 配对码 / 令牌时效判断错误 | 校时（开 NTP） |
| 服务端换了 IP | 机器仍连旧地址 | 「机器配对」→「召集机器」（或顶栏「快捷操作」→「召集机器」）；不召集也会每约 90 秒自己找一次 |
| `agent.log` 出现 `实例 ID 与本机记住的不同` / `不认得这台机器` | 局域网里应答的不是原来那台服务端（数据目录重建过、或隔壁考场），或原来那台已删除这台机器 | 确认要连新服务端：改 `agent.ini` 的地址（连上后实例 ID 自动更新）或重装；实例 ID 在 `<data_root>/server-id`，迁移服务端时连数据目录一起搬 |

前台跑一轮：

```bash
sudo -u <运行账号> /usr/bin/python3 -E -s /opt/syncoj/current/run_agent.py \
    --config /etc/syncoj/agent.ini --verbose --once
```

只校验配置（打印出错的键）：

```bash
sudo -u <运行账号> /usr/bin/python3 -E -s /opt/syncoj/current/run_agent.py \
    --config /etc/syncoj/agent.ini --check
```

### 第三步：非故障的安静

| 情况 | 表现 |
|---|---|
| 场次时间窗结束 | 409 `contest_ended`，Agent 停止上传 |
| 未超离线阈值 | 90 秒内无心跳仍显示在线 |
| 正在升级 | `agent.log` 出现 `upgrade_*`：下载 → 验签 → 切目录 → 重启；新版起不来时启动守卫自动回滚 |
| 大文件下发中 | tick 间隔收紧到 2 秒，列表显示在线 |
