# External API: access tokens, import, reading scores and code, confirmation

[中文](../../reference/integration-api.md) | **English**

The API for **external programs** such as a problem-setting workbench or a score analysis tool. Implementation: `server/syncoj_server/services/access_tokens.py` (tokens and the classification of endpoints), `server/syncoj_server/services/confirmations.py` (confirmation), `require_admin` in `server/syncoj_server/api/admin.py` (authorisation), `server/syncoj_server/api/admin_problem_io.py` (import), and `admin_scores.py`, `admin_players.py`, `admin_judge.py`, `admin_versions.py` (reading scores and code). Package format → see section 5 of [`problem-formats.md`](../../reference/problem-formats.md) (Chinese).

## 1. What is stable

| Endpoint | Permission the token needs |
|---|---|
| `GET /healthz` | No token needed |
| `GET /api/v1/admin/contests` | Any |
| `GET /api/v1/admin/access-tokens/self` | Any |
| `POST /api/v1/admin/contests/{id}/judge-import/preview` | `import` |
| `POST /api/v1/admin/contests/{id}/judge-import/apply` | `import` |
| `GET /api/v1/admin/contests/{id}/scores` | `read_results` |
| `GET /api/v1/admin/contests/{id}/players` | `read_results` |
| `GET /api/v1/admin/contests/{id}/judge/versions` | `read_results` |
| `GET /api/v1/admin/contests/{id}/judge/versions/{version_id}/content` | `read_results` |

- The paths, parameters, fields and error codes **listed on this page** are stable. Any other field in a response may change at any time; ignore fields you do not know.
- The endpoints that the other permissions open are listed in [`token-endpoints.md`](../../reference/token-endpoints.md) (Chinese); see `/docs` on the server for their fields. Fields may be added. Removing or changing a field, a path or the permission it needs is recorded in the changelog and does not raise `integration_api`.
- New fields, error codes and optional parameters may be added; that is not a breaking change. Removing, renaming, changing the meaning, or making an optional parameter required is breaking, and `integration_api` goes up by 1.
- Every change is recorded under 「对外接口」 (External API) in `CHANGELOG.md`. `server/tests/test_integration_api.py` guards the list of fields.
- The API exists only on the **admin port** (8000 by default). The public port (80 by default) returns 404 for all of it.
- Traffic is plain HTTP ([`design/06-security.md`](../../design/06-security.md) §6.2, Chinese). Use tokens only on a trusted network, keep them short-lived and limit them to the contests they need.

## 2. Access tokens

**Issuing**: 「评测」 (Judging) → 「题目」 (Problems) card → 「访问令牌」 (Access tokens) → 「签发」 (Issue) → enter a name, the contests, the permissions and how long it is valid. The token is shown only this once. It is `algogauge_` followed by 43 characters; tokens issued before 0.17.0 begin with `syncoj_` and still work.

「用 OI 工作台出题」 (Set problems with OI Workbench) is a shortcut for the same thing: the token can only import problems, covers only the current contest, is valid for 7 days by default and is named 「OI 工作台 · <contest name>」. It also shows the start command and the server address (admin port). The setter's computer must be able to reach the admin port. Do not put the token on a command line: it would stay in the shell history and the process list.

An admin session can also issue tokens through the API. A token cannot issue tokens.

```http
POST /api/v1/admin/access-tokens
Authorization: Bearer <admin session>
Content-Type: application/json

{"name": "Workbench for Zhang", "contest_ids": [2], "expires_days": 30, "permissions": ["import"]}
```

- `contest_ids`: a list of contest ids, or `null` for all. `expires_days`: 1–3650, or `null` for no expiry. Both are required.
- `permissions`: one or more from the table below. There is no “everything” permission. Left out, it is `["import"]`. It cannot be changed later; issue a new token instead. Tokens issued before this field existed have `import`. An existing permission never grows; new endpoints get a new permission name.
- Permissions that do not belong to a single contest (marked “all contests” below) need `contest_ids` to be `null`. Otherwise the answer is 400 `validation_error` and `details.permissions` names them.
- `token` in the response is the token itself. `GET /api/v1/admin/access-tokens` lists tokens without their value, and `POST /api/v1/admin/access-tokens/{id}/revoke` revokes one.

