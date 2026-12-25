# 对外接口：访问令牌与导入（工作台等外部程序）

**中文** | [English](../en/reference/integration-api.md)

给出题工作台这类**外部程序**用的稳定接口。实现：`server/syncoj_server/services/access_tokens.py`（令牌）、`server/syncoj_server/api/admin.py` 的 `integration_access`（鉴权）、`server/syncoj_server/api/admin_problem_io.py`（导入）。题目包格式见 [`problem-formats.md`](problem-formats.md) 第 5 节。

## 1. 稳定承诺

| 接口 | 要不要令牌 |
|---|---|
| `GET /healthz` | 不要 |
| `GET /api/v1/admin/contests` | 要 |
| `POST /api/v1/admin/contests/{id}/judge-import/preview` | 要 |
| `POST /api/v1/admin/contests/{id}/judge-import/apply` | 要 |

- 稳定的是**本页列出**的路径、参数、字段与错误码；响应里没列的字段随时会变，调用方忽略不认识的字段。
- 会新增字段、错误码与可选参数，不算不兼容。删除、改名、改含义、把可选改成必填是不兼容改动：`integration_api` 加 1。
- 每次改动都写进 `CHANGELOG.md` 的「对外接口」。`server/tests/test_integration_api.py` 守着字段清单。
- 只在**管理端口**（默认 8000）上有；公开端口（默认 80）一律 404。
- 传输是明文 HTTP（[`design/06-security.md`](../design/06-security.md) §6.2）：令牌只在可信网络里用，给短有效期、限定场次。

## 2. 访问令牌

**签发**：「评测」→「题目」卡片 →「访问令牌」→「签发」→ 填名称、场次、有效期。明文只显示这一次，形如 `syncoj_` 加 43 个字符。

「用 OI 工作台出题」是同一件事的快捷入口：只限当前场次、默认 7 天，令牌名为「OI 工作台 · 场次名」，并显示启动命令与服务器地址（管理端端口）。出题人的电脑要能访问管理端端口；令牌不要写进命令行，会留在 shell 历史与进程列表里。

也可以用管理员会话调接口（令牌自己不能签发令牌）：

```http
POST /api/v1/admin/access-tokens
Authorization: Bearer <管理员会话>
Content-Type: application/json

{"name": "张老师的工作台", "contest_ids": [2], "expires_days": 30}
```

- `contest_ids`：场次 id 列表，`null` = 全部。`expires_days`：1–3650，`null` = 不过期。两项都必填。
- 响应里的 `token` 是明文；`GET /api/v1/admin/access-tokens` 列出（不含明文），`POST /api/v1/admin/access-tokens/{id}/revoke` 吊销。

**使用**：

```http
Authorization: Bearer syncoj_…
```

- 只能调第 1 节的接口，管理端其余接口一律 403 `forbidden`。
- 服务端只存 SHA-256。签发、吊销、每次使用（含被拒的，不含不认识的串）写审计日志，分类「访问令牌」。
- 限定的场次删除后，令牌对它失效；限定的都删了就什么也做不了，不会变成全部。
- 签发它的管理员账号停用后，令牌失效。

## 3. 接口

### `GET /healthz`

```json
{"ok": true, "version": "0.14.0-beta1", "integration_api": 1}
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

## 4. 错误

错误体统一为 `{"detail": "给人看的中文", "code": "…", "details": {…}}`，按 `code` 分支。

| 状态 | `code` | 含义与处理 |
|---|---|---|
| 401 | `access_token_invalid` | 令牌不对、已吊销，或签发人已停用：重新签发 |
| 401 | `access_token_expired` | 令牌过期：重新签发 |
| 401 | `unauthorized` | 没带 `Authorization`，或服务端太旧不认令牌 |
| 403 | `access_token_scope` | 令牌不能用于这个场次 |
| 403 | `forbidden` | 令牌不能用这个接口 |
| 404 | `not_found` | 场次不存在 |
| 404 | `import_token_expired` | 暂存号过期、用过或不属于这个场次：重新预览 |
| 409 | `contest_in_progress` | 进行中覆盖没有确认；`details.idents` 是会被覆盖的题目。让出题人确认后带 `confirm_overwrite: true` 重发 |
| 409 | `ident_conflict` | 标识重复或已被占用；`details.key` 是哪一题 |
| 400 | `validation_error` | 包读不懂或某题有错误；`details.code_detail` 是整包错误代码，`details.key` 是哪一题 |
| 413 | `payload_too_large` / `too_many_problems` | 包超过 512 MB / 题目超过 200 道 |
| 507 | `disk_full` | 服务端磁盘余量不足，要留给选手代码；清出空间后重新上传 |
| 422 | `validation_error` | 请求字段不合法 |
