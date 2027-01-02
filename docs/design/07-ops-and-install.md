# 7. 运维与装机

决定：安装器**幂等、多入口、同一份逻辑**。只有一个 `install.py`（源码是 `agent/packaging/syncoj_install/` 包，由其中 `pack.py` 打成单文件：装机入口、发布产物、管理单元用的都是这一个；无 `install.sh`、无 `--mode`），入口由安装包来源决定：

```bash
python3 install.py --from-server --server http://<服务端>   # 从服务端拿已铺开的版本
python3 install.py --bundle <tar.gz> --sha256 <校验和>       # 离线包 / 镜像预装
python3 install.py --download-url <URL> --sha256 <校验和>    # 任意 URL
python3 install.py --from-dir <已解开的 Agent 目录>
curl … /api/v1/agent/install/bootstrap.sh | sudo sh -s -- …  # 在线自举：取回 install.py 再 --from-server
python3 install.py --uninstall [--yes] [--dry-run]           # 卸载
```

完整参数与步骤见 [`../install-agent.md`](../install-agent.md)。

- 已装则原地升级，未装则全量安装；重复执行结果一致。
- 凭据丢失自动重新 enroll，配对关系不受影响（服务端按 `machine_uuid` / 硬件指纹认回，不依赖机器上的文件）。
- **先验包、后动机器**：下载、校验和、归档内容、版本号、安装策略都在建账号和目录之前定下来，包有问题时机器上什么都不改；`--dry-run` 报本地包的真实版本与「跳过 / 覆盖」。否决单独一套计划对象：各步骤本来就幂等，中途失败重跑即可。
- **旧名字的目录**（`/opt/syncoj` 等，0.17.0 之前装的）在 `syncoj_install/legacy.py` 里搬：记账 → 停旧的 → 复制 → 照常安装 → 新的连续跑稳 10 秒 → 删旧的；任何一步失败按账退回，断电由开机运行的恢复单元接着处理。什么时候不搬、为什么不直接改名，见 [ADR-0027](../decisions/ADR-0027-rename-directories.md)。
- 离线包 = tar.gz（`syncoj_agent/` + `run_agent.py` 启动器，**不含安装器**；systemd 单元与 `agent.ini` 由安装器现场生成），不需要 pip 与网络。
- 在线自举 = `bootstrap.sh` 取回 `install.py`，再拉 tar.gz、对照台账校验 sha256，走同一条路径。

装机硬规则（有回归测试）：

1. **`bootstrap.key` 不写进 `agent.ini`**：后者选手账号可读。
2. **写文件显式用 LF**：Windows 上 `Path.write_text()` 写出 `\r\n`，systemd 解析 unit 失败且报错不指向行尾符。
3. **`agent.ini` 是 root:root 0644**：运行账号要读得到，但不能改 —— 注册单元以 root 把统一注册密钥发给其中的 `server.url`，选手改掉地址就能骗走密钥。

## 7.1 密钥从哪来：`.key/`

`algogauge-server init` 建好两把密钥（无需手工 genkey、指定私钥、拷公钥进包）：

```text
.key/                              ← 默认密钥目录（整个目录不进版本库）
├── release-key.pem                发布签名私钥  0600
├── release-key.pub.json           对应的公钥（装进离线包/镜像）
└── bootstrap.key                  统一注册密钥  0600（哈希同时入 bootstrap_key 表）
```

| 环节 | 行为 |
|---|---|
| `algogauge-server init` | 缺哪把建哪把，**已有的绝不覆盖、绝不轮换**；打印找到/创建了什么 |
| 服务端加载私钥 | `.key/release-key.pem` **存在**就用；`ALGOGAUGE_RELEASE_KEY` 覆盖一切 |
| 打包 Agent | `.key/release-key.pub.json` 存在就内嵌进包，并让机器配置指向它 |
| 统一注册密钥 | 装机时从 `.key/bootstrap.key` 带进镜像；`init` 已把哈希写进库，开箱可用 |

