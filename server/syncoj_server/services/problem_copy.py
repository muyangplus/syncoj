"""把题目连同全部设置抄进另一场：复制场次（§4.12）与从其他场次选题（§4.16）共用。"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

from sqlalchemy import select

from ..models import Problem, ProblemFile

#: **黑名单**：题目的列全是题目设置，新加的列理应一起复制。
_SKIP = frozenset(("id", "contest_id", "created_at"))


def copy_problems(session, contest_id: int, items: Sequence[Tuple[Problem, Dict[str, Any]]]) -> List[Problem]:
    """``items`` 是 ``(原题, 要改的列)``，返回新题（顺序相同）。

    数据包、标程、题面与附件按内容寻址，只抄引用：回收时按引用判断，删掉哪一场都不影响另一场。
    """
    fields = [column.name for column in Problem.__table__.columns if column.name not in _SKIP]
    copies = []
    for source, changes in items:
        values = {name: getattr(source, name) for name in fields}
        values.update(changes)
        copies.append(Problem(contest_id=contest_id, **values))
    session.add_all(copies)
    session.flush()

    new_ids = {source.id: row.id for (source, _), row in zip(items, copies)}
    session.add_all([
        ProblemFile(
            problem_id=new_ids[item.problem_id], kind=item.kind, path=item.path,
            sha256=item.sha256, size=item.size,
        )
        for item in session.execute(
            select(ProblemFile).where(ProblemFile.problem_id.in_(list(new_ids)))
        ).scalars()
    ])
    session.flush()
    return copies
