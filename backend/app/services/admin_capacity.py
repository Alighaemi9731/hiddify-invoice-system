"""Current capacity counts and Hiddify admin quota changes."""
from __future__ import annotations

import logging
from collections import defaultdict
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CapacityChange, EndUserSnapshot, Panel, Reseller
from app.services.invoice_engine import build_children_map
from app.services.job_lock import session_lock
from app.services.panel_client.admin_api import AdminApiClient
from app.services.presence import snapshot_present_filter

log = logging.getLogger("admin_capacity")


def _subtree_counts(
    nodes: list, own_total: dict[tuple[int, str], int],
    own_active: dict[tuple[int, str], int], panel_id: int,
) -> tuple[dict[str, int], dict[str, int]]:
    """Memoized post-order sums of (own + ALL descendants) per node, keyed by lowercased uuid.
    Cycle-safe (a back-edge counts own-only and stops). O(n) — each node's subtree is computed once."""
    children = build_children_map(nodes)
    memo_t: dict[str, int] = {}
    memo_a: dict[str, int] = {}
    visiting: set[str] = set()

    def dfs(u: str) -> tuple[int, int]:
        if u in memo_t:
            return memo_t[u], memo_a[u]
        if u in visiting:  # pathological cycle → count this node's own users only, don't recurse
            return own_total.get((panel_id, u), 0), own_active.get((panel_id, u), 0)
        visiting.add(u)
        t = own_total.get((panel_id, u), 0)
        a = own_active.get((panel_id, u), 0)
        for c in children.get(u, []):
            ct, ca = dfs(c.admin_uuid)
            t += ct
            a += ca
        visiting.discard(u)
        memo_t[u] = t
        memo_a[u] = a
        return t, a

    for n in nodes:
        dfs(n.admin_uuid)
    return memo_t, memo_a


async def user_counts(
    session: AsyncSession, panel_ids: set[int] | None = None,
) -> dict[tuple[int, str], tuple[int, int]]:
    """Return (present, active) users for each admin and its entire subtree.

    Match UUIDs case-insensitively within each panel, and exclude retained history.
    Disabled or expired users still occupy a slot while present.
    """
    if panel_ids is not None and not panel_ids:
        return {}

    creator = func.lower(EndUserSnapshot.added_by_uuid)
    counts_query = (
        select(
            EndUserSnapshot.panel_id,
            creator,
            func.count(EndUserSnapshot.id),
            func.count(EndUserSnapshot.id).filter(
                EndUserSnapshot.enable.is_(True), EndUserSnapshot.is_active.is_(True),
            ),
        )
        .join(Panel, Panel.id == EndUserSnapshot.panel_id)
        .where(EndUserSnapshot.added_by_uuid.is_not(None), snapshot_present_filter())
        .group_by(EndUserSnapshot.panel_id, creator)
    )
    nodes_query = select(Reseller.panel_id, Reseller.admin_uuid, Reseller.parent_admin_uuid)
    if panel_ids is not None:
        counts_query = counts_query.where(EndUserSnapshot.panel_id.in_(panel_ids))
        nodes_query = nodes_query.where(Reseller.panel_id.in_(panel_ids))

    own_total: dict[tuple[int, str], int] = {}
    own_active: dict[tuple[int, str], int] = {}
    for panel_id, uuid, total, active in (await session.execute(counts_query)).all():
        own_total[(panel_id, uuid)] = total
        own_active[(panel_id, uuid)] = active

    nodes_by_panel: dict[int, list[SimpleNamespace]] = defaultdict(list)
    originals_by_panel: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for panel_id, uuid, parent in (await session.execute(nodes_query)).all():
        lower_uuid = uuid.lower()
        nodes_by_panel[panel_id].append(SimpleNamespace(
            admin_uuid=lower_uuid, parent_admin_uuid=parent.lower() if parent else None,
        ))
        originals_by_panel[panel_id].append((uuid, lower_uuid))

    out: dict[tuple[int, str], tuple[int, int]] = {}
    for panel_id, nodes in nodes_by_panel.items():
        total, active = _subtree_counts(nodes, own_total, own_active, panel_id)
        for uuid, lower_uuid in originals_by_panel[panel_id]:
            out[(panel_id, uuid)] = (total[lower_uuid], active[lower_uuid])
    return out


