# 访问令牌能调的接口

给对接程序的人查：每项权限能调哪些管理端接口、哪些要先预演再确认。令牌怎么签发、确认怎么做 → 见 [`integration-api.md`](integration-api.md)。

本页由 `python server/tools/dump_token_endpoints.py` 生成，不手改。

- 路径都省了前缀 `/api/v1/admin`。请求与响应的字段看服务端的 `/docs`（管理端口）。
- “场次”一列：**按场次** = 限定场次的令牌只能用于自己的场次；**全部场次** = 只有「全部场次」的令牌能用；**自动筛选** = 只返回或只影响令牌自己的范围。
- “确认”一列：**要** = 每次都先回 409 `confirmation_required`；**视情况** = 会影响正在进行的比赛、撤回已公布的成绩、重新打开场次、删掉选手，或重新下发已经发出的文件时才要，按 409 处理即可。

## 任意令牌

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /contests` | 列出场次 | 自动筛选 |  |
| `GET /access-tokens/self` | 查询令牌自己 | 自动筛选 |  |

## `import`：导入题目

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /contests/{contest_id}/judge-import/preview` | 预览导入 | 按场次 |  |
| `POST /contests/{contest_id}/judge-import/apply` | 确认导入 | 按场次 |  |

## `read_results`：读成绩和代码

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /contests/{contest_id}/scores` | 读成绩表 | 按场次 |  |
| `GET /contests/{contest_id}/players` | 读选手名单 | 按场次 |  |
| `GET /contests/{contest_id}/judge/versions` | 读代码版本 | 按场次 |  |
| `GET /contests/{contest_id}/judge/versions/{version_id}/content` | 读代码原文 | 按场次 |  |

## `read_submissions`：读评测明细、回收的文件和查重

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /contests/{contest_id}/scores/progress` | 读交题进度 | 按场次 |  |
| `GET /contests/{contest_id}/scores/stats` | 读成绩统计 | 按场次 |  |
| `GET /rosters/{roster_id}/scores` | 读多场汇总 | 全部场次 |  |
| `GET /contests/{contest_id}/judge/runs` | 读评测记录 | 按场次 |  |
| `GET /contests/{contest_id}/judge/runs/{run_id}` | 读评测记录明细 | 按场次 |  |
| `GET /contests/{contest_id}/judge/tasks` | 读评测任务 | 按场次 |  |
| `GET /contests/{contest_id}/judge/tasks/{task_id}` | 读评测任务明细 | 按场次 |  |
| `GET /contests/{contest_id}/judge/tasks/{task_id}/source` | 读评测任务的代码 | 按场次 |  |
| `GET /contests/{contest_id}/judge/builtin` | 读评测进度 | 按场次 |  |
| `GET /contests/{contest_id}/judge/versions/diff` | 对比代码版本 | 按场次 |  |
| `GET /contests/{contest_id}/files` | 列出回收的文件 | 按场次 |  |
| `GET /files/{file_id}/content` | 下载回收的文件 | 按场次 |  |
| `GET /contests/{contest_id}/files/export` | 打包导出代码 | 按场次 |  |
| `GET /contests/{contest_id}/similarity` | 读查重状态 | 按场次 |  |
| `GET /contests/{contest_id}/similarity/pairs` | 读查重结果 | 按场次 |  |
| `GET /contests/{contest_id}/similarity/pairs/{pair_id}` | 读查重明细 | 按场次 |  |