- **门槛是“文件存在”**：有则生效，无则保持原样（无私钥不提供升级，无公钥打不带公钥的包）。否决“缺失即启动失败”：干净的 `git clone` 会起不来；“升级整体关闭”是安全可用状态。
- **注册密钥看“哈希是否已在库里登记”，不看文件**：`db reset` 只删库、不动 `.key/`，会出现“文件在、哈希没了”（注册报「密钥无效」）；`init` **补登记**，**已吊销的不恢复**。
- **配置项须有测试证明被读到**（ADR-0014）：`Settings.release_signing_key` 曾被声明两遍、后者静默覆盖前者，`ALGOGAUGE_RELEASE_KEY` 从未生效而全部测试仍绿。
- 测试用 autouse 夹具以 `ALGOGAUGE_KEY_DIR` 把密钥目录钉到临时目录，避免 `Settings()` 读到开发者真实的 `.key/`。

> ⚠️ 取舍：私钥放在仓库相对路径，持有该 checkout 即可签出考试机接受的升级包。`.key/` 由**两道** `gitignore`（目录自带 + 根目录）挡住。生产部署把密钥放到仅服务端账号可读的目录，用 `ALGOGAUGE_RELEASE_KEY` / `ALGOGAUGE_KEY_DIR` 指定。

## 7.2 「发布当前版本」：从界面构建并发版

- `GET /releases/source`：本机有无可构建的源码、会打出哪个版本、包里带哪把公钥。
- `POST /releases/build`：构建并签发一个版本（无需另找机器手跑 `build_bundle.py`；不会漏带签名公钥）。

| 问题 | 决定 | 依据 |
|---|---|---|
| “当前版本”指什么 | 服务端**本机仓库**的 `agent/` 源码 | 服务端运行在 checkout 中（`.key/` 同样由此定位），无新部署前提 |
| 在哪构建 | **子进程**跑 `agent/packaging/build_bundle.py` | 见下 |
| 版本号 | 界面预填 `__version__`，**须显式提交且与源码一致** | 见下 |
| 构建后是否铺开 | **只建草稿**，铺开是单独的显式一步 | 构建与推给 50 台机器风险等级不同 |

- **子进程构建**。否决 import：`build_bundle.py` 失败时抛 `SystemExit`（`collect_files`/`launcher_path`/`read_version`），非 `Exception` 子类，FastAPI 错误处理器接不住；子进程中只是非零退出码并带回 stderr，构建崩溃不影响服务端。界面与手跑命令同一入口，可复现打包（`mtime=0`、gzip 头不带文件名）保证两者逐字节相同。
- **版本号显式提交且须与源码一致**，不一致回 409 并给出两个版本号。否决自动取 `__version__`：“改了代码忘改版本号”会静默覆盖上一版，已升级的机器因“版本不高于当前”拒绝升级而界面显示正常。
- **两道拒绝**：
  1. 无签名私钥 → 503 `release_not_signed`（打出的包 Agent 一律拒收）。
  2. 有私钥、无要内嵌的发布公钥 → 503 `release_trust_anchor_missing`（否则构建、铺开都成功而机器不升级）。

  检查顺序：先配置（能否发布）后输入（本次提交是否正确）。
- **审计**：每次构建一条 `event_log`（`category=release_built`），记版本号、sha256 前 12 位、操作人（`EventLog` 无管理员外键，操作人写 `meta_json.by`）。仅管理员可触发。
- **测试**：`server/tests/test_release_build.py` 跑全链：构建 → 签发 → 铺开 → 从**面向 Agent 的接口**下载 → Agent 自己的 `verify_bundle` 验签验摘要 → `safe_extract_tar` 解开，信任锚取**包内嵌的那份**。「`.key/` 那对文件是否配套」「公钥是否真的内嵌」「签名对象是否为 `release_signing_message` 文本」任一出错即红。

### 7.2.1 安装策略：随包带下去的两条

发版时决定**机器上已有的内容是否随之改动**。位于「Agent 发布」→「发布当前版本」卡片的「高级选项」，随包（及装机台账）带下去，字段名冻结：

| 字段 | 取值 | 默认 | 管什么 |
|---|---|---|---|
| `bootstrap_key_policy` | `keep` / `replace` | **随包内有没有密钥**：带 → `replace`，不带 → 忽略 | 机器上已有的**统一注册密钥**是否被包内那把覆盖 |
| `upgrade_mode` | `apply` / `stage` / `off` | `apply` | 拿到新版本后：自动切换重启 / 只下载验签 / 不动 |