| `permissions` | What it allows | Contests |
|---|---|---|
| `import` | Import problems: preview and apply | Per contest |
| `read_results` | Read the score table, the contestants, code versions and their content | Per contest |
| `read_submissions` | Read per-test details, judging tasks, statistics, collected files and similarity results | Per contest |
| `read_contests` | See problems, file distribution, the pre-contest check, the seat map and whether scores are published | Per contest |
| `export_problems` | Export problem packages; download test data, statements and attachments | Per contest |
| `read_logs` | Read the contest log; the log of the whole site needs all contests | Per contest |
| `read_rosters` | See the roster library | All contests |
| `read_machines` | See contest machines, pairing and diagnostics | All contests |
| `read_system` | See judge machines, backups, runtime settings and update status | All contests |
| `manage_contests` | Create, change, copy and archive contests | Per contest |
| `manage_problems` | Add, change and delete problems, upload test data and model solutions, pick problems from other contests | Per contest |
| `manage_players` | Import, change and delete contestants, grant extra time, apply a roster; the roster library needs all contests | Per contest |
| `manage_files` | Upload and distribute files, schedule distribution, restore code | Per contest |
| `run_judge` | Queue judging, verify with the model solution, rescan scores, check similarity | Per contest |
| `edit_scores` | ⚠️ Enter, clear and import scores, hand in code for a contestant | Per contest |
| `publish_scores` | ⚠️ Publish and withdraw scores | Per contest |
| `delete_data` | ⚠️ Delete contests and code, clean contest machines; cannot be undone | Per contest |
| `manage_machines` | ⚠️ Pair, revoke, operate remotely and uninstall contest machines | All contests |
| `manage_judges` | ⚠️ Start, stop, set up, revoke and uninstall judge machines | All contests |
| `manage_system` | ⚠️ Change runtime settings, machine configuration, the contestant page and backups | All contests |

The endpoints behind each permission → see [`token-endpoints.md`](../../reference/token-endpoints.md) (Chinese). Login and passwords, managing tokens, issuing other credentials, releasing and installing updates, notification settings and clearing the log are not open to any token.

**Using**:

```http
Authorization: Bearer algogauge_…
```

- A token works only for the endpoints it has permission for. Every other admin endpoint returns 403 `forbidden`.
- The server stores only the SHA-256. Issuing, revoking and every use, including refused ones but not unknown strings, go to the audit log under 「访问令牌」 (Access token): the time, the token name, what was done, to what, and the result. Tokens, confirmation codes, passwords and code are never logged.
- What a token does is recorded, in logs and in “created by”, as `访问令牌「<name>」`, not as the person who issued it.
- A contest that a limited token creates or copies is added to its own scope; other tokens are not affected. Other contests mentioned in a request, such as the one problems are picked from, must be in scope too. Changing the default roster or applying a different one needs all contests.
- When a contest that a token is limited to is deleted, the token stops working for it. If all of them are deleted, the token can do nothing; it never widens to all contests.
- A token stops working when the admin account that issued it is disabled.

## 3. Endpoints

### `GET /healthz`

```json
{"ok": true, "version": "0.17.0", "integration_api": 1}
```

If `integration_api` is missing, the server is too old to have access tokens. If `ok` is `false`, the database is unavailable.

### `GET /api/v1/admin/contests?archived=false&limit=50&offset=0`

Lists only the contests the token covers. `archived=false` leaves out archived ones; `limit` is 1–500.

```json
{
  "items": [
    {"id": 2, "slug": "noip-1", "name": "NOIP mock 1", "status": "draft",
     "starts_at": "2026-12-26T00:30:00Z", "ends_at": "2026-12-26T05:00:00Z"}
  ],
  "total": 1, "limit": 50, "offset": 0
}
```

- `status`: `draft`, `running`, `frozen`, `closed` (ended) or `archived`.
- `starts_at`, `ends_at`: UTC; `null` means no limit.

### `GET /api/v1/admin/access-tokens/self`

A token looks itself up. An admin session gets 400.

```json
{"name": "AlgoTrace", "permissions": ["read_results", "edit_scores"], "contest_ids": [2],
 "expires_at": "2027-01-08T02:00:00Z"}
```

`contest_ids` is `null` for all contests, and an empty list when every contest it was limited to has been deleted. `expires_at` is `null` when it does not expire.

### `POST /api/v1/admin/contests/{id}/judge-import/preview?format=syncoj`

