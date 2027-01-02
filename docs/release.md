# 发布算衡

维护者用：把一个版本发到 GitHub Release，服务端的「系统更新」从那里取。给考试机发 Agent → 见 [`operate.md`](operate.md)「发一个 Agent 版本」。

## 发一个版本

1. 四处版本号改成同一个值：`server/pyproject.toml`、两个 `__init__.py`、`web/package.json`；`CHANGELOG.md` 的「未发布」改成 `## <版本号>（<日期>）`，日期按北京时间写。
2. 把内置的线路清单换成官网上最新的（取不到会提示，不影响发版），有变化就一起提交：

   ```bash
   python server/syncoj_server/lines.py --from https://www.muyangplus.top/dl/lines.json server/syncoj_server/lines.json
   ```

3. 检查：

   ```bash
   python scripts/release.py versions
   ./scripts/check.sh
   ```

4. 改动合入 `dev` 后，从 `dev` 向 `main` 开 PR 并合入。
5. 触发发布，二选一：
   - 在 `main` 上推标签：

     ```bash
     git tag v<版本号> && git push origin v<版本号>
     ```

   - GitHub → Actions →「release」→ Run workflow，`version` 填 `<版本号>`（不带 `v`）。在 `main` 当前提交上检查、构建，最后打标签并发布；标签已存在则失败。

预期：Actions 里「release」全绿，Releases 页出现 `v<版本号>`，说明是 `CHANGELOG.md` 里这一版的一节。

`.github/workflows/release.yml` 依次：`release.py versions --tag` 对账 → 复用 `check.yml` 全量检查（含 systemd 冒烟）→ `release.py build` → 从上一个正式版升级一次（`rehearse_update.py`）→ `release.py sign` → `gh release create` → 正式版推到官网。版本号带 `-alpha1` / `-beta1` / `-rc1` 后缀发为预发布，只有选了测试版通道的服务端会收到。

| 产物 | 内容 |
|---|---|
| `algogauge-<版本>.tar.gz` | 源码 + 预构建 `web/dist`，解开后 `pip install -e server`；第三方许可证：根目录 `THIRD-PARTY-LICENSES.md`、`web/dist/assets/third-party-licenses.txt`（打包进前端产物的全部第三方包） |
| `syncoj-<版本>.tar.gz` | 与上一个内容相同，只给 0.14.0 及以前的自更新用；不给人下载，也不能不附 |
| `algogauge-agent-<版本>.tar.gz` | Agent 离线包，不带公钥、不带服务端地址 |
| `install.py`、`bootstrap.sh`、`bootstrap.ps1` | 独立安装器 |
| `SHA256SUMS` | 校验和 |
| `release.signed.json` | 服务端自更新认的签名清单 |

本地试打包：`python scripts/release.py build --out dist [--tag v<版本号>]`。Release 里的 Agent 包需上传到本服务端签名铺开后机器才会升级 → 见 [`design/07-ops-and-install.md`](design/07-ops-and-install.md)「发布（CD）」。

## 推到官网

正式版发布后，`release.yml` 的「推到官网」把两个名字的部署包、Agent 离线包与 `syncoj-<版本>.release.signed.json` 推到 `https://www.muyangplus.top/dl/algogauge/release/`，服务端的「系统更新」从那里取。旧地址 `/dl/syncoj/release/` 由官网同时更新，0.14.0 到 0.16.0 从那里取，不能停。测试版不推。没推成不影响发版。

要三个 Actions secret，缺一个就跳过：

| Secret | 内容 |
|---|---|
| `DOWNLOADS_URL` | 官网后台的接口网址。只存在这里，不写进代码、工作流和 PR |
| `DOWNLOADS_TOKEN` | 推送令牌 |
| `DOWNLOADS_SIGNING_KEY` | 官网清单的签名私钥（P-256），与 `ALGOGAUGE_UPDATE_SIGNING_KEY` 不是同一把 |

补推：GitHub → Actions →「push-site」→ Run workflow，`version` 填已发布的正式版版本号。官网只从旧换到新，要补几个版本时从旧到新依次推。

`scripts/site_push.py` 与 `scripts/site_sign.py` 来自官网下载插件的 0.1.0 版，`server/syncoj_server/lines.py`、`lines.json` 与 `server/tests/lines_cases.json` 也来自那里；要改先改那边再同步过来。

## 更新的签名密钥（一次性）

```bash
python scripts/release.py genkey          # 私钥写到 ~/syncoj-update-signing-key.pem，公钥写进 release_keys.json
gh secret set ALGOGAUGE_UPDATE_SIGNING_KEY < ~/syncoj-update-signing-key.pem
```

以前存的 `SYNCOJ_UPDATE_SIGNING_KEY` 照样认，不用重新上传；两个都有时用新的。没有 `gh`：仓库 Settings → Secrets and variables → Actions → New repository secret，把整个 PEM 文件的内容贴进去。提交 `server/syncoj_server/release_keys.json`；私钥另存一份离线备份。从带公钥的版本起，服务端只装签过名的官方发布。

## systemd 冒烟

```bash
python scripts/smoke_systemd245.py                  # Ubuntu 20.04；需要 docker 与已安装的服务端（pip install -e server）
python scripts/smoke_systemd245.py --ubuntu 24.04   # 换一个 Ubuntu 版本
python scripts/smoke_systemd245.py --keep           # 失败后保留容器与临时目录
```

覆盖：umask 0 安装、日志与配对码、注册单元不跟随符号链接、升级切换、启动守卫回滚、主动通告切换、授权卸载、评测机一键安装与远程卸载（`ExecStopPost=+` 经 `systemd-run` 卸干净）。CI 在 Ubuntu 20.04 / 22.04 / 24.04 / 26.04 上各跑一遍。
