"""
Enforcement: suspend a delinquent reseller (disable their + sub-resellers' users,
zero their admin limits) and restore exactly on payment.

Safety: controlled by the `enforcement_enabled` setting. When False (default), runs
in DRY-RUN — it records what it *would* do (EnforcementAction with dry_run=True) and
makes no panel writes. Set it True to perform live writes (needs panel admin API keys).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
from copy import deepcopy

import httpx
from sqlalchemy import case, func, or_, select, text
from sqlalchemy import delete as _sa_delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from app.core.db import SessionLocal
from app.models import (
    EndUserSnapshot,
    EnforcementAction,
    Panel,
    Reseller,
    UsageMeter,
    UsageMeterEvent,
)
from app.models.enums import (
    EnforcementActionStatus,
    EnforcementActionType,
    EnforcementState,
)
from app.services import issuance, settings_service
from app.services.invoice_engine import build_children_map, collect_descendants
from app.services.panel_client.admin_api import (
    AdminApiClient,
    PanelAuthError,
    PanelOperationError,
    UserIdentity,
)
from app.services.periods import today as tehran_today
from app.services.presence import reseller_absent, snapshot_present_filter
from app.services.restore_capacity import CleanupPending, RestoreCapacity

log = logging.getLogger("enforcement")

_MAX_RETRIES = 5
# How many per-user id lookups to run concurrently against ONE panel — small, to stay gentle.
_ID_LOOKUP_CONCURRENCY = 8

# Advisory-lock key serializing whole enforcement-queue runs (manual endpoint vs the 5-min
# scheduler tick). Adjacent to invoicing._BILLING_LOCK_KEY (734_137_044).
_QUEUE_LOCK_KEY = 734_137_045


# ── low-level helpers ────────────────────────────────────────────────────────

async def _bundle(session: AsyncSession, reseller: Reseller) -> list[Reseller]:
    """The reseller + all descendant sub-resellers (same panel)."""
    panel_resellers = (
        await session.execute(select(Reseller).where(Reseller.panel_id == reseller.panel_id))
    ).scalars().all()
    children = build_children_map(panel_resellers)
    return collect_descendants(reseller, children)


def _delete_order(descendants: list[Reseller]) -> list[str]:
    """Admin uuids ordered deepest-first — every child strictly before its parent.

    Hiddify does NOT cascade sub-admins. `DELETE /api/v2/admin/admin_user/{uuid}/` on a parent
    fails with MySQL 1451 (`FOREIGN KEY (parent_admin_id) REFERENCES admin_user(id)`) for as long
    as any child row still points at it, so the subtree has to be dismantled from the leaves up.
    The root's parent lives outside the bundle, so it is depth 0 and therefore sorted LAST.

    Depth is walked through the bundle's own `parent_admin_uuid` links and is cycle-safe: a self-
    or mutual-parent row (which a panel restore can produce) must not spin here.
    """
    by_uuid = {d.admin_uuid: d for d in descendants if d.admin_uuid}
    depth: dict[str, int] = {}
    for uuid, node in by_uuid.items():
        d = 0
        seen = {uuid}
        cur = node
        while cur.parent_admin_uuid and cur.parent_admin_uuid not in seen:
            parent = by_uuid.get(cur.parent_admin_uuid)
            if parent is None:          # parent is outside the bundle → this node is a root
                break
            seen.add(parent.admin_uuid)
            cur = parent
            d += 1
        depth[uuid] = d
    # Deepest first; uuid as the tie-break keeps the order stable across ticks.
    return sorted(by_uuid, key=lambda u: (-depth[u], u))


async def _admin_is_gone(client: AdminApiClient, panel, admin_uuid: str) -> bool:  # noqa: ANN001
    """True only when the panel DEFINITIVELY says this admin no longer exists (HTTP 404).

    Unknown (timeout, 5xx, rejected key) is deliberately not "gone": cancelling a suspension
    because a panel blinked would hand a debtor a free pass. See `AdminApiClient.admin_exists`.
    """
    return await client.admin_exists(panel, admin_uuid, api_key=getattr(panel, "owner_uuid", None)) is False


async def _close_as_obsolete(
    session: AsyncSession, action: EnforcementAction, reason: str
) -> dict:
    """Finish an action whose PREMISE disappeared — nothing to do, and nothing wrong with us.

    A queued action outlives the world it was planned in: a parent can delete the very sub-admin
    it just asked us to suspend (which is what happened on 2026-08-06), and every panel write for
    a deleted admin then fails forever. Retrying that to exhaustion produced a red "چند تلاش
    ناموفق" alert describing a CSRF problem that did not exist. `done` + a recorded reason is the
    honest outcome: the work is not pending, it is moot.
    """
    action.status = EnforcementActionStatus.done
    action.error = f"obsolete: {reason}"[:1000]
    snapshot = action.snapshot or {}
    _progress(snapshot)["obsolete_reason"] = reason
    action.snapshot = snapshot
    flag_modified(action, "snapshot")
    await session.commit()
    log.warning("enforcement action %s closed as obsolete: %s", action.id, reason)
    return {"done": 1, "obsolete": 1}


async def _abort_if_admin_gone(
    session: AsyncSession, action: EnforcementAction, client: AdminApiClient,
    panel, reseller: Reseller,  # noqa: ANN001
) -> dict | None:
    """Pre-flight: is the reseller this action targets still an admin on the panel?

    Short-circuits every later phase at once — users, admin limits and the password lockout all
    address the same admin, so if it is gone they can only fail, five times each.

    Costs nothing on the happy path: the panel is asked ONLY when our own latest sync already
    failed to see this admin (`reseller_absent`). That local signal is never the verdict on its
    own — sync lag, a half-finished sync or a panel hiccup would then cancel real suspensions —
    the panel's 404 is. Returns the step dict when the action was closed, else None.
    """
    if not reseller_absent(reseller, panel):
        return None
    if not await _admin_is_gone(client, panel, reseller.admin_uuid):
        return None
    return await _close_as_obsolete(
        session, action,
        f"reseller '{reseller.name}' no longer exists as an admin on panel '{panel.key}'",
    )


async def _get_admin_limits_safe(
    client: AdminApiClient, panel, admin: Reseller
) -> tuple[int | None, int | None]:
    """Use the panel owner to read the exact recovery baseline."""
    try:
        return await client.get_admin_limits(panel, admin.admin_uuid, api_key=getattr(panel, "owner_uuid", None))
    except Exception:  # noqa: BLE001
        return None, None


async def _set_admin_limits(
    client: AdminApiClient, panel, admin: Reseller, mu: int, mau: int
) -> None:
    """Set an admin's limits, trying parent-UUID auth first then falling back to panel key."""
    if admin.parent_admin_uuid:
        try:
            await client.set_admin_limits(
                panel, admin.admin_uuid, mu, mau, api_key=admin.parent_admin_uuid
            )
            return
        except Exception:  # noqa: BLE001
            pass
    await client.set_admin_limits(panel, admin.admin_uuid, mu, mau)


def _operation_error(exc: Exception) -> tuple[str, bool]:
    if isinstance(exc, PanelOperationError):
        return str(exc), exc.retryable
    if isinstance(exc, PanelAuthError):
        return "panel_authentication_failed", False
    if isinstance(exc, httpx.TransportError):
        return type(exc).__name__, True
    return type(exc).__name__, True


async def _apply_admin_passwords(
    session: AsyncSession, panel, admins: list[Reseller], password: str,  # noqa: ANN001
    *, action: EnforcementAction | None = None, locking: bool = False,
) -> dict:
    client = AdminApiClient()
    protected = {
        (getattr(panel, attr, "") or "").lower() for attr in ("owner_uuid", "admin_api_key")
    }
    out: dict = {
        "ok": 0, "failed": 0, "ok_uuids": [], "failed_uuids": [],
        "missing_uuids": [], "unchanged_uuids": [], "failures": {},
    }
    snapshot = action.snapshot if action is not None else None
    intent = _progress(snapshot).setdefault("password_lock_intent", []) if locking else []
    seen: set[str] = set()

    async def apply(admin: Reseller):
        uid = admin.admin_uuid
        if not locking or action is None:
            return await client.set_admin_password(panel, uid, password)

        async def record_intent() -> None:
            if await _current_action_status(session, action.id) == EnforcementActionStatus.reverted:
                raise _RevertedMidFlight
            intent.append(uid)
            flag_modified(action, "snapshot")
            await session.commit()

        return await client.set_admin_password(
            panel, uid, password, before_lock_write=record_intent, lock_write_started=uid in intent,
        )

    for admin in admins:
        uid = admin.admin_uuid
        key = (uid or "").lower()
        if not key or key in seen or key in protected or admin.is_owner or getattr(admin, "mode", "") == "super_admin":
            continue
        seen.add(key)
        try:
            result = await apply(admin)
        except _RevertedMidFlight:
            raise
        except Exception as exc:  # noqa: BLE001
            code, retryable = _operation_error(exc)
            out["failed"] += 1
            out["failed_uuids"].append(uid)
            out["failures"][uid] = (code, retryable)
        else:
            if result == "missing":
                out["missing_uuids"].append(uid)
            elif result == "unchanged":
                out["unchanged_uuids"].append(uid)
            else:
                out["ok"] += 1
                out["ok_uuids"].append(uid)
    return out


async def _process_password_phase(
    session: AsyncSession, action: EnforcementAction, panel, targets: list[Reseller],  # noqa: ANN001
    password: str, *, locking: bool,
) -> tuple[bool, bool]:
    """Return whether any targets are retryable or terminal, respectively."""
    progress = _progress(action.snapshot)
    done = set(progress.get("password_admins_done") or [])
    missing = set(progress.get("password_admins_missing") or [])
    unchanged = set(progress.get("password_admins_unchanged") or [])
    errors = dict(progress.get("password_errors") or {})
    attempts = dict(progress.get("password_admin_attempts") or {})
    stop = set(progress.get("password_terminal") or [])
    targets = [a for a in targets if a.admin_uuid not in done | missing | unchanged | stop]
    result = await _apply_admin_passwords(session, panel, targets, password, action=action, locking=locking)
    done.update(result.get("ok_uuids") or [])
    missing.update(result.get("missing_uuids") or [])
    unchanged.update(result.get("unchanged_uuids") or [])
    for uid in done | missing | unchanged:
        errors.pop(uid, None)
    for uid in result.get("failed_uuids") or []:
        code, retryable = result.get("failures", {}).get(uid, ("password_unverified", True))
        attempts[uid] = attempts.get(uid, 0) + 1
        errors[uid] = code
        if not retryable or attempts[uid] >= _MAX_RETRIES:
            stop.add(uid)
        target_id = next(a.id for a in targets if a.admin_uuid == uid)
        log.warning("enforcement attempt action=%s panel=%s phase=%s target=%s code=%s attempt=%s",
                    action.id, panel.id, "lock" if locking else "unlock", target_id, code, attempts[uid])
    progress.update(
        password_admins_done=sorted(done), password_admins_missing=sorted(missing),
        password_admins_unchanged=sorted(unchanged), password_errors=errors,
        password_admin_attempts=attempts, password_terminal=sorted(stop),
        password_admins_failed=sorted(errors),
    )
    return bool(errors.keys() - stop), bool(stop)


async def _lockout_config(session: AsyncSession) -> tuple[bool, str, str]:
    """(enabled, lock_password, restore_password) for the admin-login lockout feature."""
    enabled = bool(await settings_service.get(session, "enforcement_admin_lockout_enabled", True))
    lock_pw = str(await settings_service.get(session, "enforcement_lock_password", "blocked-node"))
    restore_pw = str(await settings_service.get(session, "enforcement_restore_password", "") or "")
    return enabled, lock_pw, restore_pw


async def _enabled_users(
    session: AsyncSession, panel_id: int, admin_uuids: set[str]
) -> list[EndUserSnapshot]:
    rows = (
        await session.execute(
            select(EndUserSnapshot).where(
                EndUserSnapshot.panel_id == panel_id,
                # Case-INSENSITIVE like the delete cascade and the billing report. With a raw
                # `.in_()` a row written before uuid normalization shipped was silently skipped
                # here while still being deleted/billed — i.e. a debtor kept users online.
                func.lower(EndUserSnapshot.added_by_uuid).in_({u.lower() for u in admin_uuids}),
                EndUserSnapshot.enable.is_(True),
            )
        )
    ).scalars().all()
    return list(rows)


async def _enabled_present_users(
    session: AsyncSession, panel_id: int, admin_uuids: set[str]
) -> list[EndUserSnapshot]:
    """`_enabled_users`, narrowed to users still present in the panel's latest sync.

    For REASSERTION only — deliberately NOT folded into `_enabled_users`, because the two callers
    have opposite failure economics:

    * Initial enforcement runs ONCE per suspension and is never revisited, so a false negative
      there leaves a debtor's user online forever. It must keep casting the wide net; the worker
      already discards users that turn out to be absent (404 → `missing_users`) at execution time.
    * Reassertion runs every day and is self-healing, so a false negative costs at most one day.

    Without the filter, a snapshot retained after deletion (still `enable=True`, stale stamp — see
    `services/presence`) makes every daily sweep queue an identical action that the worker can only
    resolve as "user missing". That loop repeats for the whole retention window (up to ~2 months per
    dead user), each pass re-running the admin-limits phase and logging a false alarm claiming the
    debtor re-enabled their users."""
    rows = (
        await session.execute(
            select(EndUserSnapshot)
            .join(Panel, Panel.id == EndUserSnapshot.panel_id)
            .where(
                EndUserSnapshot.panel_id == panel_id,
                func.lower(EndUserSnapshot.added_by_uuid).in_({u.lower() for u in admin_uuids}),
                EndUserSnapshot.enable.is_(True),
                snapshot_present_filter(),
            )
        )
    ).scalars().all()
    return list(rows)


def _progress(snapshot: dict | None) -> dict:
    if snapshot is None:
        snapshot = {}
    p = snapshot.setdefault("progress", {})
    p.setdefault("users_done", [])
    p.setdefault("users_failed", {})
    p.setdefault("users_missing", [])
    p.setdefault("admins_done", [])
    p.setdefault("admins_failed", {})
    p.setdefault("admin_attempts", {})
    p.setdefault("user_attempts", {})
    p.setdefault("captured_limits", {})
    p.setdefault("admins_missing", [])
    p.setdefault("phase", "users")
    return p


