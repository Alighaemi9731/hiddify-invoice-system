"""Current capacity counts and Hiddify admin quota changes."""
from __future__ import annotations

import logging
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import EndUserSnapshot, Panel, Reseller
from app.services.invoice_engine import build_children_map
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


async def bump_limits(
    session: AsyncSession, reseller: Reseller, amount: int
) -> tuple[int, int]:
    """Add `amount` to the admin's max_users AND max_active_users on the panel, then
    persist the new values locally. Reads the CURRENT limits from the API first (the
    backup sync may lag), so repeated clicks compound correctly. Returns the new
    (max_users, max_active_users). Raises on API failure."""
    if amount <= 0:
        raise ValueError("amount must be a positive number")  # «bump» only ever increases capacity
    panel = await session.get(Panel, reseller.panel_id)
    client = AdminApiClient()
    # Authenticate as the admin's parent (Hiddify permits editing an admin_user when the
    # acting key is its parent), falling back to the panel/owner key inside the client.
    parent = await _authorized_key(session, panel, reseller)
    cur_mu, cur_mau = await client.get_admin_limits(panel, reseller.admin_uuid, api_key=parent)
    if cur_mu is None:
        cur_mu = reseller.panel_max_users or 0
    if cur_mau is None:
        cur_mau = reseller.panel_max_active_users or 0
    new_mu = max(0, int(cur_mu) + amount)
    new_mau = max(0, int(cur_mau) + amount)
    await client.set_admin_limits(panel, reseller.admin_uuid, new_mu, new_mau, api_key=parent)
    reseller.panel_max_users = new_mu
    reseller.panel_max_active_users = new_mau
    await session.commit()
    log.info("Bumped %s limits by %d → mu=%d mau=%d", reseller.name, amount, new_mu, new_mau)
    return new_mu, new_mau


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
