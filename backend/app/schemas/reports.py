from __future__ import annotations

import datetime as dt

from pydantic import BaseModel


class PanelSalesRow(BaseModel):
    panel_id: int
    panel_key: str
    invoices: int
    usage_gb: float
    amount_toman: float


class SalesByDayRow(BaseModel):
    day: int
    date: str
    amount_toman: float


class SalesRow(BaseModel):
    invoice_id: int
    reseller_id: int
    reseller_name: str
    panel_key: str
    usage_gb: float
    amount_toman: float
    status: str


class DebtRow(BaseModel):
    reseller_id: int
    reseller_name: str
    panel_key: str
    bot_registered: bool
    invoices_count: int
    outstanding_toman: float
    oldest_period: str | None


class StatusCount(BaseModel):
    status: str
    count: int


class DeliveryLogRow(BaseModel):
    id: int
    reseller_id: int | None
    reseller_name: str | None
    invoice_id: int | None
    kind: str
    status: str
    error: str | None
    created_at: dt.datetime | None


class EnforcementActionRow(BaseModel):
    id: int
    reseller_id: int
    reseller_name: str | None
    invoice_id: int | None
    action: str
    status: str
    dry_run: bool
    affected_count: int
    error: str | None
    progress: dict | None = None
    created_at: dt.datetime | None


class DashboardSummary(BaseModel):
    period: str
    previous_period: str
    panels: int
    active_panels: int
    healthy_panels: int
    resellers: int
    billable_resellers: int
    registered_resellers: int
    invoices_total: int
    period_invoices: int
    period_billed_toman: float
    previous_period_billed_toman: float
    period_paid_toman: float
    outstanding_toman: float
    outstanding_resellers: int
    status_counts: list[StatusCount]
    sales_by_panel: list[PanelSalesRow]
    top_resellers: list[SalesRow]


class HighVolumeDeleteRow(BaseModel):
    """One end-user's outcome from the high-volume delete action.

    `status` mirrors `services.end_user_delete.DeleteStatus`; `purged` says whether the local
    billing rows were actually dropped (only ever true once the panel is proven clear)."""
    snapshot_id: int
    user_uuid: str            # truncated to 8 chars, like the list row
    name: str
    panel_key: str
    status: str
    purged: bool
    error: str | None = None


class HighVolumeDeleteResult(BaseModel):
    deleted: int              # was on the panel, delete verified
    already_absent: int       # had already been removed from the panel
    purged: int               # local snapshot + meters dropped (billing stops)
    skipped: int              # refused by a guard (low quota / no owner / live storefront order)
    failed: int               # panel error → nothing was purged for these
    meters_deleted: int
    rows: list[HighVolumeDeleteRow]


class FinancialRecordOut(BaseModel):
    id: int
    invoice_id: int | None
    panel_key: str
    reseller_name: str
    reseller_admin_uuid: str
    period_label: str
    usage_gb: float
    price_per_gb: int
    amount_toman: float
    status: str
    paid_at: dt.datetime | None
    txid: str | None
    created_at: dt.datetime


class ZeroInvoiceReseller(BaseModel):
    reseller_id: int
    reseller_name: str
    panel_key: str
    sub_resellers: int
    registered: bool
    reseller_chat_id: int | None
    reseller_username: str | None


class HighVolumeUserOut(BaseModel):
    snapshot_id: int
    panel_id: int
    user_uuid: str
    name: str
    usage_limit_gb: float
    start_date: str | None
    in_current_month: bool
    from_deleted: bool
    panel_key: str
    creator_name: str
    creator_is_sub: bool
    root_reseller_id: int
    root_name: str
    root_bot_chat_id: int | None
    root_username: str | None
    effective_price_per_gb: int
    would_be_toman: int


class HighVolumeUsersOut(BaseModel):
    threshold: float
    rows: list[HighVolumeUserOut]


class HighVolumeWarnResult(BaseModel):
    status: str
    total: int
    unregistered: int