## `read_contests`：查看场次准备情况

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /contests/{contest_id}/problems` | 列出题目 | 按场次 |  |
| `POST /contests/{contest_id}/problems/match` | 试算归题 | 按场次 |  |
| `GET /problems/{problem_id}/files` | 列出题面和附件 | 按场次 |  |
| `GET /contests/{contest_id}/assets` | 列出下发文件 | 按场次 |  |
| `GET /contests/{contest_id}/deploys` | 列出下发任务 | 按场次 |  |
| `GET /deploys/{task_id}` | 读下发任务 | 按场次 |  |
| `GET /contests/{contest_id}/deploy-schedules` | 列出定时下发 | 按场次 |  |
| `GET /contests/{contest_id}/preflight` | 读考前检查 | 按场次 |  |
| `GET /contests/{contest_id}/seats` | 读座位图 | 按场次 |  |
| `GET /contests/{contest_id}/cleanup` | 读清理进度 | 按场次 |  |
| `GET /contests/{contest_id}/scores/publication` | 读公布状态 | 按场次 |  |
| `GET /contests/{contest_id}/judge/verify` | 读验题结果 | 按场次 |  |

## `manage_contests`：新建和修改场次

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /contests` | 新建场次 | 自动筛选 |  |
| `PATCH /contests/{contest_id}` | 修改场次 | 按场次 | 视情况 |
| `POST /contests/{contest_id}/clone` | 复制场次 | 按场次 |  |
| `POST /contests/{contest_id}/archive` | 归档场次 | 按场次 |  |
| `POST /contests/{contest_id}/unarchive` | 取消归档 | 按场次 |  |

## `manage_problems`：管理题目

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /contests/{contest_id}/problems` | 登记题目 | 按场次 | 视情况 |
| `PATCH /problems/{problem_id}` | 修改题目 | 按场次 | 视情况 |
| `DELETE /problems/{problem_id}` | 删除题目 | 按场次 | 要 |
| `POST /contests/{contest_id}/problems/clear` | 批量删除题目 | 按场次 | 要 |
| `POST /contests/{contest_id}/problems/copy` | 从其他场次选题 | 按场次 | 视情况 |
| `PUT /problems/{problem_id}/judge` | 修改评测设置 | 按场次 | 视情况 |
| `POST /problems/{problem_id}/testdata` | 上传数据包 | 按场次 | 视情况 |
| `DELETE /problems/{problem_id}/testdata` | 删除数据包 | 按场次 | 要 |
| `POST /problems/{problem_id}/std` | 上传标程 | 按场次 | 视情况 |
| `DELETE /problems/{problem_id}/std` | 删除标程 | 按场次 | 要 |
| `DELETE /problems/{problem_id}/files/{file_id}` | 删除题面或附件 | 按场次 | 要 |

## `export_problems`：导出题面和测试数据

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /contests/{contest_id}/judge-export/preview` | 预览导出 | 按场次 |  |
| `GET /contests/{contest_id}/judge-export` | 导出题目 | 按场次 |  |
| `GET /problems/{problem_id}/judge-export` | 导出单题 | 按场次 |  |
| `GET /problems/{problem_id}/testdata/file` | 下载数据包 | 按场次 |  |
| `GET /problems/{problem_id}/files/{file_id}` | 下载题面或附件 | 按场次 |  |

## `read_rosters`：查看名单库

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /rosters` | 列出名单 | 全部场次 |  |
| `GET /rosters/{roster_id}` | 读名单 | 全部场次 |  |

## `manage_players`：管理名单和选手

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /contests/{contest_id}/players` | 导入选手 | 按场次 |  |
| `PATCH /players/{player_id}` | 修改选手 | 按场次 | 视情况 |
| `DELETE /players/{player_id}` | 删除选手 | 按场次 | 要 |
| `POST /contests/{contest_id}/players/clear` | 清空选手 | 按场次 | 要 |
| `PUT /players/{player_id}/extension` | 给选手延时 | 按场次 | 视情况 |
| `POST /rosters` | 新建名单 | 全部场次 |  |
| `PATCH /rosters/{roster_id}` | 修改名单 | 全部场次 |  |
| `DELETE /rosters/{roster_id}` | 删除名单 | 全部场次 | 要 |
| `POST /rosters/{roster_id}/entries` | 导入名单条目 | 全部场次 |  |
| `PATCH /roster-entries/{entry_id}` | 修改名单条目 | 全部场次 |  |
| `DELETE /roster-entries/{entry_id}` | 删除名单条目 | 全部场次 | 要 |
| `POST /rosters/{roster_id}/entries/clear` | 清空名单条目 | 全部场次 | 要 |
| `POST /contests/{contest_id}/players/apply-roster` | 应用名单 | 按场次 | 视情况 |

