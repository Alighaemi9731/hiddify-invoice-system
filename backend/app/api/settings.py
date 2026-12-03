"""Runtime settings: read (masked) + update. Owner-only."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import get_current_subject
from app.schemas import setting as wire
from app.schemas.setting import SettingOut, SettingsBulkUpdate, SettingUpdate
from app.services import settings_service

router = APIRouter(
    prefix="/api/settings", tags=["settings"], dependencies=[Depends(get_current_subject)]
)


def _schedule_keys() -> set[str]:
    """Keys whose change must re-program the running scheduler's triggers immediately.

    Read from what the scheduler ACTUALLY reads (`jobs.load_config`) instead of a hand-kept copy:
    the copy drifted once and left two live cadences (storefront delivery, auto-renew) silently
    needing a restart. Imported lazily for the same reason the reschedule below is — `jobs` pulls
    in every service module, which the settings API has no business loading at import time."""
    from app.scheduler import jobs

    return set(jobs.SCHEDULE_SETTING_KEYS)


async def _reschedule_if_needed(session: AsyncSession, changed_keys: set[str]) -> None:
    """Live-apply scheduler timing changes so the owner doesn't need a restart."""
    try:
        if not (changed_keys & _schedule_keys()):
            return
        from app.scheduler import scheduler

        await scheduler.apply_settings(session)
    except Exception:  # noqa: BLE001 - a reschedule hiccup must never fail the save
        import logging

        logging.getLogger("api.settings").warning("live reschedule failed", exc_info=True)


async def _resync_owner_if_needed(session: AsyncSession, changed_keys: set[str]) -> None:
    """When the owner changes `owner_telegram`, re-bind the bot's pinned owner so the change takes
    effect WITHOUT a restart (fixes the bot still recognizing the old owner):
      * numeric id → re-pin `owner_chat_id` to it (authoritative immediately);
      * @username/empty → clear `owner_chat_id` so the new account's next /start re-pins.
    Best-effort moves the owner command menu to the new chat and clears it from the old."""
    if "owner_telegram" not in changed_keys:
        return
    import logging

    log = logging.getLogger("api.settings")
    val = str(await settings_service.get(session, "owner_telegram", "") or "").strip()
    old_chat = str(await settings_service.get(session, "owner_chat_id", "") or "").strip()
    new_chat = val if val.isdigit() else ""
    if new_chat:
        if new_chat != old_chat:
            await settings_service.set_value(session, "owner_chat_id", new_chat)
    elif old_chat:
        await settings_service.set_value(session, "owner_chat_id", "")  # unpin → re-pin on next /start
    # Best-effort Telegram menu move (the menu also self-syncs on the new owner's /start).
    try:
        from aiogram.types import BotCommandScopeChat

        from app.bot import commands as bot_commands
        from app.bot.telegram import build_bot

        bot = await build_bot(session)
        if bot is not None:
            try:
                if old_chat.lstrip("-").isdigit() and old_chat != new_chat:
                    await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=int(old_chat)))
                if new_chat.lstrip("-").isdigit():
                    await bot_commands.apply_owner_menu(bot, int(new_chat))
            finally:
                await bot.session.close()
    except Exception:  # noqa: BLE001 — a menu hiccup must never fail the save
        log.warning("owner menu resync failed", exc_info=True)


@router.get("", response_model=list[SettingOut])
async def list_settings(session: AsyncSession = Depends(get_session)) -> list[SettingOut]:
    return [SettingOut(**row) for row in await settings_service.all_for_api(session)]


@router.get("/schedule", response_model=wire.ScheduleState)
async def schedule_status(session: AsyncSession = Depends(get_session)) -> dict:
    """Read worker-reported state; importing a scheduler here cannot inspect another process."""
    from app.models import MonthlyBillingRun, Setting
    from app.scheduler.jobs import load_config
    from app.services import periods

    cfg = asdict(await load_config(session))
    row = await session.get(Setting, "scheduler_runtime_state", populate_existing=True)
    state = row.value if row is not None and isinstance(row.value, dict) else {}
    checked = state.get("checked_at")
    fresh = False
    if isinstance(checked, str):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(checked)).total_seconds()
            fresh = 0 <= age <= 60
        except (ValueError, TypeError):
            pass
    run = await session.get(MonthlyBillingRun, periods.previous_month().start)
    return {
        "status": "unavailable" if not fresh else "applied" if state.get("config") == cfg else "pending",
        "desired": cfg, "active": state.get("config"),
        "checked_at": checked, "applied_at": state.get("applied_at"),
        "timezone": state.get("timezone", "Asia/Tehran"),
        "next_invoice_at": state.get("jobs", {}).get("monthly_invoicing") if fresh else None,
        "next_recovery_check_at": state.get("jobs", {}).get("monthly_recovery") if fresh else None,
        "monthly_run": None if run is None else {
            "period": run.period_start.strftime("%Y-%m"), "status": run.status,
            "attempts": run.attempts, "started_at": run.started_at,
            "finished_at": run.finished_at, "next_attempt_at": run.next_attempt_at,
        },
    }


@router.put("", response_model=wire.SettingUpdateResult)
async def update_one(body: SettingUpdate, session: AsyncSession = Depends(get_session)) -> dict:
    # Skip masked secret values that weren't changed (frontend sends the mask back).
    try:
        if settings_service.is_unchanged_secret_mask(body.key, body.value):
            return {"status": "unchanged", "key": body.key}
        value = settings_service.validate_api_value(body.key, body.value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await settings_service.set_value(session, body.key, value)
    await _reschedule_if_needed(session, {body.key})
    await _resync_owner_if_needed(session, {body.key})
    return {"status": "ok", "key": body.key}


@router.patch("", response_model=wire.SettingsBulkResult)
async def update_bulk(
    body: SettingsBulkUpdate, session: AsyncSession = Depends(get_session)
) -> dict:
    validated: list[tuple[str, object]] = []
    for item in body.items:
        try:
            if settings_service.is_unchanged_secret_mask(item.key, item.value):
                continue
            value = settings_service.validate_api_value(item.key, item.value)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        validated.append((item.key, value))

    updated = 0
    changed: set[str] = set()
    for key, value in validated:
        await settings_service.set_value(session, key, value, commit=False)
        changed.add(key)
        updated += 1
    await session.commit()
    await _reschedule_if_needed(session, changed)
    await _resync_owner_if_needed(session, changed)
    return {"status": "ok", "updated": updated}