async def _authorized_key(session: AsyncSession, panel: Panel | None, reseller: Reseller) -> str:
    if panel is None or reseller.panel_id != panel.id or reseller.admin_uuid.lower() == panel.owner_uuid.lower():
        raise RuntimeError("Invalid admin capacity target")
    # Local caller authorization happens in owner/portal handlers. Verify the live parent
    # before owner-key fallback so a moved sub-admin cannot be edited through a stale portal link.
    current = await AdminApiClient().get_admin(panel, reseller.admin_uuid, api_key=panel.owner_uuid)
    if current is None or (current.get("parent_admin_uuid") or "").lower() != (reseller.parent_admin_uuid or "").lower():
        raise RuntimeError("Admin parent changed; sync before changing capacity")
    return panel.owner_uuid


def capacity_lock_key(reseller_id: int) -> int:
    return 3_720_000_000 + reseller_id


async def bump_limits(
    session: AsyncSession, reseller: Reseller, amount: int, *, request_key: str | None = None,
) -> tuple[int, int]:
    if not 0 < amount <= 5000 or (request_key is not None and not 0 < len(request_key) <= 128):
        raise ValueError("درخواست افزایش ظرفیت معتبر نیست.")
    key = request_key or uuid4().hex
    async with session_lock(session, capacity_lock_key(reseller.id), wait=True):
        change = await session.get(CapacityChange, (reseller.id, key), populate_existing=True)
        if change and change.amount != amount:
            raise ValueError("شناسهٔ درخواست برای مقدار دیگری استفاده شده است.")
        if change and change.state == "done":
            return change.start_users + amount, change.start_active + amount
        if change is None:
            pending = await session.scalar(select(CapacityChange).where(
                CapacityChange.reseller_id == reseller.id, CapacityChange.state == "pending"))
            if pending is not None:
                if pending.amount != amount or request_key is not None:
                    raise ValueError("ابتدا افزایش ظرفیت قبلی را با همان مبلغ دوباره بررسی کنید.")
                change = pending

        panel = await session.get(Panel, reseller.panel_id)
        if panel is None:
            raise ValueError("پنل پیدا نشد.")
        client = AdminApiClient()
        parent = await _authorized_key(session, panel, reseller)
        await session.commit()
        live = await client.get_admin_limits(panel, reseller.admin_uuid, api_key=parent)
        if any(value is None for value in live):
            raise ValueError("سقف زندهٔ پنل ناقص است. دوباره تلاش کنید.")
        current_users, current_active = live
        assert current_users is not None and current_active is not None
        if change is None:
            change = CapacityChange(reseller_id=reseller.id, key=key, amount=amount,
                                    start_users=current_users, start_active=current_active, state="pending")
            session.add(change)
            await session.commit()
        target = (change.start_users + amount, change.start_active + amount)
        previous = (change.start_users, change.start_active)
        if live == previous:
            await client.set_admin_limits(panel, reseller.admin_uuid, *target, api_key=parent)
        elif live != target:
            raise ValueError("سقف پنل پس از شروع درخواست تغییر کرده است. افزایش قبلی نیاز به بررسی دارد.")
        reseller.panel_max_users, reseller.panel_max_active_users = target
        change.state = "done"
        await session.commit()
        return target


async def set_can_add_admin(
    session: AsyncSession, reseller: Reseller, enabled: bool
) -> None:
    """Toggle the admin's ability to create sub-admins on the panel + persist locally."""
    panel = await session.get(Panel, reseller.panel_id)
    client = AdminApiClient()
    await client.set_can_add_admin(
        panel, reseller.admin_uuid, enabled, api_key=await _authorized_key(session, panel, reseller)
    )
    reseller.can_add_admin = enabled
    await session.commit()
    log.info("Set can_add_admin=%s for %s", enabled, reseller.name)