- **`bootstrap_key_policy` 带密钥时默认 `replace`**：否则机器上已吊销的旧钥会让包内新钥用不上、永远注册不上。替换前备份旧钥（`bootstrap.key.replaced-<时间戳>`，0600 root），回执写明备份路径与旧钥指纹；显式 `--bootstrap-key` 永远最优先。
- **`agent.ini` 不随包更新**：机器上已有的一个字节都不动；统一改配置走云控（[ADR-0019](../decisions/ADR-0019-cloud-machine-config.md)）。
- **`upgrade_mode` 默认 `apply`**（产品决定：默认自动更新、切换、重启）。例外：**镜像/包里无发布公钥时降级为 `off` 并提示**（否则 `validate()` 报错、服务起不来、整批机器失联）。显式写 `apply` 而无公钥是**硬错误**。
- **优先级**：显式 CLI 参数 > 服务端台账 > 包内 `install_policy.json` > 模板默认。台账高于包内：台账反映服务端当前状态，包可能是早先打的。
- **生效时机**：装机，以及经 root 管理单元的升级（`--admin-handoff` 走安装器同一个 `run()`，读暂存包内的 `install_policy.json`；交接请求不带台账）。Agent 进程本身不改 `agent.ini`、不碰注册密钥（root 只读）。

## 7.3 机器怎么知道服务端在哪

服务端地址是装机时唯一需人工输入的一项；故障形态：填错（注册不上），或服务端换 IP 后已装机器失联。

| 层 | 何时起作用 | 可信依据 |
|---|---|---|
| **包内嵌地址**（主路径） | 包由本服务端打出 | `build_bundle.py --server-url` 写进包内 `server.json`，装机时不用输 |
| **UDP 广播发现**（兜底） | 包在别处打出，或服务端换了地址 | 应答用**发布签名私钥**签「随机数 + 地址」，机器用包内公钥验 |

**服务端的对外地址**（否决枚举网卡：多网卡时会挑错），按可信度取：

1. `ALGOGAUGE_PUBLIC_URL` / `serve --public-url`：操作员显式配置。
2. **从请求来源反推的本机地址**（内核选出的出口网卡）：客户端无法伪造；多网卡时给出该侧真实可达的地址。
3. 教师浏览器用过的非回环 `Host`：可伪造，只记**成功**请求，排在推导之后。
4. 请求来自本机（教师在服务端上打开 `localhost`）时，默认出口网卡的地址。只为给出能用的装机命令；多网卡时可能不对，机器装好后仍会自己找。

都没有时**不做任何事**（不内嵌、不应答）。否决退回 `127.0.0.1`：每台机器连自己，现场只见“注册不上”。

- **发现必须验签**：机器找到服务端后首先发送**统一注册密钥**。否决用注册密钥做 HMAC：全机房共享，挡不住。无公钥即**不发现**（同“无密钥不升级”）。
- **UDP 防反射**：**应答不大于探测**（探测填充到 640 字节，更短的不理；地址过长时不应答），并按来源 IP 限速。
- **运行时重新发现**：连不上时按默认间隔重试（§3.2），每连续 `REDISCOVER_AFTER_FAILURES`（3）轮问一次（默认约 90 秒一次），一直问到连上为止。否决每轮都问：服务端重启、网线抖动时地址未变，广播打扰整个局域网。否决问几次就停：服务端换 IP 后可能隔很久才开机。新地址**只在进程内生效**，不写回 `agent.ini`（教师的文件）。
- **只认原来那台（双向 UUID）**：服务端有持久的实例 ID（`<data_root>/server-id`），随 tick 下发，Agent 记进 `<state_dir>/server_uuid`。运行期探测带本机 `machine_uuid` 与记住的实例 ID，服务端回 v2 应答，签名覆盖「实例 ID + 机器 UUID + 是否认得这台机器」。记着 ID 时只认 ID 相同且认得本机的应答。否决只靠验签：同一份 `.key/` 拷到隔壁考场时两台都签得出。否决把实例 ID 放 `.key/` 或库里：它不是密钥，应随数据目录走；放库里要占一个迁移。实例 ID 变了（数据目录重建）的服务端不会被自动跟随，要改 `agent.ini` 或重装。
- **反方向：服务端主动通告**（§11）：服务端周期广播地址，机器挑战应答验签后切换，换 IP 后一两秒内转过来；机器主动探测保留为兜底。
- **多个答案时不猜**：两个考场同层或有假服务端时可能有多个验得过的地址；如实报出，由人显式指定（猜错表现为“代码交了但成绩为空”）。

