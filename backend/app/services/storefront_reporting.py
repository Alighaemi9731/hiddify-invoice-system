"""Read-only, tenant-scoped reporting for the storefront portal.

Every function receives a storefront that has already passed ``StorefrontAccess``.  Queries still
scope through the storefront id (rather than trusting child ids) to keep the reporting layer safe
when it is reused by later portal releases.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.storefront_access import StorefrontAccess
from app.models import (
    EndUserSnapshot,
    StorefrontCreditRedemption,
    StorefrontCustomer,
    StorefrontOperation,
    StorefrontOrder,
    StorefrontPlan,
    StorefrontWalletTxn,
)
from app.schemas.portal_storefront import (
    BotHealthOut,
    CreditMetricsOut,
    CustomerMetricsOut,
    DailySalesPointOut,
    DashboardRangeOut,
    FinancePeriodOut,
    PanelHealthOut,
    PendingTopupsOut,
    SalesBucketOut,
    SalesPeriodOut,
    StorefrontDashboardOut,
    StorefrontFinanceOut,
    StorefrontHealthOut,
    StorefrontPanelOut,
    StorefrontResellerOut,
    StorefrontSummaryOut,
    TopPlanOut,
    TrialConversionOut,
)
from app.services import periods, pricing, storefront_pricing
from app.services.invoice_engine import _excluded
from app.services.storefront_expiry import _days_left

TEHRAN = ZoneInfo("Asia/Tehran")
SERVICE_STATES = ("pending", "provisioned", "renewing", "disabled", "failed", "deleted")
OPERATION_STATES = ("pending", "in_progress", "done", "failed", "reversed")


def classify_health_error(error: str | None) -> str | None:
    """Map a persisted error to a stable, non-sensitive class without returning its text."""
    if not error:
        return None
    value = error.casefold()
    if any(term in value for term in ("unauthorized", "forbidden", "401", "403", "revoked")):
        return "unauthorized"
    if any(
        term in value
        for term in ("timeout", "timed out", "network", "connection", "dns", "unreachable")
    ):
        return "network"
    if any(
        term in value
        for term in ("configuration", "not configured", "missing", "decrypt", "invalid token")
    ):
        return "configuration"
    return "unknown"


def storefront_summary(access: StorefrontAccess, *, cost_per_gb: int = 0) -> StorefrontSummaryOut:
    bot_error = classify_health_error(access.shop.last_error)
    panel_error = classify_health_error(access.panel.last_error)
    error_class = bot_error or panel_error
    state_updated_at = max(access.shop.updated_at, access.panel.updated_at)
    if bot_error is not None:
        state_updated_at = access.shop.updated_at
    elif panel_error is not None:
        state_updated_at = access.panel.updated_at
    return StorefrontSummaryOut(
        id=access.shop.id,
        reseller=StorefrontResellerOut(id=access.reseller.id, name=access.reseller.name),
        panel=StorefrontPanelOut(id=access.panel.id, key=access.panel.key),
        bot_username=access.shop.bot_username,
        enabled=access.shop.enabled,
        status=access.shop.status,
        health_error_class=error_class,  # type: ignore[arg-type]
        health_state_updated_at=state_updated_at,
        shop_closed=access.shop.shop_closed,
        cost_per_gb_toman=int(cost_per_gb),
    )


def tehran_bounds(day_from: dt.date, day_to: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """Convert an inclusive Tehran calendar range to a half-open UTC timestamp range."""
    start = dt.datetime.combine(day_from, dt.time.min, TEHRAN).astimezone(dt.timezone.utc)
    end = dt.datetime.combine(day_to + dt.timedelta(days=1), dt.time.min, TEHRAN).astimezone(
        dt.timezone.utc
    )
    return start, end


def recognized_at():
    return func.coalesce(StorefrontWalletTxn.decided_at, StorefrontWalletTxn.created_at)


def plan_sale_amount():
    return case((StorefrontWalletTxn.id.is_not(None), -StorefrontWalletTxn.amount_toman),
                else_=StorefrontOperation.price_toman)


def join_plan_sale(query):
    return query.select_from(StorefrontOperation).outerjoin(StorefrontWalletTxn, and_(
        StorefrontWalletTxn.id == StorefrontOperation.debit_txn_id,
        StorefrontWalletTxn.kind == "purchase", StorefrontWalletTxn.status == "done",
        StorefrontWalletTxn.amount_toman < 0,
    ))


def plan_sale_date():
    return func.coalesce(StorefrontWalletTxn.decided_at, StorefrontWalletTxn.created_at, StorefrontOperation.created_at)


def _period_condition(start: dt.datetime, end: dt.datetime):
    return and_(recognized_at() >= start, recognized_at() < end)


async def _daily_sales(
    session: AsyncSession, storefront_id: int, day_from: dt.date, day_to: dt.date
) -> list[DailySalesPointOut]:
    """Net sales per Tehran day across the range, zero-filled so the chart has no gaps.

    Bucketed in Python from a `created_at`-ordered scan (the codebase's precedent) because the day
    boundary is Tehran-local and SQLite/Postgres truncate differently. Purchases are stored as
    NEGATIVE ledger rows and are written already-`done`, so `created_at` is the moment money was
    taken; refunds/reversals are separate positive rows and are subtracted on the day they happen,
    matching how the period totals are computed.
    """
    start, end = tehran_bounds(day_from, day_to)
    rows = (await session.execute(
        select(recognized_at(), StorefrontWalletTxn.kind,
               StorefrontWalletTxn.amount_toman)
        .where(
            StorefrontWalletTxn.storefront_bot_id == storefront_id,
            StorefrontWalletTxn.status == "done",
            StorefrontWalletTxn.kind.in_(("purchase", "refund", "renew_reversal")),
            recognized_at() >= start,
            recognized_at() < end,
        )
    )).all()

    amounts: dict[dt.date, int] = {}
    orders: dict[dt.date, int] = {}
    for created_at, kind, amount in rows:
        when = created_at
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        day = when.astimezone(TEHRAN).date()
        value = int(amount or 0)
        if kind == "purchase" and value < 0:
            amounts[day] = amounts.get(day, 0) + (-value)
            orders[day] = orders.get(day, 0) + 1
        elif kind in ("refund", "renew_reversal") and value > 0:
            amounts[day] = amounts.get(day, 0) - value

    out: list[DailySalesPointOut] = []
    cursor = day_from
    while cursor <= day_to:
        out.append(DailySalesPointOut(
            day=cursor.day, date=cursor,
            amount_toman=amounts.get(cursor, 0), orders=orders.get(cursor, 0),
        ))
        cursor += dt.timedelta(days=1)
    return out


async def _top_plans(
    session: AsyncSession, storefront_id: int, day_from: dt.date, day_to: dt.date, limit: int = 8
) -> list[TopPlanOut]:
    """Which plans actually sold in the range — revenue and count, best-seller first.

    Money comes from the OPERATION (`price_toman` charged at the time), never from the plan's
    current price: plans are edited in place, so joining today's price to historic sales would
    quietly restate past revenue. A plan deleted since the sale keeps its rows (`plan_id` is
    SET NULL) and is grouped under a single «حذف‌شده» bucket rather than vanishing.
    """
    start, end = tehran_bounds(day_from, day_to)
    rows = (await session.execute(
        join_plan_sale(select(
            StorefrontOperation.plan_id,
            func.count(StorefrontOperation.id),
            func.coalesce(func.sum(plan_sale_amount()), 0),
        ))
        .where(
            StorefrontOperation.storefront_bot_id == storefront_id,
            StorefrontOperation.status == "done",
            StorefrontOperation.op_type.in_(("purchase", "renewal")),
            plan_sale_date() >= start,
            plan_sale_date() < end,
        )
        .group_by(StorefrontOperation.plan_id)
    )).all()
    if not rows:
        return []

    plan_ids = [pid for pid, _c, _a in rows if pid is not None]
    plans: dict[int, StorefrontPlan] = {}
    if plan_ids:
        plans = {
            p.id: p for p in (await session.execute(
                select(StorefrontPlan).where(StorefrontPlan.id.in_(plan_ids))
            )).scalars().all()
        }

    out: list[TopPlanOut] = []
    for plan_id, count, amount in rows:
        plan = plans.get(plan_id) if plan_id is not None else None
        if plan is not None:
            title = f"{plan.gb} گیگابایت · {plan.days} روزه"
        elif plan_id is None:
            title = "بدون پلن (تمدید/قدیمی)"
        else:
            title = "پلن حذف‌شده"
        out.append(TopPlanOut(
            plan_id=plan_id, title=title,
            gb=plan.gb if plan else None, days=plan.days if plan else None,
            orders=int(count or 0), amount_toman=int(amount or 0),
        ))
    out.sort(key=lambda p: (p.amount_toman, p.orders), reverse=True)
    return out[:limit]


async def _sales_periods(
    session: AsyncSession,
    storefront_id: int,
    periods: Mapping[str, tuple[dt.datetime, dt.datetime]],
) -> dict[str, SalesPeriodOut]:
    """Calculate all requested periods in one ledger scan."""
    columns = []
    for prefix, (start, end) in periods.items():
        window = _period_condition(start, end)
        purchase = and_(
            window,
            StorefrontWalletTxn.kind == "purchase",
            StorefrontWalletTxn.amount_toman < 0,
        )
        reversal = and_(
            window,
            StorefrontWalletTxn.kind.in_(("refund", "renew_reversal")),
            StorefrontWalletTxn.amount_toman > 0,
        )
        columns.extend(
            [
                func.coalesce(
                    func.sum(case((purchase, -StorefrontWalletTxn.amount_toman), else_=0)), 0
                ).label(f"{prefix}_gross"),
                func.coalesce(
                    func.sum(case((reversal, StorefrontWalletTxn.amount_toman), else_=0)), 0
                ).label(f"{prefix}_reversals"),
            ]
        )
        for bucket, op_type in (("purchase", "purchase"), ("renewal", "renewal")):
            bucket_condition = and_(purchase, StorefrontOperation.op_type == op_type)
            columns.extend(
                [
                    func.sum(case((bucket_condition, 1), else_=0)).label(
                        f"{prefix}_{bucket}_count"
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (bucket_condition, -StorefrontWalletTxn.amount_toman), else_=0
                            )
                        ),
                        0,
                    ).label(f"{prefix}_{bucket}_amount"),
                ]
            )
        unknown = and_(
            purchase,
            or_(
                StorefrontOperation.id.is_(None),
                StorefrontOperation.op_type.not_in(("purchase", "renewal")),
            ),
        )
        columns.extend(
            [
                func.sum(case((unknown, 1), else_=0)).label(f"{prefix}_unknown_count"),
                func.coalesce(
                    func.sum(
                        case((unknown, -StorefrontWalletTxn.amount_toman), else_=0)
                    ),
                    0,
                ).label(f"{prefix}_unknown_amount"),
            ]
        )

    earliest = min(start for start, _end in periods.values())
    latest = max(end for _start, end in periods.values())
    row = (
        await session.execute(
            select(*columns)
            .select_from(StorefrontWalletTxn)
            .join(StorefrontCustomer, StorefrontCustomer.id == StorefrontWalletTxn.customer_id)
            .outerjoin(
                StorefrontOperation,
                and_(
                    StorefrontOperation.id == StorefrontWalletTxn.operation_id,
                    StorefrontOperation.storefront_bot_id == storefront_id,
                ),
            )
            .where(
                StorefrontCustomer.storefront_bot_id == storefront_id,
                StorefrontWalletTxn.status == "done",
                StorefrontWalletTxn.created_at >= earliest,
                StorefrontWalletTxn.created_at < latest,
                StorefrontWalletTxn.kind.in_(("purchase", "refund", "renew_reversal")),
            )
        )
    ).mappings().one()

    result: dict[str, SalesPeriodOut] = {}
    for prefix in periods:
        gross = int(row[f"{prefix}_gross"] or 0)
        reversals = int(row[f"{prefix}_reversals"] or 0)
        result[prefix] = SalesPeriodOut(
            gross_sales_toman=gross,
            reversals_toman=reversals,
            net_sales_toman=gross - reversals,
            purchase=SalesBucketOut(
                count=int(row[f"{prefix}_purchase_count"] or 0),
                amount_toman=int(row[f"{prefix}_purchase_amount"] or 0),
            ),
            renewal=SalesBucketOut(
                count=int(row[f"{prefix}_renewal_count"] or 0),
                amount_toman=int(row[f"{prefix}_renewal_amount"] or 0),
            ),
            unknown=SalesBucketOut(
                count=int(row[f"{prefix}_unknown_count"] or 0),
                amount_toman=int(row[f"{prefix}_unknown_amount"] or 0),
            ),
        )
    return result


async def _operation_states(session: AsyncSession, storefront_id: int) -> dict[str, int]:
    rows = (
        await session.execute(
            select(StorefrontOperation.status, func.count(StorefrontOperation.id))
            .where(StorefrontOperation.storefront_bot_id == storefront_id)
            .group_by(StorefrontOperation.status)
        )
    ).all()
    counts = {state: 0 for state in OPERATION_STATES}
    for state, count in rows:
        if state in counts:
            counts[state] = int(count)
    return counts


FINANCE_MONTH_LIMIT = 36


class _FinanceAcc:
    """Mutable per-month accumulator; converted to a DTO once both scans are folded in."""

    __slots__ = ("purchases", "renewals", "gb_sold", "gb_free", "gross", "reversals", "unresolved")

    def __init__(self) -> None:
        self.purchases = 0
        self.renewals = 0
        self.gb_sold = 0.0
        self.gb_free = 0.0
        self.gross = 0
        self.reversals = 0
        self.unresolved = 0


def _finance_out(label: str, acc: _FinanceAcc, cost_per_gb: int) -> FinancePeriodOut:
    billable = acc.gb_sold - acc.gb_free
    cost = int(round(billable * cost_per_gb))
    net = acc.gross - acc.reversals
    return FinancePeriodOut(
        label=label,
        purchases=acc.purchases,
        renewals=acc.renewals,
        gb_sold=acc.gb_sold,
        gb_free=acc.gb_free,
        gb_billable=billable,
        cost_toman=cost,
        gross_sales_toman=acc.gross,
        reversals_toman=acc.reversals,
        net_sales_toman=net,
        profit_toman=net - cost,
        unresolved_ops=acc.unresolved,
    )


async def finance(
    session: AsyncSession, access: StorefrontAccess, *, month_limit: int = FINANCE_MONTH_LIMIT
) -> StorefrontFinanceOut:
    """The shop's own profit and loss: quota sold through the bot, what it costs the reseller on
    the owner's invoice, what the bot collected, and the difference.

    Every month with activity is returned in ONE payload (newest first) plus an all-time `totals`,
    so the page switches months client-side without a refetch.  Both scans bucket in Python by
    Tehran calendar month — the same reason `_daily_sales` does: SQLite and Postgres truncate dates
    differently and the boundary is Tehran-local, never UTC.
    """
    cost_per_gb = await storefront_pricing.cost_per_gb(session, access.reseller)
    # A reseller we never invoice has no cost, whatever their nominal price per GB says.
    effective_cost = 0 if access.reseller.exclude_from_billing else int(cost_per_gb)
    free_threshold = await pricing.get_free_threshold_gb(session)
    excluded_sizes = await pricing.get_excluded_usage_gb(session)

    months: dict[str, _FinanceAcc] = {}

    def bucket(when: dt.datetime) -> _FinanceAcc:
        label = periods.to_local_date(when).strftime("%Y-%m")
        acc = months.get(label)
        if acc is None:
            acc = months[label] = _FinanceAcc()
        return acc

    # ── scan A: quota sold ──────────────────────────────────────────────────────────────────
    # The purchase path claims its operation with only a plan_id, and `claim` overwrites what
    # `reserve` stored with its 0 defaults — so `StorefrontOperation.gb` is 0 on every historical
    # purchase, while renewals carry the real figure.  Fall back through the plan BEFORE the order:
    # `StorefrontOrder.gb` is rewritten in place by each renewal (despite its docstring claiming it
    # snapshots the purchase), so it is the less faithful of the two.  Trials need no filter — a
    # trial grant never creates an operation at all.
    resolved_gb = func.coalesce(
        func.nullif(StorefrontOperation.gb, 0), StorefrontPlan.gb, StorefrontOrder.gb
    )
    op_rows = (await session.execute(
        select(StorefrontOperation.created_at, StorefrontOperation.op_type, resolved_gb)
        .select_from(StorefrontOperation)
        .outerjoin(StorefrontPlan, StorefrontPlan.id == StorefrontOperation.plan_id)
        .outerjoin(
            StorefrontOrder,
            StorefrontOrder.id == func.coalesce(
                StorefrontOperation.order_id, StorefrontOperation.result_order_id
            ),
        )
        .where(
            StorefrontOperation.storefront_bot_id == access.shop.id,
            StorefrontOperation.status == "done",
            StorefrontOperation.op_type.in_(("purchase", "renewal")),
        )
    )).all()

    for created_at, op_type, gb in op_rows:
        acc = bucket(created_at)
        if op_type == "renewal":
            acc.renewals += 1
        else:
            acc.purchases += 1
        quota = float(gb or 0)
        if quota <= 0:
            acc.unresolved += 1
            continue
        acc.gb_sold += quota
        # The invoice's own free-test predicate, so this tracks `free_under_gb` when the owner
        # changes it instead of hard-coding "1 GB".
        if _excluded(quota, excluded_sizes, free_threshold):
            acc.gb_free += quota

    # ── scan B: money collected ─────────────────────────────────────────────────────────────
    # Bucketed on `decided_at`, not `created_at`: auto-renew debits the wallet at ARM time and
    # `settle_hold` relabels that same row into a `purchase` when the renewal fires, leaving
    # `created_at` on the arm date.  Bucketing on it would book a hold armed in March and fired in
    # April as revenue in March against its cost in April — wrong in both months.  `charge_purchase`
    # stamps `decided_at` too, so both paths agree.
    txn_rows = (await session.execute(
        select(
            func.coalesce(StorefrontWalletTxn.decided_at, StorefrontWalletTxn.created_at),
            StorefrontWalletTxn.kind,
            StorefrontWalletTxn.amount_toman,
        ).where(
            StorefrontWalletTxn.storefront_bot_id == access.shop.id,
            StorefrontWalletTxn.status == "done",
            StorefrontWalletTxn.kind.in_(("purchase", "refund", "renew_reversal")),
        )
    )).all()

    for when, kind, amount in txn_rows:
        value = int(amount or 0)
        if kind == "purchase" and value < 0:
            bucket(when).gross += -value
        elif kind in ("refund", "renew_reversal") and value > 0:
            bucket(when).reversals += value

    totals = _FinanceAcc()
    for acc in months.values():
        totals.purchases += acc.purchases
        totals.renewals += acc.renewals
        totals.gb_sold += acc.gb_sold
        totals.gb_free += acc.gb_free
        totals.gross += acc.gross
        totals.reversals += acc.reversals
        totals.unresolved += acc.unresolved

    # Truncate the OUTPUT list, never the queries — a cutoff predicate would quietly stop `totals`
    # from being all-time.
    ordered = sorted(months.items(), key=lambda item: item[0], reverse=True)[:month_limit]
    return StorefrontFinanceOut(
        cost_per_gb_toman=effective_cost,
        excluded_below_gb=float(free_threshold),
        months=[_finance_out(label, acc, effective_cost) for label, acc in ordered],
        totals=_finance_out("", totals, effective_cost),
    )


async def dashboard(
    session: AsyncSession,
    access: StorefrontAccess,
    day_from: dt.date,
    day_to: dt.date,
    *,
    now: dt.datetime | None = None,
) -> StorefrontDashboardOut:
    """Return the fixed Release-A dashboard using at most nine reporting queries."""
    current = (now or dt.datetime.now(dt.timezone.utc)).astimezone(TEHRAN)
    today = current.date()
    month_start = today.replace(day=1)
    # Previous month rides along as an extra CASE column in the SAME scan — no extra round-trip —
    # so the dashboard can show a month-over-month comparison instead of a number with no context.
    prev_month_end = month_start - dt.timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)
    periods = {
        "today": tehran_bounds(today, today),
        "month": tehran_bounds(month_start, today),
        "range": tehran_bounds(day_from, day_to),
        "prev_month": tehran_bounds(prev_month_start, prev_month_end),
    }
    sales = await _sales_periods(session, access.shop.id, periods)
    active_cutoff = current.astimezone(dt.timezone.utc) - dt.timedelta(days=30)

    customer_row = (
        await session.execute(
            select(
                func.count(StorefrontCustomer.id),
                func.sum(case((StorefrontCustomer.last_seen_at >= active_cutoff, 1), else_=0)),
                func.coalesce(func.sum(StorefrontCustomer.wallet_balance_toman), 0),
            ).where(StorefrontCustomer.storefront_bot_id == access.shop.id)
        )
    ).one()
    customers = CustomerMetricsOut(
        total=int(customer_row[0] or 0),
        active_30d=int(customer_row[1] or 0),
        wallet_liability_toman=int(customer_row[2] or 0),
    )

    status_rows = (
        await session.execute(
            select(StorefrontOrder.status, func.count(StorefrontOrder.id))
            .join(StorefrontCustomer, StorefrontCustomer.id == StorefrontOrder.customer_id)
            .where(StorefrontCustomer.storefront_bot_id == access.shop.id)
            .group_by(StorefrontOrder.status)
        )
    ).all()
    service_states = {state: 0 for state in SERVICE_STATES}
    for state, count in status_rows:
        if state in service_states:
            service_states[state] = int(count)

    expiry_orders = list(
        (
            await session.execute(
                select(StorefrontOrder)
                .join(StorefrontCustomer, StorefrontCustomer.id == StorefrontOrder.customer_id)
                .where(
                    StorefrontCustomer.storefront_bot_id == access.shop.id,
                    StorefrontOrder.is_trial.is_(False),
                    StorefrontOrder.status == "provisioned",
                )
            )
        ).scalars().all()
    )
    snapshot_keys = {
        (order.panel_id, order.panel_user_uuid)
        for order in expiry_orders
        if order.panel_id is not None and order.panel_user_uuid
    }
    snapshots: dict[tuple[int, str], EndUserSnapshot] = {}
    if snapshot_keys:
        panel_ids = {panel_id for panel_id, _uuid in snapshot_keys}
        uuids = {uuid for _panel_id, uuid in snapshot_keys}
        snapshot_rows = (
            await session.execute(
                select(EndUserSnapshot).where(
                    EndUserSnapshot.panel_id.in_(panel_ids),
                    EndUserSnapshot.user_uuid.in_(uuids),
                )
            )
        ).scalars().all()
        snapshots = {(snap.panel_id, snap.user_uuid): snap for snap in snapshot_rows}
    near_expiry = 0
    for order in expiry_orders:
        snap = (
            snapshots.get((order.panel_id, order.panel_user_uuid or ""))
            if order.panel_id is not None
            else None
        )
        days_left = _days_left(order, snap, today)
        if days_left is not None and 0 <= days_left <= 3:
            near_expiry += 1

    topup_row = (
        await session.execute(
            select(
                func.count(StorefrontWalletTxn.id),
                func.coalesce(func.sum(StorefrontWalletTxn.amount_toman), 0),
            )
            .join(StorefrontCustomer, StorefrontCustomer.id == StorefrontWalletTxn.customer_id)
            .where(
                StorefrontCustomer.storefront_bot_id == access.shop.id,
                StorefrontWalletTxn.kind == "topup",
                StorefrontWalletTxn.status == "pending",
            )
        )
    ).one()
    pending_topups = PendingTopupsOut(
        count=int(topup_row[0] or 0), amount_toman=int(topup_row[1] or 0)
    )

    credit_row = (
        await session.execute(
            select(
                func.count(StorefrontCreditRedemption.id),
                func.coalesce(func.sum(StorefrontCreditRedemption.bonus_toman), 0),
            )
            .join(
                StorefrontCustomer,
                StorefrontCustomer.id == StorefrontCreditRedemption.customer_id,
            )
            .where(
                StorefrontCustomer.storefront_bot_id == access.shop.id,
                StorefrontCreditRedemption.created_at >= periods["month"][0],
                StorefrontCreditRedemption.created_at < periods["month"][1],
            )
        )
    ).one()
    credits = CreditMetricsOut(
        redemptions=int(credit_row[0] or 0), bonus_toman=int(credit_row[1] or 0)
    )

    operation_states = await _operation_states(session, access.shop.id)

    trial_dates = (
        select(
            StorefrontOrder.customer_id.label("customer_id"),
            func.min(StorefrontOrder.created_at).label("trial_at"),
        )
        .join(StorefrontCustomer, StorefrontCustomer.id == StorefrontOrder.customer_id)
        .where(
            StorefrontCustomer.storefront_bot_id == access.shop.id,
            StorefrontOrder.is_trial.is_(True),
            StorefrontOrder.status.in_(("provisioned", "disabled", "deleted")),
        )
        .group_by(StorefrontOrder.customer_id)
        .subquery()
    )
    paid_txn = aliased(StorefrontWalletTxn)
    refund_txn = aliased(StorefrontWalletTxn)
    purchase_op = aliased(StorefrontOperation)
    refunded = exists(
        select(refund_txn.id).where(
            refund_txn.customer_id == paid_txn.customer_id,
            refund_txn.order_id == paid_txn.order_id,
            refund_txn.kind == "refund",
            refund_txn.status == "done",
            refund_txn.amount_toman > 0,
        )
    )
    converted = exists(
        select(paid_txn.id)
        .join(
            purchase_op,
            and_(
                purchase_op.id == paid_txn.operation_id,
                purchase_op.storefront_bot_id == access.shop.id,
                purchase_op.op_type == "purchase",
                purchase_op.status == "done",
            ),
        )
        .where(
            paid_txn.customer_id == trial_dates.c.customer_id,
            paid_txn.kind == "purchase",
            paid_txn.status == "done",
            paid_txn.amount_toman < 0,
            paid_txn.created_at > trial_dates.c.trial_at,
            ~refunded,
        )
    )
    trial_row = (
        await session.execute(
            select(func.count(), func.sum(case((converted, 1), else_=0))).select_from(trial_dates)
        )
    ).one()
    trial_count = int(trial_row[0] or 0)
    converted_count = int(trial_row[1] or 0)
    trial_conversion = TrialConversionOut(
        trial_customers=trial_count,
        converted_customers=converted_count,
        rate=round(converted_count / trial_count, 4) if trial_count else None,
    )

    daily_sales = await _daily_sales(session, access.shop.id, day_from, day_to)
    top_plans = await _top_plans(session, access.shop.id, day_from, day_to)
    range_start, range_end = tehran_bounds(day_from, day_to)
    new_customers_range = int((await session.execute(
        select(func.count(StorefrontCustomer.id)).where(
            StorefrontCustomer.storefront_bot_id == access.shop.id,
            StorefrontCustomer.created_at >= range_start,
            StorefrontCustomer.created_at < range_end,
        )
    )).scalar_one() or 0)

    return StorefrontDashboardOut(
        storefront_id=access.shop.id,
        range=DashboardRangeOut(from_date=day_from, to_date=day_to),
        sales_today=sales["today"],
        sales_month=sales["month"],
        sales_range=sales["range"],
        customers=customers,
        service_states=service_states,
        near_expiry=near_expiry,
        pending_topups=pending_topups,
        credits=credits,
        operation_states=operation_states,
        trial_conversion=trial_conversion,
        sales_prev_month=sales.get("prev_month"),
        daily_sales=daily_sales,
        top_plans=top_plans,
        new_customers_range=new_customers_range,
    )


async def health(session: AsyncSession, access: StorefrontAccess) -> StorefrontHealthOut:
    """Return only persisted health; never consult in-process bot manager state."""
    bot_error = classify_health_error(access.shop.last_error)
    panel_error = classify_health_error(access.panel.last_error)
    return StorefrontHealthOut(
        storefront_id=access.shop.id,
        bot=BotHealthOut(
            enabled=access.shop.enabled,
            status=access.shop.status,
            error_class=bot_error,  # type: ignore[arg-type]
            state_updated_at=access.shop.updated_at,
        ),
        panel=PanelHealthOut(
            id=access.panel.id,
            key=access.panel.key,
            enabled=access.panel.enabled,
            status=access.panel.status.value,
            last_synced_at=access.panel.last_synced_at,
            error_class=panel_error,  # type: ignore[arg-type]
            state_updated_at=access.panel.updated_at,
        ),
        operation_states=await _operation_states(session, access.shop.id),
    )
