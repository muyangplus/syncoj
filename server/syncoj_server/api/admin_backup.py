"""整站备份（§7.7）：状态、设置、立即备份。

恢复与下载刻意没有接口：恢复要停服务端，只在命令行做；备份里有密钥，不经浏览器拿出去。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends

from ..context import AppContext
from ..errors import ApiError
from ..models import EventLog, iso_utc
from ..schemas import BackupItemOut, BackupSettings, BackupsOut
from ..services import backup
from .admin import AdminIdentity, require_admin
from .deps import get_ctx

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _status(ctx: AppContext) -> BackupsOut:
    runner = ctx.backup
    with ctx.db.session() as session:
        settings = backup.load_settings(session)
    return BackupsOut(
        settings=BackupSettings(**settings),
        directory=str(ctx.settings.backup_root),
        same_disk=backup.same_disk(ctx.settings),
        running=runner.running,
        error=runner.error,
        next_run_at=iso_utc(runner.next_run(ctx.settings, settings["hour"])) if settings["enabled"] else None,
        waiting=runner.waiting,
        items=[
            BackupItemOut(
                name=item["name"],
                created_at=item["created_at"],
                trigger=item["trigger"],
                version=item["version"],
                total_bytes=item["bytes"] + item["db_bytes"],
                added_bytes=item["added_bytes"],
                files=item["files"],
                has_keys=bool(item["keys"]),
                problems=item["problems"],
            )
            for item in backup.list_backups(ctx.settings.backup_root)
        ],
    )


@router.get("/backups", response_model=BackupsOut)
def list_backups(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BackupsOut:
    """备份列表、进行状态与设置。"""
    return _status(ctx)


@router.post("/backups", response_model=BackupsOut)
def create_backup(
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BackupsOut:
    """立即备份一次。在后台跑，进度看 ``GET /backups`` 的 ``running``。"""
    if not ctx.backup.start(ctx, admin.username):
        raise ApiError(409, "conflict", "正在备份")
    return _status(ctx)


@router.put("/settings/backup", response_model=BackupsOut)
def save_backup_settings(
    payload: BackupSettings,
    ctx: AppContext = Depends(get_ctx),
    admin: AdminIdentity = Depends(require_admin),
) -> BackupsOut:
    """改备份设置（整份替换），立即生效。"""
    with ctx.db.session() as session:
        before = backup.load_settings(session)
        after = backup.save_settings(session, payload.model_dump())
        changed = [key for key in backup.DEFAULTS if before[key] != after[key]]
        if changed:
            admin.confirm("修改备份设置", changes=["%s：%s → %s" % (key, before[key], after[key]) for key in changed])
            session.add(EventLog(
                level="warning",
                category="backup_settings",
                message="修改备份设置（%s）：%s" % (
                    admin.username,
                    "；".join("%s：%s → %s" % (key, before[key], after[key]) for key in changed),
                ),
                meta_json=json.dumps({"by": admin.username, "changed": changed}, ensure_ascii=False),
            ))
    return _status(ctx)