## `manage_files`：下发文件

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /contests/{contest_id}/assets` | 上传下发文件 | 按场次 | 视情况 |
| `POST /contests/{contest_id}/assets/text` | 新建文本文件 | 按场次 |  |
| `GET /contests/{contest_id}/assets/{asset_id}/text` | 读文本文件 | 按场次 |  |
| `PUT /contests/{contest_id}/assets/{asset_id}/text` | 修改文本文件 | 按场次 | 视情况 |
| `GET /contests/{contest_id}/assets/{asset_id}/zip-password` | 查压缩包有没有密码 | 按场次 |  |
| `POST /contests/{contest_id}/assets/{asset_id}/zip-password` | 给文件打密码 | 按场次 | 视情况 |
| `PATCH /assets/{asset_id}` | 下发文件改名 | 按场次 |  |
| `DELETE /assets/{asset_id}` | 删除下发文件 | 按场次 | 要 |
| `POST /contests/{contest_id}/deploys` | 下发文件 | 按场次 | 要 |
| `POST /deploys/{task_id}/cancel` | 取消下发 | 按场次 |  |
| `POST /deploys/{task_id}/retry` | 重试下发 | 按场次 |  |
| `DELETE /deploys/{task_id}` | 删除下发记录 | 按场次 | 要 |
| `POST /contests/{contest_id}/deploy-schedules` | 定时下发 | 按场次 | 要 |
| `DELETE /deploy-schedules/{schedule_id}` | 撤销定时下发 | 按场次 | 要 |
| `POST /players/{player_id}/restore-code` | 恢复代码 | 按场次 | 要 |

## `run_judge`：运行评测和查重

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /contests/{contest_id}/judge/builtin` | 排评测 | 按场次 |  |
| `POST /contests/{contest_id}/judge/builtin/cancel` | 取消评测 | 按场次 |  |
| `PUT /contests/{contest_id}/judge/auto` | 设置自动评测 | 按场次 |  |
| `POST /contests/{contest_id}/judge/rescan` | 重扫成绩 | 按场次 |  |
| `POST /contests/{contest_id}/judge/verify` | 标程验题 | 按场次 |  |
| `POST /contests/{contest_id}/similarity` | 开始查重 | 按场次 |  |

## `edit_scores`：修改成绩和补交代码

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `PUT /contests/{contest_id}/judge/score` | 录入成绩 | 按场次 | 要 |
| `DELETE /contests/{contest_id}/judge/score` | 清除一条成绩 | 按场次 | 要 |
| `POST /contests/{contest_id}/judge/runs/clear` | 清空成绩 | 按场次 | 要 |
| `POST /contests/{contest_id}/judge/tasks/{task_id}/adopt` | 采用历史版本成绩 | 按场次 | 要 |
| `POST /contests/{contest_id}/scores/import/preview` | 预览导入成绩 | 按场次 |  |
| `POST /contests/{contest_id}/scores/import` | 导入成绩 | 按场次 | 要 |
| `POST /contests/{contest_id}/manual-submit/preview` | 预览补交代码 | 按场次 |  |
| `POST /contests/{contest_id}/manual-submit` | 补交代码 | 按场次 | 要 |

## `publish_scores`：公布和撤回成绩

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `PUT /contests/{contest_id}/scores/publication` | 公布成绩 | 按场次 | 要 |
| `DELETE /contests/{contest_id}/scores/publication` | 撤回成绩 | 按场次 | 要 |

