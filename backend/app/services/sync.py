"""
Sync a panel's backup into our DB: upsert resellers (admins) and end-user snapshots.

Idempotent: existing rows are updated in place, new ones inserted. `exclude_from_billing`
is seeded once (from a "-" comment) on insert and never overwritten afterwards, so the
owner's manual toggle is preserved across syncs.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import weakref

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal
from app.models import EndUserRemoval, EndUserSnapshot, Panel, Reseller, SyncRun
from app.models.enums import EnforcementState, PanelStatus, SyncSource, SyncStatus
from app.services.panel_client import BackupJsonClient, PanelClient, PanelData
from app.services.panel_maintenance import panel_operation
from app.services.periods import previous_month

log = logging.getLogger("sync")

# Two-key advisory-lock namespace for serializing a SINGLE panel's sync (F12) — distinct key-space
# from the billing lock (invoicing._BILLING_LOCK_KEY, single-key) so they never collide.
_SYNC_LOCK_NS = 0x53594E43  # "SYNC"

# Only ONE panel may be in its WRITE phase at a time, per event loop.
#
# `sync_all` fans out to `_SYNC_ALL_CONCURRENCY` panels so a slow/unreachable panel can't
# serialize the rest — but that concurrency was applied to the whole of `sync_panel`, write
# phase included. One 20k-user panel's upsert peaks around 139 MB (the existing snapshot map,
# this month's meters, the parsed PanelData, and SQLAlchemy's unit-of-work batching the
# UPDATEs), so three at once meant ~416 MB of simultaneous Python allocation in a 768 MB
# container — the largest single term in the scheduler's budget.
#
# Since Wave 4/B10 the network fetch happens BEFORE the lock, and the fetch (45–90 s per panel)
# is what dominates wall clock; the upsert is ~3.5 s. Gating only the write phase therefore
# keeps the fan-out benefit almost entirely while making the peak ONE upsert instead of three:
# ~175 MB rather than ~416 MB. This sits OUTSIDE the per-panel advisory lock, the F12 recency
# guard and the superseded guard, none of which change.
#
# Keyed by running loop, NOT a module-level singleton: an asyncio primitive binds itself to the
# first loop that awaits it and then raises "bound to a different event loop" everywhere else.
# Production runs one long-lived loop, but the test suite (and any `asyncio.run` tool path)
# creates a fresh one per case, so a singleton would be a latent trap. Weak keys let a finished
# loop's gate be collected. Same shape as storefront_provision._customer_locks.
_write_gates: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Semaphore
] = weakref.WeakKeyDictionary()


def write_gate() -> asyncio.Semaphore:
    """The write-phase gate for the currently running loop (created on first use)."""
    loop = asyncio.get_running_loop()
    gate = _write_gates.get(loop)
    if gate is None:
        gate = asyncio.Semaphore(1)
        _write_gates[loop] = gate
    return gate


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _newer_success_since(last_synced_at: dt.datetime | None, attempt_started: dt.datetime) -> bool:
    """True if a successful sync landed at or after this attempt began its work (F12 recency guard).
    Normalizes a naive value to UTC — SQLite reads DateTime(timezone=True) back as naive, so a bare
    comparison against an aware `attempt_started` would raise."""
    if last_synced_at is None:
        return False
    if last_synced_at.tzinfo is None:
        last_synced_at = last_synced_at.replace(tzinfo=dt.timezone.utc)
    return last_synced_at >= attempt_started


async def sync_panel(
    session: AsyncSession,
    panel: Panel,
    *,
    data: PanelData | None = None,
    client: PanelClient | None = None,
    source: SyncSource = SyncSource.backup_json,
    allow_maintenance: bool = False,
) -> SyncRun:
    # Drain an ordinary read/upsert too: a backup fetched before the upgrade must
    # not finish writing stale snapshots after maintenance has been acknowledged.
    if allow_maintenance:
        return await _sync_panel(session, panel, data=data, client=client, source=source)
    async with panel_operation(panel, session):
        return await _sync_panel(session, panel, data=data, client=client, source=source)


async def _sync_panel(
    session: AsyncSession,
    panel: Panel,
    *,
    data: PanelData | None = None,
    client: PanelClient | None = None,
    source: SyncSource = SyncSource.backup_json,
) -> SyncRun:
    """Sync one panel. Tests may inject parsed `data` directly."""
    # Capture the id NOW: session.rollback() in the except block expires every attribute,
    # so reading panel.id afterwards would trigger a sync lazy-load (MissingGreenlet) and
    # mask the real error / abort the whole run.
    panel_id = panel.id
    # When this attempt began — anchors the F12 recency guard below AND the new
    # superseded guard: because the fetch now happens BEFORE the lock, a concurrent sync
    # that COMMITTED after this timestamp has strictly fresher data than ours.
    attempt_started = _now()

    # Wave 4 (B10): fetch the backup BEFORE opening the write transaction / taking the
    # per-panel lock. The network call (up to the panel timeout, 45–90 s) used to hold a
    # pooled connection idle-in-transaction for its whole duration — the single biggest
    # pool/lock hold in the app. A fetch failure is re-raised inside the guarded block so
    # the failure bookkeeping below stays identical.
    fetch_exc: Exception | None = None
    if data is None:
        client = client or BackupJsonClient()
        try:
            data = await client.fetch_backup(panel)
        except Exception as exc:  # noqa: BLE001 - recorded via the unified failure path
            fetch_exc = exc

    # Serialize concurrent syncs of THIS panel (F12): scheduler tick, sync-all, a manual sync click,
    # create/update-panel background sync, and recompute can all target one panel at once — without a
    # lease, a reverse-order finish overwrites newer data or two first-time inserts collide on
    # uq_enduser_panel_uuid and spuriously mark the panel errored. Blocking (not try) + per-panel key
    # so different panels never wait on each other; released on commit/rollback. No-op on SQLite.
    bind = session.get_bind()
    is_postgres = getattr(bind.dialect, "name", "") == "postgresql"
    # Everything from here is the WRITE phase — the memory-heavy part. Hold the process-wide
    # write gate across it (including the failure bookkeeping, which also opens a transaction)
    # so at most one panel's upsert is resident at a time. Acquired OUTSIDE the per-panel
    # advisory lock and released in `finally`, so it can neither deadlock nor leak.
    async with write_gate():
        if is_postgres:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:ns, :pid)"),
                {"ns": _SYNC_LOCK_NS, "pid": panel_id},
            )
        run = SyncRun(panel_id=panel_id, source=source, status=SyncStatus.running)
        session.add(run)
        await session.flush()

        try:
            if fetch_exc is not None:
                raise fetch_exc
            assert data is not None
            # Superseded guard (new with fetch-outside-lock): if another sync COMMITTED after
            # this attempt began, its data is fresher than what we fetched — writing ours,
            # stamped with a later last_synced_at, would regress the snapshots. Abort through
            # the failure path; the recency guard there keeps the panel's ok status intact.
            await session.refresh(panel)
            if _newer_success_since(panel.last_synced_at, attempt_started):
                raise RuntimeError("superseded by a newer concurrent sync (kept its data)")

            now = _now()
            await _upsert_resellers(session, panel, data, now)
            await _upsert_users(session, panel, data, now, observed_at=attempt_started)

            # Capture/refresh the end-user (client) secret path used to build customers' sub
            # links (differs from the admin proxy path in Hiddify v12).
            if data.client_proxy_path and data.client_proxy_path != panel.client_proxy_path:
                panel.client_proxy_path = data.client_proxy_path

            panel.last_synced_at = now
            panel.status = PanelStatus.ok
            panel.last_error = None

            run.status = SyncStatus.success
            run.admin_count = len(data.admins)
            run.user_count = len(data.users)
            run.finished_at = now
            await session.commit()
            log.info(
                "Synced panel '%s': %d admins, %d users",
                panel.key, run.admin_count, run.user_count,
            )
        except Exception as exc:  # noqa: BLE001
            # The flushed run row is gone after rollback; record a fresh failure row.
            await session.rollback()   # ends the txn → releases the per-panel advisory lock
            err = str(exc)[:1000]
            # F12: the rollback dropped the advisory lock, so failure bookkeeping would otherwise
            # run UNSERIALIZED and could overwrite a newer concurrent success's `ok`. Re-acquire
            # the same per-panel lock, then only downgrade to `error` if NO successful sync has
            # landed since this attempt began (recency guard) — a newer success must always win.
            # The failed SyncRun row is always recorded for audit.
            if is_postgres:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:ns, :pid)"),
                    {"ns": _SYNC_LOCK_NS, "pid": panel_id},
                )
            current_panel = await session.get(Panel, panel_id)  # re-attach after rollback
            if current_panel is not None and not _newer_success_since(
                current_panel.last_synced_at, attempt_started
            ):
                current_panel.status = PanelStatus.error
                current_panel.last_error = err
            run = SyncRun(
                panel_id=panel_id,
                source=source,
                status=SyncStatus.failed,
                error=err,
                finished_at=_now(),
            )
            session.add(run)
            await session.commit()
            log.exception("Sync failed for panel '%s'", getattr(current_panel, "key", "?"))
        finally:
            # Drop the parsed backup before releasing the gate: `data` holds one PanelUser
            # dataclass per end-user (~12 MB for a 20k-user panel) and the caller's frame keeps
            # it alive until `sync_panel` returns, so the next panel through the gate would
            # otherwise start while this one's document is still resident.
            data = None

    return run


async def _upsert_resellers(
    session: AsyncSession, panel: Panel, data: PanelData, now: dt.datetime
) -> None:
    existing = {
        r.admin_uuid: r
        for r in (
            await session.execute(select(Reseller).where(Reseller.panel_id == panel.id))
        ).scalars()
    }
    seen_uuids: set[str] = set()
    for a in data.admins:
        seen_uuids.add(a.uuid)
        r = existing.get(a.uuid)
        if r is None:
            r = Reseller(
                panel_id=panel.id,
                admin_uuid=a.uuid,
                exclude_from_billing=((a.comment or "").strip() == "-"),
            )
            session.add(r)
        r.name = a.name
        r.parent_admin_uuid = a.parent_admin_uuid
        r.mode = a.mode
        r.comment = a.comment
        r.is_owner = a.is_owner
        r.panel_telegram_id = a.telegram_id
        # While a reseller is suspended/frozen its ON-PANEL limits are the ZEROED enforcement
        # values, not its real quota — recording them would make the capacity UI lie and, worse,
        # feed a restore-from-DB fallback the zeros (restore-zeros, the M38 bug class). Only
        # refresh panel_max_* while the reseller is active; a real quota change during suspension
        # lands on the next sync after restore. (A brand-new row's state is not yet defaulted →
        # treat None as active so its first limits ARE recorded.)
        if r.enforcement_state in (None, EnforcementState.active):
            r.panel_max_users = a.max_users
            r.panel_max_active_users = a.max_active_users
        r.can_add_admin = a.can_add_admin
        r.last_seen_at = now

    # If the panel's owner UUID changed (e.g. restored backup on a new server), the old
    # owner row is no longer in data.admins.  Delete it — owner rows are never billed and
    # have no invoices/payments/enforcement actions, so there is nothing to orphan.
    for uuid, r in existing.items():
        if r.is_owner and uuid not in seen_uuids:
            await session.delete(r)


async def _notify_panel_rollback(session: AsyncSession, panel: Panel, users: int) -> None:  # noqa: ANN001
    """Tell the owner that a panel's counters were rewound and metering absorbed it. Silent handling
    would be worse than the old bug: the owner would have no way to tell a restore from a quiet month
    of «no abuse detected». Best-effort — a notification failure must never break a sync."""
    try:
        from app.services import owner_notify

        await owner_notify.notify_owner(
            session,
            f"♻️ پنل «{panel.key}»: مصرفِ {users} کاربر به عقب برگشت — احتمالاً بکاپ روی سرور "
            "دیگری بازگردانی شده است.\n"
            "شمارشگرِ مصرف برای همین کاربران بازتنظیم شد تا حجمی که قبلاً شمرده شده بود، هنگام "
            "مصرفِ دوباره «مصرف مازاد» حساب نشود. کاری لازم نیست انجام دهید.",
            html=False,
        )
    except Exception:  # noqa: BLE001
        log.warning("panel-rollback notification failed", exc_info=True)


async def _upsert_users(
    session: AsyncSession, panel: Panel, data: PanelData, now: dt.datetime,
    *, observed_at: dt.datetime | None = None,
) -> None:
    from app.models import UsageMeter, UsageMeterEvent
    from app.services import metering

    existing = {
        s.user_uuid: s
        for s in (
            await session.execute(
                select(EndUserSnapshot).where(EndUserSnapshot.panel_id == panel.id)
            )
        ).scalars()
    }
    period_label = now.strftime("%Y-%m")
    metering_on = await metering.is_enabled(session)
    meters = await metering.load_period_meters(session, panel.id, period_label) if metering_on else {}

    # A restored Hiddify backup (the owner's mid-month server migrations) rewinds every user's usage
    # counter at once. Detect that BEFORE metering anything, so the rewound GB are handed back
    # instead of being re-billed as "overage" while the panel climbs back to where it already was.
    rolled_back = metering.detect_panel_rollback(
        [u for u in data.users if not u.deleted], existing
    ) if metering_on else 0
    if rolled_back:
        log.warning(
            "panel %s: usage counters rewound for %d users — treating this sync as a restored "
            "backup (metering re-baselined, nothing billed for the recovered usage)",
            panel.key, rolled_back,
        )
        await _notify_panel_rollback(session, panel, rolled_back)

    removed = {r.user_uuid: r for r in (await session.scalars(
        select(EndUserRemoval).where(EndUserRemoval.panel_id == panel.id)
    )).all()}
    keep_from = previous_month(now.date()).start
    for u in data.users:
        s = existing.get(u.uuid)
        marker = removed.get(u.uuid)
        observed = observed_at or now
        recent_removal = marker is not None and (
            marker.removed_at.replace(tzinfo=dt.timezone.utc) if marker.removed_at.tzinfo is None
            else marker.removed_at
        ) >= observed
        if marker is not None and (u.deleted or recent_removal):
            # A confirmed operator purge is final, even though Hiddify includes its
            # tombstone in every backup. Remove a row recreated by an overlapping old sync.
            if s is not None:
                await session.delete(s)
            for model in (UsageMeter, UsageMeterEvent):
                await session.execute(delete(model).where(
                    model.panel_id == panel.id, model.user_uuid == u.uuid,
                ))
            continue
        if marker is not None:
            # A later backup proves this UUID has actually been restored/recreated.
            await session.delete(marker)
        if s is None and u.deleted and (u.start_date is None or u.start_date < keep_from):
            # Do not resurrect tombstones already eligible for retention cleanup on every sync.
            continue
        if s is None:
            s = EndUserSnapshot(panel_id=panel.id, user_uuid=u.uuid)
            session.add(s)

        # Meter from the DELTA between the stored snapshot (prev) and the new values —
        # must run BEFORE we overwrite the snapshot's usage fields below.
        meter_ok = True
        if metering_on:
            try:
                meter = meters.get(u.uuid)
                is_new_meter = meter is None
                if meter is None:
                    meter = UsageMeter(panel_id=panel.id, user_uuid=u.uuid, period_label=period_label)
                # F10: compute() is PURE — it mutates nothing. Apply the result (and register a NEW
                # meter row) ONLY after it succeeds, so a metering failure leaves neither a partial
                # snapshot baseline nor an empty UsageMeter row; the next sync recaptures the full delta.
                update = metering.compute(
                    snapshot=s, meter=meter,
                    prev_limit=float(s.usage_limit_gb or 0), prev_used=float(s.current_usage_gb or 0),
                    new_limit=float(u.usage_limit_gb or 0), new_used=float(u.current_usage_gb or 0),
                    start_date=u.start_date, added_by_uuid=u.added_by_uuid, name=u.name,
                    period_label=period_label, panel_rollback=bool(rolled_back),
                )
                if is_new_meter:
                    session.add(meter)
                    meters[u.uuid] = meter
                metering.write(s, meter, update)
                metering.record_events(
                    session, panel_id=panel.id, user_uuid=u.uuid,
                    period_label=period_label, u=update,
                )
            except Exception:  # noqa: BLE001 — metering must never break a sync
                meter_ok = False
                log.warning("metering.apply failed for user %s", u.uuid, exc_info=True)

        s.name = u.name
        s.added_by_uuid = u.added_by_uuid
        # F10: only advance the metering BASELINE (usage/limit) when metering succeeded (or is off).
        # If metering.apply raised, keeping the prev values means the NEXT sync recomputes the full
        # combined delta — otherwise the failed interval's usage/overage would be lost forever.
        if meter_ok:
            s.usage_limit_gb = u.usage_limit_gb
            s.current_usage_gb = u.current_usage_gb
            # `compute()` compares the incoming date with the PREVIOUS snapshot date to detect a
            # renewal. Advancing it on a failed calculation would erase that transition and make the
            # retry misclassify/miss the renewal, so it is part of the same atomic baseline.
            s.start_date = u.start_date
        s.package_days = u.package_days
        if bool(s.panel_deleted) != u.deleted:
            s.panel_user_id = None
        s.panel_deleted = u.deleted
        s.enable = u.enable
        s.is_active = u.is_active
        s.mode = u.mode
        s.last_online = u.last_online
        s.comment = u.comment
        s.last_synced_at = now


# Bounded fan-out for sync_all: panels are independent (per-panel advisory locks), so a
# slow/unreachable panel must not serialize the rest — but unbounded parallelism would
# burst connections and panel-API load. 3 keeps worst-case wall time ≈ ceil(N/3)×slowest
# instead of N×slowest, with at most 3 pooled connections in write phases.
_SYNC_ALL_CONCURRENCY = 3


async def sync_all(session: AsyncSession) -> list[SyncRun]:
    """Sync every enabled panel with bounded concurrency, one session per panel.

    The caller's session is used only to list panels; each panel's sync runs in its own
    short-lived session so a failure/rollback in one can never poison another's
    transaction (the old serial loop shared one session across all panels)."""
    panel_ids = (
        await session.execute(select(Panel.id).where(Panel.enabled.is_(True), Panel.maintenance.is_(False)))
    ).scalars().all()
    # The coordinator only collected IDs. Release its connection before awaiting workers.
    await session.commit()
    sem = asyncio.Semaphore(_SYNC_ALL_CONCURRENCY)

    async def _one(pid: int) -> SyncRun | None:
        async with sem:
            async with SessionLocal() as s:
                panel = await s.get(Panel, pid)
                if panel is None:
                    return None
                # SessionLocal retains the loaded connection parameters across commit.
                await s.commit()
                try:
                    return await sync_panel(s, panel)
                except Exception:  # noqa: BLE001 — one bad panel must not abort the rest
                    log.exception("sync_all: panel id=%s failed", pid)
                    return None

    results = await asyncio.gather(*(_one(pid) for pid in panel_ids))
    return [r for r in results if r is not None]
