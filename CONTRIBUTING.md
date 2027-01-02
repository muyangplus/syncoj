# 参与算衡

给想报告问题、提建议或改代码的人。

| 想做的 | 怎么做 |
|---|---|
| 报告 Bug | 照 [`docs/report-bug.md`](docs/report-bug.md) 取信息，再[开 issue](https://github.com/muyangplus/algogauge/issues/new?template=bug.yml) |
| 提建议 | [说清遇到的不便](https://github.com/muyangplus/algogauge/issues/new?template=feature.yml) |
| 报告安全问题 | 走 [`SECURITY.md`](SECURITY.md) 的私密报告，不开公开 issue |
| 改文档里的小错 | 直接开 PR |
| 改代码 | 照下面的步骤 |

## 提一个 PR

1. 改动大的（新功能、协议、数据库、界面流程）先开 issue 说想怎么做；修 Bug 与小改动直接做。已经否决过的方案 → 见 [`docs/decisions/README.md`](docs/decisions/README.md)。
2. fork 仓库，从 `dev` 拉分支（默认分支是 `main`，要自己切）：

   ```bash
   git clone https://github.com/<你的账号>/algogauge.git && cd algogauge
   git remote add upstream https://github.com/muyangplus/algogauge.git
   git fetch upstream && git switch -c <分支名> upstream/dev
   ```

3. 照「起开发环境」装好，改代码。修 Bug 的带一条能复现它的测试。
4. 改了使用者看得到的行为，同一个 PR 里改文档，并在 `CHANGELOG.md` 的「未发布」一节写一条（没有这一节就在最上面加 `## 未发布`）。
5. 跑「先跑检查」里的全部检查。
6. 推到自己的 fork，开 PR，⚠️ 目标分支选 `dev`：GitHub 默认填 `main`，而发往 `main` 的 PR 不跑 CI，也不会合入。
7. CI 有红的，在同一个分支上接着提交。首次参与的人，CI 可能要等维护者点批准才开始跑。

## 起开发环境

```bash
# 服务端
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e "server[dev]"
algogauge-server init                 # 建库 + 生成管理员口令
algogauge-server serve --host 0.0.0.0

# 管理界面（热更新）
cd web && npm install
npm run dev                        # http://localhost:5173，API 代理到 :8000
npm run build                      # 产出 web/dist；服务端启动时自动挂载，缺失时只提供 API 与 /docs

# Agent
python agent/run_agent.py --check  # 内置默认配置自检
python agent/run_agent.py --config agent/config.example.ini --check
python agent/run_agent.py --once
```

| 情况 | 结果 |
|---|---|
| `--check` 不带 `--config` | 用内置默认值（`ca_file` 空、服务端 `https://127.0.0.1:8000`） |
| 带 `agent/config.example.ini` | 读取 `/etc/algogauge/ca.pem`；先填真实路径 |
| 直接运行 `syncoj_agent/main.py` | `ImportError: attempted relative import with no known parent package`；须经 `run_agent.py` 启动 |

## 先跑检查

提交前运行全部检查。步骤只写在 `scripts/check.py`；`check.sh`（Linux / Git bash）与 `check.ps1`（Windows）只负责选 Python 并转发参数：

```bash
./scripts/check.sh
```

```powershell
.\scripts\check.ps1
```

| 步骤名 | 内容 |
|---|---|
| `py38` | py38 兼容门禁（Agent、服务端与 `scripts/` 各一遍） |
| `ps1-bom` | `.ps1` 保留 UTF-8 BOM 与 CRLF（丢了 BOM，Windows PowerShell 5.1 解析失败） |
| `versions` | 四处版本号一致 |
| `agent-tests` / `server-tests` | Agent 测试 / 服务端测试 |
| `py38-tests` | 可选：Python 3.8 下的服务端测试 |
| `openapi` / `web-types` | `web/openapi.json` 与 schema 同步 / `schema.d.ts` 与 `openapi.json` 同步 |
| `licenses` | 第三方许可证声明与依赖一致 |
| `web-build` | 前端入口对账 + typecheck + build |

默认某步失败后继续跑完并汇总；`--fail-fast` 在第一处失败即停。环境变量 `PYTHON` 指定解释器，默认先找仓库 `.venv`，再找系统里可运行的 Python ≥ 3.8。

只跑一部分：

```bash
./scripts/check.sh --list                     # 列出步骤名
./scripts/check.sh --only server-tests        # 只跑某几步（可重复）
./scripts/check.sh --skip-web                 # 没装 web/node_modules 时
python server/tools/parallel_tests.py --root server --pattern "tests/test_docs.py"   # 挑文件（glob）
```

本地用 Python 3.8 跑服务端测试（目标机 NOI Linux 2.0 是 3.8；py38 门禁只查语法与标准库用法，查不出 3.8 上行为不同的地方）：

```bash
python3.8 -m venv .venv38 && .venv38/bin/pip install -e "server[dev]"
./scripts/check.sh --only py38-tests --py38 .venv38/bin/python                # 全部服务端测试
ALGOGAUGE_PY38=.venv38/bin/python ./scripts/check.sh --only py38-tests \
  --py38-pattern "tests/test_problem_io_*.py"                                  # 只跑一部分
```

`py38-tests` 只有给了解释器（`--py38` 或环境变量 `ALGOGAUGE_PY38`）才跑，否则记为跳过；CI 的 py38 任务直接用 3.8 跑全量检查。`parallel_tests` 会把 `server/` 放在 `PYTHONPATH` 最前面，所以那个 venv 的可编辑安装指向别的检出（如另一个 worktree）也没关系。与 CI 一样，这一步不对账 `openapi.json`（3.8 只能装较老的 pydantic，生成结果有无害差异）。以 root 跑时评测沙箱会降权到普通用户执行 `sys.executable`，venv 要放在该用户能进入的目录（不要放在 700 的私有目录下），否则 `test_judging_runner` 等评测用例会报 Permission denied。

## 硬规则

| 规则 | 检查 |
|---|---|
| Agent 代码兼容 Python 3.8、零第三方依赖（目标机 NOI Linux 2.0） | `python agent/tools/check_py38.py agent/` |
| 协议改动同步三处：`server/syncoj_server/schemas.py`、`agent/syncoj_agent/` 报文构造、`docs/reference/protocol.md` | `server/tests/test_agent_contract.py` |
| 前端类型不手写；改服务端模型后运行 `python server/tools/dump_openapi.py && (cd web && npm run gen:types)` | `check.py` 的 `openapi` / `web-types` 步骤 |
| 新的管理端接口在 `services/access_tokens.py` 里归类（`ACTIONS` 或 `CLOSED`），再运行 `python server/tools/dump_token_endpoints.py` | `server/tests/test_token_permissions.py` |
| 服务端路径校验独立实现，不信任 Agent 上报路径；`agent/syncoj_agent/safepath.py` 是另一份实现 | `test_path_validation_parity` |
| 增删或升级依赖（`web/package.json` 的 `dependencies`、`server/pyproject.toml` 的 `dependencies`、`judging/vendor/`）后运行 `python scripts/collect_licenses.py`，生成的 `THIRD-PARTY-LICENSES.md` 与 `web/src/legal/credits.generated.ts` 一起提交 | `check.py` 的 `licenses` 步骤 |
| `docs/**` 每个文件列进 `docs/README.md`；`§` 引用落到设计文档标题；`README.md` ≤ 40 行、`DESIGN.md` ≤ 60 行 | `server/tests/test_docs.py` |

有哪些文档 → 见 [`docs/README.md`](docs/README.md)；放哪、怎么写、用什么词 → 见 [`docs/style.md`](docs/style.md)。发版 → 见 [`docs/release.md`](docs/release.md)。

## 提交

- 检查未全绿不提交（部分失败也不提交）。
- 一次提交一件事（接口改动 + 文案改动 = 两次提交）。
- 提交信息用中文，写清「改了什么、为什么」；写明破坏性改动与主动留下的代价。
- 日常开发在 `dev` 分支（或从 `dev` 拉出的功能分支）；`main` 只经 PR 从 `dev` 合入，合并前 CI 全绿。
- CI（`check.yml`）在推送到 `main` 以外的分支时跑；合入 `main` 的 PR 不触发（用 `dev` 推送那次的结果），其余本仓库分支发起的 PR 也不重复跑，外部 fork 的 PR 照跑；合入 `main` 不跑，发版时 `release.yml` 对 `main` 的提交再跑一遍。
- PR 合入 `dev` 后，已合并的来源分支自动删除，包括以前留下的（`cleanup-branch.yml`）；`dev`、`main`、合并后又有新提交的分支、还有打开的 PR 在用的分支保留。不要打开仓库设置里的「Automatically delete head branches」，它会在发版时删掉 `dev`。

## 许可

- 搬来的代码注明出处与许可证；与 Apache-2.0 不兼容的（如 GPL）不收。
- 贡献按 [`LICENSE`](LICENSE)（Apache-2.0）授权（第 5 条覆盖未另行声明的贡献），不需要签 CLA。