`multipart/form-data` with a field named `file`, at most 512 MB. `format` defaults to `auto` (detect it). This only stores the package temporarily and checks it; no problem is changed.

```bash
curl -H "Authorization: Bearer $TOKEN" -F "file=@contest.zip" \
  "http://10.0.0.5:8000/api/v1/admin/contests/2/judge-import/preview?format=syncoj"
```

```json
{
  "token": "12d2136f8e70df0897697c5663f7b894",
  "format": "syncoj",
  "problems": [
    {"key": "problems[0]", "source_name": "sum", "ident": "sum", "title": "Sum",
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

- `token`: the **upload handle**, not an access token. Valid for 2 hours; a contest keeps at most 5.
- `action`: the suggested action. `create` makes a new problem, `update` overwrites (when `exists` is true), `skip` means there are errors and it can only be skipped.
- `warnings` / `errors`: `{"code", "message"}`; the codes are in section 8 of [`problem-formats.md`](../../reference/problem-formats.md) (Chinese).
- `stack_limit_mb`: stack limit; `null` means no separate limit. `statement_files` / `attachments`: how many statement and attachment files the package contains.
- `existing_idents`: identifiers already used in the contest.
- `contest_in_progress`: the contest is in progress, so overwriting needs `confirm_overwrite`.

### `POST /api/v1/admin/contests/{id}/judge-import/apply`

```json
{
  "token": "12d2136f8e70df0897697c5663f7b894",
  "items": [{"key": "problems[0]", "ident": "sum", "action": "create"}],
  "set_builtin": true,
  "confirm_overwrite": false
}
```

- `items`: take `key` unchanged from the preview. You may change `ident`. Set `action` to `create` or `update` depending on whether the final `ident` is in `existing_idents`, and to `skip` for problems you do not want. Problems you leave out are skipped.
- `set_builtin`: defaults to `true`, which switches overwritten problems to the built-in judge. Native packages use the value in the package and ignore this.
- `confirm_overwrite`: defaults to `false`. It must be `true` to overwrite existing problems while the contest is in progress (status running or frozen, or between the start and end times). Creating new problems does not need it.

```json
{"created": 1, "updated": 0, "skipped": 0,
 "problems": [{"id": 1, "ident": "sum", "title": "Sum"}]}
