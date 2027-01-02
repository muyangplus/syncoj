# 对外接口：访问令牌、导入、读成绩和代码、确认

**中文** | [English](../en/reference/integration-api.md)

给出题工作台、成绩分析这类**外部程序**用的接口。实现：`server/syncoj_server/services/access_tokens.py`（令牌与接口归类）、`server/syncoj_server/services/confirmations.py`（确认）、`server/syncoj_server/api/admin.py` 的 `require_admin`（鉴权）、`server/syncoj_server/api/admin_problem_io.py`（导入），`admin_scores.py`、`admin_players.py`、`admin_judge.py`、`admin_versions.py`（读成绩和代码）。题目包格式见 [`problem-formats.md`](problem-formats.md) 第 5 节。

## 1. 稳定承诺

| 接口 | 令牌要有的权限 |
|---|---|
| `GET /healthz` | 不要令牌 |
| `GET /api/v1/admin/contests` | 任意一种 |
| `GET /api/v1/admin/access-tokens/self` | 任意一种 |
| `POST /api/v1/admin/contests/{id}/judge-import/preview` | `import` |
| `POST /api/v1/admin/contests/{id}/judge-import/apply` | `import` |
| `GET /api/v1/admin/contests/{id}/scores` | `read_results` |
| `GET /api/v1/admin/contests/{id}/players` | `read_results` |
| `GET /api/v1/admin/contests/{id}/judge/versions` | `read_results` |
| `GET /api/v1/admin/contests/{id}/judge/versions/{version_id}/content` | `read_results` |

- 稳定的是**本页列出**的路径、参数、字段与错误码；响应里没列的字段随时会变，调用方忽略不认识的字段。
- 其他权限能调的接口列在 [`token-endpoints.md`](token-endpoints.md)，字段看服务端的 `/docs`。它们会新增字段；删改字段、路径或要的权限时写进更新日志，不给 `integration_api` 加 1。
- 会新增字段、错误码与可选参数，不算不兼容。删除、改名、改含义、把可选改成必填是不兼容改动：`integration_api` 加 1。
- 每次改动都写进 `CHANGELOG.md` 的「对外接口」。`server/tests/test_integration_api.py` 守着字段清单。
- 只在**管理端口**（默认 8000）上有；公开端口（默认 80）一律 404。
- 传输是明文 HTTP（[`design/06-security.md`](../design/06-security.md) §6.2）：令牌只在可信网络里用，给短有效期、限定场次。

## 2. 访问令牌

**签发**：「评测」→「题目」卡片 →「访问令牌」→「签发」→ 填名称、场次、权限、有效期。明文只显示这一次，形如 `algogauge_` 加 43 个字符；0.17.0 之前签发的以 `syncoj_` 开头，照常能用。

「用 OI 工作台出题」是同一件事的快捷入口：只能导入题目、只限当前场次、默认 7 天，令牌名为「OI 工作台 · 场次名」，并显示启动命令与服务器地址（管理端端口）。出题人的电脑要能访问管理端端口；令牌不要写进命令行，会留在 shell 历史与进程列表里。

也可以用管理员会话调接口（令牌自己不能签发令牌）：

```http
POST /api/v1/admin/access-tokens
Authorization: Bearer <管理员会话>
Content-Type: application/json

{"name": "张老师的工作台", "contest_ids": [2], "expires_days": 30, "permissions": ["import"]}
```

- `contest_ids`：场次 id 列表，`null` = 全部。`expires_days`：1–3650，`null` = 不过期。两项都必填。
- `permissions`：下表里的一项或多项，没有“全部权限”这一项；不传 = `["import"]`。签发后不能改，要换就重新签发。加这一项之前签发的令牌都是 `import`。已有权限的范围不会变大，新接口用新权限名。
- 不分场次的权限（表里标“全部场次”的）要 `contest_ids` 为 `null`，否则 400 `validation_error`，`details.permissions` 是哪几项。
- 响应里的 `token` 是明文；`GET /api/v1/admin/access-tokens` 列出（不含明文），`POST /api/v1/admin/access-tokens/{id}/revoke` 吊销。