## 7.4 远程卸载：管理端点一下，机器自己清干净

前提：Agent 以选手账号运行（../design/00-decisions.md §0），卸载要删的 `/opt/algogauge`、`/etc/algogauge`（含统一注册密钥）、systemd 单元都属 root；授权须经得起不可信链路（局域网与机器上的该账号本人）。

| 要求 | 做法 |
|---|---|
| 选手**伪造不出来** | 服务端用发布签名私钥签令牌，机器用**已有的升级信任锚**（`/etc/algogauge/release-key.pub.json`）验签。否决第二套信任链：多一把密钥多一处铺设、轮换与出错点 |
| **搬不到别的机器** | payload 绑本机 `machine_uuid`（以 root 拥有、选手改不动的那份为准），机器逐字比对 |
| **不会一直有效** | 15 分钟有效期；`kind` / `v` 防止被当成别的用途的令牌 |

- 令牌 = `b64url(payload) + "." + b64url(签名)`，签名覆盖**第一段 ASCII 字符串**而非原始 JSON（两端键序与空白不保证相同）。
- **令牌只在教师点过之后才存在**：选手无私钥，任何重放只能发生在教师点过之后。待卸载登记表**只放内存**。否决落库：等于把一枚 root 删除凭据留在 `syncoj.db`（备份、误传都会带走）；代价是服务端重启后请求消失，重点一次即可。
- **服务端两道当场拒绝**：服务端无发布私钥；机器最近一次心跳未报本机有公钥（心跳上报 `release_public_key` 即为此）。两者 `detail` 指向同一替代办法：到机器前运行装机页的 `--uninstall` 命令（../design/05-api-and-frontend.md §5.6），共用一个错误码。
- 卸载与配对状态**无关**（可能是配错人的机器，也可能是未认领的测试机）。
- **机器侧执行**：Agent 把令牌写进 `<状态目录>/handoff/request.json`；root 管理单元（`algogauge-agent-admin.path` → `algogauge-agent-admin.service` → `install.py --admin-handoff`）以 no-follow 方式读取（`handoff` 可能被选手换成符号链接）、自行验签，走 `--uninstall` 同一条路：先 stop 主单元再删除，**不动**选手桌面、家目录、运行账号、`/tmp`。Agent 无需提权，主单元保持 `NoNewPrivileges=yes`（../design/03-agent.md §3.5）。被否方案（sudo + 无参 sudoers）见 [ADR-0012](../decisions/ADR-0012-remote-uninstall-authorization.md)。
- systemd 245 容器冒烟（`scripts/smoke_systemd245.py`，CI 每次跑）验证未配对机器经 root 管理单元卸干净。
- **审计不写令牌**：令牌可在该机器换一次 root 删除，写进日志即泄露（同“审计不写 zip 密码”，../design/05-api-and-frontend.md §5.5）。

## 7.5 发布（CD）：打标签即发版

`.github/workflows/release.yml`：推 `v<版本号>` 标签触发；或在 Actions 页手动运行（填版本号），在 `main` 当前提交上跑完下面各步后由工作流打标签（标签已存在则拒绝）。

1. **版本号对账**（`scripts/release.py versions --tag`）：`server/pyproject.toml`、两个 `__init__.py`、`web/package.json` 四处一致，标签恰为 `v<版本号>`；带 `-alpha1` / `-beta1` / `-rc1` 后缀的发成预发布（后缀里不能有点）。日常 `check.py` 也跑“四处一致”。
2. **全量检查**：以 `workflow_call` 复用 `check.yml`（py38 / 最新 Python + 前端 / root / systemd 245 冒烟），任一路不过不发。
3. **构建**（`scripts/release.py build`）：`algogauge-<版本>.tar.gz`（`git archive` + 预构建 `web/dist`，解开后 `pip install -e server`）、内容相同的 `syncoj-<版本>.tar.gz`（只给 0.14.0 及以前的自更新用，ADR-0025）、`algogauge-agent-<版本>.tar.gz`（可复现的 Agent 离线包）、独立的 `install.py`、`bootstrap.sh` 与 `bootstrap.ps1`、`SHA256SUMS`。产物 mtime 取提交时间，同一提交逐字节相同。
4. **升级演练**（`scripts/rehearse_update.py`）：装上一个正式版，建库、写数据，用它自己的「系统更新」升到刚打好的包，再确认版本号与数据。上一版没有自更新时把新包改成 0.0.1 当旧版本。`check.yml` 里也自己升自己跑一次。
5. **签名清单**（`scripts/release.py sign`）：`release.signed.json`，私钥取自 secret `ALGOGAUGE_UPDATE_SIGNING_KEY`，公钥在 `server/syncoj_server/release_keys.json`。仓库里有公钥而没给私钥、或两者对不上时不发。
6. **发布**：`gh release create`；说明 = `CHANGELOG.md` 里这一版的一节 + 分界线 `<!-- syncoj:deploy -->` + 部署命令 + 自动生成的变更列表。对账时没有这一节就不发。
7. **推到官网**：只推正式版，没配 secret 或没推成都不影响发版；`push-site.yml` 手动补推。操作见 [`../release.md`](../release.md)「推到官网」。

