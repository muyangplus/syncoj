# Agent 安装器与打包器

装机步骤、参数、建镜像、目录约定、卸载与排障 → 见 [`docs/install-agent.md`](../../docs/install-agent.md)。本页只写改这几个脚本时要知道的事。

| 文件 | 作用 |
|---|---|
| `install.py` | 幂等安装器：装、升级、卸载；机器上的 root 管理单元（`--admin-handoff`）与启动守卫（`--boot-guard`）也由它执行。这里是源码入口，实现在 `syncoj_install/`；只用标准库、兼容 Python 3.8 |
| `syncoj_install/` | 安装器源码包；`pack.py` 把它打成发给机器的单文件 `install.py`。`vendored_*.py` 是 Agent 源码的逐字节拷贝，别手改：改源文件后跑 `python agent/tools/vendor_installer.py` |
| `build_bundle.py` | 打离线包 |
| `bootstrap.sh` | 在线自举：取回 `install.py`，再 `--from-server` |
| `bootstrap.ps1` | Windows 的自举：先放一份嵌入版 Python，再跑 `install.py`；必须保留 UTF-8 BOM。Python 的版本与 sha256 和服务端 `services/python_embed.py` 一起改 |

镜像预装、离线包、在线安装共用 `install.py` 的同一份逻辑 → 设计见 [`docs/design/07-ops-and-install.md`](../../docs/design/07-ops-and-install.md)。

## 约束

| 约束 | 原因 |
|---|---|
| `/etc/algogauge/bootstrap.key` 为 0600、属主 root，不写进 `agent.ini` | `agent.ini` 选手账号可读 |
| `agent.ini` 为 root:root 0644，运行账号可读不可改 | 注册单元会把统一密钥发给其中的服务端地址 |
| 注册只由 root 一次性单元 `algogauge-agent-enroll.service` 执行（`/usr/lib/algogauge/install.py --provision`，不执行发布目录里的代码） | Agent 本体读不到密钥 → [ADR-0009](../../docs/decisions/ADR-0009-registration-is-a-root-unit.md) |
| `ReadWritePaths=` 每条带 `-`，家目录用安装时解析的绝对路径；不设 `ProtectHome` | [ADR-0007](../../docs/decisions/ADR-0007-unit-path-whitelist.md)、[ADR-0008](../../docs/decisions/ADR-0008-systemd-unit-hardening.md) |
| `{home}` / `{desktop}` 按运行账号展开，与当前进程用户无关 | 按 root 会得到 `/root/桌面`，注册退出 2 → [ADR-0010](../../docs/decisions/ADR-0010-run-user-owns-path-templates.md) |
| 写 systemd 单元与 `agent.ini` 显式用 LF | CRLF 会让 systemd 解析失败 |
| `agent.ini` 里残留的 `enroll_code =` 静默忽略 | 每选手注册码（`--enroll-code`）已删除 |

## 打包

```bash
python3 build_bundle.py                                                  # 产出 dist/algogauge-agent-<版本>.tar.gz
python3 build_bundle.py --verify-signature /etc/algogauge/release-key.pem   # 另产出 .sig（供手工核对）
```

可复现：同样内容产出逐字节相同的包，与输出文件名无关（gzip 头时间戳与文件名、tar 成员 mtime 均已归零）。

## 测试

```bash
python server/tools/parallel_tests.py --root agent --jobs 8   # 含安装器测试
python scripts/smoke_systemd245.py                            # 真 systemd 245 容器冒烟（要 docker）
```