| `permissions` | 能做什么 | 场次 |
|---|---|---|
| `import` | 导入题目：预览、确认导入 | 按场次 |
| `read_results` | 读成绩表、选手名单、代码版本与原文 | 按场次 |
| `read_submissions` | 读测试点明细、评测任务、统计、回收的文件、查重结果 | 按场次 |
| `read_contests` | 看题目、下发、考前检查、座位图、公布状态 | 按场次 |
| `export_problems` | 导出题目包，下载数据包、题面与附件 | 按场次 |
| `read_logs` | 看场次日志；全站日志要“全部场次” | 按场次 |
| `read_rosters` | 看名单库 | 全部场次 |
| `read_machines` | 看考试机、配对、诊断包 | 全部场次 |
| `read_system` | 看评测机、备份、运行参数、更新状态 | 全部场次 |
| `manage_contests` | 新建、修改、复制、归档场次 | 按场次 |
| `manage_problems` | 登记、修改、删除题目，传数据包与标程，从其他场次选题 | 按场次 |
| `manage_players` | 导入、修改、删除选手，延时，应用名单；名单库要“全部场次” | 按场次 |
| `manage_files` | 上传与下发文件、定时下发、恢复代码 | 按场次 |
| `run_judge` | 排评测、验题、重扫成绩、查重 | 按场次 |
| `edit_scores` | ⚠️ 录入、清空、导入成绩，补交代码 | 按场次 |
| `publish_scores` | ⚠️ 公布、撤回成绩 | 按场次 |
| `delete_data` | ⚠️ 删除场次与代码，清理考试机，不可恢复 | 按场次 |
| `manage_machines` | ⚠️ 配对、作废、远程操作、卸载考试机程序 | 全部场次 |
| `manage_judges` | ⚠️ 启停、装环境、吊销、卸载评测机 | 全部场次 |
| `manage_system` | ⚠️ 改运行参数、云控配置、考生页、备份 | 全部场次 |

每项权限对应的接口 → 见 [`token-endpoints.md`](token-endpoints.md)。登录与密码、管理令牌、签发其他凭据、发布与安装更新、通知设置、清空日志对任何令牌都不开放。

**使用**：

```http
Authorization: Bearer algogauge_…
```

- 只能调自己有权限的接口，其余一律 403 `forbidden`。
- 服务端只存 SHA-256。签发、吊销、每次使用（含被拒的，不含不认识的串）写审计日志，分类「访问令牌」：时间、令牌名、做了什么、对象、结果。不记令牌、确认码、密码、代码内容。
- 用令牌做的事，日志与“创建人”写成 `访问令牌「名称」`，不写签发人。
- 限定场次的令牌新建或复制出来的场次自动加进它自己的范围，别的令牌不受影响。请求里另外提到的场次（如从哪一场选题）也要在范围内；换默认名单、应用别的名单要“全部场次”。
- 限定的场次删除后，令牌对它失效；限定的都删了就什么也做不了，不会变成全部。
- 签发它的管理员账号停用后，令牌失效。

## 3. 接口

### `GET /healthz`

```json
{"ok": true, "version": "0.18.0", "integration_api": 1}
```

`integration_api` 缺失 = 这台服务端太旧，没有访问令牌。`ok` 为 `false` = 数据库不可用。

### `GET /api/v1/admin/contests?archived=false&limit=50&offset=0`

只列令牌限定的场次。`archived=false` 不含已归档的；`limit` 1–500。

```json
{
  "items": [
    {"id": 2, "slug": "noip-1", "name": "NOIP 模拟赛 1", "status": "draft",
     "starts_at": "2026-12-26T00:30:00Z", "ends_at": "2026-12-26T05:00:00Z"}
  ],
  "total": 1, "limit": 50, "offset": 0
}
```

- `status`：`draft`（筹备中）/ `running`（进行中）/ `frozen`（封榜）/ `closed`（已结束）/ `archived`（已归档）。
- `starts_at`、`ends_at`：UTC，`null` = 不限。

### `GET /api/v1/admin/access-tokens/self`

令牌查自己。用管理员会话调回 400。

```json
{"name": "算迹", "permissions": ["read_results", "edit_scores"], "contest_ids": [2],
 "expires_at": "2027-01-08T02:00:00Z"}
```

`contest_ids` 为 `null` = 全部场次，空列表 = 限定的场次都删了。`expires_at` 为 `null` = 不过期。

### `POST /api/v1/admin/contests/{id}/judge-import/preview?format=syncoj`

`multipart/form-data`，字段名 `file`，≤ 512 MB。`format` 缺省 `auto`（自动识别）。不改题目，只暂存并校验。

```bash
curl -H "Authorization: Bearer $TOKEN" -F "file=@contest.zip" \
  "http://10.0.0.5:8000/api/v1/admin/contests/2/judge-import/preview?format=syncoj"
```