## `read_machines`：查看考试机

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /machines/announce` | 读通告状态 | 全部场次 |  |
| `GET /machines/pending` | 列出待配对机器 | 全部场次 |  |
| `GET /machines/clone-alerts` | 读克隆告警 | 全部场次 |  |
| `GET /machines/bound` | 列出已配对机器 | 全部场次 |  |
| `GET /contests/{contest_id}/agents` | 列出本场机器 | 全部场次 |  |
| `GET /agents/{agent_id}/binding-suggestions` | 读配对建议 | 全部场次 |  |
| `GET /agents/{agent_id}/diagnostics` | 读诊断包 | 全部场次 |  |
| `GET /machine-actions/machines` | 读远程操作状态 | 全部场次 |  |
| `GET /machine-actions/apps` | 列出可启动的程序 | 全部场次 |  |

## `manage_machines`：管理考试机

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /machines/announce` | 召集机器 | 全部场次 |  |
| `POST /machines/bind-by-code` | 按配对码配对 | 全部场次 |  |
| `POST /machines/{agent_id}/bind` | 按机器配对 | 全部场次 |  |
| `POST /agents/{agent_id}/rebind` | 改派机器 | 全部场次 | 要 |
| `DELETE /agents/{agent_id}/bind` | 解除配对 | 全部场次 | 要 |
| `POST /agents/{agent_id}/contest` | 指定机器的场次 | 全部场次 | 要 |
| `DELETE /agents/{agent_id}` | 作废机器 | 全部场次 | 要 |
| `DELETE /machines/pending/{agent_id}` | 移除待配对机器 | 全部场次 | 要 |
| `POST /machines/pending/clear` | 清空待配对机器 | 全部场次 | 要 |
| `POST /rosters/{roster_id}/match-machines/preview` | 预览按姓名匹配 | 全部场次 |  |
| `POST /rosters/{roster_id}/match-machines/apply` | 应用按姓名匹配 | 全部场次 | 要 |
| `POST /machine-actions` | 远程操作 | 全部场次 | 要 |
| `POST /agents/{agent_id}/diagnostics/request` | 要诊断包 | 全部场次 |  |
| `POST /agents/{agent_id}/uninstall` | 卸载考试机程序 | 全部场次 | 要 |

## `manage_judges`：管理评测机

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `PUT /judge-service` | 开关评测服务 | 全部场次 |  |
| `PATCH /judge-workers/{worker_id}` | 修改评测机 | 全部场次 |  |
| `POST /judge-workers/{worker_id}/stop` | 停止评测机 | 全部场次 |  |
| `POST /judge-workers/{worker_id}/restart` | 重启评测机 | 全部场次 |  |
| `POST /judge-workers/{worker_id}/environment` | 管理评测环境 | 全部场次 | 要 |
| `POST /judge-workers/{worker_id}/uninstall` | 卸载评测机 | 全部场次 | 要 |
| `DELETE /judge-workers/{worker_id}` | 吊销评测机 | 全部场次 | 要 |
| `POST /judge-local/start` | 启动本机评测机 | 全部场次 |  |
| `POST /judge-local/stop` | 停止本机评测机 | 全部场次 |  |

## `delete_data`：删除场次和代码

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `DELETE /contests/{contest_id}` | 删除场次 | 按场次 | 要 |
| `DELETE /files/{file_id}` | 删除代码记录 | 按场次 | 要 |
| `POST /contests/{contest_id}/files/clear` | 清理代码记录 | 按场次 | 要 |
| `POST /contests/{contest_id}/cleanup` | 清理考试机 | 按场次 | 要 |
| `POST /contests/{contest_id}/cleanup/cancel` | 取消清理 | 按场次 | 要 |
| `POST /cleanups/{cleanup_id}/allow` | 同意丢弃文件 | 按场次 | 要 |