async def _stamp_invoices_enforced(session: AsyncSession, reseller: Reseller) -> int:
    """Mark EVERY still-owed invoice of a suspended reseller `enforced`.

    Suspension is a RESELLER-level fact — all of that reseller's unpaid months are blocked by
    the same action — so the invoice list must not label the one invoice that happened to
    trigger the queue «مسدود» while the reseller's other unpaid months still read
    «ارسال‌شده»/«سررسید گذشته». (A manual suspend carries no `invoice_id` at all, so it used to
    stamp nothing.) This is the exact mirror of `_unstamp_invoices_enforced` on restore.

    Only OWED invoices are touched: a payment can land while chunks are still flying, and
    flipping a PAID invoice to enforced would resurrect it as owed on restore — dunning would
    then chase settled debt. Returns how many rows actually changed (does NOT commit).
    """
    from app.models import Invoice
    from app.models.enums import InvoiceStatus
    from app.services import financial_archive, invoice_state, registration_policy
    if await registration_policy.only_registration_suspension(session, reseller):
        return 0
    invoices = (
        await session.execute(
            select(Invoice).where(
                Invoice.reseller_id == reseller.id,
                Invoice.status.in_(invoice_state.OWED),
            )
        )
    ).scalars().all()
    changed = 0
    for inv in invoices:
        if inv.status == InvoiceStatus.enforced:
            continue
        inv.status = InvoiceStatus.enforced
        # Mirror the flip into the ledger so «تاریخچهٔ مالی» reflects the real state.
        await financial_archive.record(session, inv, reseller=reseller)
        changed += 1
    return changed


async def _unstamp_invoices_enforced(session: AsyncSession, reseller: Reseller) -> int:
    """Reverse of `_stamp_invoices_enforced`: a restored reseller has no `enforced` invoice.

    Each one goes back to the state dunning would give it on its own clock — `overdue` once the
    hard-warning day has passed (same anchor dunning uses: a payment deadline restarts the
    cycle, otherwise `sent_at`), `sent` before that. Blanket-`overdue` was fine while only the
    invoice that triggered enforcement was stamped, but it would now label a month that was
    issued days ago as past-due; and blanket-`sent` would strand a genuinely overdue invoice,
    because dunning only flips `sent → overdue` in the warning branch, which never re-fires
    once the warning is in the delivery log.
    """
    from app.models import Invoice
    from app.models.enums import InvoiceStatus
    from app.services import financial_archive

    invoices = (
        await session.execute(
            select(Invoice).where(
                Invoice.reseller_id == reseller.id,
                Invoice.status == InvoiceStatus.enforced,
            )
        )
    ).scalars().all()
    if not invoices:
        return 0
    cfg = await settings_service.get_many(session, ["warning_day"])
    dw = int(cfg["warning_day"]) if cfg.get("warning_day") is not None else 10
    today = tehran_today()
    from app.services.issuance import collection_anchor
    for inv in invoices:
        anchor = collection_anchor(inv)
        inv.status = (
            InvoiceStatus.overdue
            if anchor is not None and (today - anchor).days >= dw
            else InvoiceStatus.sent
        )
        await financial_archive.record(session, inv, reseller=reseller)
    return len(invoices)


_LIVE_ACTION_STATUSES = (
    EnforcementActionStatus.planned,
    EnforcementActionStatus.partial,
    EnforcementActionStatus.done,
    EnforcementActionStatus.failed,
)
# How many recent live actions `queue_restore` scans to find one that carries real limits. A
# re-assert is queued at most once per daily sweep, so this covers weeks of re-assertion.
_RESTORE_SOURCE_SCAN = 50


# Sentinel returned by the limits worker when an admin reads 0/0 with no recovery snapshot: the
# restriction needs no write, but 0 must NOT be recorded as its real limit (see the guard below).
_ZERO_CAPTURE = "__zero_capture__"


def _is_reassert(action: EnforcementAction) -> bool:
    """A users-only re-assertion (`reassert_enforced`): carries no admin limits by design."""
    return bool((action.snapshot or {}).get("reassert"))


def _applied_users(action: EnforcementAction) -> dict[str, str]:
    """The users this action actually disabled on the panel (`{user_uuid: owner_admin_uuid}`).

    Uses the committed progress rather than the planned set, so a partial run only hands the restore
    the users it really touched. Users the panel reported as absent are excluded."""
    snapshot = action.snapshot or {}
    users = dict(snapshot.get("users") or {})
    progress = snapshot.get("progress") or {}
    done = set(progress.get("users_done") or [])
    missing = set(progress.get("users_missing") or [])
    if done:
        return {u: o for u, o in users.items() if u in done and u not in missing}
    if action.status == EnforcementActionStatus.done:
        return {u: o for u, o in users.items() if u not in missing}
    return {}


async def _independently_restricted(
    session: AsyncSession, reseller: Reseller, descendants: list[Reseller]
) -> dict[str, EnforcementAction]:
    """Remaining restrictions by affected admin, including each independent action's subtree."""
    roots = {d.id: d for d in descendants if d.id != reseller.id}
    if not roots:
        return {}
    actions = (await session.execute(
        select(EnforcementAction).where(
            EnforcementAction.reseller_id.in_(roots),
            EnforcementAction.action.in_([EnforcementActionType.disable_users, EnforcementActionType.freeze]),
            EnforcementAction.dry_run.is_(False),
            EnforcementAction.status.in_(list(_LIVE_ACTION_STATUSES)),
        ).order_by(EnforcementAction.id.desc())
    )).scalars()
    children = build_children_map(descendants)
    restrictions: dict[str, EnforcementAction] = {}
    for action in actions:
        root = roots[action.reseller_id]
        if (root.enforcement_state == EnforcementState.active
                and action.status != EnforcementActionStatus.partial):
            continue
        if _is_reassert(action):
            continue
        for node in collect_descendants(root, children):
            existing = restrictions.get(node.admin_uuid)
            if existing is None or (
                existing.action == EnforcementActionType.freeze
                and action.action == EnforcementActionType.disable_users
            ):
                restrictions[node.admin_uuid] = action
    return restrictions


def _freeze_active_limit(action: EnforcementAction, uid: str) -> int | None:
    snap = action.snapshot or {}
    progress = snap.get("progress") or {}
    baseline = (progress.get("captured_limits") or {}).get(uid) or (snap.get("limits") or {}).get(uid) or {}
    return baseline.get("max_active_users")


async def _enforced_ancestor(session: AsyncSession, reseller: Reseller) -> Reseller | None:
    """The nearest ancestor reseller that is currently `enforced`, if any.

    A sub-reseller inside a suspended subtree must not be independently un-suspended (a parent's
    «unfreeze», or a payment landing on the sub) while the debt that suspended the whole branch is
    still unpaid. Walks `parent_admin_uuid` within the panel, stopping at the panel owner, with a
    cycle guard (a corrupt hierarchy must never spin)."""
    rows = (
        await session.execute(select(Reseller).where(Reseller.panel_id == reseller.panel_id))
    ).scalars().all()
    by_uuid = {(r.admin_uuid or "").lower(): r for r in rows}
    seen: set[str] = {(reseller.admin_uuid or "").lower()}
    current = reseller
    while current is not None and current.parent_admin_uuid:
        key = (current.parent_admin_uuid or "").lower()
        if not key or key in seen:
            return None
        seen.add(key)
        parent = by_uuid.get(key)
        if parent is None or parent.is_owner or parent.id == current.id:
            return None
        if parent.enforcement_state == EnforcementState.enforced:
            return parent
        current = parent
    return None


async def suspended_branch_root(
    session: AsyncSession, reseller: Reseller | None
) -> Reseller | None:
    """The reseller itself, or its nearest suspended ancestor, when this branch is under a live
    suspension — else None. THE central "is this reseller cut off?" question.

    Exists because every storefront path (customer resume/renew/buy, one-shot auto-renew, the durable
    reconciler) wrote to the panel with a hardcoded `enable=True` and never asked whether the owning
    reseller was suspended. A suspended debtor's shop could therefore keep putting users back online
    — invisibly, since those writes create no EnforcementAction. Ancestor-aware: a sub-reseller's
    shop is equally cut off when the branch above it is the one in debt."""
    if reseller is None:
        return None
    if reseller.enforcement_state == EnforcementState.enforced:
        return reseller
    return await _enforced_ancestor(session, reseller)


async def _queued_snapshot(session: AsyncSession, reseller: Reseller) -> dict:
    """Build a DB-local work snapshot without writing to the panel."""
    panel = await session.get(Panel, reseller.panel_id)
    if panel is None:
        raise ValueError("panel not found for reseller")
    descendants = await _bundle(session, reseller)
    admin_uuids = {d.admin_uuid for d in descendants}
    users = await _enabled_users(session, panel.id, admin_uuids)
    snapshot: dict = {
        "limits": {
            d.admin_uuid: {
                "max_users": d.panel_max_users,
                "max_active_users": d.panel_max_active_users,
            }
            for d in descendants
        },
        "admins": [d.admin_uuid for d in descendants],
        "users": {u.user_uuid: (u.added_by_uuid or "") for u in users},
    }
    _progress(snapshot)
    return snapshot


# ── inner worker helpers ─────────────────────────────────────────────────────

class _RevertedMidFlight(Exception):
    """Raised inside a suspend/freeze worker when the action's DB row was flipped to
    `reverted` by a concurrent payment/defer (queue_restore in another session). The worker's
    in-memory object is stale (sessions are expire_on_commit=False), so without this check it
    would keep disabling users, finalize `done` over the `reverted` status, and stamp a
    now-PAID invoice as enforced — resurrecting settled debt as overdue after the restore."""


async def _current_action_status(
    session: AsyncSession, action_id: int
) -> EnforcementActionStatus | None:
    """The action's CURRENT status as committed in the DB (core-column select, so the ORM
    identity map's stale in-memory object is bypassed)."""
    return (
        await session.execute(
            select(EnforcementAction.status).where(EnforcementAction.id == action_id)
        )
    ).scalar_one_or_none()


async def _merge_into_pending_restore(session: AsyncSession, action_id: int) -> None:
    """A suspend/freeze was reverted mid-run: the payment-triggered restore copied the
    progress it could see at that instant, but this worker may have completed one more chunk
    after the copy — those users/admins are missing from the restore's work set and would
    stay disabled/zeroed forever. Union the source's FINAL committed progress into the
    still-`planned` restore (the same panel lane processes actions serially, so the restore
    cannot have started; if it unexpectedly has, log a warning — its own retry logic covers
    partially-applied work). Takes the id (not the ORM object): the caller rolled back,
    which expires the in-memory object — re-load the committed truth."""
    action = await session.get(EnforcementAction, action_id)
    if action is None:
        return
    src_snapshot = action.snapshot or {}
    src_progress = _progress(src_snapshot)
    src_users = dict(src_snapshot.get("users") or {})
    applied_users = (
        set(src_progress.get("users_done") or []) - set(src_progress.get("users_missing") or [])
    )
    captured = dict(src_progress.get("captured_limits") or src_snapshot.get("limits") or {})
    applied_admins = (set(src_progress.get("admins_done") or []) | set(
        src_progress.get("admin_limits_intended") or []
    )) & captured.keys()
    password_targets = set(src_progress.get("password_lock_intent") or [])
    if not applied_users and not applied_admins and not password_targets:
        return  # nothing was applied — nothing to undo

    candidates = (
        await session.execute(
            select(EnforcementAction)
            .where(
                EnforcementAction.reseller_id == action.reseller_id,
                EnforcementAction.action == EnforcementActionType.restore,
                EnforcementAction.status.in_(
                    [EnforcementActionStatus.planned, EnforcementActionStatus.partial]
                ),
            )
            .order_by(EnforcementAction.created_at.desc(), EnforcementAction.id.desc())
            .with_for_update()
        )
    ).scalars().all()
    restore = next(
        (r for r in candidates if (r.snapshot or {}).get("source_action_id") == action.id),
        None,
    )
    if restore is None:
        # The revert landed before ANY progress had been committed, so queue_restore saw an
        # empty work set and created no restore — but this worker applied chunks right after
        # the copy. Create the restore NOW from the source's final committed progress so
        # that work is undone (otherwise those users would stay disabled forever).
        src_order = list(src_snapshot.get("admins") or [])
        admins = [u for u in src_order if u in applied_admins]
        admins += [u for u in applied_admins if u not in src_order]
        limits = {u: captured[u] for u in applied_admins}
        users = {u: src_users.get(u, "") for u in applied_users}
        restore = EnforcementAction(
            reseller_id=action.reseller_id,
            invoice_id=action.invoice_id,
            action=EnforcementActionType.restore,
            dry_run=False,
            status=EnforcementActionStatus.planned,
            snapshot={
                "limits": limits, "admins": admins, "users": users,
                "source_action_id": action.id,
                "password_targets": sorted(password_targets),
                "require_no_due": False, "reason": "reverted-mid-flight",
                "progress": {
                    "phase": "limits",
                    "users_done": [], "users_missing": [], "users_failed": {},
                    "user_attempts": {}, "admins_done": [], "admins_missing": [],
                    "admins_failed": {}, "admin_attempts": {},
                    "captured_limits": limits,
                },
            },
        )
        session.add(restore)
        await session.commit()
        log.info(
            "created restore %s for mid-flight-reverted action %s (%d users, %d admins)",
            restore.id, action.id, len(users), len(admins),
        )
        return
    if restore.status != EnforcementActionStatus.planned:
        log.warning(
            "restore %s already started while merging mid-flight progress of %s; "
            "late chunks are appended and will be retried by the restore's own loop",
            restore.id, action.id,
        )

    snap = deepcopy(restore.snapshot or {})
    merged_users = dict(snap.get("users") or {})
    for uuid in applied_users:
        merged_users.setdefault(uuid, src_users.get(uuid, ""))
    merged_limits = dict(snap.get("limits") or {})
    for uuid in applied_admins:
        merged_limits.setdefault(uuid, captured[uuid])
    # Keep the restore's top-down order: rebuild from the source's root→leaf admin list.
    admin_set = set(snap.get("admins") or []) | set(merged_limits)
    src_order = list(src_snapshot.get("admins") or [])
    merged_admins = [u for u in src_order if u in admin_set]
    merged_admins += [u for u in admin_set if u not in src_order]

    snap["users"] = merged_users
    snap["limits"] = merged_limits
    snap["admins"] = merged_admins
    prog = _progress(snap)
    prog["captured_limits"] = merged_limits
    restore.snapshot = snap
    flag_modified(restore, "snapshot")
    await session.commit()
    log.info(
        "merged mid-flight progress of reverted action %s into restore %s "
        "(%d users, %d admins)", action.id, restore.id, len(merged_users), len(merged_admins),
    )