```json
{
  "token": "12d2136f8e70df0897697c5663f7b894",
  "format": "syncoj",
  "problems": [
    {"key": "problems[0]", "source_name": "sum", "ident": "sum", "title": "求和",
     "exists": false, "action": "create", "judge_mode": "builtin", "problem_type": "traditional",
     "time_limit_ms": 1000, "memory_limit_mb": 256, "io_mode": "file",
     "cases": 3, "subtasks": 0, "total_score": 100, "has_checker": false,
     "warnings": [], "errors": []}
  ],
  "warnings": [],
  "existing_idents": [],
  "contest_in_progress": false
}
```

- `token`：**暂存号**，不是访问令牌；2 小时有效，每个场次最多留 5 份。
- `action`：建议动作。`create` 新建、`update` 覆盖（`exists` 为真）、`skip` 有错误只能跳过。
- `warnings` / `errors`：`{"code", "message"}`，代码见 [`problem-formats.md`](problem-formats.md) 第 8 节。
- `stack_limit_mb`：栈限制，`null` = 不单独限制。`statement_files` / `attachments`：包里带的题面、附件文件数。
- `existing_idents`：场次里已有的题目标识。
- `contest_in_progress`：场次进行中，覆盖要带 `confirm_overwrite`。

### `POST /api/v1/admin/contests/{id}/judge-import/apply`

```json
{
  "token": "12d2136f8e70df0897697c5663f7b894",
  "items": [{"key": "problems[0]", "ident": "sum", "action": "create"}],
  "set_builtin": true,
  "confirm_overwrite": false
}
```

- `items`：`key` 原样取自预览；`ident` 可改；`action` 按改后的 `ident` 是否在 `existing_idents` 里选 `create` / `update`，不要的写 `skip`。没列出的题目跳过。
- `set_builtin`：缺省 `true`，覆盖时把评测方式改成自带评测；原生包按包里的值，忽略这一项。
- `confirm_overwrite`：缺省 `false`。场次进行中（状态为进行中 / 封榜，或在开考与结束时间之间）覆盖已有题目必须为 `true`；只新建不需要。

```json
{"created": 1, "updated": 0, "skipped": 0,
 "problems": [{"id": 1, "ident": "sum", "title": "求和"}]}
```

整批要么全部落库，要么都不落。成功后暂存号作废；失败时还能用同一个暂存号重发。

### `GET /api/v1/admin/contests/{id}/scores`

成绩表，一次给全场，不分页。

```json
{
  "contest_id": 2,
  "columns": [{"ident": "sum", "title": "求和", "declared": true}],
  "rows": [
    {"player_id": 7, "player_no": "S001", "player_name": "张三", "total": 70,
     "cells": [
       {"problem": "sum", "score": 70, "max_score": 100, "status": "WA",
        "parse_status": "ok", "submitted": true, "updated_at": "2026-12-26T04:10:00Z"}
     ]}
  ]
}
```

- `columns`：题目，`cells` 与它同序。`declared` 为 `false` = 不在题目清单里，只在评测结果里出现过。
- `score`：`null` = 没有分数，**不是 0 分**；`total` 只加有分数的题。
- `parse_status`：`ok` / `manual`（教师手工录入）/ `unparsed`（收到结果但读不出分数）/ `missing`（没收到结果）。
- `submitted`：这题收到过代码。`missing` 时 `true` = 已交未评测，`false` = 未交。
- `cells[].status`：评测结果给的状态原文，外部评测器的写法不统一，只用来显示。

### `GET /api/v1/admin/contests/{id}/players?limit=500&offset=0`

选手名单，按考号排序，列表信封同场次列表；`limit` 1–500。

```json
{"id": 7, "player_no": "S001", "name": "张三", "seat": "A01", "group_name": "提高组"}
```

`id` 就是其他接口里的 `player_id`。`name`、`seat`、`group_name` 没填时为 `null`。

### `GET /api/v1/admin/contests/{id}/judge/versions?player_id=7&problem=sum&limit=500&offset=0`

一名选手的代码版本，旧的在前，列表信封同上。`player_id` 必填；`problem` 是题目标识，不传 = 全部。

```json
{
  "id": 31, "player_id": 7, "rel_path": "sum/sum.cpp", "sha256": "9f2c…", "size": 412,
  "received_at": "2026-12-26T02:31:00Z", "problem": "sum", "current": true,
  "in_matrix": true, "manual": false,
  "judge": {"status": "done", "score": 70, "max_score": 100, "outcome": "WA",
            "finished_at": "2026-12-26T04:10:00Z"}
}
```

