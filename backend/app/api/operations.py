"""On-demand operations the owner can trigger from the panel (mirrors scheduler jobs)."""
from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import logging
import math
import os
import re
import signal
import tempfile
import zipfile
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Form,
    HTTPException,
    Response,
    UploadFile,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal, get_session
from app.core.security import get_current_subject
from app.models import (
    BotUser,
    DeliveryLog,
    EndUserSnapshot,
    EnforcementAction,
    Invoice,
    InvoiceLine,
    Panel,
    Payment,
    Reseller,
    ResellerTrafficDaily,
    SyncRun,
    UsageMeter,
    UsageMeterEvent,
)
from app.models.enums import PanelStatus
from app.schemas import operations as wire
from app.schemas.broadcast import BroadcastFilters
from app.services import (
    backup as backup_service,
)
from app.services import (
    backup_delivery,
    channel_guard,
    delivery,
    dunning,
    enforcement,
    invoicing,
    traffic_audit,
)
from app.services import (
    broadcast as broadcast_service,
)
from app.services import (
    sync as sync_service,
)
from app.services.periods import parse_period, previous_month

log = logging.getLogger("operations")

router = APIRouter(
    prefix="/api/ops", tags=["operations"], dependencies=[Depends(get_current_subject)]
)


def _schedule_self_restart(delay: float = 1.0) -> None:
    """Gracefully exit the process after `delay`s. Docker's `restart: unless-stopped`
    brings the backend straight back up — so the owner never needs the server terminal."""
    def _stop() -> None:
        log.info("self-restart: sending SIGTERM to pid %s", os.getpid())
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        asyncio.get_event_loop().call_later(delay, _stop)
    except Exception:  # noqa: BLE001
        log.warning("self-restart scheduling failed", exc_info=True)


class WipeBody(BaseModel):
    confirm: str  # must equal "DELETE" to proceed


class DomainBody(BaseModel):
    domain: str
    acme_email: str | None = None


class BroadcastBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(default="", max_length=4096)
    filters: BroadcastFilters = Field(default_factory=BroadcastFilters)
    preview_token: str | None = Field(default=None, max_length=64)
    audience: str = "all"          # one of broadcast_service.AUDIENCES (validated in the endpoints)
    panel_id: int | None = None    # optional single-panel restriction (combinable)
    # few_active: max active users • invoice_below/above: Toman • new_resellers: days (default 30).
    # REQUIRED (positive) for few_active/invoice_below/invoice_above — else the request is 400.
    threshold: float | None = Field(default=None, allow_inf_nan=False)


# Audiences that are meaningless without a positive threshold. invoice_above with a
# missing threshold would otherwise match EVERY billable reseller (>= 0).
_THRESHOLD_REQUIRED = ("few_active", "invoice_below", "invoice_above")


def _validate_audience(audience: str, threshold: float | None = None) -> None:
    """An unknown audience must NEVER silently fall back to «all» (a typo would message
    everyone), and a threshold audience without a positive threshold is rejected."""
    if threshold is not None and (not math.isfinite(threshold) or threshold < 0 or threshold > 1e15):
        raise HTTPException(400, "آستانه نامعتبر است.")
    if audience == "new_resellers" and threshold is not None and threshold > 36500:
        raise HTTPException(400, "بازه ثبت‌نام بیش از حد بزرگ است.")
    if audience not in broadcast_service.AUDIENCES:
        raise HTTPException(400, "فیلترِ گیرندگان نامعتبر است.")
    if audience in _THRESHOLD_REQUIRED and (threshold is None or threshold <= 0):
        raise HTTPException(400, "این فیلتر به مقدارِ آستانهٔ معتبر نیاز دارد.")


class PanelMigrationBody(BaseModel):
    panel_id: int
    previous_host: str | None = None  # which old host to show as «قبلی» (defaults to the first alias)


@router.post("/dunning/run", response_model=wire.DunningResult, response_model_exclude_unset=True)
async def run_dunning(session: AsyncSession = Depends(get_session)) -> dict:
    return await dunning.run_dunning(session)


