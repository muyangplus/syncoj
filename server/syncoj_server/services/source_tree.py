"""``source/`` 跟着扫描对账走：消失的文件移出，重新出现的放回（§4.18）。

``source/`` 是给外部评测器读的。台账把一个文件标成"已消失"之后，自带评测与成绩页都
当他没交；文件还留在 ``source/`` 里的话，外部评测器会照评旧文件，改名之后新旧两份都在。

移出的放进 ``source_removed/``，目录结构与 ``source/`` 相同，同名的只留最后一次移出的。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import List, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..context import AppContext
from ..models import SourceFile
from ..paths import PathValidationError, safe_join
from ..storage import materialize

log = logging.getLogger("syncoj.source_tree")


def sync(
    ctx: AppContext,
    session: Session,
    player_id: int,
    contest_slug: str,
    player_no: str,
    *,
    deleted: Sequence[str],
    restored: Sequence[str],
) -> List[str]:
    """按一轮对账的结果挪文件，返回放不回去、得让机器重传的路径。

    在提交之前调用：提交失败时下一轮对账会得到同样的结果，再做一遍无害。单个文件挪不动
    （Windows 上正被评测器打开、磁盘满）只记日志，不拖垮这一轮心跳。
    """
    settings = ctx.settings
    live = Path(settings.source_root) / contest_slug / player_no
    removed = Path(settings.source_removed_root) / contest_slug / player_no

    for path in deleted:
        try:
            src = safe_join(live, path, max_length=settings.max_relpath_length)
            if not src.is_file():
                continue  # 还没收上来过
            dest = safe_join(removed, path, max_length=settings.max_relpath_length)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(src), str(dest))
        except (OSError, PathValidationError):
            log.warning("已消失的文件没能移出 source/: %s/%s/%s", contest_slug, player_no, path, exc_info=True)

    if not restored:
        return []
    again: List[str] = []
    rows = session.execute(
        select(SourceFile).where(SourceFile.player_id == player_id, SourceFile.rel_path.in_(list(restored)))
    ).scalars()
    for row in rows:
        if not row.content_stored:
            continue  # 本来就在等上传
        try:
            # 从存档放回，不从 source_removed/ 挪：那里可能是同标识的旧场次留下的
            if not ctx.blobs.intact(row.sha256):
                raise OSError("存档已损坏")
            dest = safe_join(live, row.rel_path, max_length=settings.max_relpath_length)
            materialize(ctx.blobs.path_for(row.sha256), dest)
        except (OSError, PathValidationError):
            log.warning("重新出现的文件没能放回 source/，改为要求重传: %s/%s/%s",
                        contest_slug, player_no, row.rel_path, exc_info=True)
            row.content_stored = False
            again.append(row.rel_path)
            continue
        try:
            safe_join(removed, row.rel_path, max_length=settings.max_relpath_length).unlink()
        except (OSError, PathValidationError):
            pass  # 没移出过，或者删不掉：多留一份不影响评测
    return again
