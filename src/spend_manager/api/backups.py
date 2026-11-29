"""``POST /api/backups`` — back up now (2026-11-03-transactions-inline-edit unit 1 FD §2.7).

A failed backup is reported in the body (200, ``status: "failed"``), not as an
HTTP error: the database itself is fine.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter

from spend_manager.api.deps import SettingsDep
from spend_manager.api.models import BackupNowResult
from spend_manager.db.backup import create_backup
from spend_manager.exceptions import BackupError

router = APIRouter(prefix="/api", tags=["write"])
logger = logging.getLogger(__name__)


@router.post("/backups", response_model=BackupNowResult)
def backup_now(settings: SettingsDep) -> BackupNowResult:
    """Create a backup of the database now (skipped if nothing changed since the last one)."""
    if settings.backup_dir is None:
        return BackupNowResult(status="disabled")
    try:
        result = create_backup(
            settings.db_path,
            settings.backup_dir,
            settings.environment.value,
            keep=settings.spend_manager_backup_keep,
        )
    except (BackupError, OSError) as exc:
        logger.error("Backup now failed: %s", exc, exc_info=exc)
        return BackupNowResult(status="failed", detail=str(exc))
    logger.info("Backup now: %s %s", result.status, result.file)
    return BackupNowResult(status=result.status, file=result.file)
