"""把访问令牌能调的接口导出成 docs/reference/token-endpoints.md。

归类写在 ``syncoj_server/services/access_tokens.py``，文档由它生成，``tests/test_token_permissions.py`` 对账。

用法::

    python server/tools/dump_token_endpoints.py
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Dict, List, Tuple

SERVER_ROOT = Path(__file__).resolve().parents[1]
TARGET = SERVER_ROOT.parent / "docs" / "reference" / "token-endpoints.md"

HEAD = """# 访问令牌能调的接口

给对接程序的人查：每项权限能调哪些管理端接口、哪些要先预演再确认。令牌怎么签发、确认怎么做 → 见 [`integration-api.md`](integration-api.md)。

本页由 `python server/tools/dump_token_endpoints.py` 生成，不手改。

- 路径都省了前缀 `/api/v1/admin`。请求与响应的字段看服务端的 `/docs`（管理端口）。
- “场次”一列：**按场次** = 限定场次的令牌只能用于自己的场次；**全部场次** = 只有「全部场次」的令牌能用；**自动筛选** = 只返回或只影响令牌自己的范围。
- “确认”一列：**要** = 每次都先回 409 `confirmation_required`；**视情况** = 会影响正在进行的比赛、撤回已公布的成绩、重新打开场次、删掉选手，或重新下发已经发出的文件时才要，按 409 处理即可。
"""
SCOPES = {"none": "自动筛选", "all": "全部场次"}
CONFIRMS = {"always": "要", "live": "视情况", "": ""}


def routes() -> Dict[str, Tuple[str, str]]:
    """处理函数名 → (方法, 去掉前缀的路径)。"""
    found = {}
    for path in sorted((SERVER_ROOT / "syncoj_server" / "api").glob("admin*.py")):
        for route in importlib.import_module("syncoj_server.api." + path.stem).router.routes:
            (method,) = route.methods
            found[route.endpoint.__name__] = (method, route.path[len("/api/v1/admin"):])
    return found


def render() -> str:
    from syncoj_server.services.access_tokens import ACTIONS, CLOSED, PERMISSIONS

    where = routes()
    parts: List[str] = [HEAD]

    def table(permission) -> None:
        parts.append("| 接口 | 做什么 | 场次 | 确认 |\n|---|---|---|---|\n" + "".join(
            "| `%s %s` | %s | %s | %s |\n" % (
                where[name] + (action.label, SCOPES.get(action.scope, "按场次"), CONFIRMS[action.confirm]))
            for name, action in ACTIONS.items() if action.permission == permission
        ))

    parts.append("## 任意令牌\n")
    table(None)
    for permission, label in PERMISSIONS.items():
        parts.append("## `%s`：%s\n" % (permission, label))
        table(permission)
    parts.append("## 不开放的接口\n\n有全部权限的令牌也是 403 `forbidden`。\n")
    parts.append("| 接口 | 原因 |\n|---|---|\n" + "".join(
        "| `%s %s` | %s |\n" % (where[name] + (reason,)) for name, reason in CLOSED.items()
    ))
    return "\n".join(parts)


if __name__ == "__main__":
    sys.path.insert(0, str(SERVER_ROOT))
    TARGET.write_bytes(render().encode("utf-8"))
    print("已写入 %s" % TARGET)