@router.post("/enforcement-queue/run", response_model=wire.EnforcementQueueResult, response_model_exclude_unset=True)
async def run_enforcement_queue(session: AsyncSession = Depends(get_session)) -> dict:
    """Process a bounded slice of the queued live enforcement work."""
    return await enforcement.process_enforcement_queue(session)


@router.get("/storefront/below-cost-report", response_model=wire.BelowCostReport, response_model_exclude_unset=True)
async def below_cost_report(session: AsyncSession = Depends(get_session)) -> dict:
    """Which storefront plans are priced below the owning reseller's own cost, and what the sweep
    would do about them. Pure read — safe to call any time."""
    from app.services import storefront_belowcost

    return await storefront_belowcost.report(session)


@router.post("/storefront/below-cost-sweep", response_model=wire.BelowCostSweep, response_model_exclude_unset=True)
async def below_cost_sweep(
    dry_run: bool = True, limit: int | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Disable below-cost storefront plans, close shops left with nothing to sell, and DM each
    owning reseller. Idempotent — safe to re-run.

    `dry_run` defaults to TRUE: an accidental POST reports instead of acting. Use `limit` to
    canary a few shops before the full run."""
    from app.services import storefront_belowcost

    return await storefront_belowcost.run_sweep(session, dry_run=dry_run, limit=limit)


@router.get("/storefront/trial-reset-report", response_model=wire.TrialResetReport, response_model_exclude_unset=True)
async def trial_reset_report() -> dict:
    """Which shops the next monthly free-trial re-arm would touch. Pure read.

    The re-arm itself is a scheduled job (`storefront_trial_reset`); this exists so the owner can
    see the fleet-wide cost of the giveaway BEFORE it happens — every re-armed customer who claims
    is quota the platform, not the reseller, pays for."""
    from app.services import storefront_trial_reset

    return await storefront_trial_reset.report()


@router.post("/storefront/trial-reset-sweep", response_model=wire.TrialResetSweep, response_model_exclude_unset=True)
async def trial_reset_sweep(dry_run: bool = True) -> dict:
    """Run the monthly free-trial re-arm now, instead of waiting for its scheduled day.

    The manual escape hatch for the scheduled job — for the OWNER, not for shop admins (whose
    button was removed). Idempotent by construction: a shop already stamped with the current
    period is skipped, so re-running never double-announces. `dry_run` defaults to TRUE, so an
    accidental POST reports instead of messaging thousands of customers."""
    from app.services import storefront_trial_reset

    return await storefront_trial_reset.sweep(dry_run=dry_run)


@router.post("/storefront/reset-trial-quota", response_model=wire.TrialQuotaResult, response_model_exclude_unset=True)
async def reset_trial_quota(session: AsyncSession = Depends(get_session)) -> dict:
    """One-time cleanup: reset over-renewed free-trial configs back to 1 GB on their panels
    (the renewal-abuse fix). Idempotent — safe to re-run. Returns {checked, reset, skipped, failed}."""
    from app.services import storefront_subscription

    return await storefront_subscription.reset_over_renewed_trials(session)


# ── Traffic audit («بررسی مصرف غیرعادی») ──────────────────────────────────────
#
# REPORT-ONLY, deliberately. `high-volume-users` has a `/warn` sibling and the below-cost sweep
# disables plans; this one has neither, by the owner's decision. Do not "complete the pattern".
#
# The status dict below is process-local. That is safe for the manual scan because the API runs a
# SINGLE uvicorn worker, but the daily job runs in the SCHEDULER container — so its outcome is
# never in this dict and must be read from `/traffic-audit/latest`, which reads the DB.
_traffic_status: dict = {"running": False}


async def _traffic_audit_bg(panel_id: int | None) -> None:
    """Background task: scan the fleet in its own sessions (the request's is already closed).

    Two sessions, with the 2–3 minute network phase deliberately BETWEEN them: holding a pooled
    connection idle for the whole fan-out would starve the API that launched the scan.
    """
    global _traffic_status
    try:
        async with SessionLocal() as session:
            jobs, skipped, thresholds = await traffic_audit.collect(session, panel_id=panel_id)
        total = sum(len(j.roots) for j in jobs)
        _traffic_status.update({
            "running": True, "scanned": 0, "total": total,
            "panels_total": len(jobs), "panel": None,
        })

        def progress(panel_key: str) -> None:
            _traffic_status["scanned"] = int(_traffic_status.get("scanned", 0)) + 1
            _traffic_status["panel"] = panel_key

        result = await traffic_audit.measure(
            jobs, thresholds, skipped=skipped, on_progress=progress
        )
        async with SessionLocal() as session:
            await traffic_audit.store(session, result)
        _traffic_status.update({"running": False, "result": result.as_dict(), "error": None})
    except Exception as exc:  # noqa: BLE001 — a failed scan must not wedge the flag forever
        log.exception("traffic audit failed")
        _traffic_status.update({"running": False, "error": str(exc)[:300]})


@router.post("/traffic-audit/run", response_model=wire.TrafficStart, response_model_exclude_unset=True)
async def traffic_audit_run(
    background: BackgroundTasks, panel_id: int | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Start a live traffic scan and return immediately.

    Takes 2–3 minutes (one ~1.8 s panel call per reseller, panels concurrent), so it is backgrounded
    and polled through `/traffic-audit/status`. A second start while one is running is refused
    rather than queued — two concurrent scans would just make each other slower.
    """
    if _traffic_status.get("running"):
        return {"status": "already_running", **_traffic_status}
    # Cheap pre-count so the UI can show honest progress from the very first poll.
    jobs, _skipped, _t = await traffic_audit.collect(session, panel_id=panel_id)
    total = sum(len(j.roots) for j in jobs)
    _traffic_status.update({
        "running": True, "scanned": 0, "total": total, "panels_total": len(jobs),
        "panel": None, "result": None, "error": None,
    })
    background.add_task(_traffic_audit_bg, panel_id)
    return {"status": "started", "total": total, "panels": len(jobs)}


@router.get("/traffic-audit/status", response_model=wire.TrafficProgress, response_model_exclude_unset=True)
async def traffic_audit_status() -> dict:
    """Live progress of the MANUAL scan running in this process (no DB)."""
    return _traffic_status


@router.get("/traffic-audit/latest", response_model=wire.TrafficScan, response_model_exclude_unset=True)
async def traffic_audit_latest(session: AsyncSession = Depends(get_session)) -> dict:
    """The last STORED scan — instant, no panel calls. This is what the page shows on open, and
    the only way to see the scheduled run's result (it happens in the scheduler container)."""
    return await traffic_audit.latest(session)


@router.post("/refresh-rate", response_model=wire.RatesRefreshed, response_model_exclude_unset=True)
async def refresh_rate(session: AsyncSession = Depends(get_session)) -> dict:
    """Fetch the live USDT→Toman rate now (Tetherland/Wallex) and cache it for billing/display.
    Also refreshes the TON→Toman rate, and the (derived) AVAX→Toman rate when AVAX is enabled."""
    from app.services import rates, settings_service

    usdt = await rates.refresh_auto_rate(session)
    ton = await rates.refresh_ton_rate(session)
    avax = None
    if await settings_service.get(session, "pay_avax_enabled", False):
        avax = await rates.refresh_avax_rate(session)
    if usdt is None and ton is None and avax is None:
        raise HTTPException(
            502, "دریافت نرخ آنلاین ناموفق بود؛ لطفاً بعداً دوباره تلاش کنید یا نرخ را به‌صورت دستی تنظیم کنید."
        )
    return {
        "rate": usdt, "ton": ton, "avax": avax,
        "effective": await rates.get_effective_rate(session),
        "ton_effective": await rates.get_ton_toman(session),
        "avax_effective": await rates.get_avax_toman(session),
    }


@router.get("/rates", response_model=wire.RatesSnapshot, response_model_exclude_unset=True)
async def get_rates(session: AsyncSession = Depends(get_session)) -> dict:
    """Live exchange rates for display (read-only, NO network I/O — reads the cached values).
    `effective` is exactly what invoice generation will apply."""
    from app.services import rates, settings_service

    cfg = await settings_service.get_many(
        session,
        ["rate_mode", "rate_source", "toman_per_usdt", "toman_per_usdt_auto",
         "toman_per_usdt_auto_at", "ton_rate_mode", "ton_toman_auto", "ton_toman_manual",
         "rate_max_age_hours", "pay_ton_enabled",
         "avax_rate_mode", "avax_toman_auto", "avax_toman_manual", "pay_avax_enabled"],
    )

    def _int(v) -> int:
        try:
            return int(v)
        except (TypeError, ValueError):
            return 0

    mode = str(cfg.get("rate_mode") or "manual").lower()
    usdt_auto = _int(cfg.get("toman_per_usdt_auto"))
    max_age = _int(cfg.get("rate_max_age_hours")) or 48
    fresh = rates._rate_is_fresh(cfg.get("toman_per_usdt_auto_at"), max_age)  # noqa: SLF001
    return {
        "mode": mode,
        "source": str(cfg.get("rate_source") or "wallex").lower(),
        "effective": await rates.get_effective_rate(session),
        "usdt_auto": usdt_auto,
        "usdt_auto_at": cfg.get("toman_per_usdt_auto_at") or "",
        "usdt_manual": _int(cfg.get("toman_per_usdt")),
        "ton_mode": str(cfg.get("ton_rate_mode") or "auto").lower(),
        "ton_effective": await rates.get_ton_toman(session),
        "ton_auto": _int(cfg.get("ton_toman_auto")),
        "ton_manual": _int(cfg.get("ton_toman_manual")),
        "ton_enabled": bool(cfg.get("pay_ton_enabled")),
        "avax_mode": str(cfg.get("avax_rate_mode") or "auto").lower(),
        "avax_effective": await rates.get_avax_toman(session),
        "avax_auto": _int(cfg.get("avax_toman_auto")),
        "avax_manual": _int(cfg.get("avax_toman_manual")),
        "avax_enabled": bool(cfg.get("pay_avax_enabled")),
        "stale": bool(mode == "auto" and usdt_auto > 0 and not fresh),
    }


@router.post("/run-monthly", response_model=wire.MonthlyResult, response_model_exclude_unset=True)
async def run_monthly(
    period: str | None = None,
    send: bool = True,
    sync_first: bool = True,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Full monthly cycle: (sync) → generate invoices → (send). Defaults to previous month."""
    p = parse_period(period) if period else previous_month()
    result: dict = {"period": p.label}
    if sync_first:
        runs = await sync_service.sync_all(session)
        result["synced_panels"] = len(runs)
    summary = await invoicing.generate_invoices(session, p)
    result["generated"] = summary.__dict__
    if send:
        from app.services import issuance
        await issuance.issue_period(session, p.label, invoice_ids=summary.invoice_ids)
        result["delivery"] = await delivery.send_period(session, p.label, issued_only=True)
    return result


@router.post("/wipe-data", response_model=wire.OperationStatus, response_model_exclude_unset=True)
async def wipe_data(body: WipeBody, session: AsyncSession = Depends(get_session)) -> dict:
    """Delete ALL business data (panels, resellers, invoices, payments, snapshots,
    logs). Keeps the owner login and settings. Irreversible — guard with confirm."""
    if body.confirm != "DELETE":
        raise HTTPException(400, "برای تأیید باید عبارت DELETE ارسال شود")
    # Order matters for FK constraints: children before parents. UsageMeter and BotUser
    # have NO foreign keys, so stale rows would otherwise survive a wipe and (for meters)
    # be re-billed against a freshly-seeded panel. FinancialRecord is intentionally kept
    # (durable ledger); app_users + settings are kept (owner login + config).
    #
    # ⚠️ LEDGER SAFETY — keep this a per-row DELETE, never `TRUNCATE ... RESTART IDENTITY`.
    # financial_records.invoice_id is UNIQUE and mirrors the invoices id. DELETE preserves the
    # invoices id sequence on Postgres, so new invoices get fresh ids that never collide with the
    # kept ledger rows. TRUNCATE ... RESTART IDENTITY would reset the sequence, and the next
    # invoice would reuse an old id and silently overwrite a historic financial_records row.
    for model in (
        InvoiceLine, Payment, DeliveryLog, EnforcementAction, Invoice,
        # ResellerTrafficDaily is denormalized with no FKs (so a deleted reseller keeps its
        # history), which means a wipe must delete it explicitly or trend lines would survive for
        # accounts that no longer exist. Unlike FinancialRecord it is telemetry, not a money fact.
        UsageMeter, UsageMeterEvent, EndUserSnapshot, SyncRun, BotUser, ResellerTrafficDaily,
        Reseller, Panel,
    ):
        await session.execute(delete(model))
    await session.commit()
    return {"status": "ok", "message": "همهٔ داده‌ها پاک شد (به‌جز حساب مدیر، تنظیمات و تاریخچهٔ مالی)."}


@router.post("/set-domain", response_model=wire.DomainResult, response_model_exclude_unset=True)
async def set_domain(body: DomainBody, session: AsyncSession = Depends(get_session)) -> dict:
    """Set the panel's public domain and trigger automatic HTTPS via Caddy."""
    from app.services import domain_setup

    return await domain_setup.set_domain(session, body.domain, body.acme_email)


@router.post("/broadcast", status_code=202, response_model=wire.BroadcastAccepted)
async def broadcast(
    body: BroadcastBody, response: Response,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Resolve recipients fast, launch the send in the BACKGROUND, and return immediately. The
    result summary is delivered to the owner's Telegram when it finishes (and is also visible via
    the live status endpoint). Avoids the request timeout on large audiences."""
    _validate_audience(body.audience, body.threshold)
    if not body.text.strip():
        raise HTTPException(400, "متن پیام خالی است.")
    result = await broadcast_service.preview(
        session, audience=body.audience, panel_id=body.panel_id, threshold=body.threshold, filters=body.filters)
    if body.preview_token is not None and not hmac.compare_digest(body.preview_token, result["preview_token"]):
        raise HTTPException(409, "گیرندگان یا وضعیت بدهی تغییر کرده‌اند؛ دوباره پیش‌نمایش بگیرید.")
    from app.services import broadcast_queue
    job_id = await broadcast_queue.enqueue(session, [
        (r["chat_id"], body.text) for r in result["recipients"] if r["chat_id"] is not None
    ], result["unregistered"])
    response.headers["Location"] = f"/api/ops/broadcast/status/{job_id}"
    return {"job_id": job_id, "status": "started", "total": result["total"], "unregistered": result["unregistered"]}


@router.get("/broadcast/options", response_model=wire.BroadcastOptions, response_model_exclude_unset=True)
async def broadcast_options(session: AsyncSession = Depends(get_session)) -> dict:
    return await broadcast_service.filter_options(session)


@router.get("/broadcast/jobs", response_model=list[wire.BroadcastRunSummary])
async def broadcast_jobs(session: AsyncSession = Depends(get_session)) -> list[dict]:
    from app.services import broadcast_queue

    return await broadcast_queue.recent(session)


@router.get("/broadcast/status", response_model=wire.BroadcastStatus, response_model_exclude_unset=True)
async def broadcast_status(session: AsyncSession = Depends(get_session)) -> dict:
    from app.services import broadcast_queue
    return await broadcast_queue.status(session) or broadcast_service.current_status()


@router.get("/broadcast/status/{job_id}", response_model=wire.BroadcastStatus, response_model_exclude_unset=True)
async def broadcast_job_status(job_id: str, session: AsyncSession = Depends(get_session)) -> dict:
    from app.services import broadcast_queue
    result = await broadcast_queue.status(session, job_id)
    if result is None:
        raise HTTPException(404, "ارسال پیدا نشد.")
    return result


@router.post("/broadcast/preview", response_model=broadcast_service.BroadcastResult, response_model_exclude_unset=True)
async def broadcast_preview(
    body: BroadcastBody, session: AsyncSession = Depends(get_session)
) -> broadcast_service.BroadcastResult:
    """Resolve who WOULD receive the broadcast (no message sent), so the owner can verify the
    filter and see the exact recipient list before sending."""
    _validate_audience(body.audience, body.threshold)
    return await broadcast_service.preview(
        session, audience=body.audience, panel_id=body.panel_id, threshold=body.threshold, filters=body.filters
    )


# ----- panel-migration broadcast (personalized «new panel address» per reseller) -----
_PRESENCE_SKEW = dt.timedelta(seconds=2)


def _present(reseller: Reseller, panel: Panel) -> bool:
    if panel.status != PanelStatus.ok or panel.last_synced_at is None:
        return True
    if reseller.last_seen_at is None:
        return True
    return reseller.last_seen_at >= panel.last_synced_at - _PRESENCE_SKEW


async def _panel_migration_targets(session: AsyncSession, panel: Panel) -> tuple[list[Reseller], int]:
    """Present non-owner resellers on the panel, split into (registered-in-bot, unregistered-count).
    Each registered reseller gets their own link (NOT deduped by chat_id)."""
    rows = (await session.execute(
        select(Reseller).where(Reseller.panel_id == panel.id, Reseller.is_owner.is_(False))
    )).scalars().all()
    present = [r for r in rows if _present(r, panel)]
    registered = [r for r in present if r.bot_chat_id]
    return registered, len(present) - len(registered)


def _resolve_prev_host(panel: Panel, requested: str | None) -> str:
    aliases = panel.host_alias_list
    return (requested or "").strip() or (aliases[0] if aliases else "")


@router.post("/broadcast/panel-migration", status_code=202, response_model=wire.PanelMigrationAccepted)
async def broadcast_panel_migration(
    body: PanelMigrationBody, response: Response,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Send each registered reseller on the panel a personalized «new address» message (their own
    new + previous link), in the background via the shared broadcast worker."""
    panel = await session.get(Panel, body.panel_id)
    if panel is None:
        raise HTTPException(404, "Panel not found")
    prev = _resolve_prev_host(panel, body.previous_host)
    if not prev:
        raise HTTPException(
            400, "هاستِ قبلی ثبت نشده است؛ ابتدا در ویرایشِ پنل یک «هاستِ قبلی/مستعار» اضافه کنید.")
    registered, unregistered = await _panel_migration_targets(session, panel)
    from app.services import broadcast_queue
    job_id = await broadcast_queue.enqueue(session, [
        (r.bot_chat_id, broadcast_service.migration_text(panel, prev, r.admin_uuid, r.link_tag))
        for r in registered if r.bot_chat_id is not None
    ], unregistered, "HTML")
    response.headers["Location"] = f"/api/ops/broadcast/status/{job_id}"
    return {"job_id": job_id, "status": "started", "total": len(registered),
            "unregistered": unregistered, "previous_host": prev}


@router.post("/broadcast/panel-migration/preview", response_model=wire.MigrationPreview, response_model_exclude_unset=True)
async def broadcast_panel_migration_preview(
    body: PanelMigrationBody, session: AsyncSession = Depends(get_session)
) -> dict:
    """Recipient counts + a sample of the two links, so the owner can verify before sending."""
    panel = await session.get(Panel, body.panel_id)
    if panel is None:
        raise HTTPException(404, "Panel not found")
    prev = _resolve_prev_host(panel, body.previous_host)
    registered, unregistered = await _panel_migration_targets(session, panel)
    sample = registered[0] if registered else None
    sample_uuid = sample.admin_uuid if sample else "00000000-0000-0000-0000-000000000000"
    sample_tag = sample.link_tag if sample else None
    return {
        "total": len(registered), "unregistered": unregistered,
        "new_host": panel.host, "previous_host": prev, "aliases": panel.host_alias_list,
        "sample_new_link": panel.admin_link(sample_uuid, tag=sample_tag),
        "sample_previous_link": panel.admin_link(sample_uuid, tag=sample_tag, host=prev) if prev else "",
    }


@router.post("/channel-guard", response_model=wire.ChannelGuardResult, response_model_exclude_unset=True)
async def channel_guard_run(session: AsyncSession = Depends(get_session)) -> dict:
    """Run the channel guard now (dry-run unless channel_kick_enabled is on)."""
    return await channel_guard.enforce_channel(session)


# ------------------------------- backup / restore -------------------------------
@router.get("/backup/download", response_class=StreamingResponse, responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}})
async def backup_download(session: AsyncSession = Depends(get_session)) -> StreamingResponse:
    # Built on disk and streamed from there: a browser download must not cost the API process
    # the whole archive in RAM (same reason the scheduler's auto-backup no longer does).
    built, name = await backup_service.create_backup_file(session)
    size = built.stat().st_size

    def _stream():  # noqa: ANN202
        try:
            with built.open("rb") as fh:
                while chunk := fh.read(1 << 20):
                    yield chunk
        finally:
            backup_service.discard_temp_archive(built)

    return StreamingResponse(
        _stream(), media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(size),
        },
    )