- 决定：**CI 不持有 Agent 的发布私钥，Release 里的 Agent 包不带公钥与服务端地址**；信任锚是每台服务端自己的私钥（§7.1）。否决 CI 统一签名：一把所有学校共用的私钥泄露一次即可给所有机房推包。
- Release 是**服务端**的分发渠道；机房 Agent 从自己的服务端升级（「发布当前版本」，或「上传新版本」上传该离线包，由服务端签名铺开）。

## 7.6 服务端自更新

取舍见 [ADR-0020](../decisions/ADR-0020-server-self-update.md)；操作见 [`../operate.md`](../operate.md)「系统更新」。代码在 `services/self_update.py`，设置存 `runtime_setting.self_update`，状态只在内存里。

1. **检查**：后台循环每分钟醒一次，距上次检查满 24 小时（上次失败则 6 小时）才联网（启动一分钟后第一次）。官方来源取签名清单 `release.signed.json`，按线路逐条试，验签后才用：GitHub 上正式版从 `releases/latest/download/` 取，测试通道先读发布列表定标签；官网先读 `version.json`，只拿版本号拼文件名，没有更新的版本就再问 GitHub；其他来源直连读发布列表，取通道内版本号最高的。比当前新的各版说明一并带回。
2. **暂停**：场次进行中 / 封榜，或草稿场次在开考前后两小时内、过了开考还没到结束时间时整轮跳过（`during_contest` 可改）；有评测任务在运行时先下载、不安装。
3. **下载**：安装包 `algogauge-<版本>.tar.gz`（没有就用 `syncoj-<版本>.tar.gz`）按 sha256（签名清单里的；其他来源取发布接口的 `digest`，没有则取 `SHA256SUMS`）校验，按线路逐条试，留在 `<程序目录>/.syncoj-update/package.tar.gz`；重启后 sha256 对得上就不重下。安装前解到同目录的 `new`，拒绝链接、越界路径与 `.key`、`runtime` 等同名项。自动安装在下载完后再确认一次没有场次开始。
4. **安装**：请 uvicorn 退出，逐个顶层目录改名换入，旧的留在 `.syncoj-update/old`；`server/pyproject.toml` 的依赖清单有变化才 `pip install -e`（0.14.0 及以前：除版本号外有任何变化）；子进程确认新版本能载入。任何一步失败换回旧文件。
5. **重启**：同样的参数 `exec` 自己。更新前在跑的本机评测机重新拉起；失败记审计。