- 收到一份新内容记一版。`problem` 为 `null` = 归不到任何题目。
- `current`：选手目录里现在的那一版。`in_matrix`：成绩表这一格用的是这一版的结果。`manual`：教师手工补交的。
- `judge`：这一版最近一次**自带评测**的结果，`null` = 没评过。`status` 为 `queued` / `running` / `done` / `failed` / `cancelled`；没出分时 `score` 为 `null`。
- 用 LemonLime / Arbiter 等外部评测器的场次没有各版得分，`judge` 都是 `null`，只有成绩表里的最终成绩。

### `GET /api/v1/admin/contests/{id}/judge/versions/{version_id}/content`

这一版代码的原文，`application/octet-stream`，逐字节与选手交的相同，可以用 `sha256` 核对。不转码：可能是 UTF-8，也可能是 GBK。

## 4. 先预演，再确认

改成绩、删除、公布成绩、操作考试机、比赛进行中改题这类操作，令牌要发两次请求。管理员会话不受影响；导入题目仍用自己的暂存号与 `confirm_overwrite`。

1. 照常发请求。预期：409 `confirmation_required`，什么都没改，`details` 里是影响范围和确认码。
2. 把 `details.summary` 给人看过。
3. 原样再发一次，加请求头 `X-Confirm: <确认码>`。预期：执行，返回这个接口平常的响应。

```json
{
  "detail": "这个操作要先确认，请核对影响范围后带上确认码重试",
  "code": "confirmation_required",
  "details": {
    "confirm": "qk1mZ0v8Jt4bN2sXw7RfYc3h",
    "expires_at": "2027-01-01T11:00:00Z",
    "summary": {
      "title": "录入成绩",
      "players": {"total": 1, "items": ["S001"]},
      "problems": {"total": 1, "items": ["sum"]},
      "changes": ["成绩：30/100 → 99/100"],
      "changes_total": 1
    }
  }
}
```

- `summary.title` 一定有，其余没有内容就不出现：`contests`（场次标识）、`players`（考号，不含姓名）、`problems`（题目标识）、`machines`（机器名）都是 `{"total", "items"}`，`items` 最多 50 个，`total` 是实际数量；`counts` 是“什么 → 多少”；`changes` 是逐条的改动，最多 50 条，`changes_total` 是实际条数；`confirm_text` 是请求里原样输入的名称。
- 确认码一小时有效、只能用一次，只认原来那枚令牌和一模一样的请求：方法、路径、参数、正文都要相同，上传的文件按内容核对。服务端重启后作废。
- 请求变了、会被改的内容在这期间变了，或确认码过期、用过：409 `confirmation_changed`，`details` 同上，是**新的**影响范围和确认码。重新给人看，不要自动重试。
- 接口原来要求原样输入名称的（`confirm` 等参数），令牌也照样要传。
- 哪些接口要确认 → 见 [`token-endpoints.md`](token-endpoints.md)。

## 5. 错误

错误体统一为 `{"detail": "给人看的中文", "code": "…", "details": {…}}`，按 `code` 分支。

| 状态 | `code` | 含义与处理 |
|---|---|---|
| 401 | `access_token_invalid` | 令牌不对、已吊销，或签发人已停用：重新签发 |
| 401 | `access_token_expired` | 令牌过期：重新签发 |
| 401 | `unauthorized` | 没带 `Authorization`，或服务端太旧不认令牌 |
| 403 | `access_token_scope` | 令牌不能用于这个场次，或这个接口只给“全部场次”的令牌 |
| 403 | `forbidden` | 令牌没有这个接口要的权限，或服务端太旧、这个接口还不认令牌 |
| 404 | `not_found` | 场次不存在，或选手、代码版本不在这个场次；限定场次的令牌查不存在的对象也是它 |
| 404 | `import_token_expired` | 暂存号过期、用过或不属于这个场次：重新预览 |
| 410 | `gone` | 这一版代码的内容已不在服务端 |
| 409 | `confirmation_required` | 要先确认：把 `details.summary` 给人看过，带 `X-Confirm` 重发（第 4 节） |
| 409 | `confirmation_changed` | 确认码失效，或内容变过：按新的 `details` 重新确认 |
| 409 | `contest_in_progress` | 进行中覆盖没有确认；`details.idents` 是会被覆盖的题目。让出题人确认后带 `confirm_overwrite: true` 重发 |
| 409 | `ident_conflict` | 标识重复或已被占用；`details.key` 是哪一题 |
| 400 | `validation_error` | 包读不懂或某题有错误；`details.code_detail` 是整包错误代码，`details.key` 是哪一题 |
| 413 | `payload_too_large` / `too_many_problems` | 包超过 512 MB / 题目超过 200 道 |
| 507 | `disk_full` | 服务端磁盘余量不足，要留给选手代码；清出空间后重新上传 |
| 422 | `validation_error` | 请求字段不合法 |