class BackupStatus(BaseModel):
    local_built_at: str | None
    offsite_delivered_at: str | None
    last_drill_at: str | None
    encrypted_delivery_configured: bool


@router.get("/backup/status", response_model=BackupStatus)
async def backup_status(session: AsyncSession = Depends(get_session)) -> BackupStatus:
    from app.services import settings_service

    values = await settings_service.get_many(session, [
        "last_backup_built_at", "last_backup_offsite_at", "last_backup_drill_at", "backup_passphrase",
    ])
    return BackupStatus(local_built_at=values.get("last_backup_built_at") or None,
                        offsite_delivered_at=values.get("last_backup_offsite_at") or None,
                        last_drill_at=values.get("last_backup_drill_at") or None,
                        encrypted_delivery_configured=bool(str(values.get("backup_passphrase") or "").strip()))


@router.post("/backup/send", response_model=wire.BackupDeliveryResult, response_model_exclude_unset=True)
async def backup_send(session: AsyncSession = Depends(get_session)) -> dict:
    """Build a backup now and send it to the owner's Telegram PV."""
    return await backup_delivery.send_backup_to_owner(session)


@router.post("/backup/restore", response_model=wire.RestoreResult, response_model_exclude_unset=True)
async def backup_restore(
    file: UploadFile | None = None,
    files: list[UploadFile] | None = None,
    passphrase: str | None = Form(None),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from app.services import backup_parts, settings_service

    uploads = [file] if file and not files else files if not file else None
    if not uploads or len(uploads) > 32:
        raise HTTPException(400, "یک آرشیو یا مجموعهٔ کامل قطعه‌ها را انتخاب کنید.")
    if not (passphrase or "").strip():
        passphrase = await settings_service.get(session, "backup_passphrase", "") or None
    await session.rollback()
    backup_service.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    total = 0
    try:
        with tempfile.TemporaryDirectory(prefix="restore-upload-", dir=backup_service.BACKUP_DIR) as directory:
            upload_paths = {}
            for upload in uploads:
                name = upload.filename or ""
                if not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", name) or name in (".", "..") or name in upload_paths:
                    raise ValueError("نام فایل ورودی معتبر نیست.")
                path = Path(directory) / name
                with path.open("wb") as target:
                    while chunk := await upload.read(1 << 20):
                        total += len(chunk)
                        if total > backup_service.MAX_ARCHIVE_BYTES + (64 << 10):
                            raise HTTPException(413, "حجم فایل پشتیبان بیش از حد مجاز است.")
                        target.write(chunk)
                upload_paths[name] = path
            archive = next(iter(upload_paths.values()))
            if len(upload_paths) > 1 or archive.name.endswith(".manifest.json") or re.search(r"\.part[0-9]+$", archive.name):
                archive = Path(directory) / "assembled-backup"
                await asyncio.to_thread(backup_parts.assemble, upload_paths, archive, backup_service.MAX_ARCHIVE_BYTES)
            if archive.stat().st_size > backup_service.MAX_ARCHIVE_BYTES:
                raise HTTPException(413, "حجم فایل پشتیبان بیش از حد مجاز است.")
            result = await asyncio.to_thread(backup_service.restore_from_file, archive, passphrase=passphrase)
    except HTTPException:
        raise
    except (ValueError, OSError, zipfile.BadZipFile, backup_service.BackupError) as exc:
        log.warning("Backup restore rejected: %s", type(exc).__name__)
        raise HTTPException(400, str(exc)) from exc

    if result.get("restored"):
        # Drop pooled connections (they point at the pre-restore DB) and restart so
        # everything comes up cleanly against the restored data.
        from app.core.db import engine

        await engine.dispose()
        result["note"] = "بازیابی انجام شد. سرویس به‌صورت خودکار مجدداً راه‌اندازی می‌شود (لطفاً چند ثانیه صبر کنید)."
        _schedule_self_restart(1.5)
    return {key: result[key] for key in ("status", "db_kind", "restored", "note") if key in result}


@router.post("/restart", response_model=wire.OperationStatus, response_model_exclude_unset=True)
async def restart_service() -> dict:
    """Restart the backend service from the panel (no server terminal needed)."""
    _schedule_self_restart(1.0)
    return {"status": "restarting", "message": "سرویس در حال راه‌اندازی مجدد است (لطفاً چند ثانیه صبر کنید)."}


# ------------------------------- self-update -------------------------------
# The backend container is intentionally sandboxed (no Docker socket), so it can't
# rebuild itself. Instead the panel writes a request flag into the shared data volume
# and a tiny host-side watcher (systemd unit `hiddify-updater`, installed by
# deploy/install.sh) downloads and verifies an exact GitHub release asset before
# rebuilding. The watcher reports progress back into the same volume. These files live under
# /app/data (the `app_data` volume), which the host mounts at the repo's data dir.
_UPDATE_DIR = os.environ.get("UPDATE_DIR", "/app/data")
_UPDATE_REQUEST = os.path.join(_UPDATE_DIR, ".update-requested")
_UPDATE_STATUS = os.path.join(_UPDATE_DIR, ".update-status")
# Persistent marker the host watcher writes on startup (survives request/status resets),
# so the panel reliably knows the watcher is installed even between updates.
_UPDATE_ALIVE = os.path.join(_UPDATE_DIR, ".updater-alive")


def _read_update_status() -> dict:
    """Read the watcher's status file: {phase, version, message, ts}. phase is one of
    idle | requested | running | done | failed. Defaults to idle when absent."""
    import json

    try:
        with open(_UPDATE_STATUS, encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001 — a half-written file: treat as running
        return {"phase": "running"}
    # No status file but a request is pending → the watcher hasn't picked it up yet.
    if os.path.exists(_UPDATE_REQUEST):
        return {"phase": "requested"}
    return {"phase": "idle"}


@router.post("/update", response_model=wire.UpdateRequestResult, response_model_exclude_unset=True)
async def update_now() -> dict:
    """Ask the host-side watcher to update the system to the latest release.

    Writes a request flag the watcher polls; returns immediately. Poll
    GET /api/ops/update-status to follow progress; the site briefly goes down while the
    containers rebuild, then comes back on the new version."""
    from app import __version__

    try:
        os.makedirs(_UPDATE_DIR, exist_ok=True)
        # Reset any stale status, then drop the request flag.
        try:
            os.remove(_UPDATE_STATUS)
        except FileNotFoundError:
            pass
        with open(_UPDATE_REQUEST, "w", encoding="utf-8") as fh:
            fh.write(__version__)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"ثبت درخواست به‌روزرسانی ناموفق بود: {exc}") from exc
    return {
        "status": "requested",
        "current_version": __version__,
        "message": (
            "درخواست به‌روزرسانی ثبت شد. اگر سرویس به‌روزرسانیِ خودکار روی سرور نصب باشد، "
            "چند دقیقه بعد سامانه به آخرین نسخه به‌روزرسانی می‌شود و دوباره در دسترس قرار می‌گیرد."
        ),
    }


@router.get("/update-status", response_model=wire.UpdateStatus, response_model_exclude_unset=True)
async def update_status() -> dict:
    """Current update phase for the panel to poll. updater_installed=False means the
    host watcher isn't present (older installs) — the request would sit unhandled."""
    from app import __version__

    st = _read_update_status()
    st.setdefault("current_version", __version__)
    # The watcher is installed if its persistent alive-marker exists (written on startup),
    # OR it has touched the status file / is mid-run. The alive-marker is the reliable
    # signal because it survives the status reset that happens on each update request.
    st["updater_installed"] = (
        os.path.exists(_UPDATE_ALIVE)
        or os.path.exists(_UPDATE_STATUS)
        or st.get("phase") in ("running", "done", "failed")
    )
    return st