- **线路**（`services/update_routes.py`）：「来源」默认自动，官网（`SITE_URL`，只有正式版，每条连接限 128 KB/s）与 GitHub 的直连、各镜像一起挑最快的；官网是单独的来源，没有镜像。不止一条时，下载前各取安装包开头 256 KB 测速（最多同时 4 条，每条测 5 秒，没下完的按已下到的算），差不到两成按清单先后，没测通的排最后。断了、或连着 15 秒不到 20 KB/s 就换下一条接着下，换掉的歇 60 分钟；只剩最后一条时再慢也接着下，别的都不通就回到换掉的里最快的那条；接起来的文件校验不过就从头再下一次。顺序只在内存里留 24 小时，全部失败就重比。
- **线路清单**：格式与挑选规则在 `lines.py`，与官网及其他项目共用同一份，不在这里单独改；例子在 `server/tests/lines_cases.json`。检查更新或下载前从 `https://www.muyangplus.top/dl/lines.json` 取，6 小时内取过不再取，超时 3 秒，存在 `<数据目录>/update-lines.json`；取不到就在存的和内置的 `lines.json` 里用版本号大的。清单不签名，只决定从哪下。设置只走固定一条时不取，也就不连官网。
- 一处与共用规则不同：测速用自己的实现，因为要走设置里的 HTTP 代理；签名清单里没有安装包大小，改看是不是 gzip，免得把镜像的错误页当成最快的。
- 0.14.0 之前保存的设置：官方仓库且代理源为自动的，来源变成自动；指定过直连、镜像或 HTTP 代理的，来源变成 GitHub，线路不变。
- 签名对象是 `syncoj-server-release-v1\n` + 清单原文，RSA PKCS#1 v1.5 (SHA-256)，与 Agent 安装包的签名格式不同名、不同密钥。
- 「复制诊断信息」（`GET /api/v1/admin/support-info`）给报问题用：版本、环境、更新设置与各类计数；不含人名、场次名、机器名与地址，最近的错误只给时间与类别。
- 同一版本安装失败后不再自动重试，可手动再装；下载失败等下一次检查。
- `.key/`、数据目录、`.venv` 不在包里，不受影响。对程序目录里源码的改动会被换掉（旧文件在 `.syncoj-update/old`，留到下一次更新）。

## 7.7 整站备份与恢复

取舍见 [ADR-0022](../decisions/ADR-0022-site-backup.md)；操作见 [`../operate.md`](../operate.md)「备份与恢复」。代码在 `services/backup.py`，设置存 `runtime_setting.backup`；备份列表就是目录本身，不进库（库坏了也要列得出来）。

```text
<备份目录>/  0700
├── objects/ab/<sha256>          内容，各份备份共用
└── <时间>-auto|manual/          summary.json、manifest.json、syncoj.db、server-id、keys/
```

- **先库后文件**：内容总是先落盘再记进库，所以先做数据库快照（SQLite 在线备份），快照引用的内容此刻都在盘上。快照过不了 `quick_check` 就算失败，不挤掉旧备份。
- **同盘硬链接、异盘拷贝**：blob 从不原地改写，可以链接；`source/`、`judge_result/` 会被就地改，一律拷贝（内容相同的仍只存一份）。
- **做完才改名**：先写 `.partial/`，完整后改名；没有备份引用的内容随后清掉，有一份清单读不出来就不清。
- **旧名字的目录** `syncoj-backups/`：没有新的就照旧读它，下次备份时改名；两个都在就把旧的并过来（先内容后快照）。
- **节奏**：每分钟看一次。到点且没有场次进行（`contest_reason`，与自更新同一判据）才跑；场次结束后立即补一份（欠着的标记是数据目录里的 `.backup-owed`，重启后照样补）；最多推迟 24 小时，防止忘了结束的场次让备份停掉。失败每小时重试，同一原因只记一条审计。
- **恢复**：命令行、服务端停着（`serve` 期间持有 `<数据目录>/.serve.lock`）。逐个文件核对 sha256 → 在 `.restore-new/` 拼好 → 旧数据改名进 `before-restore-<时间>/` → 新数据改名换入；任一步失败全部换回。清单里的路径按不可信处理。
- 备份目录只能用环境变量指定，管理端不提供下载：里面有签名私钥。

## 7.8 服务端磁盘余量

`services/disk.py`。写满时收不了代码也写不了库，所以分两级：偏低只提醒；即将写满时拒掉管理端的大文件上传与备份，余量留给选手代码。阈值按总容量的 10% / 3% 算并封顶封底。`GET /admin/health` 的 `disks` 现读，界面顶栏据此显示；后台每分钟看一次，级别变化才写审计（`disk_space`）。备份目录在另一块盘上时一起看。

## 7.9 异常通知

`services/notify.py`，发到企业微信 / 钉钉的群机器人（文本消息）。没配机器人地址就不发，等于默认关闭。

| 异常 | 什么时候发 | 不重复发 |
|---|---|---|
| 磁盘不足 | §7.8 的级别与上次通知的不同 | 同一块盘一小时内不发「偏低」「恢复」；「即将写满」立即发 |
| 备份失败 | 一次备份失败 | 连续失败只发第一次，成功后发一条恢复 |
| 机器大量掉线 | 同一场次 10 分钟内判定离线的机器达到设定台数（默认 5） | 每台机器回来之前只算一次，同一场次两条至少隔 10 分钟；全部回来后发一条恢复 |

