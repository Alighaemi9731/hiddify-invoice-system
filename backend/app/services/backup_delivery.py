"""Send the system backup ZIP to the owner's Telegram PV (scheduled + on demand)."""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram.types import FSInputFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.telegram import build_bot
from app.services import backup, backup_parts, settings_service

log = logging.getLogger("backup.delivery")


async def send_backup_to_owner(session: AsyncSession) -> dict:
    passphrase = await settings_service.get(session, "backup_passphrase", "") or ""
    built, name = await backup.create_backup_file(session)
    try:
        try:
            result = await _deliver(session, built, name, encrypted=bool(passphrase.strip()))
        finally:
            _keep_on_disk(built, name)
            await backup.mark_backup_event(session, "last_backup_built_at")
        return result
    finally:
        backup.discard_temp_archive(built)


def _keep_on_disk(built, name: str) -> str:  # noqa: ANN001
    """Move an already-built archive into the backups folder and return its path.

    Same bounded retention as `backup.save_backup_to_disk`: the newest copy replaces the
    oldest, so this folder can never grow without limit."""
    backup.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = backup.BACKUP_DIR / name
    os.replace(built, path)
    for old in sorted(backup.BACKUP_DIR.glob("invoice-backup-*.zip"))[
        : -backup._KEEP_LOCAL_BACKUPS
    ]:
        old.unlink(missing_ok=True)
    return str(path)


async def _deliver(session: AsyncSession, built, name: str, *, encrypted: bool) -> dict:
    chat_id = await settings_service.get(session, "owner_chat_id", "") or ""
    if not encrypted:
        return {"status": "passphrase_required", "filename": name}
    if not chat_id:
        return {"status": "no_owner_chat", "filename": name}
    bot = await build_bot(session)
    if bot is None:
        return {"status": "no_bot", "filename": name}

    size = built.stat().st_size
    try:
        parts = await asyncio.to_thread(backup_parts.split, built, backup.TELEGRAM_DOC_LIMIT_BYTES, name) if (
            size > backup.TELEGRAM_DOC_LIMIT_BYTES
        ) else [built]
        for index, part in enumerate(parts, 1):
            caption = "پشتیبان رمزگذاری‌شدهٔ سامانه"
            if len(parts) > 1:
                caption += f" · {index}/{len(parts)} — همهٔ فایل‌ها را برای بازیابی نگه دارید."
            await bot.send_document(int(chat_id), FSInputFile(part, filename=part.name), caption=caption)
    finally:
        await bot.session.close()
    await backup.mark_backup_done(session)
    return {"status": "sent", "filename": name, "size": size, "files": len(parts)}