async def _run_user_chunks(
    *,
    session: AsyncSession,
    action: EnforcementAction,
    client: AdminApiClient,
    panel,
    snapshot: dict,
    progress: dict,
    users_map: dict[str, str],
    done_users: set[str],
    missing_users: set[str],
    failed_users: dict[str, str],
    user_attempts: dict[str, int],
    enable: bool,
    chunk_size: int,
    blocked_owners: set[str] | None = None,
) -> tuple[int, bool]:
    """Disable or enable all remaining users in a loop, committing after each chunk.

    Returns (users_patched, had_error). On error the progress is persisted so the
    next worker tick resumes from exactly where this one stopped — never repeating
    a chunk that already succeeded.
    """
    stopped = set(progress.get("user_terminal") or [])
    blocked = {u.lower() for u in (blocked_owners or set())}
    remaining = [u for u in users_map if u not in done_users | missing_users | stopped]
    if not remaining:
        if stopped:
            action.status = EnforcementActionStatus.failed
            await session.commit()
        return 0, bool(stopped)

    # Snapshot rows for all targets up front: they hold the cached numeric id (panel_user_id) and
    # we flip their `enable` flag after a successful chunk.
    snapshot_rows: dict[str, EndUserSnapshot] = {
        r.user_uuid: r
        for r in (
            await session.execute(
                select(EndUserSnapshot).where(
                    EndUserSnapshot.panel_id == panel.id,
                    EndUserSnapshot.user_uuid.in_(remaining),
                )
            )
        ).scalars().all()
    }

    # Resolve UUID → Hiddify numeric id for ONLY the target users (NEVER the whole panel list,
    # which 503s on large panels).
    #
    # CRITICAL — the numeric id is VOLATILE; only the uuid is a stable identity. Hiddify renumbers
    # its user table whenever the panel is restored/re-imported, so a numeric id captured on an
    # earlier run can later belong to a COMPLETELY DIFFERENT user (possibly another reseller's).
    # A durable cross-run cache once caused a suspension to disable 305 innocent users of ~20 other
    # resellers while leaving the target's own users enabled — and the panel still answered 200, so
    # it was recorded as success. Therefore we resolve every id FRESH from the panel each run and
    # NEVER seed from the durable `EndUserSnapshot.panel_user_id` (kept only as a forensic
    # last-resolved value). Nothing is cached between passes at all — see below.
    # NOT seeded from, and NOT persisted into, the action snapshot either. It used to be kept there
    # as a crash-resume cache and only stripped on SUCCESSFUL finalize — so an action that ended
    # `partial`/`failed` (panel down, retry-exhausted lookup, worker restart) kept the ids in the DB
    # and reseeded from them on the next tick, hours or days later. That is the original incident by
    # another route. Ids live for exactly one pass now; a resume re-resolves.
    panel_user_ids: dict[str, int] = {}

    to_lookup = [u for u in remaining if u not in panel_user_ids]
    lookup_failed = False
    if to_lookup:
        sem = asyncio.Semaphore(_ID_LOOKUP_CONCURRENCY)

        async def _resolve(uuid: str) -> tuple[str, UserIdentity | None, tuple[str, bool] | None]:
            async with sem:
                try:
                    return uuid, await client.get_user_identity(panel, uuid), None
                except Exception as exc:  # noqa: BLE001 — a single user's lookup failed
                    return uuid, None, _operation_error(exc)

        # The action's user→owner map was frozen when it was queued; the panel is the live truth.
        # A user whose owner has moved OUTSIDE this action's subtree is no longer ours to touch —
        # deleting a sub-admin re-parents its users to the parent, and disabling those would hit an
        # unrelated, fully paid-up reseller's customer. Anything still inside the subtree is fair
        # game (a reseller may shuffle users between their own sub-admins mid-flight); we simply
        # re-point it at the owner the panel reports, so the write is scoped by the right key.
        # uuids are compared case-insensitively project-wide — Hiddify's own storage is.
        owned_by = {
            str(u).lower()
            for u in ((snapshot.get("admins") or []) + list(users_map.values()))
            if u
        }
        for uuid, identity, err in await asyncio.gather(*[_resolve(u) for u in to_lookup]):
            if err is not None:
                user_attempts[uuid] = user_attempts.get(uuid, 0) + 1
                code, retryable = err
                failed_users[uuid] = code
                action.error = f"user id lookup failed: {code}"
                if not retryable or user_attempts[uuid] >= _MAX_RETRIES:
                    stopped.add(uuid)
                else:
                    lookup_failed = True
                log.warning("enforcement attempt action=%s panel=%s phase=user_lookup code=%s attempt=%s",
                            action.id, panel.id, code, user_attempts[uuid])
                continue
            failed_users.pop(uuid, None)
            if identity is None or identity.panel_user_id is None:
                # 404 → user absent on the panel; skip it (we only act on present users).
                missing_users.add(uuid)
                done_users.add(uuid)
                continue
            live_owner = identity.added_by_uuid
            if live_owner and owned_by and live_owner.lower() not in owned_by:
                missing_users.add(uuid)
                done_users.add(uuid)
                progress.setdefault("users_reassigned", {})[uuid] = live_owner
                log.warning(
                    "action %s skips user %s: the panel now reports owner %s, outside this "
                    "action's subtree", action.id, uuid, live_owner,
                )
                continue
            if (live_owner or users_map.get(uuid) or "").lower() in blocked:
                done_users.add(uuid)
                skipped = progress.setdefault("users_policy_skipped", [])
                if uuid not in skipped:
                    skipped.append(uuid)
                continue
            if live_owner and live_owner != users_map.get(uuid):
                users_map[uuid] = live_owner       # moved within the subtree → follow it
            panel_user_ids[uuid] = identity.panel_user_id
            row = snapshot_rows.get(uuid)
            if row is not None:
                row.panel_user_id = identity.panel_user_id  # cache durably → next time zero lookups
        # Persist resolved ids + progress so a restart resumes without re-looking-up.
        progress["users_done"] = sorted(done_users)
        progress["users_missing"] = sorted(missing_users)
        progress["users_failed"] = failed_users
        progress["user_attempts"] = user_attempts
        progress["user_terminal"] = sorted(stopped)
        action.snapshot = snapshot
        flag_modified(action, "snapshot")
        await session.commit()

    # Act only on users we resolved an id for; 404-missing and not-yet-retried lookup errors are
    # skipped this run (the latter keep the action partial → retried next tick).
    remaining = [u for u in remaining if u in panel_user_ids and u not in missing_users]

    # Chunk WITHIN one owning admin at a time and run each batch under THAT admin's own key, so
    # Hiddify confines the action to their users. A rowid that isn't theirs then simply matches
    # nothing instead of hitting another reseller's customer — the panel becomes a second line of
    # defence that does not depend on our ids being right. (Running these as the super-admin is
    # exactly what let a stale-id bug disable 305 users across ~20 other resellers.) Users whose
    # owner we don't know fall back to the panel key, as before.
    remaining.sort(key=lambda u: (users_map.get(u) or ""))

    total_patched = 0
    verb = "enable" if enable else "disable"
    batch_sizes: dict[str, int] = {}
    while remaining:
        owner = users_map.get(remaining[0]) or ""
        same_owner = [u for u in remaining if (users_map.get(u) or "") == owner]
        chunk = same_owner[:batch_sizes.get(owner, max(1, chunk_size))]
        try:
            await client.bulk_set_users_enabled(
                panel, [panel_user_ids[u] for u in chunk], enable,
                api_key=owner or None,
            )
            for uuid in chunk:
                if uuid in snapshot_rows:
                    snapshot_rows[uuid].enable = enable
                done_users.add(uuid)
                failed_users.pop(uuid, None)
            total_patched += len(chunk)
            action.error = None
        except CleanupPending:
            raise
        except Exception as exc:  # noqa: BLE001
            # v14 checks the entire disabled batch against available active slots BEFORE
            # writing, even for expired users. Smaller batches let it recount actual actives.
            if (enable and isinstance(exc, PanelOperationError) and exc.status == 400
                    and exc.code == "active_user_limit_reached"):
                if len(chunk) > 1:
                    batch_sizes[owner] = len(chunk) // 2
                    continue
                # Even one cannot fit. Keep this owner's remaining targets recoverable
                # without issuing a rejected request for every user.
                chunk = same_owner
            # The panel refused the OWNING admin's key. If that admin is definitively gone, no
            # number of retries brings it back and its users are unreachable through the scoped
            # path — skip them for good instead of burning five ticks on a dead credential and
            # then alarming the owner about a CSRF token. Any OTHER auth failure keeps the normal
            # retry path: it may well be transient.
            if (
                isinstance(exc, PanelAuthError)
                and owner
                and await _admin_is_gone(client, panel, owner)
            ):
                for uuid in chunk:
                    missing_users.add(uuid)
                    done_users.add(uuid)
                    failed_users.pop(uuid, None)
                    progress.setdefault("users_owner_missing", {})[uuid] = owner
                log.warning(
                    "action %s: owning admin %s no longer exists on panel %s; skipping %d user(s)",
                    action.id, owner, panel.key, len(chunk),
                )
                progress["users_done"] = sorted(done_users)
                progress["users_missing"] = sorted(missing_users)
                progress["users_failed"] = failed_users
                action.affected_count = len(done_users - missing_users - set(progress.get("users_policy_skipped") or []))
                action.snapshot = snapshot
                flag_modified(action, "snapshot")
                await session.commit()
                remaining = [u for u in remaining if u not in chunk]
                continue
            code, retryable = _operation_error(exc)
            for uuid in chunk:
                user_attempts[uuid] = user_attempts.get(uuid, 0) + 1
                failed_users[uuid] = code
                if not retryable or user_attempts[uuid] >= _MAX_RETRIES:
                    stopped.add(uuid)
            action.error = f"bulk {verb} failed: {code}"
            progress["user_terminal"] = sorted(stopped)
            log.warning("enforcement attempt action=%s panel=%s phase=%s count=%s code=%s attempt=%s",
                        action.id, panel.id, verb, len(chunk), code, max(user_attempts[u] for u in chunk))

        # Commit after each successful chunk — a restart resumes from here rather than
        # re-disabling/re-enabling users that already succeeded.
        progress["users_done"] = sorted(done_users)
        progress["users_missing"] = sorted(missing_users)
        progress["users_failed"] = failed_users
        progress["user_attempts"] = user_attempts
        action.affected_count = len(done_users - missing_users - set(progress.get("users_policy_skipped") or []))
        action.snapshot = snapshot
        flag_modified(action, "snapshot")
        await session.commit()
        remaining = [u for u in remaining if u not in chunk]

        # A payment can land while chunks are flying: queue_restore (another session) flips a
        # SUSPEND action to `reverted`. Notice it before the next panel write — a reverted
        # suspension must stop disabling users. (Restores never self-abort; the last chunk is
        # covered by the caller's pre-finalize check.)
        if not enable and action.action == EnforcementActionType.disable_users and remaining:
            current = await _current_action_status(session, action.id)
            if current == EnforcementActionStatus.reverted:
                raise _RevertedMidFlight

    if failed_users:
        if action.error is None:
            action.error = next(iter(failed_users.values()))
        if failed_users.keys() <= stopped:
            action.status = EnforcementActionStatus.failed
        await session.commit()
    return total_patched, lookup_failed or bool(failed_users)


