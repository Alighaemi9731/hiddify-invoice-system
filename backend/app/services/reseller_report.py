"""
Headline numbers for a reseller/sub-reseller node, used by the bot's sub-reseller
management view. Sub-resellers are folded into their parent's invoice, so they have
no Invoice rows of their own — we compute their sales straight from the end-user
snapshots, the same way the invoice engine does for a bundle.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import EndUserSnapshot, Invoice, InvoiceLine, Panel, Reseller
from app.models.enums import InvoiceStatus
from app.services import metering, pricing, storefront
from app.services.invoice_engine import (
    BundleResult,
    build_children_map,
    collect_descendants,
    compute_invoices,
)
from app.services.periods import Period, current_month, month_period
from app.services.periods import today as _today


class MonthSummary(TypedDict):
    label: str
    gb: float
    amount_toman: int
    new_services: int


def _last_months(n: int, today: dt.date | None = None) -> list[Period]:
    today = today or _today()
    out: list[Period] = []
    y, m = today.year, today.month
    for _ in range(n):
        out.append(month_period(y, m))
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    return out


async def node_descendants(
    session: AsyncSession,
    reseller: Reseller,
    *,
    _panel_resellers: list[Reseller] | None = None,
) -> list[Reseller]:
    """The reseller node + all of its descendant sub-resellers (same panel).

    `_panel_resellers` lets a caller iterating MANY nodes of the same panel load the
    panel's reseller list once (Wave 6 — the portal subs view called this per sub,
    re-reading the whole table each time)."""
    panel_resellers = _panel_resellers if _panel_resellers is not None else (
        await session.execute(select(Reseller).where(Reseller.panel_id == reseller.panel_id))
    ).scalars().all()
    children = build_children_map(panel_resellers)
    return collect_descendants(reseller, children)


async def node_invoice(
    session: AsyncSession, node: Reseller, period: Period
) -> BundleResult | None:
    """Compute an invoice bundle ROOTED at `node` for a period — node + its sub-resellers,
    priced at the node's own price_per_gb. Used so a reseller can bill each of their
    sub-resellers separately. Not persisted (the owner's invoice already covers the whole
    subtree); rendered on demand."""
    descendants = await node_descendants(session, node)
    uuids = {d.admin_uuid for d in descendants}
    users = (
        await session.execute(
            select(EndUserSnapshot).where(
                EndUserSnapshot.panel_id == node.panel_id,
                EndUserSnapshot.added_by_uuid.in_(uuids),
            )
        )
    ).scalars().all()
    # Pass only the subtree (no owner) so `node` is treated as the single billable root.
    bundles = compute_invoices(
        descendants, users, period,
        default_price_per_gb=await pricing.get_default_price_per_gb(session),
        excluded_usage_gb=await pricing.get_excluded_usage_gb(session),
        default_min_sale_toman=await pricing.get_default_min_sale(session),
        free_threshold_gb=await pricing.get_free_threshold_gb(session),
        panel_synced_at=await _panel_synced_at(session, node.panel_id),
        deleted_full_quota_over_gb=await pricing.get_deleted_full_quota_over_gb(session),
        exclude_user_uuids=await storefront.trial_user_uuids(session, node.panel_id),
        cap_gb_by_uuid=await storefront.billing_caps(session, node.panel_id),
    )
    return next((b for b in bundles if b.root.id == node.id), None)


async def node_invoice_own(
    session: AsyncSession, node: Reseller, period: Period
) -> BundleResult | None:
    """Compute an invoice bundle for `node`'s OWN users only — just `node.admin_uuid`, NOT
    its descendants — priced at the node's own price_per_gb. Used so the top reseller's
    interim PDF shows ONLY their own users, mirroring each sub-reseller's separate subtree
    PDF (own + each sub's subtree together cover everyone exactly once). Not persisted.
    Returns None if the node has no billable own usage in the period."""
    users = (
        await session.execute(
            select(EndUserSnapshot).where(
                EndUserSnapshot.panel_id == node.panel_id,
                EndUserSnapshot.added_by_uuid == node.admin_uuid,
            )
        )
    ).scalars().all()
    # Pass [node] alone so it's the single billable root and only its own users are summed.
    bundles = compute_invoices(
        [node], users, period,
        default_price_per_gb=await pricing.get_default_price_per_gb(session),
        excluded_usage_gb=await pricing.get_excluded_usage_gb(session),
        default_min_sale_toman=await pricing.get_default_min_sale(session),
        free_threshold_gb=await pricing.get_free_threshold_gb(session),
        panel_synced_at=await _panel_synced_at(session, node.panel_id),
        deleted_full_quota_over_gb=await pricing.get_deleted_full_quota_over_gb(session),
        exclude_user_uuids=await storefront.trial_user_uuids(session, node.panel_id),
        cap_gb_by_uuid=await storefront.billing_caps(session, node.panel_id),
    )
    return next((b for b in bundles if b.root.id == node.id), None)


async def _persisted_lines_for_node(
    session: AsyncSession, node: Reseller, period: Period, *, own_only: bool
) -> tuple[list[dict], float] | None:
    """I12: when the period is already LOCKED in a persisted, non-draft invoice covering this
    node (the node's own invoice, or an ancestor top-level root's), source the node's PDF lines
    from the stored `InvoiceLine` rows instead of a live snapshot recompute — daily snapshot
    pruning (and later panel edits) otherwise silently shrinks historic on-demand sub PDFs.
    Returns None when no covering invoice exists (open/current period, drafts, canceled) →
    the caller uses the live path unchanged."""
    panel_resellers = (
        await session.execute(select(Reseller).where(Reseller.panel_id == node.panel_id))
    ).scalars().all()
    by_uuid = {(r.admin_uuid or "").lower(): r for r in panel_resellers}

    # Climb node → parent → … (cycle-safe) and take the FIRST candidate with a locked invoice
    # for this period. Sub-resellers have no Invoice rows, so this normally lands on the root.
    inv: Invoice | None = None
    inv_owner: Reseller | None = None
    cur: Reseller | None = node
    seen: set[int] = set()
    while cur is not None and cur.id not in seen:
        seen.add(cur.id)
        inv = (
            await session.execute(
                select(Invoice).where(
                    Invoice.reseller_id == cur.id,
                    Invoice.period_label == period.label,
                    Invoice.status.notin_((InvoiceStatus.draft, InvoiceStatus.canceled)),
                ).limit(1)
            )
        ).scalars().first()
        if inv is not None:
            inv_owner = cur
            break
        parent_uuid = (cur.parent_admin_uuid or "").lower()
        cur = by_uuid.get(parent_uuid) if parent_uuid else None
    if inv is None or inv_owner is None:
        return None

    if own_only:
        wanted = {(node.admin_uuid or "").lower()}
    else:
        wanted = {(d.admin_uuid or "").lower() for d in await node_descendants(session, node)}
    root_uuid = (inv_owner.admin_uuid or "").lower()

    rows = (
        await session.execute(
            select(InvoiceLine).where(InvoiceLine.invoice_id == inv.id)
            .order_by(InvoiceLine.usage_gb.desc())
        )
    ).scalars().all()
    lines: list[dict] = []
    for ln in rows:
        # A line with no creator attribution belongs to the invoice owner's OWN group
        # (same convention as the delivered-invoice grouping).
        eff = ((ln.added_by_uuid or "") or root_uuid).lower()
        if eff not in wanted:
            continue
        lines.append({
            "name": ln.name, "uuid": ln.end_user_uuid, "start_date": ln.start_date,
            "usage_gb": float(ln.usage_gb),
            "sub_reseller_name": ln.sub_reseller_name or node.name,
        })
    total_gb = round(sum(x["usage_gb"] for x in lines), 3)
    if not lines or total_gb <= 0:
        return None
    return lines, total_gb


async def node_invoice_pdf_lines(
    session: AsyncSession, node: Reseller, period: Period, *, own_only: bool
) -> tuple[list[dict], float] | None:
    """The PDF line items + total for a node's interim/sub invoice, INCLUDING the abuse-metered
    extra (overage + renew-by-edit) — so the PDF matches the interim text AND the real end-of-month
    invoice (which adds the same extras in `invoicing._persist_bundle`). Mirrors that merge exactly:
    base snapshot lines (deleted users flagged) + per-user metering-extra lines. `own_only` → just the
    node's own users (`node_invoice_own`); else the whole subtree (`node_invoice`). Returns
    (lines, total_gb) or None when there's nothing billable.

    Persisted-first (I12): a period already locked in a non-draft invoice renders from the
    stored invoice lines (authoritative, survives snapshot pruning; the metered extras were
    persisted as lines at generation) — only open/unbilled periods use the live recompute."""
    persisted = await _persisted_lines_for_node(session, node, period, own_only=own_only)
    if persisted is not None:
        return persisted
    bundle = await (node_invoice_own if own_only else node_invoice)(session, node, period)
    if bundle is None:
        return None
    free_threshold = await pricing.get_free_threshold_gb(session)
    extra = await metering.bundle_extra(
        session, node.panel_id, bundle.admin_uuids, period.label, free_threshold,
        exclude_user_uuids=await storefront.trial_user_uuids(session, node.panel_id),
    )
    lines: list[dict] = [
        {
            "name": ((ln.name or "")[:235] + " — مصرف حذف‌شده از پنل") if ln.from_deleted else ln.name,
            "uuid": ln.user_uuid, "start_date": ln.start_date, "usage_gb": float(ln.usage_gb),
            "sub_reseller_name": ln.sub_reseller_name or node.name,
        }
        for ln in bundle.lines
    ]
    # The metered extra as explicit typed lines (identical labels to the real invoice —
    # `display_name` comes from the same metering builder).
    for el in extra.get("lines", []):
        lines.append({
            "name": (el.get("display_name") or el.get("name") or "")[:255],
            "uuid": el.get("user_uuid", ""), "start_date": None,
            "usage_gb": float(el.get("usage_gb", 0) or 0), "sub_reseller_name": node.name,
        })
    total_gb = round(float(bundle.total_gb) + float(extra.get("gb", 0) or 0), 3)
    if total_gb <= 0:
        return None
    return lines, total_gb


async def _panel_synced_at(session: AsyncSession, panel_id: int) -> dt.datetime | None:
    """The panel's latest sync time — a user whose snapshot is older than this is gone from
    the panel, so it's billed on consumption (mirrors the real invoice)."""
    p = await session.get(Panel, panel_id)
    return p.last_synced_at if p else None


def _billable_gb_for_period(
    users, period: Period, free_threshold: float, excluded: set[float] | None = None,
    panel_synced_at: dt.datetime | None = None,
    deleted_full_quota_over_gb: float = 0.0,
    exclude_user_uuids: set[str] | None = None,
    cap_gb_by_uuid: dict[str, float] | None = None,
    base_by_day: list[float] | None = None,
) -> tuple[float, int]:
    """Sum of billable GB (and count) of services created in `period`, using the invoice
    engine's EXACT per-user rule via `billable_gb_for_user` — free threshold, excluded sizes,
    AND the deleted-user rule (consumption, or full sold quota over the cutoff) — so this
    report/interim/cap math matches the real invoice. Pass `panel_synced_at` to enable the
    deleted-user rule. `exclude_user_uuids` = free-trial config uuids (never billed);
    `cap_gb_by_uuid` = storefront config uuid → plan sold (caps the inflated renewal quota)."""
    from app.services.invoice_engine import billable_gb_for_user

    excluded = excluded or set()
    gb = 0.0
    cnt = 0
    for u in users:
        res = billable_gb_for_user(
            u, period, excluded, free_threshold, panel_synced_at, deleted_full_quota_over_gb,
            exclude_user_uuids, cap_gb_by_uuid,
        )
        if res is None:
            continue
        gb += res[0]
        cnt += 1
        if base_by_day is not None and u.start_date is not None:
            base_by_day[u.start_date.day - 1] += res[0]
    return round(gb, 2), cnt


async def _billable_gb_with_metering(
    session: AsyncSession,
    panel_id: int,
    uuids: set[str],
    users,
    period: Period,
    free_threshold: float,
    excluded: set[float],
    panel_synced_at: dt.datetime | None,
    deleted_full_quota_over_gb: float = 0.0,
    exclude_user_uuids: set[str] | None = None,
    cap_gb_by_uuid: dict[str, float] | None = None,
) -> tuple[float, int]:
    """Base billable GB (snapshot rule) PLUS the abuse-metered extra (overage + renew-by-edit)
    for `uuids` in `period`. This is EXACTLY what `generate_invoices` bills for that subtree, so
    the bot's interim («علی‌الحساب»), sub-reseller report, and GB-cap numbers match the
    end-of-month invoice instead of under-reporting whenever there is metered abuse.
    `exclude_user_uuids` = free-trial config uuids (never billed, base + metering);
    `cap_gb_by_uuid` = storefront config uuid → plan sold (caps the inflated renewal quota)."""
    base_gb, cnt = _billable_gb_for_period(
        users, period, free_threshold, excluded, panel_synced_at, deleted_full_quota_over_gb,
        exclude_user_uuids, cap_gb_by_uuid,
    )
    extra = await metering.bundle_extra(
        session, panel_id, uuids, period.label, free_threshold,
        exclude_user_uuids=exclude_user_uuids,
    )
    # Extras split into one line per component → count DISTINCT metered users, not lines.
    extra_users = {el["user_uuid"] for el in extra.get("lines", [])}
    return round(base_gb + float(extra.get("gb", 0) or 0), 3), cnt + len(extra_users)


@dataclass
class _NodeCtx:
    """Everything the per-node month math needs, loaded ONCE per node (the panel's
    reseller tree, the subtree's snapshots, and the pricing settings)."""
    descendants: list[Reseller]
    uuids: set[str]
    users: list[EndUserSnapshot]
    price: int
    free_threshold: float
    excluded: set[float]
    psa: dt.datetime | None
    deleted_over: float
    trial_uuids: set[str]
    caps: dict[str, float]


async def _node_ctx(
    session: AsyncSession,
    reseller: Reseller,
    *,
    _panel_resellers: list[Reseller] | None = None,
    descendants: list[Reseller] | None = None,
) -> _NodeCtx:
    descendants = descendants if descendants is not None else await node_descendants(
        session, reseller, _panel_resellers=_panel_resellers
    )
    uuids = {d.admin_uuid for d in descendants}
    users = (
        await session.execute(
            select(EndUserSnapshot).where(
                EndUserSnapshot.panel_id == reseller.panel_id,
                EndUserSnapshot.added_by_uuid.in_(uuids),
            )
        )
    ).scalars().all()
    default_price = await pricing.get_default_price_per_gb(session)
    return _NodeCtx(
        descendants=list(descendants),
        uuids=uuids,
        users=list(users),
        price=int(reseller.price_per_gb or default_price),
        free_threshold=await pricing.get_free_threshold_gb(session),
        excluded=await pricing.get_excluded_usage_gb(session),
        psa=await _panel_synced_at(session, reseller.panel_id),
        deleted_over=await pricing.get_deleted_full_quota_over_gb(session),
        trial_uuids=await storefront.trial_user_uuids(session, reseller.panel_id),
        caps=await storefront.billing_caps(session, reseller.panel_id),
    )


async def monthly_sales_detail(
    session: AsyncSession, reseller: Reseller, period: Period,
) -> tuple[MonthSummary, list[float]]:
    ctx = await _node_ctx(session, reseller)
    extras = await metering.bundle_extra_many(
        session, reseller.panel_id, ctx.uuids, [period.label], ctx.free_threshold,
        exclude_user_uuids=ctx.trial_uuids,
    )
    base_by_day = [0.0] * period.end.day
    total, = _month_summaries(ctx, [period], extras, base_by_day=base_by_day)
    return total, [gb * ctx.price for gb in base_by_day]


async def node_months(
    session: AsyncSession, reseller: Reseller, *, months: int,
    _ctx: _NodeCtx | None = None,
) -> list[MonthSummary]:
    """The by-month sales summaries of `node_report` WITHOUT its cap/enabled-users
    section: the node context is loaded once and the metered extra for ALL months comes
    from ONE UsageMeter query (`bundle_extra_many`). The portal sales chart calls this
    per reseller row. Output is exactly `node_report(...)["months"]` (parity-tested in
    tests/test_portal.py) — these are money figures shown to resellers and must never
    drift from the invoice math."""
    ctx = _ctx or await _node_ctx(session, reseller)
    periods = _last_months(months)
    extras = await metering.bundle_extra_many(
        session, reseller.panel_id, ctx.uuids, [p.label for p in periods],
        ctx.free_threshold, exclude_user_uuids=ctx.trial_uuids,
    )
    return _month_summaries(ctx, periods, extras)


def _month_summaries(
    ctx: _NodeCtx, periods: list[Period], extras: dict, *, base_by_day: list[float] | None = None,
) -> list[MonthSummary]:
    by_month: list[MonthSummary] = []
    for p in periods:
        base_gb, cnt = _billable_gb_for_period(
            ctx.users, p, ctx.free_threshold, ctx.excluded, ctx.psa, ctx.deleted_over,
            ctx.trial_uuids, ctx.caps, base_by_day,
        )
        extra = extras.get(p.label) or {"gb": 0.0, "lines": []}
        gb = round(base_gb + float(extra.get("gb", 0) or 0), 3)
        by_month.append({
            "label": p.label,
            "gb": gb,
            "amount_toman": round(gb * ctx.price),
            "new_services": cnt + len({el["user_uuid"] for el in extra.get("lines", [])}),
        })
    return by_month


async def node_report(
    session: AsyncSession,
    reseller: Reseller,
    *,
    months: int = 3,
    _panel_resellers: list[Reseller] | None = None,
) -> dict:
    ctx = await _node_ctx(session, reseller, _panel_resellers=_panel_resellers)
    by_month = await node_months(session, reseller, months=months, _ctx=ctx)

    return _report_values(reseller, ctx, by_month)


async def child_reports(
    session: AsyncSession, nodes: list[Reseller], panel_resellers: list[Reseller], months: int,
) -> dict[int, dict]:
    """Build every direct child's figures from shared panel data and bounded monthly reads."""
    if not nodes:
        return {}
    children = build_children_map(panel_resellers)
    branches = [collect_descendants(node, children) for node in nodes]
    unique = {r.id: r for branch in branches for r in branch}
    base = await _node_ctx(session, nodes[0], descendants=list(unique.values()))
    default_price = await pricing.get_default_price_per_gb(session)
    periods = _last_months(months)
    bundles = [{r.admin_uuid for r in branch} for branch in branches]
    users_by_admin: dict[str, list[EndUserSnapshot]] = defaultdict(list)
    for user in base.users:
        if user.added_by_uuid is not None:
            users_by_admin[user.added_by_uuid].append(user)
    extras = {p.label: await metering.bundle_extra_for_bundles(
        session, nodes[0].panel_id, bundles, p.label, base.free_threshold, base.trial_uuids,
    ) for p in periods}
    result = {}
    for idx, node in enumerate(nodes):
        owners = bundles[idx]
        ctx = replace(base, descendants=branches[idx], uuids=owners, price=int(node.price_per_gb or default_price),
                      users=[u for owner in owners for u in users_by_admin[owner]])
        by_month = _month_summaries(ctx, periods, {key: values[idx] for key, values in extras.items()})
        result[node.id] = _report_values(node, ctx, by_month)
    return result


def _report_values(reseller: Reseller, ctx: _NodeCtx, by_month: list[MonthSummary]) -> dict:
    # Current-month progress against the parent-set GB cap (the bot shows this so the
    # parent can see how much of the sub's monthly quota is used).
    this_period = current_month()
    used_gb = float(
        next((m["gb"] for m in by_month if m["label"] == this_period.label), 0.0)
    )
    cap = int(reseller.gb_cap or 0)

    return {
        "name": reseller.name,
        "admin_uuid": reseller.admin_uuid,
        "sub_count": max(0, len(ctx.descendants) - 1),
        "total_users": len(ctx.users),
        "enabled_users": sum(1 for u in ctx.users if u.enable),
        "price_per_gb": ctx.price,
        "enforcement_state": reseller.enforcement_state.value,
        "months": by_month,
        "gb_cap": cap,
        "current_period": this_period.label,
        "current_gb": used_gb,
        "cap_pct": (round(used_gb / cap * 100) if cap > 0 else 0),
        "cap_remaining_gb": (round(cap - used_gb, 2) if cap > 0 else None),
    }


async def interim_breakdown(session: AsyncSession, reseller: Reseller, period: Period) -> dict:
    """Interim (so-far-this-period) breakdown for a reseller, split into:
      - own:  the reseller's OWN users (just their admin_uuid)
      - subs: each DIRECT sub-reseller's WHOLE subtree (so every user is counted once,
              under the top sub it rolls up to)
    ALL priced at the MAIN reseller's price_per_gb (a single unit price across the bundle),
    so the totals exactly match the real end-of-month invoice for this node.

    Returns: {price, own:{gb,users,amount}, subs:[{name,gb,users,amount}], total_gb,
    total_amount, total_users}.
    """
    default_price = await pricing.get_default_price_per_gb(session)
    price = int(reseller.price_per_gb or default_price)
    free_threshold = await pricing.get_free_threshold_gb(session)
    excluded = await pricing.get_excluded_usage_gb(session)
    psa = await _panel_synced_at(session, reseller.panel_id)
    deleted_over = await pricing.get_deleted_full_quota_over_gb(session)

    # All resellers on the panel → children map, to find this node's DIRECT subs + subtrees.
    panel_resellers = (
        await session.execute(select(Reseller).where(Reseller.panel_id == reseller.panel_id))
    ).scalars().all()
    children = build_children_map(panel_resellers)

    async def _users_for(uuids: set[str]):
        if not uuids:
            return []
        return (
            await session.execute(
                select(EndUserSnapshot).where(
                    EndUserSnapshot.panel_id == reseller.panel_id,
                    EndUserSnapshot.added_by_uuid.in_(uuids),
                )
            )
        ).scalars().all()

    # Free-trial config uuids on this panel — never billed (a giveaway).
    trial_uuids = await storefront.trial_user_uuids(session, reseller.panel_id)
    # Storefront config uuid → plan sold — caps the inflated renewal quota (matches the invoice).
    caps = await storefront.billing_caps(session, reseller.panel_id)

    # Own users: exactly this reseller's admin_uuid (NOT descendants). Includes the metered
    # abuse extra so the interim matches the real invoice.
    own_users = await _users_for({reseller.admin_uuid})
    own_gb, own_cnt = await _billable_gb_with_metering(
        session, reseller.panel_id, {reseller.admin_uuid}, own_users,
        period, free_threshold, excluded, psa, deleted_over, exclude_user_uuids=trial_uuids,
        cap_gb_by_uuid=caps,
    )

    # Each direct sub-reseller, counted as its whole subtree (so no user is double-counted).
    subs_out: list[dict] = []
    for child in children.get(reseller.admin_uuid, []):
        subtree = collect_descendants(child, children)
        sub_uuids = {d.admin_uuid for d in subtree}
        sub_users = await _users_for(sub_uuids)
        sgb, scnt = await _billable_gb_with_metering(
            session, reseller.panel_id, sub_uuids, sub_users,
            period, free_threshold, excluded, psa, deleted_over,
            exclude_user_uuids=trial_uuids, cap_gb_by_uuid=caps,
        )
        if scnt == 0 and sgb == 0:
            continue  # skip sub-resellers with no sales this period (keeps the report tidy)
        subs_out.append({
            "id": child.id,
            "name": child.name,
            "gb": sgb,
            "users": scnt,
            "amount": round(sgb * price),
        })
    subs_out.sort(key=lambda s: s["gb"], reverse=True)

    total_gb = round(own_gb + sum(s["gb"] for s in subs_out), 2)
    total_users = own_cnt + sum(s["users"] for s in subs_out)
    return {
        "price": price,
        "own": {"gb": own_gb, "users": own_cnt, "amount": round(own_gb * price)},
        "subs": subs_out,
        "total_gb": total_gb,
        "total_users": total_users,
        "total_amount": round(total_gb * price),
        "period": period.label,
    }


async def current_billable_gb(session: AsyncSession, reseller: Reseller) -> float:
    """The sub-tree's billable GB for the CURRENT billing month (for cap checks) — matches the
    real invoice: sold quota for live users, consumption for users removed from the panel."""
    descendants = await node_descendants(session, reseller)
    uuids = {d.admin_uuid for d in descendants}
    users = (
        await session.execute(
            select(EndUserSnapshot).where(
                EndUserSnapshot.panel_id == reseller.panel_id,
                EndUserSnapshot.added_by_uuid.in_(uuids),
            )
        )
    ).scalars().all()
    free_threshold = await pricing.get_free_threshold_gb(session)
    excluded = await pricing.get_excluded_usage_gb(session)
    psa = await _panel_synced_at(session, reseller.panel_id)
    deleted_over = await pricing.get_deleted_full_quota_over_gb(session)
    gb, _ = await _billable_gb_with_metering(
        session, reseller.panel_id, uuids, users, current_month(), free_threshold, excluded, psa,
        deleted_over, exclude_user_uuids=await storefront.trial_user_uuids(session, reseller.panel_id),
        cap_gb_by_uuid=await storefront.billing_caps(session, reseller.panel_id),
    )
    return gb