- 掉线只看进行中、还没到结束时间的场次：考完关机、有人延时时其他人先走，都不算。
- **消息会离开机房**，只含场次名与座位号，不含考号与姓名。
- **机器人地址等同密码**：接口只回最后几位，审计只记「已更换」，发送失败的记录不带地址；存在数据库里，因此备份里也有（与「包含密钥」无关）。
- 只接受两家的官方地址，不跟随跳转：服务端不替人往任意地址发请求。需要代理时按环境变量 `HTTPS_PROXY` 走。
- 在自己的线程里排队发送，失败后隔 5 秒、30 秒、2 分钟各重试一次，仍不行记审计（`notify`），不影响心跳、备份与维护循环。
- 已通知过什么只在内存里：服务端重启后问题还在，会再发一次。整间机房断网时服务端多半也出不去，这种情况发不出来。
- 没有对真实的企业微信 / 钉钉群实测；报文与加签按官方文档写，测试里用假的应答。

## 7.10 Windows 考试机

取舍见 [ADR-0023](../decisions/ADR-0023-windows-contestant-machines.md)；操作见 [`../install-agent.md`](../install-agent.md)「Windows 考试机」。

`bootstrap.ps1` 只做一件 `bootstrap.sh` 不用做的事：放一份官方嵌入版 Python。其余仍是同一个 `install.py`，和操作系统打交道的步骤由 `syncoj_install/windows.py` 覆盖。

| Linux | Windows |
|---|---|
| `/opt/algogauge`、`/etc/algogauge`、`/var/lib/algogauge`、`/usr/lib/algogauge` | `%ProgramFiles%\AlgoGauge\agent` 下的 `app`、`etc`、`state`、`admin`；另有 `python`、`log` |
| `algogauge-agent.service` | 计划任务「AlgoGauge Agent」：选手账号、登录后运行；每分钟触发一次，已在跑就忽略，崩了由此补起 |
| `algogauge-agent-enroll.service` | 「AlgoGauge Agent Enroll」：SYSTEM，开机与每 5 分钟，没有凭据才注册 |
| `algogauge-agent-admin.path` / `.service` | 「AlgoGauge Agent Admin」：SYSTEM，每分钟由 `cmd.exe` 看一眼请求在不在，在才起 Python |
| 单元的 `ExecStartPre=+` 启动守卫 | `admin\launch.py` 在回滚期内每次启动记一行，管理任务数到第 3 次就切回上一版 |
| 属主与权限位 | icacls 按 SID 授权 |

- **Python 从哪来**：先问服务端 `/install/python-embed.zip`（服务端第一次被问到时下载、缓存），再试国内镜像与 python.org，都核对 sha256。服务端下载失败后 5 分钟内不再试：接口不鉴权，不能让外人催着它反复连外网。
- **SYSTEM 会进选手可写的目录，而建目录联接不需要特权**：`state`、`state\handoff`、`state\upgrade` 各放一个选手删不掉的占位文件（非空目录变不成联接），选手也没有这三个目录本身的删除权。请求与升级包读之前再查一遍不是链接、限长，验签照旧由 SYSTEM 自己做。
- **放 Program Files 而不是 ProgramData**：后者允许普通用户建目录，选手可以在装机之前先建好 `AlgoGauge` 目录当它的主人。
- **选手用管理员账号登录时**：他能改任何东西，上面几条挡不住；升级、回滚仍走 SYSTEM 任务（启动器设 `ALGOGAUGE_HANDOFF_ONLY`），行为一致。
- **目录链接换不成原子的**：Windows 的改名不能覆盖目录链接，切换是“先删旧的、再改名”；断电断在中间时管理任务下一分钟接着做完。
- **卸载**：正在运行的 Python 删不掉自己，由管理任务的最后一步（`cmd.exe`）删目录、再删掉管理任务自己。
- **防火墙**：放行 `pythonw.exe` 收 UDP。不放行的话，Windows 会在选手桌面上弹询问框。
- `scripts/smoke_agent_windows.py` 在 CI 的 Windows Server 上走一遍装机、越权尝试、升级、坏版本回滚、两种卸载。真机、“登录后才运行”这一条、机房还原软件没有实测。

## 7.11 部署到公网：HTTPS 反向代理与共用出口 IP

操作见 [`../operate.md`](../operate.md)「部署到公网」。

