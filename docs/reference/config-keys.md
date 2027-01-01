# `agent.ini` 逐键说明

- 权威来源：[`../../agent/config.example.ini`](../../agent/config.example.ini)。
- 本页键清单 = `agent/config.example.ini`，由 `server/tests/test_docs.py` 对账。
- 默认路径：`/etc/algogauge/agent.ini`，属主 root，权限 `0644`（运行账号可读不可改）。

## 逐键

| 键 | 示例里的默认值 | 说明 |
|---|---|---|
| `server.url` | `https://10.0.0.1:8443` | 服务端地址。生产环境用 https，并配 `ca_file` |
| `server.verify_tls` | `true` | 校验服务端证书。`false` 仅用于调试 |
| `server.ca_file` | `/etc/algogauge/ca.pem` | 自签 CA 证书路径；用自签证书时必填 |
| `agent.bootstrap_key_file` | `/etc/algogauge/bootstrap.key` | 统一注册密钥文件（整间机房一份），root 只读、`0600`。密钥内容不写进 `agent.ini` |
| `agent.run_user` | 空 | 运行账号；`{home}` / `{desktop}` 只按它展开。安装器写入执行安装的账号；留空 = 当前用户 |
| `agent.state_dir` | `/var/lib/algogauge` | 状态目录：凭据、哈希缓存、日志、未完成的分片 |
| `agent.machine_id` | 空 | 本机标识；留空读 `/etc/machine-id`（推荐留空）。不参与身份判定，只供人工辨认 |
| `agent.deploy_root` | `{desktop}` | 下发文件落地根目录；服务端下发的 `dest` 相对于它 |
| `pairing.show_on_desktop` | `true` | 把配对码 / 等待场次原因写到桌面。`false` 时只写日志 |
| `pairing.file_name` | `配对码.txt` | 桌面配对码文件名 |
| `scan.roots` | `{desktop}/{player_no}` | 回收的代码目录，绝对路径；多个用换行或逗号分隔 |
| `scan.prefix` | `none` | 上报路径前缀：`none` / `auto`（取根目录名）/ 字面量（可含 `{player_no}` / `{contest_slug}`）。改动后同步修改题目的「代码路径」 |
| `scan.interval` | `30` | 扫描 / 心跳间隔（秒）的本地兜底值；服务端下发的策略与 `next_tick_seconds` 优先 |
| `scan.max_file_size` | `2097152` | 单文件大小上限（字节）；超过则跳过并记审计事件 |
| `log.level` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `log.file` | 空 | 日志文件路径；留空 = `<state_dir>/agent.log`，轮转 4 MB × 3 |
| `log.to_stderr` | `false` | 同时输出到 stderr（由 journal 收集） |
| `upgrade.mode` | `apply` | `apply`（下载 → 验签 → 原子切换并重启）/ `stage`（下载验签、不激活）/ `off`（只上报有新版本） |
| `upgrade.install_root` | `/opt/algogauge` | 安装根目录（安装器创建；手工部署可留空） |
| `upgrade.public_key` | 空 | 发布签名公钥；留空则拒绝一切升级 |

## 路径模板里的占位符

| 占位符 | 何时展开 | 展开成 |
|---|---|---|
| `{desktop}` | 载入配置时 | 运行账号的桌面（自动探测，兼容「桌面」与 `Desktop`） |
| `{home}` | 载入配置时 | 运行账号的家目录 |
| `{player_no}` | 注册后 | 准考证号 |
| `{contest_slug}` | 注册后 | 场次标识 |

- `{player_no}` / `{contest_slug}` 在注册前原样保留，不报错。
- 注册完成后，启动日志打印最终展开的目录。
- `{desktop}` / `{home}` 按运行账号展开 → 见 [`ADR-0010`](../decisions/ADR-0010-run-user-owns-path-templates.md)。

## 云控配置

「机器配对」→「云控配置」里设过的键覆盖本文件的值，下一次心跳生效；清掉就还原。可云控的键：`scan.roots`、`scan.prefix`、`agent.deploy_root`、`pairing.show_on_desktop`、`pairing.file_name`、`log.level`、`upgrade.mode`。取值规则见 [`protocol.md`](protocol.md) 第 7 节，取舍见 [`ADR-0019`](../decisions/ADR-0019-cloud-machine-config.md)。

## 环境变量覆盖

0.17.0 之前的名字以 `SYNCOJ_` 开头，照样生效，启动时提示改名；新旧都设了以新的为准。

| 环境变量 | 覆盖 |
|---|---|
| `ALGOGAUGE_SERVER_URL` | `server.url` |
| `ALGOGAUGE_CA_FILE` | `server.ca_file` |
| `ALGOGAUGE_VERIFY_TLS` | `server.verify_tls` |
| `ALGOGAUGE_STATE_DIR` | `agent.state_dir` |
| `ALGOGAUGE_MACHINE_ID` | `agent.machine_id` |
| `ALGOGAUGE_SCAN_ROOTS` | `scan.roots`（同样按运行账号展开占位符） |
| `ALGOGAUGE_LOG_STDERR` | `log.to_stderr` |

## 安装器怎么写这份文件

- 首次安装整份生成；机器上已有时一个字节都不动，`--force-config` 整份重建。
- 0.17.0 之前装的机器，用的是 `/etc/syncoj`、`/var/lib/syncoj`、`/opt/syncoj`：重跑安装器时搬到新目录，只改这份文件里指向旧目录的路径；没重跑的照旧用旧目录，没写 `state_dir`、`install_root` 时默认值也按旧的取。
- `upgrade.mode` 默认 `apply`；安装器在机器上没有发布公钥时写 `off`。
- `upgrade.mode=apply` 要求版本化目录 + `current` 软链布局，且 `upgrade.public_key` 非空，否则升级失败。
- 默认值取舍 → 见 [`ADR-0013`](../decisions/ADR-0013-install-policy-defaults.md)。