async def _verify_user_states(
    client: AdminApiClient, panel, uuids: list[str], *, expect_enabled: bool,  # noqa: ANN001
    sample: int = 20,
) -> tuple[int, int]:
    """Read a spread-out sample of the users we just wrote back from the panel.

    Hiddify's bulk action answers 200 even when it changed nothing we intended — if the rowids we
    sent no longer belong to our users, the write "succeeds" while missing every target (and hitting
    somebody else). Reading back by UUID is the only way to turn that silent failure into a loud
    one. Returns (in_expected_state, wrong). Users absent from the panel are ignored.
    """
    if not uuids:
        return 0, 0
    step = max(1, len(uuids) // sample)
    ok = wrong = 0
    for uu in uuids[::step][:sample]:
        try:
            data = await client.get_user(panel, uu)
        except Exception:  # noqa: BLE001 — a flaky read must not fail the action by itself
            continue
        if data is None:
            continue
        if bool(data.get("enable")) == expect_enabled:
            ok += 1
        else:
            wrong += 1
    return ok, wrong


async def _fail_if_writes_missed(
    session: AsyncSession, action: EnforcementAction, client: AdminApiClient, panel,  # noqa: ANN001
    written_uuids: list[str], *, expect_enabled: bool,
) -> bool:
    """Verify a sample actually reached the intended state; fail the action loudly if it didn't.

    Guards the catastrophic silent-miss mode (stale panel ids → the bulk write lands on the wrong
    users). A MAJORITY-wrong sample means a systemic miss, not a one-off drift, so we refuse to
    record success. Returns True when the action was failed."""
    ok, wrong = await _verify_user_states(
        client, panel, written_uuids, expect_enabled=expect_enabled)
    # Fail on ANY meaningful drift, not just a majority. The guarded failure is catastrophic and
    # asymmetric (a mis-addressed bulk write hits other tenants), so a "majority wrong" bar was far
    # too lenient — a 40%-wrong sample would still have been recorded as success. One mismatch is
    # tolerated because a reseller can legitimately flip a single user between our write and this
    # read; two independent mismatches in a small sample is a systemic miss.
    if wrong < 2 and not (wrong and ok == 0):
        return False
    verb = "enabled" if expect_enabled else "disabled"
    action.status = EnforcementActionStatus.failed
    action.error = (
        f"verification failed: {wrong} of {wrong + ok} sampled users are NOT {verb} after the bulk "
        "write. The panel's user ids may have been renumbered (restore/re-import). Refusing to "
        "report success — re-run after a fresh sync."
    )
    log.error("enforcement action %s verification failed: %s", action.id, action.error)
    await session.commit()
    return True


async def _run_admin_limits(
    *,
    session: AsyncSession,
    action: EnforcementAction,
    client: AdminApiClient,
    panel,
    snapshot: dict,
    progress: dict,
    by_uuid: dict[str, Reseller],
    admin_order: list[str],
    done_admins: set[str],
    failed_admins: dict[str, str],
    admin_attempts: dict[str, int],
    captured_limits: dict[str, dict],
    is_suspend: bool,
    parallelism: int,
    freeze: bool = False,
    independent: dict[str, EnforcementAction] | None = None,
) -> tuple[int, bool]:
    """Durably save the exact recovery values before any quota write."""
    independent = independent or {}
    stopped = set(progress.get("admin_terminal") or [])
    remaining = [u for u in admin_order if u not in done_admins | stopped]
    if not remaining:
        return 0, bool(failed_admins)
    sem = asyncio.Semaphore(max(1, parallelism))
    intended = set(progress.get("admin_limits_intended") or [])
    provenance = progress.setdefault("admin_limit_sources", {})
    preflight: dict[str, tuple[str, bool]] = {}

    async def capture(uid: str) -> tuple[str, int | None, int | None]:
        async with sem:
            mu, mau = await _get_admin_limits_safe(client, panel, by_uuid[uid])
            return uid, mu, mau

    if is_suspend:
        if await _current_action_status(session, action.id) == EnforcementActionStatus.reverted:
            raise _RevertedMidFlight
        uncaptured = [u for u in remaining if u in by_uuid and u not in intended]
        for uid, mu, mau in await asyncio.gather(*(capture(u) for u in uncaptured)):
            admin = by_uuid[uid]
            restriction = independent.get(uid)
            if mu is None or mau is None:
                preflight[uid] = ("current_admin_limits_unconfirmed", True)
                continue
            if restriction and restriction.action == EnforcementActionType.freeze:
                # A child's own freeze persists across restoration of its parent.
                provenance[uid] = "live_frozen"
            elif admin.enforcement_state == EnforcementState.frozen and not freeze and (
                admin.max_users_snapshot is not None and admin.max_active_users_snapshot is not None
            ):
                # This action supersedes a freeze of its own root.
                mu, mau = admin.max_users_snapshot, admin.max_active_users_snapshot
                provenance[uid] = "pre_freeze_snapshot"
            elif mu == mau == 0 and uid not in captured_limits:
                if (admin.max_users_snapshot is None or admin.max_active_users_snapshot is None
                        or admin.max_users_snapshot == admin.max_active_users_snapshot == 0):
                    preflight[uid] = (_ZERO_CAPTURE, False)
                    continue
                mu, mau = admin.max_users_snapshot, admin.max_active_users_snapshot
                provenance[uid] = "recovery_snapshot"
            else:
                provenance[uid] = "live"
            captured_limits[uid] = {"max_users": mu, "max_active_users": mau}
            intended.add(uid)
        progress["admin_limits_intended"] = sorted(intended)
        progress["captured_limits"] = captured_limits
        action.snapshot = snapshot
        flag_modified(action, "snapshot")
        await session.commit()
        if await _current_action_status(session, action.id) == EnforcementActionStatus.reverted:
            raise _RevertedMidFlight

    async def patch_one(uid: str) -> tuple[str, str | None, bool]:
        async with sem:
            admin = by_uuid.get(uid)
            if admin is None:
                return uid, "__missing__", False
            if uid in preflight:
                return uid, *preflight[uid]
            lim = captured_limits.get(uid) or {}
            mu = lim.get("max_users", admin.max_users_snapshot)
            mau = lim.get("max_active_users", admin.max_active_users_snapshot)
            if mu is None or mau is None:
                return uid, "saved_admin_limits_incomplete", False
            if is_suspend:
                mu, mau = 0, mau if freeze else 0
            try:
                await _set_admin_limits(client, panel, admin, int(mu), int(mau))
            except Exception as exc:  # noqa: BLE001
                return uid, *_operation_error(exc)
            return uid, None, False

    outcomes = await asyncio.gather(*(patch_one(u) for u in remaining))
    patched = 0
    for uid, error, retryable in outcomes:
        if error is None:
            if is_suspend and uid not in independent:
                lim = captured_limits[uid]
                admin = by_uuid[uid]
                admin.max_users_snapshot = lim["max_users"]
                admin.max_active_users_snapshot = lim["max_active_users"]
            done_admins.add(uid)
            failed_admins.pop(uid, None)
            patched += 1
        elif error == _ZERO_CAPTURE:
            done_admins.add(uid)
            failed_admins.pop(uid, None)
            zero_capture = progress.setdefault("admins_zero_capture", [])
            if uid not in zero_capture:
                zero_capture.append(uid)
            log.warning("enforcement action=%s panel=%s phase=limits code=unknown_zero_baseline",
                        action.id, getattr(panel, "id", None))
        elif error == "__missing__" or await _admin_is_gone(client, panel, uid):
            done_admins.add(uid)
            failed_admins.pop(uid, None)
            if uid not in progress["admins_missing"]:
                progress["admins_missing"].append(uid)
        else:
            admin_attempts[uid] = admin_attempts.get(uid, 0) + 1
            failed_admins[uid] = error
            if not retryable or admin_attempts[uid] >= _MAX_RETRIES:
                stopped.add(uid)
            log.warning("enforcement attempt action=%s panel=%s phase=limits target=%s code=%s attempt=%s",
                        action.id, panel.id, by_uuid[uid].id, error, admin_attempts[uid])
    progress["admin_terminal"] = sorted(stopped)
    progress["admins_done"] = sorted(done_admins)
    progress["admins_failed"] = failed_admins
    progress["admin_attempts"] = admin_attempts
    if is_suspend:
        progress["captured_limits"] = captured_limits
        snapshot["limits"] = captured_limits
        action.snapshot = snapshot
    else:
        action.snapshot = snapshot
    flag_modified(action, "snapshot")

    if is_suspend:
        await session.commit()
        if await _current_action_status(session, action.id) == EnforcementActionStatus.reverted:
            raise _RevertedMidFlight
    if failed_admins and failed_admins.keys() <= stopped:
        action.status = EnforcementActionStatus.failed
        action.error = (
            f"admin limit failed for: {', '.join(list(failed_admins)[:10])}"[:1000]
        )
        await session.commit()
        return patched, True

    if failed_admins:
        action.status = EnforcementActionStatus.partial
        action.error = f"{len(failed_admins)} admin limit failure(s), will retry"
        await session.commit()
        return patched, True

    await session.commit()
    return patched, False


# ── queue API ────────────────────────────────────────────────────────────────

async def queue_enforcement(
    session: AsyncSession,
    reseller: Reseller,
    *,
    invoice_id: int | None = None,
    dry_run: bool | None = None,
    reason: str = "debt",
) -> EnforcementAction:
    """Plan an enforcement action without doing panel writes.

    Dry-run actions are finalized immediately. Live actions are durable queue items
    that the enforcement worker processes in resumable chunks.
    """
    enabled = await settings_service.get(session, "enforcement_enabled", False)
    is_dry = (not enabled) if dry_run is None else dry_run

    if invoice_id is not None or reason == "registration":
        criteria = [EnforcementAction.action == EnforcementActionType.disable_users]
        if invoice_id is not None:
            criteria.append(EnforcementAction.invoice_id == invoice_id)
        else:
            criteria.extend([
                EnforcementAction.reseller_id == reseller.id,
                EnforcementAction.snapshot["restriction_reason"].as_string() == "registration",
            ])
        if not is_dry:
            # A previous dry-run is only an audit record. It must not block the first
            # real queued enforcement after the operator enables enforcement.
            criteria.append(EnforcementAction.dry_run.is_(False))
            criteria.append(
                EnforcementAction.status.in_(
                    [
                        EnforcementActionStatus.planned,
                        EnforcementActionStatus.partial,
                        EnforcementActionStatus.done,
                        EnforcementActionStatus.failed,
                    ]
                )
            )
        else:
            criteria.append(EnforcementAction.status == EnforcementActionStatus.dry_run)
        existing = (
            await session.execute(
                select(EnforcementAction)
                .where(*criteria)
                .order_by(EnforcementAction.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            # A hard-`failed` suspend (retries exhausted, e.g. the panel was unreachable) would
            # otherwise be returned forever while the worker only executes planned/partial — so
            # dunning re-requests it daily and it never runs again. Reset it to planned with
            # cleared attempt counters, exactly like queue_restore does for a failed restore.
            if existing.status == EnforcementActionStatus.failed:
                snap = existing.snapshot or {}
                prog = _progress(snap)
                if prog.get("notification_attempted"):
                    return existing
                prog["users_failed"] = {}
                prog["user_attempts"] = {}
                prog["admins_failed"] = {}
                prog["admin_attempts"] = {}
                for key in ("user_terminal", "admin_terminal", "password_terminal",
                            "password_admin_attempts", "retry_not_before"):
                    prog.pop(key, None)
                existing.snapshot = snap
                existing.status = EnforcementActionStatus.planned
                existing.error = None
                flag_modified(existing, "snapshot")
                await session.commit()
            return existing

    if not is_dry and reseller.enforcement_state == EnforcementState.enforced:
        prior = (
            await session.execute(
                select(EnforcementAction)
                .where(
                    EnforcementAction.reseller_id == reseller.id,
                    EnforcementAction.action == EnforcementActionType.disable_users,
                    EnforcementAction.status == EnforcementActionStatus.done,
                )
                .order_by(EnforcementAction.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if prior is not None:
            return prior

    snapshot = await _queued_snapshot(session, reseller)
    snapshot["restriction_reason"] = reason
    action = EnforcementAction(
        reseller_id=reseller.id,
        invoice_id=invoice_id,
        action=EnforcementActionType.disable_users,
        dry_run=is_dry,
        affected_count=len(snapshot.get("users") or {}),
        snapshot=snapshot,
        status=EnforcementActionStatus.dry_run if is_dry else EnforcementActionStatus.planned,
    )
    session.add(action)
    await session.commit()
    if is_dry:
        log.info(
            "[dry-run] queued enforcement intent for reseller %s: %d users, %d admins",
            reseller.name,
            len(snapshot.get("users") or {}),
            len(snapshot.get("admins") or []),
        )
    return action


async def reassert_enforced(session: AsyncSession, *, limit: int = 50, registration_only: bool = False) -> dict:
    """Re-apply a suspension whose users have come back online.

    THE HOLE THIS CLOSES: dunning only ever triggers enforcement for an `active` reseller
    (`dunning.py`: `days >= de and reseller.enforcement_state == EnforcementState.active`), and
    `queue_enforcement` returns the prior `done` action for an already-`enforced` one. Zeroing a
    reseller's limits stops them CREATING users — it does not remove their Hiddify admin login, so a
    suspended debtor can simply re-enable their existing users from the panel. Nothing ever looked
    again: the action said `done`, the state said `enforced`, and they were back in business with the
    invoice still unpaid. Observed live on five resellers, one of them within three hours of being
    suspended.

    So: for every still-indebted `enforced` reseller, if the latest sync shows any of their subtree's
    users enabled again, queue a USERS-ONLY re-disable. Deliberately users-only — `admins`/`limits`
    are left empty so the limits phase no-ops and the captured pre-suspension limits (the restore
    source) are never overwritten, which is the very thing the re-enforcement guard protects.

    It also repairs DISPLAY drift on the same sweep — every enforced reseller here is one whose
    unpaid months must all read «مسدود» (see `_stamp_invoices_enforced`). This is the daily
    catch-all: it heals rows that predate the rule and any path that stamped only the invoice an
    enforcement action was queued against.
    """
    out = {"checked": 0, "requeued": 0, "restamped": 0}
    query = select(Reseller).where(Reseller.enforcement_state == EnforcementState.enforced)
    if registration_only:
        query = query.where(Reseller.registration_blocked.is_(True))
    rows = (await session.execute(query)).scalars().all()
    for reseller in rows:
        out["checked"] += 1
        restamped = await _stamp_invoices_enforced(session, reseller)
        if restamped:
            await session.commit()
            out["restamped"] += restamped
        from app.services import registration_policy
        if not await issuance.has_enforcement_debt(session, reseller.id) and not await registration_policy.blocking(session, reseller):
            continue
        descendants = await _bundle(session, reseller)
        admin_uuids = {d.admin_uuid for d in descendants}
        back_online = await _enabled_present_users(session, reseller.panel_id, admin_uuids)
        if not back_online:
            continue
        # An identical re-assert already waiting/running → don't pile up duplicates.
        pending = (await session.execute(
            select(EnforcementAction.id).where(
                EnforcementAction.reseller_id == reseller.id,
                EnforcementAction.action == EnforcementActionType.disable_users,
                EnforcementAction.status.in_((
                    EnforcementActionStatus.planned, EnforcementActionStatus.partial)),
            ).limit(1)
        )).first()
        if pending:
            continue
        snapshot: dict = {
            "limits": {}, "admins": [],      # users-only: never re-capture limits
            "users": {u.user_uuid: (u.added_by_uuid or "") for u in back_online},
            "reassert": True,
            "restriction_reason": "registration" if reseller.registration_blocked else "debt",
        }
        _progress(snapshot)
        session.add(EnforcementAction(
            reseller_id=reseller.id,
            action=EnforcementActionType.disable_users,
            dry_run=False,
            affected_count=len(back_online),
            snapshot=snapshot,
            status=EnforcementActionStatus.planned,
        ))
        await session.commit()
        out["requeued"] += 1
        log.warning(
            "re-asserting suspension for reseller %s (%s): %d users were re-enabled while enforced",
            reseller.name, reseller.id, len(back_online),
        )
        if out["requeued"] >= limit:
            break
    return out


async def queue_restore(
    session: AsyncSession,
    reseller: Reseller,
    *,
    require_no_due: bool = False,
    reason: str = "manual",
    expected_source_id: int | None = None,
    commit: bool = True,
) -> EnforcementAction | None:
    """Queue an exact, resumable restore and cancel any still-running suspension."""
    persist = session.commit if commit else session.flush
    from app.services import registration_policy
    if await registration_policy.blocking(session, reseller):
        log.info("restore held for reseller %s: registration incomplete", reseller.id)
        return None
    if reason == "registration-completed" and await registration_policy.financial_blocking(session, reseller):
        return None
    # A sub-reseller inside a still-suspended subtree must not be re-opened on its own: the branch is
    # off because an ANCESTOR's invoice is unpaid, and lifting one node would put its users back
    # online while the debt stands. The ancestor's own restore cascades down to it instead.
    blocking = await _enforced_ancestor(session, reseller)
    if blocking is not None:
        log.info(
            "restore refused for reseller %s: ancestor %s (%s) is still suspended",
            reseller.id, blocking.name, blocking.id,
        )
        return None
    existing = (
        await session.execute(
            select(EnforcementAction)
            .where(
                EnforcementAction.reseller_id == reseller.id,
                EnforcementAction.action == EnforcementActionType.restore,
                EnforcementAction.status.in_(
                    [
                        EnforcementActionStatus.planned,
                        EnforcementActionStatus.partial,
                        EnforcementActionStatus.failed,
                    ]
                ),
            )
            .order_by(EnforcementAction.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if require_no_due and existing.invoice_id is None:
            return None
        if expected_source_id is not None and (existing.snapshot or {}).get("source_action_id") != expected_source_id:
            return None
        if existing.status == EnforcementActionStatus.failed:
            snap = existing.snapshot or {}
            prog = _progress(snap)
            prog["users_failed"] = {}
            prog["user_attempts"] = {}
            prog["admins_failed"] = {}
            prog["admin_attempts"] = {}
            snap["require_no_due"] = require_no_due
            for key in ("user_terminal", "admin_terminal", "password_terminal",
                        "password_admin_attempts", "cleanup_attempts", "retry_not_before"):
                prog.pop(key, None)
            snap["reason"] = reason
            existing.snapshot = snap
            existing.status = EnforcementActionStatus.planned
            existing.error = None
            flag_modified(existing, "snapshot")
            await persist()
        return existing

    candidates = (
        await session.execute(
            select(EnforcementAction)
            .where(
                EnforcementAction.reseller_id == reseller.id,
                # A restore reverts the latest live suspend OR freeze (unfreeze == restore: it
                # re-applies the captured max_users and re-enables the — for freeze, empty — user set).
                EnforcementAction.action.in_(
                    [EnforcementActionType.disable_users, EnforcementActionType.freeze]
                ),
                EnforcementAction.dry_run.is_(False),
                EnforcementAction.status.in_(list(_LIVE_ACTION_STATUSES)),
            )
            .order_by(EnforcementAction.created_at.desc(), EnforcementAction.id.desc())
            .limit(_RESTORE_SOURCE_SCAN)
            # Serialize against the queue worker: its row lock is held between chunk commits,
            # so this read waits for the freshest committed progress before copying it (the
            # residual one-chunk window is handled by _merge_into_pending_restore).
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    if not candidates:
        return None

    # PICKING THE SOURCE. A re-assert (`reassert_enforced`) is deliberately users-only — `admins: []`,
    # `limits: {}` — so it never re-captures the already-zeroed limits. Taking the newest action
    # blindly therefore picked the re-assert and produced the failure observed in production: the
    # restore re-enabled every user, restored NO limits, and then NULLed `max_users_snapshot` —
    # leaving the reseller online but unable to create a single user, with the only record of their
    # real limits destroyed. So the SOURCE is the newest action that actually carries limits; every
    # NEWER re-assert is ABSORBED instead, contributing the users it disabled to this restore.
    source = next((a for a in candidates if not _is_reassert(a)), None)
    # Invoice events can release a financial suspension, but cannot undo a manual freeze
    # or suspension. An operator can still explicitly restore those using the same queue.
    if require_no_due and (source is None or source.invoice_id is None):
        return None
    if expected_source_id is not None and (source is None or source.id != expected_source_id):
        return None
    absorbed: list[EnforcementAction] = []
    if source is None:
        source = candidates[0]  # only re-asserts survive (source pruned) → snapshot fallback below
    else:
        absorbed = list(candidates[: candidates.index(source)])

    absorbed_users: dict[str, str] = {}
    for extra in absorbed:
        absorbed_users.update(_applied_users(extra))

    def _revert_absorbed() -> None:
        for extra in absorbed:
            extra.status = EnforcementActionStatus.reverted

    source_snapshot = deepcopy(source.snapshot or {})
    source_progress = _progress(source_snapshot)

    if source.status == EnforcementActionStatus.planned and not (
        source_progress.get("users_done") or source_progress.get("admin_limits_intended")
        or source_progress.get("password_lock_intent")
    ):
        source.status = EnforcementActionStatus.reverted
        _revert_absorbed()
        await persist()
        return None

    users_map: dict[str, str] = dict(source_snapshot.get("users") or {})
    admins = list(source_snapshot.get("admins") or [])
    limits = dict(
        source_progress.get("captured_limits") or source_snapshot.get("limits") or {}
    )

    if source.status in (
        EnforcementActionStatus.partial,
        EnforcementActionStatus.failed,
        EnforcementActionStatus.planned,
    ):
        completed_users = set(source_progress.get("users_done") or [])
        missing_users_set = set(source_progress.get("users_missing") or [])
        completed_admins = set(source_progress.get("admins_done") or []) | set(
            source_progress.get("admin_limits_intended") or []
        )
        users_map = {
            uuid: owner
            for uuid, owner in users_map.items()
            if uuid in completed_users and uuid not in missing_users_set
        }
        admins = [uuid for uuid in admins if uuid in completed_admins]
        limits = {uuid: limits[uuid] for uuid in admins if uuid in limits}
        source.status = EnforcementActionStatus.reverted
        if not users_map and not admins and not absorbed_users and not source_progress.get("password_lock_intent"):
            _revert_absorbed()
            await persist()
            return None
    elif not admins:
        # No admin list on the source (a re-assert-only fallback, or a suspend whose limits phase
        # never ran). Include subtree admins that still hold a recovery snapshot so the restore's
        # limits phase can recover from `max_users_snapshot` instead of restoring nothing at all.
        descendants = await _bundle(session, reseller)
        admins = [
            d.admin_uuid
            for d in descendants
            if d.admin_uuid in limits
            or d.max_users_snapshot is not None
            or d.max_active_users_snapshot is not None
        ]

    # Users disabled by the absorbed re-asserts are exactly the ones the debtor turned back on and
    # we turned off again — they must be re-enabled by this restore too.
    for user_uuid, owner_uuid in absorbed_users.items():
        users_map.setdefault(user_uuid, owner_uuid)

    snapshot: dict = {
        "limits": limits,
        "admins": admins,
        "users": users_map,
        "source_action_id": source.id,
        # Re-asserts folded into this restore; reverted alongside the source at finalize so a stale
        # `done` re-assert can never become the source of a LATER restore.
        "absorbed_action_ids": [a.id for a in absorbed],
        "require_no_due": require_no_due,
        "reason": reason,
        "progress": {
            "phase": "limits",
            "users_done": [],
            "users_missing": [],
            "users_failed": {},
            "user_attempts": {},
            "admins_done": [],
            "admins_missing": [],
            "admins_failed": {},
            "admin_attempts": {},
            "captured_limits": limits,
        },
    }
    snapshot["progress"]["admins_zero_capture"] = source_progress.get("admins_zero_capture") or []
    if source_progress.get("password_tracking") or "password_lock_intent" in source_progress:
        snapshot["password_targets"] = source_progress.get("password_lock_intent") or []
    elif source.action == EnforcementActionType.freeze or _is_reassert(source):
        snapshot["password_targets"] = []
    restore = EnforcementAction(
        reseller_id=reseller.id,
        invoice_id=source.invoice_id,
        action=EnforcementActionType.restore,
        dry_run=False,
        snapshot=snapshot,
        status=EnforcementActionStatus.planned,
    )
    session.add(restore)
    # Keep a frozen reseller `frozen` while the unfreeze is queued (restore completion flips it to
    # active); a suspended reseller stays `enforced` as before.
    if reseller.enforcement_state != EnforcementState.frozen:
        reseller.enforcement_state = EnforcementState.enforced
    await persist()
    return restore


async def queue_freeze(session: AsyncSession, reseller: Reseller) -> EnforcementAction | None:
    """Queue a limits-only «freeze»: zero the reseller subtree's `max_users` so they can't create new
    users / expand, WITHOUT disabling existing users (they stay online). Reversible via `queue_restore`
    (unfreeze == restore). Always live — an explicit, parent-initiated action. Returns None when the
    reseller is not `active` (already frozen/enforced → the UI hides the button). Idempotent: returns an
    in-flight freeze action if one is already queued for this reseller."""
    if getattr(reseller, "is_owner", False):
        raise ValueError("cannot freeze the panel owner")
    if reseller.enforcement_state != EnforcementState.active:
        return None

    existing = (
        await session.execute(
            select(EnforcementAction)
            .where(
                EnforcementAction.reseller_id == reseller.id,
                EnforcementAction.action == EnforcementActionType.freeze,
                EnforcementAction.status.in_(
                    [EnforcementActionStatus.planned, EnforcementActionStatus.partial]
                ),
            )
            .order_by(EnforcementAction.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    descendants = await _bundle(session, reseller)
    snapshot: dict = {
        "limits": {},
        "admins": [d.admin_uuid for d in descendants],
        "users": {},
    }
    _progress(snapshot)["phase"] = "limits"
    action = EnforcementAction(
        reseller_id=reseller.id,
        action=EnforcementActionType.freeze,
        dry_run=False,
        affected_count=0,
        snapshot=snapshot,
        status=EnforcementActionStatus.planned,
    )
    session.add(action)
    await session.commit()
    log.info("queued freeze for reseller %s (%d admins in subtree)", reseller.name, len(descendants))
    return action


async def _notify_owner_failed(session: AsyncSession, action: EnforcementAction) -> None:
    """Claim the terminal alert durably. Telegram has no idempotent send API."""
    from app.services import owner_notify

    snapshot = action.snapshot or {}
    progress = _progress(snapshot)
    if progress.get("notification_attempted"):
        return
    progress["notification_attempted"] = True
    action.snapshot = snapshot
    flag_modified(action, "snapshot")
    await session.commit()

    reseller = await session.get(Reseller, action.reseller_id)
    kind = _ACTION_KIND_FA.get(action.action, "مسدودسازی")
    who = owner_notify.user_link(reseller) if reseller else f"#{action.reseller_id}"
    failed = action.status == EnforcementActionStatus.failed
    state = "تکمیل نشد" if failed else "انجام شد و نیاز به بررسی دارد"
    rows = [f"⚠️ {kind} برای {who} {state}.", f"شمارهٔ عملیات {action.id}"]
    if progress.get("password_admins_failed"):
        rows.append(f"تغییر وضعیت لینک ورود {len(progress['password_admins_failed'])} ادمین تأیید نشد.")
    if progress.get("admins_zero_capture"):
        rows.append(f"سقف قابل‌بازگردانی {len(progress['admins_zero_capture'])} ادمین نامعلوم است.")
    if progress.get("temporary_active_limits"):
        rows.append("بازگشت سقف موقت کاربران فعال به مقدار قبلی تأیید نشد. سقف پنل را بررسی کنید.")
    if progress.get("admins_failed"):
        rows.append(f"تغییر سقف {len(progress['admins_failed'])} ادمین تکمیل نشد.")
    if progress.get("users_failed"):
        rows.append(f"تغییر وضعیت {len(progress['users_failed'])} کاربر تکمیل نشد.")
    if action.action != EnforcementActionType.delete_admin:
        rows.append(f"تعداد کاربران پردازش‌شده {action.affected_count}")
    rows.append("جزئیات را در گزارش عملیات سامانه بررسی کنید.")
    if failed:
        log.error("enforcement terminal action=%s panel=%s phase=%s",
                  action.id, reseller.panel_id if reseller else None, progress.get("phase"))
    try:
        await owner_notify.notify_owner(session, "\n".join(rows), html=True)
    except Exception:  # noqa: BLE001
        log.warning("owner failure notification failed for action %s", action.id, exc_info=True)


_ACTION_KIND_FA = {
    EnforcementActionType.restore: "بازگردانی",
    EnforcementActionType.delete_admin: "حذف آبشاری",
    EnforcementActionType.freeze: "توقف ساخت کاربر",
}


async def _notify_owner_obsolete(session: AsyncSession, action: EnforcementAction) -> None:
    """Tell the owner an action became MOOT — calmly, and without an action item.

    The failure alert asks for an intervention ("کلید API را بررسی کنید"). Sending that for a
    sub-admin the reseller themself deleted sent the owner hunting a panel fault that never
    existed. This one just states what happened."""
    try:
        from app.services import owner_notify

        reseller = await session.get(Reseller, action.reseller_id)
        who = owner_notify.user_link(reseller) if reseller else f"#{action.reseller_id}"
        kind = _ACTION_KIND_FA.get(action.action, "مسدودسازی")
        await owner_notify.notify_owner(
            session,
            f"ℹ️ {kind} برای نماینده {who} منتفی شد: این نماینده دیگر روی پنل وجود ندارد "
            f"(از پنل حذف شده است).\nاقدامی لازم نیست.",
            html=bool(reseller),
        )
    except Exception:  # noqa: BLE001
        log.warning("owner obsolete notification failed for action %s", action.id, exc_info=True)


# ── worker actions ───────────────────────────────────────────────────────────

async def _automatic_restriction_resolved(
    session: AsyncSession, action: EnforcementAction, reseller: Reseller,
) -> bool:
    from app.services import registration_policy
    if await registration_policy.blocking(session, reseller):
        return False
    if (action.snapshot or {}).get("restriction_reason") == "registration":
        return not await registration_policy.financial_blocking(session, reseller)
    return action.invoice_id is not None and not await issuance.has_enforcement_debt(session, reseller.id)


async def _process_enforcement_action(
    session: AsyncSession,
    action: EnforcementAction,
    *,
    user_chunk_size: int,
    admin_parallelism: int,
) -> dict:
    """Process one queued live enforcement (suspend) action.

    Phase 1 — users: all remaining chunks processed in a loop, commit after each.
    Phase 2 — admin limits: all remaining admins patched in parallel.
    A failure in either phase commits progress and returns partial/failed so the
    next worker tick can resume exactly where this one stopped.
    """
    if action.dry_run or action.action != EnforcementActionType.disable_users:
        return {"skipped": 1}
    if action.status == EnforcementActionStatus.done:
        return {"done": 1}

    reseller = await session.get(Reseller, action.reseller_id)
    if reseller is None:
        action.status = EnforcementActionStatus.failed
        action.error = "reseller not found"
        await session.commit()
        return {"failed": 1}

    if await _automatic_restriction_resolved(session, action, reseller):
        restore = await queue_restore(
            session, reseller, require_no_due=action.invoice_id is not None, reason="disable-canceled-no-debt"
        )
        if restore is None:
            action.status = EnforcementActionStatus.reverted
            await session.commit()
            return {"skipped": 1}
        return {"restore_queued": 1}

    # A RE-ASSERT exists precisely to run against an already-enforced reseller — the debtor turned
    # their users back on while suspended — so the idempotency guard below must not swallow it.
    # Without this exemption the whole re-assertion path was inert: `reassert_enforced` only ever
    # selects resellers in `enforced` state, so every action it queued was marked done here having
    # disabled nobody, and the sweep re-queued it again the next day.
    #
    # Exempting it is safe ONLY because a re-assert is users-only. The guard was added in M38
    # because re-running the LIMITS phase against an enforced reseller re-read the now-zero
    # on-panel limits and overwrote max_users_snapshot with 0/0, permanently destroying the real
    # values restore depends on. A re-assert carries `admins: []` / `limits: {}` and so never
    # enters that phase — see the `admins_planned` handling in Phase 2, which had to be fixed to
    # honour an explicitly EMPTY list for that guarantee to actually hold.
    is_reassert = bool((action.snapshot or {}).get("reassert"))
    if (reseller.enforcement_state == EnforcementState.enforced and not is_reassert
            and ((action.snapshot or {}).get("progress") or {}).get("phase") != "passwords"):
        action.status = EnforcementActionStatus.done
        await session.commit()
        return {"done": 1}

    panel = await session.get(Panel, reseller.panel_id)
    if panel is None:
        action.status = EnforcementActionStatus.failed
        action.error = "panel not found"
        await session.commit()
        return {"failed": 1}

    snapshot = action.snapshot or await _queued_snapshot(session, reseller)
    progress = _progress(snapshot)
    users_map: dict[str, str] = dict(snapshot.get("users") or {})
    done_users: set[str] = set(progress.get("users_done") or [])
    missing_users: set[str] = set(progress.get("users_missing") or [])
    failed_users: dict[str, str] = dict(progress.get("users_failed") or {})
    user_attempts: dict[str, int] = dict(progress.get("user_attempts") or {})
    client = AdminApiClient()

    if (obsolete := await _abort_if_admin_gone(session, action, client, panel, reseller)):
        return obsolete

    action.status = EnforcementActionStatus.partial
    action.snapshot = snapshot
    flag_modified(action, "snapshot")
    await session.commit()

    result: dict = {"patched_users": 0, "patched_admins": 0}

    # ── Phase 1: disable users ────────────────────────────────────────────────
    if progress.get("phase") in ("users", None):
        patched_u, had_error = await _run_user_chunks(
            session=session, action=action, client=client, panel=panel,
            snapshot=snapshot, progress=progress,
            users_map=users_map, done_users=done_users, missing_users=missing_users,
            failed_users=failed_users, user_attempts=user_attempts,
            enable=False, chunk_size=user_chunk_size,
        )
        result["patched_users"] = patched_u
        if had_error:
            result["partial"] = int(action.status == EnforcementActionStatus.partial)
            result["failed"] = int(action.status == EnforcementActionStatus.failed)
            return result

        # The bulk write reported success — prove it actually landed on OUR users before we zero
        # any admin limits or call this action done.
        if patched_u and await _fail_if_writes_missed(
            session, action, client, panel,
            sorted(done_users - missing_users), expect_enabled=False,
        ):
            result["failed"] = 1
            return result

        progress["phase"] = "limits"
        action.snapshot = snapshot
        flag_modified(action, "snapshot")
        await session.commit()

    # ── Phase 2: zero admin limits (parallel) ────────────────────────────────
    descendants = await _bundle(session, reseller)
    by_uuid = {d.admin_uuid: d for d in descendants}
    independent = await _independently_restricted(session, reseller, descendants)
    fully_restricted = {
        uid for uid, item in independent.items() if item.action == EnforcementActionType.disable_users
    }
    # Bottom-up (leaf → root): children lose quota first so they can't create new
    # users while the parent still has capacity.
    # `or` would treat an explicitly EMPTY admin list as "not supplied" and fall through to the
    # full descendant set. A re-assert snapshot (`reassert_enforced`) sets `admins: []` precisely
    # to mean "users only, touch no limits" — under `or` it silently re-ran the limits phase over
    # every descendant and re-captured max_users_snapshot from the already-zeroed panel, which is
    # the same shape as the M38 bug that destroyed real max_users. Presence of the KEY is the
    # signal; its emptiness is an instruction, not an absence.
    admins_planned = snapshot.get("admins")
    if admins_planned is None:
        admins_planned = [d.admin_uuid for d in descendants]
    admin_order = [u for u in reversed(admins_planned) if u not in fully_restricted]
    done_admins: set[str] = set(progress.get("admins_done") or [])
    failed_admins: dict[str, str] = dict(progress.get("admins_failed") or {})
    admin_attempts: dict[str, int] = dict(progress.get("admin_attempts") or {})
    captured_limits: dict[str, dict] = dict(progress.get("captured_limits") or {})

    patched_a, had_error = await _run_admin_limits(
        session=session, action=action, client=client, panel=panel,
        snapshot=snapshot, progress=progress,
        by_uuid=by_uuid, admin_order=admin_order,
        done_admins=done_admins, failed_admins=failed_admins,
        admin_attempts=admin_attempts, captured_limits=captured_limits,
        is_suspend=True, parallelism=admin_parallelism, independent=independent,
    )
    result["patched_admins"] = patched_a
    if had_error:
        result["partial"] = int(action.status == EnforcementActionStatus.partial)
        result["failed"] = int(action.status == EnforcementActionStatus.failed)
        return result

    # ── Finalize ─────────────────────────────────────────────────────────────
    if not done_users and not done_admins:
        action.status = EnforcementActionStatus.failed
        action.error = "enforcement did nothing"
        await session.commit()
        return {"failed": 1}

    # The last chunk isn't covered by the in-loop revert checks — re-read the DB status once
    # more so a `done` write can never overwrite a concurrent `reverted`.
    if await _current_action_status(session, action.id) == EnforcementActionStatus.reverted:
        raise _RevertedMidFlight
    # Debt can also vanish mid-run WITHOUT a queued restore (auto_restore_on_payment off, or
    # the payment landed between the head check and here) — mirror the head check: hand the
    # applied work to a restore instead of finalizing a suspension nobody owes for.
    if await _automatic_restriction_resolved(session, action, reseller):
        restore = await queue_restore(
            session, reseller, require_no_due=action.invoice_id is not None, reason="paid-mid-suspend"
        )
        if restore is None:
            action.status = EnforcementActionStatus.reverted
            await session.commit()
            return {"skipped": 1}
        return {"restore_queued": 1, "patched_users": result["patched_users"],
                "patched_admins": result["patched_admins"]}

    password_pending = password_failed = False
    if not is_reassert and admins_planned:
        enabled, lock_pw, _restore_pw = await _lockout_config(session)
        progress["password_tracking"] = True
        if enabled and lock_pw:
            progress["phase"] = "passwords"
            targets = [d for d in descendants if d.admin_uuid in admin_order]
            password_pending, password_failed = await _process_password_phase(
                session, action, panel, targets, lock_pw, locking=True,
            )
            if await _current_action_status(session, action.id) == EnforcementActionStatus.reverted:
                raise _RevertedMidFlight

    reseller.enforcement_state = EnforcementState.enforced
    # Mark the cascade: a descendant whose users were disabled and whose limits were zeroed IS
    # suspended, and the database must say so — otherwise the panel shows it «active», the storefront
    # guard lets its shop keep selling, and its own «unfreeze» could quietly re-open a branch of a
    # suspended tree. Only descendants that were actually processed are marked, and an already
    # restricted one keeps its own (frozen/enforced) state and its own recovery snapshot.
    for descendant in descendants:
        if descendant.id == reseller.id:
            continue
        if descendant.admin_uuid not in done_admins:
            continue
        if descendant.enforcement_state == EnforcementState.active:
            descendant.enforcement_state = EnforcementState.enforced
    action.status = (
        EnforcementActionStatus.partial if password_pending else
        EnforcementActionStatus.failed if password_failed else EnforcementActionStatus.done
    )
    action.error = "admin_login_lock_unverified" if password_pending or password_failed else None
    progress["phase"] = "passwords" if action.error else "done"
    action.affected_count = len(done_users - missing_users)
    # Legacy cleanup: older rows may still carry a persisted panel_user_ids cache; strip it so the row
    # doesn't hold ~100 KB of integer-ID mappings that have no audit value after completion.
    snapshot.pop("panel_user_ids", None)
    action.snapshot = snapshot
    flag_modified(action, "snapshot")

    # Every owed month of this reseller — not just `action.invoice_id` — is blocked by this one
    # suspension, so every one of them says so.
    await _stamp_invoices_enforced(session, reseller)

    await session.commit()
    log.info(
        "enforcement action=%s panel=%s status=%s users=%s limits=%s",
        action.id, panel.id, action.status.value, len(done_users - missing_users),
        len(done_admins - set(progress["admins_missing"]) - set(progress.get("admins_zero_capture") or [])),
    )
    result["partial" if password_pending else "failed" if password_failed else "done"] = 1
    return result


async def _process_restore_action(
    session: AsyncSession,
    action: EnforcementAction,
    *,
    user_chunk_size: int,
    admin_parallelism: int,
) -> dict:
    try:
        return await _restore(session, action, user_chunk_size, admin_parallelism)
    except CleanupPending:
        progress = _progress(action.snapshot)
        attempts = progress.get("cleanup_attempts", 0) + 1
        progress["cleanup_attempts"] = attempts
        action.error = "temporary_active_limit_unverified"
        action.status = (EnforcementActionStatus.failed if attempts >= _MAX_RETRIES
                         else EnforcementActionStatus.partial)
        flag_modified(action, "snapshot")
        await session.commit()
        return {action.status.value: 1}


async def _restore(
    session: AsyncSession, action: EnforcementAction, user_chunk_size: int, admin_parallelism: int,
) -> dict:
    """Process one queued restore action.

    Phase 1 — admin limits: all admins restored in parallel (bounded by admin_parallelism).
    Phase 2 — users: all remaining chunks in a loop, commit after each.
    The reseller is only flipped to active once ALL users are re-enabled — a partial
    restore leaves enforcement_state=enforced so the next trigger retries cleanly.
    """
    if action.dry_run or action.action != EnforcementActionType.restore:
        return {"skipped": 1}

    reseller = await session.get(Reseller, action.reseller_id)
    if reseller is None:
        action.status = EnforcementActionStatus.failed
        action.error = "reseller not found"
        await session.commit()
        return {"failed": 1}

    if action.snapshot is None:
        action.snapshot = {}
    snapshot = action.snapshot
    panel = await session.get(Panel, reseller.panel_id)
    if panel is None:
        action.status = EnforcementActionStatus.failed
        action.error = "panel not found"
        await session.commit()
        return {"failed": 1}
    progress = _progress(snapshot)
    client = AdminApiClient()
    capacity = RestoreCapacity(session, action, client, panel, reseller, progress)
    await capacity.recover()

    from app.services import registration_policy
    if await registration_policy.blocking(session, reseller) or (
        snapshot.get("reason") == "registration-completed"
        and await registration_policy.financial_blocking(session, reseller)
    ):
        action.status = EnforcementActionStatus.failed
        action.error = "restore held: registration or financial restriction remains"
        await session.commit()
        return {"failed": 1}
    if snapshot.get("require_no_due") and await issuance.has_enforcement_debt(session, reseller.id):
        action.status = EnforcementActionStatus.failed
        action.error = "restore canceled: reseller still has a due invoice"
        await session.commit()
        return {"failed": 1}

    if (obsolete := await _abort_if_admin_gone(session, action, client, panel, reseller)):
        # Nothing left to give back: the admin (and with it its users) is off the panel. Leaving the
        # restore pending would retry forever and keep the reseller pinned in `enforced`.
        reseller.enforcement_state = EnforcementState.active
        await session.commit()
        return obsolete

    action.status = EnforcementActionStatus.partial
    descendants = await _bundle(session, reseller)
    by_uuid = {d.admin_uuid: d for d in descendants}
    independent = await _independently_restricted(session, reseller, descendants)
    fully_restricted = {
        uid for uid, item in independent.items() if item.action == EnforcementActionType.disable_users
    }
    limits: dict[str, dict] = dict(snapshot.get("limits") or {})
    source = await session.get(EnforcementAction, snapshot["source_action_id"]) if snapshot.get(
        "source_action_id"
    ) else None
    source_snapshot = (source.snapshot or {}) if source is not None else {}
    source_progress = source_snapshot.get("progress") or {}
    unknown = set(progress.get("admins_zero_capture") or []) | set(source_progress.get("admins_zero_capture") or [])
    missing_admins = set(progress["admins_missing"])
    for uid in sorted(unknown):
        if uid in missing_admins or await _admin_is_gone(client, panel, uid):
            missing_admins.add(uid)
            unknown.remove(uid)
    admins = [
        u for u in (snapshot.get("admins") or limits)
        if u not in fully_restricted and u not in unknown and u not in missing_admins
    ]
    done_admins: set[str] = set(progress.get("admins_done") or []) | missing_admins
    failed_admins: dict[str, str] = dict(progress.get("admins_failed") or {})
    admin_attempts: dict[str, int] = dict(progress.get("admin_attempts") or {})
    captured_limits: dict[str, dict] = dict(progress.get("captured_limits") or limits)
    frozen_targets = dict(progress.get("frozen_restore_limits") or {})
    for uid in admins[:]:
        remaining_restriction = independent.get(uid)
        if remaining_restriction is None:
            continue
        mau = _freeze_active_limit(remaining_restriction, uid)
        if source_progress.get("admin_limit_sources", {}).get(uid) == "live_frozen":
            mau = (limits.get(uid) or {}).get("max_active_users", mau)
        if mau is None:
            if await _admin_is_gone(client, panel, uid):
                missing_admins.add(uid)
                done_admins.add(uid)
            else:
                unknown.add(uid)
            admins.remove(uid)
            continue
        desired = {"max_users": 0, "max_active_users": mau}
        if frozen_targets.get(uid) != desired:
            done_admins.discard(uid)
        frozen_targets[uid] = desired
        captured_limits[uid] = desired
    progress["frozen_restore_limits"] = frozen_targets
    progress["admins_done"] = sorted(done_admins)
    progress["admins_missing"] = sorted(missing_admins)
    progress["admins_zero_capture"] = sorted(unknown)
    # Old restore records can already be in the user phase with a skipped frozen child.
    if any(uid in frozen_targets and uid not in done_admins for uid in admins):
        progress["phase"] = "limits"

    result: dict = {"restored_users": 0, "restored_admins": 0}

    # ── Phase 1: restore admin limits (parallel) ─────────────────────────────
    if progress.get("phase") == "limits":
        patched_a, had_error = await _run_admin_limits(
            session=session, action=action, client=client, panel=panel,
            snapshot=snapshot, progress=progress,
            by_uuid=by_uuid, admin_order=admins,
            done_admins=done_admins, failed_admins=failed_admins,
            admin_attempts=admin_attempts, captured_limits=captured_limits,
            is_suspend=False, parallelism=admin_parallelism,
        )
        result["restored_admins"] = patched_a
        if had_error:
            result["partial"] = int(action.status == EnforcementActionStatus.partial)
            result["failed"] = int(action.status == EnforcementActionStatus.failed)
            return result

        progress["phase"] = "users"
        action.snapshot = snapshot
        flag_modified(action, "snapshot")
        await session.commit()

    # ── Phase 2: re-enable users ──────────────────────────────────────────────
    capacity.eligible = {
        uid: by_uuid[uid] for uid in admins
        if uid in by_uuid and uid in done_admins and uid not in independent
    }
    client.activation_capacity = capacity.for_batch
    users_map: dict[str, str] = dict(snapshot.get("users") or {})
    done_users: set[str] = set(progress.get("users_done") or [])
    missing_users: set[str] = set(progress.get("users_missing") or [])
    failed_users: dict[str, str] = dict(progress.get("users_failed") or {})
    user_attempts: dict[str, int] = dict(progress.get("user_attempts") or {})

    patched_u, had_error = await _run_user_chunks(
        session=session, action=action, client=client, panel=panel,
        snapshot=snapshot, progress=progress,
        users_map=users_map, done_users=done_users, missing_users=missing_users,
        failed_users=failed_users, user_attempts=user_attempts,
        enable=True, chunk_size=user_chunk_size, blocked_owners=fully_restricted,
    )
    result["restored_users"] = patched_u
    if had_error:
        result["partial"] = int(action.status == EnforcementActionStatus.partial)
        result["failed"] = int(action.status == EnforcementActionStatus.failed)
        return result
    restored_users = done_users - missing_users - set(progress.get("users_policy_skipped") or [])

    # Prove the re-enable actually landed on OUR users before declaring the reseller active —
    # a silent miss here would leave a paying customer's users offline while we report success.
    if patched_u and await _fail_if_writes_missed(
        session, action, client, panel,
        sorted(restored_users), expect_enabled=True,
    ):
        result["failed"] = 1
        return result

    password_pending = password_failed = False
    enabled, _lock_pw, restore_pw = await _lockout_config(session)
    if "password_targets" in snapshot:
        selected = set(snapshot["password_targets"])
    elif source_progress.get("password_tracking") or "password_lock_intent" in source_progress:
        selected = set(source_progress.get("password_lock_intent") or [])
    elif source is not None and (source.action == EnforcementActionType.freeze or _is_reassert(source)):
        selected = set()
    elif enabled and not progress.get("password_restored"):
        # Historical suspensions recorded a single lock flag, without a target ledger.
        # Legacy failed restores already know exactly which account needs reconciliation.
        selected = set(progress.get("password_admins_failed") or [d.admin_uuid for d in descendants])
    else:
        selected = set()
    targets = [d for d in descendants if d.admin_uuid in selected and d.admin_uuid not in fully_restricted]
    if targets:
        password_pending, password_failed = await _process_password_phase(
            session, action, panel, targets, restore_pw, locking=False,
        )
    progress["password_restored"] = not password_pending and not password_failed

    if await registration_policy.blocking(session, reseller):
        action.status = EnforcementActionStatus.failed
        action.error = "restore held: registration deadline expired during restore"
        await session.commit()
        return {"failed": 1}
    # ── Finalize ─────────────────────────────────────────────────────────────
    reseller.enforcement_state = EnforcementState.active
    for descendant in descendants:
        # Keep the recovery snapshot of an independently frozen/suspended descendant — it was
        # NOT restored above and still needs its snapshot to be lifted by its own action.
        restriction = independent.get(descendant.admin_uuid)
        if restriction is not None:
            if (restriction.action == EnforcementActionType.freeze
                    and restriction.reseller_id != descendant.id
                    and descendant.enforcement_state == EnforcementState.enforced):
                descendant.enforcement_state = EnforcementState.active
            continue
        # Clear the recovery snapshot ONLY for admins whose limits this restore actually re-applied.
        # Clearing it unconditionally destroyed the real max_users of every admin a restore had not
        # touched (the source carried no limits) — after which the next suspend captured the panel's
        # zero as the "real" limit and every later restore handed back 0. The snapshot is the last
        # copy of that number: keep it until it has demonstrably been put back.
        if (descendant.admin_uuid in done_admins
                and descendant.admin_uuid not in set(progress["admins_missing"])):
            descendant.max_users_snapshot = None
            descendant.max_active_users_snapshot = None
        if descendant.admin_uuid not in set(admins) | unknown:
            continue
        # Suspended-by-cascade descendants go back to `active` with the root (see the suspend
        # finalize). An independently restricted one was skipped above and keeps its own state.
        if descendant.id != reseller.id:
            descendant.enforcement_state = EnforcementState.active

    await _unstamp_invoices_enforced(session, reseller)

    source_id = snapshot.get("source_action_id")
    if source_id:
        src = await session.get(EnforcementAction, int(source_id))
        if src is not None:
            src.status = EnforcementActionStatus.reverted
    # Re-asserts folded into this restore are spent too — leaving them `done` would let one become
    # the source of a later restore, which is exactly the users-only-source failure being fixed.
    for absorbed_id in snapshot.get("absorbed_action_ids") or []:
        absorbed = await session.get(EnforcementAction, int(absorbed_id))
        if absorbed is not None and absorbed.status != EnforcementActionStatus.reverted:
            absorbed.status = EnforcementActionStatus.reverted

    action.status = (
        EnforcementActionStatus.partial if password_pending else
        EnforcementActionStatus.failed if password_failed else EnforcementActionStatus.done
    )
    action.error = "admin_login_restore_unverified" if password_pending or password_failed else None
    progress["phase"] = "passwords" if action.error else "done"
    action.affected_count = len(restored_users)
    snapshot.pop("panel_user_ids", None)
    action.snapshot = snapshot
    flag_modified(action, "snapshot")
    await session.commit()
    log.info(
        "enforcement action=%s panel=%s status=%s users=%s limits=%s",
        action.id, panel.id, action.status.value, len(restored_users),
        len(done_admins - set(progress["admins_missing"])),
    )
    result["partial" if password_pending else "failed" if password_failed else "done"] = 1
    return result


async def _process_freeze_action(
    session: AsyncSession, action: EnforcementAction, *, admin_parallelism: int
) -> dict:
    """Process one queued «freeze» (limits-only) action: zero the subtree's max_users (keep
    max_active_users → existing users stay ONLINE), then mark the reseller `frozen`. No user phase.
    Resumable: admin progress is committed so a restart resumes with only the unfinished admins."""
    if action.dry_run or action.action != EnforcementActionType.freeze:
        return {"skipped": 1}
    if action.status == EnforcementActionStatus.done:
        return {"done": 1}

    reseller = await session.get(Reseller, action.reseller_id)
    if reseller is None:
        action.status = EnforcementActionStatus.failed
        action.error = "reseller not found"
        await session.commit()
        return {"failed": 1}
    if reseller.enforcement_state == EnforcementState.enforced:
        # A full suspension already covers (and supersedes) a freeze — nothing to do.
        action.status = EnforcementActionStatus.done
        await session.commit()
        return {"done": 1}

    panel = await session.get(Panel, reseller.panel_id)
    if panel is None:
        action.status = EnforcementActionStatus.failed
        action.error = "panel not found"
        await session.commit()
        return {"failed": 1}

    snapshot = action.snapshot or {}
    progress = _progress(snapshot)
    client = AdminApiClient()

    if (obsolete := await _abort_if_admin_gone(session, action, client, panel, reseller)):
        return obsolete

    descendants = await _bundle(session, reseller)
    by_uuid = {d.admin_uuid: d for d in descendants}
    # Bottom-up (leaf → root) so a child loses new-user capacity before its parent.
    admin_order = list(reversed(snapshot.get("admins") or [d.admin_uuid for d in descendants]))
    done_admins: set[str] = set(progress.get("admins_done") or [])
    failed_admins: dict[str, str] = dict(progress.get("admins_failed") or {})
    admin_attempts: dict[str, int] = dict(progress.get("admin_attempts") or {})
    captured_limits: dict[str, dict] = dict(progress.get("captured_limits") or {})

    action.status = EnforcementActionStatus.partial
    flag_modified(action, "snapshot")
    await session.commit()

    patched_a, had_error = await _run_admin_limits(
        session=session, action=action, client=client, panel=panel,
        snapshot=snapshot, progress=progress,
        by_uuid=by_uuid, admin_order=admin_order,
        done_admins=done_admins, failed_admins=failed_admins,
        admin_attempts=admin_attempts, captured_limits=captured_limits,
        is_suspend=True, freeze=True, parallelism=admin_parallelism,
    )
    result = _empty_queue_result()
    result["patched_admins"] = patched_a
    if had_error:
        result["partial"] = int(action.status == EnforcementActionStatus.partial)
        result["failed"] = int(action.status == EnforcementActionStatus.failed)
        return result

    # An unfreeze (queue_restore) can revert this action while the limit writes were flying —
    # never overwrite `reverted` with `done` (see _RevertedMidFlight).
    if await _current_action_status(session, action.id) == EnforcementActionStatus.reverted:
        raise _RevertedMidFlight

    reseller.enforcement_state = EnforcementState.frozen
    action.status = EnforcementActionStatus.done
    action.error = None
    progress["phase"] = "done"
    action.affected_count = len(done_admins)
    action.snapshot = snapshot
    flag_modified(action, "snapshot")
    await session.commit()
    log.info(
        "Freeze done for reseller %s: %d admins capped to max_users=0", reseller.name, len(done_admins)
    )
    result["done"] = 1
    return result


async def queue_admin_deletion(session: AsyncSession, reseller: Reseller) -> EnforcementAction:
    """Queue a CASCADE deletion of a reseller (admin) + its whole sub-tree from the panel and our
    DB. Always live (dry_run=False) — it's an explicit, confirmation-gated owner action, not the
    automatic dunning path. Refuses the panel owner / an `is_owner` reseller. Idempotent: returns
    an existing not-yet-finished delete action for the same reseller if one is queued."""
    if getattr(reseller, "is_owner", False):
        raise ValueError("cannot delete the panel owner")
    panel = await session.get(Panel, reseller.panel_id)
    if panel is not None and reseller.admin_uuid and panel.owner_uuid and \
            reseller.admin_uuid.lower() == str(panel.owner_uuid).lower():
        raise ValueError("cannot delete the panel owner")

    existing = (
        await session.execute(
            select(EnforcementAction).where(
                EnforcementAction.reseller_id == reseller.id,
                EnforcementAction.action == EnforcementActionType.delete_admin,
                EnforcementAction.status.in_(
                    [EnforcementActionStatus.planned, EnforcementActionStatus.partial]
                ),
            ).limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    descendants = await _bundle(session, reseller)
    snapshot: dict = {
        "panel_id": reseller.panel_id,
        "root_uuid": reseller.admin_uuid,
        "admins": [d.admin_uuid for d in descendants],
        "deleted_users": 0,
    }
    _progress(snapshot)
    snapshot["progress"]["phase"] = "users"
    action = EnforcementAction(
        reseller_id=reseller.id,
        action=EnforcementActionType.delete_admin,
        dry_run=False,
        affected_count=0,
        snapshot=snapshot,
        status=EnforcementActionStatus.planned,
    )
    session.add(action)
    await session.commit()
    log.info("queued cascade delete for reseller %s (%d admins in subtree)",
             reseller.name, len(descendants))
    return action


async def _process_delete_action(
    session: AsyncSession, action: EnforcementAction, *, user_chunk_size: int
) -> dict:
    """Resumable cascade deletion: (1) delete the subtree's users on the panel in bounded chunks
    via the native bulk delete (one quick_apply per batch) and drop their DB rows as we go; then
    (2) delete the subtree's admins on the panel DEEPEST FIRST (Hiddify does NOT cascade
    sub-admins — see `_delete_order`); then (3) purge the subtree from our DB (ledger kept).
    Progress phase is committed so a restart resumes mid-cascade."""
    result = _empty_queue_result()
    snapshot = action.snapshot or {}
    progress = _progress(snapshot)
    reseller = await session.get(Reseller, action.reseller_id)
    if reseller is None:
        # DB rows already gone (purge done) → finalize.
        action.status = EnforcementActionStatus.done
        progress["phase"] = "done"
        flag_modified(action, "snapshot")
        await session.commit()
        result["done"] = 1
        return result
    panel = await session.get(Panel, reseller.panel_id)
    if panel is None:
        action.status = EnforcementActionStatus.failed
        action.error = "panel not found"
        await session.commit()
        result["failed"] = 1
        return result

    # Deletion is unrecoverable, so an action must never widen past what the owner confirmed. A
    # queued cascade can sit for days (panel down, retries), and in that time the reseller may have
    # created new sub-admins — whose users this action would silently destroy. If the subtree grew,
    # stop and hand it back to the owner to re-confirm instead.
    planned_admins = {u for u in (snapshot.get("admins") or []) if u}
    if planned_admins:
        grown = sorted(
            {d.admin_uuid for d in await _bundle(session, reseller) if d.admin_uuid}
            - planned_admins
        )
        if grown:
            action.status = EnforcementActionStatus.failed
            action.error = (
                "subtree changed after this deletion was confirmed — "
                f"{len(grown)} new sub-admin(s) appeared: {', '.join(grown[:10])}. "
                "Nothing was deleted; re-queue the deletion to include them."
            )[:1000]
            await session.commit()
            result["failed"] = 1
            return result

    client = AdminApiClient()
    chunk = max(1, int(user_chunk_size or 500))

    # ---- Phase 1: delete the subtree's users on the panel (bounded, resumable) ----
    if progress.get("phase", "users") == "users":
        descendants = await _bundle(session, reseller)
        admin_uuids_lower = [(d.admin_uuid or "").lower() for d in descendants]
        deleted_total = int(progress.get("deleted_users") or snapshot.get("deleted_users") or 0)
        sem = asyncio.Semaphore(_ID_LOOKUP_CONCURRENCY)
        while True:
            batch = (
                await session.execute(
                    select(EndUserSnapshot).where(
                        EndUserSnapshot.panel_id == panel.id,
                        func.lower(EndUserSnapshot.added_by_uuid).in_(admin_uuids_lower),
                    ).limit(chunk)
                )
            ).scalars().all()
            if not batch:
                break

            async def _resolve(row):  # noqa: ANN001, ANN202
                # ALWAYS resolve fresh — never reuse the durable `panel_user_id`. Hiddify renumbers
                # user ids on a panel restore/re-import, so a stale id can point at another
                # reseller's user. Here that would DELETE the wrong user (unrecoverable), so this
                # path must never trade correctness for a saved lookup. See _run_user_chunks.
                # Resolve AS THE OWNING ADMIN too: the panel then 404s a user that is not theirs,
                # so a row whose ownership drifted since our last sync is skipped rather than
                # deleted out of somebody else's account.
                async with sem:
                    try:
                        return row, await client.get_user_id(
                            panel, row.user_uuid, api_key=row.added_by_uuid or None), None
                    except Exception as exc:  # noqa: BLE001
                        return row, None, str(exc)[:200]

            resolved = await asyncio.gather(*[_resolve(r) for r in batch])
            # Deletes are grouped per owning admin and sent under THAT admin's key, so Hiddify
            # confines each batch to their own users (see _user_bulk_action).
            ids_by_owner: dict[str, list[int]] = {}
            removable_uuids: list[str] = []  # rows safe to drop from our DB this chunk
            last_err: str | None = None
            for row, uid, err in resolved:
                if err is not None:
                    last_err = err
                    continue          # transient lookup error → leave for retry
                if uid is not None:
                    ids_by_owner.setdefault(row.added_by_uuid or "", []).append(uid)
                removable_uuids.append(row.user_uuid)   # resolved OR 404 (absent) → removable
            ids_on_panel = [i for ids in ids_by_owner.values() for i in ids]

            if not removable_uuids:
                # Whole batch errored (panel down) → stop; the worker retries next tick.
                action.error = f"user id lookup failed (will retry): {last_err or ''}"
                action.status = EnforcementActionStatus.partial
                snapshot["deleted_users"] = deleted_total
                progress["deleted_users"] = deleted_total
                action.affected_count = deleted_total
                flag_modified(action, "snapshot")
                await session.commit()
                result["partial"] = 1
                result["failed_users"] = len(batch)
                return result

            try:
                for owner_uuid, owned_ids in ids_by_owner.items():
                    await client.bulk_delete_users(
                        panel, owned_ids, api_key=owner_uuid or None)
            except Exception as exc:  # noqa: BLE001
                action.error = f"bulk delete failed (will retry): {str(exc)[:300]}"
                action.status = EnforcementActionStatus.partial
                snapshot["deleted_users"] = deleted_total
                progress["deleted_users"] = deleted_total
                flag_modified(action, "snapshot")
                await session.commit()
                result["partial"] = 1
                return result

            # VERIFY before we forget who they were. The panel answers 200 for a bulk action even
            # when the rowids matched nobody we meant, and the very next statements delete our own
            # snapshot rows — i.e. the evidence needed to notice. Deletion is unrecoverable, so this
            # path (unlike suspend/restore) must never take success on trust. A user that is really
            # gone reads back as absent (get_user_id → None).
            if ids_on_panel:
                still_present = 0
                for uu in removable_uuids[: max(1, len(removable_uuids) // 20)][:20]:
                    try:
                        if await client.get_user_id(panel, uu) is not None:
                            still_present += 1
                    except Exception:  # noqa: BLE001 — a flaky read must not fail the action alone
                        continue
                if still_present >= 2:
                    action.status = EnforcementActionStatus.failed
                    action.error = (
                        f"delete verification failed: {still_present} sampled users still exist on "
                        "the panel after the bulk delete. The panel's user ids may have been "
                        "renumbered; refusing to drop local records."
                    )
                    log.error("cascade delete verification failed for action %s", action.id)
                    snapshot["deleted_users"] = deleted_total
                    progress["deleted_users"] = deleted_total
                    flag_modified(action, "snapshot")
                    await session.commit()
                    result["failed"] = 1
                    return result

            # Drop the just-deleted (or absent) users from our DB so the next batch shrinks.
            await session.execute(
                _sa_delete(UsageMeter).where(
                    UsageMeter.panel_id == panel.id, UsageMeter.user_uuid.in_(removable_uuids)
                )
            )
            await session.execute(
                _sa_delete(UsageMeterEvent).where(
                    UsageMeterEvent.panel_id == panel.id,
                    UsageMeterEvent.user_uuid.in_(removable_uuids),
                )
            )
            await session.execute(
                _sa_delete(EndUserSnapshot).where(
                    EndUserSnapshot.panel_id == panel.id,
                    EndUserSnapshot.user_uuid.in_(removable_uuids),
                )
            )
            deleted_total += len(removable_uuids)
            snapshot["deleted_users"] = deleted_total
            progress["deleted_users"] = deleted_total
            action.affected_count = deleted_total
            action.error = None
            flag_modified(action, "snapshot")
            await session.commit()
            result["patched_users"] += len(removable_uuids)
        progress["phase"] = "panel_admin"
        flag_modified(action, "snapshot")
        await session.commit()

    # ---- Phase 2: delete the subtree's admins on the panel, DEEPEST FIRST ----
    # Hiddify does not cascade sub-admins (see _delete_order): deleting only the root fails with
    # MySQL 1451 forever while any child still references it.
    if progress.get("phase") == "panel_admin":
        descendants = await _bundle(session, reseller)   # fresh: the subtree can have changed
        done_admins: set[str] = set(progress.get("admins_done") or [])
        failed_admins: dict[str, str] = dict(progress.get("admins_failed") or {})
        admin_attempts: dict[str, int] = dict(progress.get("admin_attempts") or {})
        any_hard_fail = False

        for admin_uuid in _delete_order(descendants):
            if admin_uuid in done_admins:
                continue
            try:
                # 404 (already gone) is tolerated by the client → idempotent across retries.
                await client.delete_admin(panel, admin_uuid)
            except Exception as exc:  # noqa: BLE001
                admin_attempts[admin_uuid] = admin_attempts.get(admin_uuid, 0) + 1
                failed_admins[admin_uuid] = str(exc)[:300]
                if admin_attempts[admin_uuid] >= _MAX_RETRIES:
                    any_hard_fail = True
                # A child that refuses to die blocks its parent too (that is the whole point of
                # the ordering) — stop here rather than burning calls that cannot succeed.
                break
            done_admins.add(admin_uuid)
            failed_admins.pop(admin_uuid, None)
            admin_attempts.pop(admin_uuid, None)

        progress["admins_done"] = sorted(done_admins)
        progress["admins_failed"] = failed_admins
        progress["admin_attempts"] = admin_attempts

        if any_hard_fail:
            action.status = EnforcementActionStatus.failed
            action.error = (
                f"cascade delete failed for admin(s): {', '.join(list(failed_admins)[:10])} — "
                f"{next(iter(failed_admins.values()), '')}"
            )[:1000]
            flag_modified(action, "snapshot")
            await session.commit()
            result["failed"] = 1
            return result
        if failed_admins:
            action.status = EnforcementActionStatus.partial
            action.error = f"{len(failed_admins)} admin delete failure(s), will retry"
            flag_modified(action, "snapshot")
            await session.commit()
            result["partial"] = 1
            return result

        result["patched_admins"] += len(done_admins)
        progress["phase"] = "db"
        action.error = None
        flag_modified(action, "snapshot")
        await session.commit()

    # ---- Phase 3: purge the subtree from our DB (financial ledger kept) ----
    if progress.get("phase") == "db":
        descendants = await _bundle(session, reseller)
        purge_ids = [d.id for d in descendants]
        purge_uuids = [d.admin_uuid for d in descendants]
        # Mark done FIRST while the action row is still valid: purging deletes the reseller, and
        # the action's reseller_id FK is ondelete=CASCADE, so the action row itself disappears on
        # Postgres once we purge — we must not try to update it afterwards.
        progress["phase"] = "done"
        action.status = EnforcementActionStatus.done
        flag_modified(action, "snapshot")
        await session.commit()
        try:
            from app.services import reseller_purge

            await reseller_purge.purge_subtree(
                session, panel_id=panel.id, reseller_ids=purge_ids, admin_uuids=purge_uuids,
            )
        except Exception:  # noqa: BLE001
            # Panel deletion already succeeded; the DB rows are now "absent" and get cleaned by
            # the daily prune / re-running the tool. Don't fail the action over a DB-purge hiccup.
            log.warning("cascade DB purge failed for reseller %s", action.reseller_id, exc_info=True)
        result["done"] = 1
    return result


def _empty_queue_result() -> dict:
    return {
        "picked": 0,
        "done": 0, "partial": 0, "failed": 0, "skipped": 0,
        "patched_users": 0, "failed_users": 0, "patched_admins": 0,
        "restored_users": 0, "restored_admins": 0, "restore_queued": 0,
        "reverted_midflight": 0, "obsolete": 0,
    }


def _retry_due():
    deadline = EnforcementAction.snapshot["progress"]["retry_not_before"].as_integer()
    return or_(deadline.is_(None), deadline <= int(dt.datetime.now(dt.timezone.utc).timestamp()))


async def _schedule_retry(session: AsyncSession, action: EnforcementAction) -> None:
    snapshot = action.snapshot or {}
    progress = _progress(snapshot)
    attempts = [
        n for key in ("user_attempts", "admin_attempts", "password_admin_attempts")
        for n in (progress.get(key) or {}).values()
    ]
    if not attempts:
        return
    delay = min(30 * 60, 5 * 60 * 2 ** (min(max(attempts), _MAX_RETRIES) - 1))
    progress["retry_not_before"] = int(dt.datetime.now(dt.timezone.utc).timestamp() + delay * (1 + random.random() / 5))
    action.snapshot = snapshot
    flag_modified(action, "snapshot")
    await session.commit()


_PENDING_ACTION_FILTER = (
    EnforcementAction.action.in_(
        [
            EnforcementActionType.disable_users,
            EnforcementActionType.restore,
            EnforcementActionType.delete_admin,
            EnforcementActionType.freeze,
        ]
    ),
    EnforcementAction.dry_run.is_(False),
    EnforcementAction.status.in_(
        [EnforcementActionStatus.planned, EnforcementActionStatus.partial]
    ),
)


async def _process_panel_queue(
    session: AsyncSession, panel_id: int, *, limit: int, chunk: int, para: int
) -> dict:
    from app.services.panel_maintenance import PanelMaintenanceError, panel_operation

    panel = await session.get(Panel, panel_id, populate_existing=True)
    try:
        async with panel_operation(panel, session):
            return await _process_panel_queue_ready(session, panel_id, limit=limit, chunk=chunk, para=para)
    except PanelMaintenanceError:
        return _empty_queue_result()  # No action/retry budget was consumed.


async def _process_panel_queue_ready(
    session: AsyncSession, panel_id: int, *, limit: int, chunk: int, para: int
) -> dict:
    """Process up to `limit` pending actions for ONE panel, sequentially (restores first), on a
    dedicated session. One lane per panel; lanes run concurrently (see process_enforcement_queue).
    Each panel is processed serially so we never hammer a single panel's API in parallel."""
    actions = (
        await session.execute(
            select(EnforcementAction)
            .where(
                *_PENDING_ACTION_FILTER,
                _retry_due(),
                # Scope to this panel only. A scalar subquery keeps the row-lock on
                # EnforcementAction (not the joined Reseller rows).
                EnforcementAction.reseller_id.in_(
                    select(Reseller.id).where(Reseller.panel_id == panel_id)
                ),
            )
            .order_by(
                # Restores first so paying customers are un-blocked before new suspensions run.
                case(
                    (EnforcementAction.action == EnforcementActionType.restore, 0),
                    else_=1,
                ),
                EnforcementAction.created_at,
                EnforcementAction.id,
            )
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
    ).scalars().all()

    result = _empty_queue_result()
    result["picked"] = len(actions)
    for action in actions:
        action_id = action.id  # read while fresh — a rollback below expires the object
        try:
            if action.action == EnforcementActionType.restore:
                step = await _process_restore_action(
                    session, action, user_chunk_size=chunk, admin_parallelism=para,
                )
            elif action.action == EnforcementActionType.delete_admin:
                step = await _process_delete_action(session, action, user_chunk_size=chunk)
            elif action.action == EnforcementActionType.freeze:
                step = await _process_freeze_action(session, action, admin_parallelism=para)
            else:
                step = await _process_enforcement_action(
                    session, action, user_chunk_size=chunk, admin_parallelism=para,
                )
        except _RevertedMidFlight:
            # A payment/defer reverted this suspend/freeze while its chunks were flying.
            # Never write status/snapshot over the `reverted` row; hand the chunks that
            # landed after the restore's copy over to that pending restore instead.
            await session.rollback()
            await _merge_into_pending_restore(session, action_id)
            step = {"skipped": 1, "reverted_midflight": 1}
        # A hard failure (exhausted retries) is no longer silent: ping the owner so a stuck
        # suspension/restore is visible instead of leaving debt uncollected.
        progress = ((action.snapshot or {}).get("progress") or {}) if not step.get("reverted_midflight") else {}
        if step.get("failed") or (step.get("done") and progress.get("admins_zero_capture")):
            await _notify_owner_failed(session, action)
        elif step.get("obsolete"):
            await _notify_owner_obsolete(session, action)
        elif step.get("partial") and action.action != EnforcementActionType.delete_admin:
            await _schedule_retry(session, action)
        for key in result:
            if key != "picked":
                result[key] += int(step.get(key, 0) or 0)
    return result


async def process_enforcement_queue(
    session: AsyncSession,
    *,
    action_limit: int | None = None,
    user_chunk_size: int | None = None,
    admin_chunk_size: int | None = None,
) -> dict:
    """Process pending enforcement/restore actions, **one lane per panel running in parallel** so
    suspensions/restores on different panels progress simultaneously instead of one-at-a-time.

    Each panel lane gets its OWN session (an AsyncSession is not concurrency-safe) and processes up
    to `enforcement_action_batch_limit` of that panel's actions sequentially (restores first). The
    number of panels processed concurrently is bounded by `enforcement_panel_concurrency`. Per-action
    chunking/resumability is unchanged, so a large reseller still resumes across ticks — now without
    blocking other panels. `admin_chunk_size` bounds concurrent admin-limit calls within one action.
    """
    cfg = await settings_service.get_many(
        session,
        [
            "enforcement_action_batch_limit",
            "enforcement_user_chunk_size",
            "enforcement_admin_chunk_size",
            "enforcement_panel_concurrency",
        ],
    )
    limit = max(1, int(action_limit or cfg.get("enforcement_action_batch_limit") or 1))
    chunk = max(1, int(user_chunk_size or cfg.get("enforcement_user_chunk_size") or 500))
    para = max(1, int(admin_chunk_size or cfg.get("enforcement_admin_chunk_size") or 10))
    panel_para = max(1, int(cfg.get("enforcement_panel_concurrency") or 20))

    # Each lane needs its OWN session (an AsyncSession is NOT safe to share across tasks). Derive the
    # factory from the caller's bind so it uses the same engine in production AND in tests; fall back
    # to the app-wide SessionLocal if the session isn't engine-bound.
    bind = session.bind
    lane_factory = (
        async_sessionmaker(bind, expire_on_commit=False, autoflush=False) if bind is not None
        else SessionLocal
    )

    # Serialize WHOLE queue runs: the per-row FOR UPDATE skip_locked evaporates at the first
    # mid-action commit, so a manual «اجرای صف» overlapping the 5-min scheduler tick could
    # re-pick a partial action and (worst case) re-capture already-zeroed limits into the
    # restore snapshot (the M38 restore-zeros class). A transaction-level advisory lock on a
    # DEDICATED session (its transaction stays open for the whole run; xact locks would die
    # at the first chunk commit on a shared session) makes runs mutually exclusive; the loser
    # returns an "already_running" result instead of double-processing. No-op on SQLite.
    lock_session = None
    try:
        sync_bind = session.get_bind()
    except Exception:  # noqa: BLE001 — unbound session (tests) → skip locking
        sync_bind = None
    if sync_bind is not None and getattr(sync_bind.dialect, "name", "") == "postgresql":
        lock_session = lane_factory()
        got = (
            await lock_session.execute(
                text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _QUEUE_LOCK_KEY}
            )
        ).scalar()
        if not got:
            await lock_session.close()
            agg = _empty_queue_result()
            agg["panels"] = 0
            agg["already_running"] = 1
            return agg

    try:
        # Retention of terminal enforcement_action rows (incl. their large JSON snapshots) is
        # handled centrally by the daily maintenance job — see app.services.maintenance.
        panel_ids = list((
            await session.execute(
                select(Reseller.panel_id)
                .join(EnforcementAction, EnforcementAction.reseller_id == Reseller.id)
                .where(*_PENDING_ACTION_FILTER, _retry_due())
                .distinct()
            )
        ).scalars().all())
        panel_ids = [p for p in panel_ids if p is not None]

        agg = _empty_queue_result()
        agg["panels"] = len(panel_ids)
        if not panel_ids:
            return agg

        sem = asyncio.Semaphore(panel_para)

        async def _lane(pid: int) -> dict:
            async with sem:
                try:
                    async with lane_factory() as lane_session:
                        return await _process_panel_queue(
                            lane_session, pid, limit=limit, chunk=chunk, para=para
                        )
                except Exception:  # noqa: BLE001 — one panel's failure must not abort the others
                    log.exception("enforcement queue lane failed for panel %s", pid)
                    return {}

        steps = await asyncio.gather(*[_lane(pid) for pid in panel_ids])
        for step in steps:
            for key, val in step.items():
                agg[key] = agg.get(key, 0) + int(val or 0)
        return agg
    finally:
        if lock_session is not None:
            await lock_session.rollback()
            await lock_session.close()


# ── public API (thin wrappers) ───────────────────────────────────────────────

async def enforce_reseller(
    session: AsyncSession,
    reseller: Reseller,
    *,
    dry_run: bool | None = None,
    invoice_id: int | None = None,
) -> EnforcementAction:
    """Queue a suspension so API and bot requests never wait for panel writes."""
    return await queue_enforcement(
        session, reseller, invoice_id=invoice_id, dry_run=dry_run
    )


async def freeze_reseller(
    session: AsyncSession, reseller: Reseller
) -> EnforcementAction | None:
    """Queue a limits-only freeze (block new-user creation; existing users stay online). Returns None
    if the reseller isn't `active` (already frozen/enforced)."""
    return await queue_freeze(session, reseller)