## `read_logs`：查看日志

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /contests/{contest_id}/events` | 读场次日志 | 按场次 |  |
| `GET /events` | 读全部日志 | 全部场次 |  |

## `read_system`：查看系统状态和设置

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `GET /judge-service` | 读评测服务状态 | 全部场次 |  |
| `GET /judge-workers` | 列出评测机 | 全部场次 |  |
| `GET /judge-local` | 读本机评测机状态 | 全部场次 |  |
| `GET /backups` | 列出备份 | 全部场次 |  |
| `GET /settings/runtime` | 读运行参数 | 全部场次 |  |
| `GET /settings/machine` | 读云控配置 | 全部场次 |  |
| `GET /settings/player-page` | 读考生页设置 | 全部场次 |  |
| `GET /settings/notify` | 读通知设置 | 全部场次 |  |
| `GET /releases` | 列出考试机程序版本 | 全部场次 |  |
| `GET /releases/source` | 读考试机程序源码状态 | 全部场次 |  |
| `GET /update` | 读更新状态 | 全部场次 |  |
| `GET /update/changelog` | 读更新日志 | 全部场次 |  |
| `POST /update/check` | 检查更新 | 全部场次 |  |
| `GET /support-info` | 读诊断信息 | 全部场次 |  |

## `manage_system`：修改运行设置和备份

| 接口 | 做什么 | 场次 | 确认 |
|---|---|---|---|
| `POST /backups` | 立即备份 | 全部场次 |  |
| `PUT /settings/backup` | 修改备份设置 | 全部场次 | 要 |
| `PUT /settings/runtime` | 修改运行参数 | 全部场次 |  |
| `PUT /settings/machine` | 修改云控配置 | 全部场次 | 要 |
| `PUT /settings/player-page` | 修改考生页设置 | 全部场次 | 要 |
| `POST /settings/notify/test` | 发测试通知 | 全部场次 |  |

## 不开放的接口

有全部权限的令牌也是 403 `forbidden`。

| 接口 | 原因 |
|---|---|
| `POST /login` | 登录和账号：一枚令牌不能换成更大的权限 |
| `GET /login/key` | 登录和账号：一枚令牌不能换成更大的权限 |
| `POST /login/sealed` | 登录和账号：一枚令牌不能换成更大的权限 |
| `POST /logout` | 登录和账号：一枚令牌不能换成更大的权限 |
| `GET /me` | 登录和账号：一枚令牌不能换成更大的权限 |
| `GET /health` | 探活用不要令牌的 /healthz |
| `GET /devices` | 登录和账号：一枚令牌不能换成更大的权限 |
| `DELETE /devices/{device_id}` | 登录和账号：一枚令牌不能换成更大的权限 |
| `POST /password` | 登录和账号：一枚令牌不能换成更大的权限 |
| `GET /access-tokens` | 令牌不能管理令牌 |
| `POST /access-tokens` | 令牌不能管理令牌 |
| `POST /access-tokens/{token_id}/revoke` | 令牌不能管理令牌 |
| `GET /settings/workbench` | 改的是让出题人复制运行的命令 |
| `PUT /settings/workbench` | 改的是让出题人复制运行的命令 |
| `POST /judge-workers` | 会签发或管理另一种长期凭据 |
| `GET /bootstrap-keys` | 会签发或管理另一种长期凭据 |
| `POST /bootstrap-keys` | 会签发或管理另一种长期凭据 |
| `POST /bootstrap-keys/{key_id}/revoke` | 会签发或管理另一种长期凭据 |
| `DELETE /bootstrap-keys/{key_id}` | 会签发或管理另一种长期凭据 |
| `POST /releases/build` | 等于在服务端或全部考试机上安装程序 |
| `POST /releases` | 等于在服务端或全部考试机上安装程序 |
| `POST /releases/{release_id}/rollout` | 等于在服务端或全部考试机上安装程序 |
| `POST /releases/{release_id}/yank` | 等于在服务端或全部考试机上安装程序 |
| `PATCH /releases/{release_id}` | 等于在服务端或全部考试机上安装程序 |
| `DELETE /releases/{release_id}` | 等于在服务端或全部考试机上安装程序 |
| `PUT /settings/update` | 等于在服务端或全部考试机上安装程序 |
| `POST /update/install` | 等于在服务端或全部考试机上安装程序 |
| `PUT /settings/notify` | 含机器人密钥，也能把通知改发到别处 |
| `POST /events/clear` | 会抹掉令牌的调用记录 |