- **TLS 交给反向代理**，服务端仍只有 HTTP。否决 `serve` 自带证书参数：申请、续期、重载证书都要自己做，Caddy 已经做好；局域网部署用不上。
- **用两个域名分开公开端口与管理端口**，沿用 §5.7 的门禁。否决一个域名按路径分：理由同 §5.7，而且公网上谁都能打开登录框。
- **请求是不是 HTTPS**：`Host` 就是配置的对外地址时以配置为准，否则看 `request.url.scheme`。后者由 uvicorn 按 `X-Forwarded-Proto` 改写，只信 `FORWARDED_ALLOW_IPS`（默认 `127.0.0.1`）里的代理；来源 IP 同理。局域网直连的客户端自己写这些头不起作用。
- **装机命令与考生页网址用配置的对外地址**（`window.__SYNCOJ__.serverUrl`）：代理后面，地址栏的端口与服务端监听的端口没有关系，前端拼不出来。
- **共用出口 IP 时考生页不猜**：整间机房经 NAT 出来是一个 IP，按“最近说话的机器”取一台会让选手看到别人的清单。来源是公网地址时，只要两台未作废的机器用过它就算共用；内网地址只数最近 10 分钟，免得 DHCP 换过地址的机房认不出来。只有一台机器用过的公网 IP 仍按 IP 认。
- **考生页登录限速只数失败的**（30 次 / 分钟），开考时几十人从一个 IP 登录不会被挡；含成功的总数另有上限（300 次 / 分钟），因为每次都要算 scrypt。
- 启动时两种配法会提醒：对外地址是 `https://` 而管理端口仍对外明文监听；对外地址是公网 IP 且没有 HTTPS。
- UDP 发现与通告只在局域网内有效，公网部署时关掉。服务端换 IP 靠改域名解析。

## 7.12 远程操作考试机

操作见 [`../exam-day.md`](../exam-day.md)「在考试机上打开考生页或程序」。代码在 `services/machine_actions.py` 与 `agent/syncoj_agent/desktop.py`；报文见 [`../reference/protocol.md`](../reference/protocol.md) §5.3。

- **边界：服务端只能说“哪种动作 + 应用菜单里的哪一项”**，报文里没有命令、路径、参数与网址，也不该加。服务端或教师账号被盗时，对方能在选手屏幕上弹窗口，不能执行代码。
    - 考生页网址由考试机按自己连着的服务端拼；服务端只告诉它公开端口，设了 `--public-url` 时不告诉，用同一个地址。
    - 程序按 id 在系统级应用菜单里找：Linux 是 `/usr/share/applications` 等四个目录，Windows 是所有用户的开始菜单。都要管理员权限才写得进去，所以下发的文件与选手自己加的菜单项启动不了。
- **没有做远程命令行**：理由见 [`08-milestones-and-open.md`](08-milestones-and-open.md) §10.4。要进系统查问题用 SSH。
- **Linux 由桌面助手执行**：Agent 是系统服务，沙箱里连不上图形会话，内存只有 200 MB，重启时会带走子进程。安装器在 `/etc/xdg/autostart/` 放一个启动项，选手登录后以选手身份运行 `run_agent.py --desktop-session`，与 Agent 经 `<状态目录>/desktop/` 里的文件交接。启动项由安装器写，自更新不会补，所以旧机器要重跑一次安装命令并重新登录。
- **Windows 直接执行**：Agent 本来就在选手的桌面会话里。经 `explorer.exe` 打开，否则计划任务结束时会连带关掉选手正在用的程序；代价是打没打开看不出来，回执的成功只表示已交给系统。
- **过期**：两分钟（心跳调慢时按 3 轮）内没做成就作废，机器后来开机不会突然弹窗口。取诊断包不影响屏幕，一直等到上线。
- **比赛中要确认**：选中的机器里有正在比赛的，先回 409 `machine_in_contest`，教师确认后带 `during_contest` 重发。取诊断包不用。
- **谁点的**：每次发起记一条审计（`machine_action` / `diagnostics_request`），没打开的另记一条。
- 程序清单随诊断包来（[`03-agent.md`](03-agent.md) §3.7），没收到过诊断包的机器没有清单。
- `scripts/smoke_systemd245.py` 在真 systemd 里走一遍“没人登录 → 助手起来 → 打开考生页”，浏览器是假的。真桌面环境与真 Windows 考试机没有实测。