```

Either the whole batch is saved or none of it. After success the upload handle is used up; after a failure you can send the request again with the same one.

### `GET /api/v1/admin/contests/{id}/scores`

The score table for the whole contest in one response, without paging.

```json
{
  "contest_id": 2,
  "columns": [{"ident": "sum", "title": "Sum", "declared": true}],
  "rows": [
    {"player_id": 7, "player_no": "S001", "player_name": "Zhang San", "total": 70,
     "cells": [
       {"problem": "sum", "score": 70, "max_score": 100, "status": "WA",
        "parse_status": "ok", "submitted": true, "updated_at": "2026-12-26T04:10:00Z"}
     ]}
  ]
}
```

- `columns`: the problems; `cells` are in the same order. `declared` is `false` when a problem is not in the problem list and appears only in judging results.
- `score`: `null` means there is no score, **not 0**. `total` adds up only the problems that have a score.
- `parse_status`: `ok`, `manual` (entered by a teacher), `unparsed` (a result arrived but no score could be read) or `missing` (no result).
- `submitted`: code was received for this problem. With `missing`, `true` means submitted but not judged and `false` means not submitted.
- `cells[].status`: the status text as the judge wrote it. External judges differ, so use it only for display.

### `GET /api/v1/admin/contests/{id}/players?limit=500&offset=0`

The contestants, sorted by contestant number, in the same list envelope as the contest list; `limit` is 1–500.

```json
{"id": 7, "player_no": "S001", "name": "Zhang San", "seat": "A01", "group_name": "Senior"}
```

`id` is the `player_id` used by the other endpoints. `name`, `seat` and `group_name` are `null` when not filled in.

### `GET /api/v1/admin/contests/{id}/judge/versions?player_id=7&problem=sum&limit=500&offset=0`

One contestant's code versions, oldest first, in the same list envelope. `player_id` is required; `problem` is a problem identifier, and leaving it out returns all.

```json
{
  "id": 31, "player_id": 7, "rel_path": "sum/sum.cpp", "sha256": "9f2c…", "size": 412,
  "received_at": "2026-12-26T02:31:00Z", "problem": "sum", "current": true,
  "in_matrix": true, "manual": false,
  "judge": {"status": "done", "score": 70, "max_score": 100, "outcome": "WA",
            "finished_at": "2026-12-26T04:10:00Z"}
}
```

- Each new content received is one version. `problem` is `null` when it matches no problem.
- `current`: the version in the contestant's folder now. `in_matrix`: the score table uses this version's result. `manual`: handed in by a teacher.
- `judge`: the latest **built-in judge** result for this version, or `null` if it was never judged. `status` is `queued`, `running`, `done`, `failed` or `cancelled`; `score` is `null` when there is no score.
- Contests judged by an external judge such as LemonLime or Arbiter have no score per version: `judge` is always `null`, and only the final score in the score table exists.

### `GET /api/v1/admin/contests/{id}/judge/versions/{version_id}/content`

The code of this version as `application/octet-stream`, byte for byte what the contestant handed in, so you can check it against `sha256`. It is not converted: it may be UTF-8 or GBK.

## 4. Preview, then confirm

For operations such as changing scores, deleting, publishing scores, operating contest machines or changing problems during a contest, a token sends the request twice. Admin sessions are not affected. Importing problems keeps its own upload handle and `confirm_overwrite`.

1. Send the request as usual. Expected: 409 `confirmation_required`. Nothing has changed; `details` holds what would be affected and a confirmation code.
2. Show `details.summary` to a person.
3. Send exactly the same request again with the header `X-Confirm: <code>`. Expected: it runs and returns the usual response of that endpoint.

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

- `summary.title` is always there; the others appear only when they have something to say. `contests` (contest identifiers), `players` (contestant numbers, never names), `problems` (problem identifiers) and `machines` (machine names) are `{"total", "items"}`: `items` has at most 50 entries, `total` is the real number. `counts` maps a thing to how many. `changes` lists the changes, at most 50; `changes_total` is the real number. `confirm_text` is the name typed in the request.
- A code is valid for one hour and for one use, and only for the same token and an identical request: method, path, parameters and body. Uploaded files are compared by content. A server restart voids it.
- If the request differs, if what would be changed has changed since, or if the code has expired or was used: 409 `confirmation_changed`, with `details` as above holding the **new** scope and code. Show it to a person again; do not retry automatically.
- Endpoints that ask for a name to be typed exactly (`confirm` and similar) ask tokens for it too.
- Which endpoints need confirmation → see [`token-endpoints.md`](../../reference/token-endpoints.md) (Chinese).

## 5. Errors

Every error has the form `{"detail": "text for people, in Chinese", "code": "…", "details": {…}}`. Branch on `code`.

| Status | `code` | Meaning and what to do |
|---|---|---|
| 401 | `access_token_invalid` | The token is wrong or revoked, or its issuer is disabled: issue a new one |
| 401 | `access_token_expired` | The token has expired: issue a new one |
| 401 | `unauthorized` | No `Authorization` header, or the server is too old to know tokens |
| 403 | `access_token_scope` | The token does not cover this contest, or the endpoint is only for tokens that cover all contests |
| 403 | `forbidden` | The token lacks the permission for this endpoint, or the server is too old to accept tokens here |
| 404 | `not_found` | No such contest, or the contestant or code version is not in this contest. A limited token also gets it for objects that do not exist |
| 404 | `import_token_expired` | The upload handle has expired, was used, or belongs to another contest: preview again |
| 410 | `gone` | The content of this version is no longer on the server |
| 409 | `confirmation_required` | Confirm first: show `details.summary` to a person, then send again with `X-Confirm` (section 4) |
| 409 | `confirmation_changed` | The code is no longer valid, or something changed: confirm again with the new `details` |
| 409 | `contest_in_progress` | Overwriting during a contest was not confirmed. `details.idents` lists the problems that would be overwritten. Ask the setter, then send again with `confirm_overwrite: true` |
| 409 | `ident_conflict` | The identifier is duplicated or taken; `details.key` says which problem |
| 400 | `validation_error` | The package cannot be read, or a problem has errors; `details.code_detail` is the error code for the package, `details.key` says which problem |
| 413 | `payload_too_large` / `too_many_problems` | The package is over 512 MB, or has more than 200 problems |
| 507 | `disk_full` | The server is low on disk space and keeps the rest for contestants' code. Free some space and upload again |
| 422 | `validation_error` | A field in the request is not valid |
