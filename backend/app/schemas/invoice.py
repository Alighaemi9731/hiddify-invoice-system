from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, ConfigDict, Field


class InvoiceLineOut(BaseModel):
    end_user_uuid: str
    name: str
    start_date: dt.date | None
    usage_gb: float
    added_by_uuid: str | None
    sub_reseller_name: str = ""


class InvoiceOut(BaseModel):
    id: int
    number: str = ""   # public 8-digit invoice number (non-sequential; hides the count)
    reseller_id: int
    reseller_name: str
    reseller_chat_id: int | None = None   # Telegram id, set once the reseller starts the bot
    reseller_username: str | None = None  # Telegram @username (for a reliable PV deep-link)
    panel_id: int
    panel_key: str
    period_label: str
    period_start: dt.date
    period_end: dt.date
    usage_gb: float
    users_count: int
    price_per_gb: int
    amount_toman: float
    base_amount_toman: float = 0
    min_sale_toman: int = 0
    floor_applied: bool = False
    status: str
    display_status: str | None = None
    financial_status: str | None = None
    message_delivery: str | None = None
    content_version: int = 1
    delivered_version: int | None = None
    last_delivered_at: dt.datetime | None = None
    sent_at: dt.datetime | None
    issued_at: dt.datetime | None = None
    collection_started_at: dt.datetime | None = None
    due_on: dt.date | None = None
    enforcement_on: dt.date | None = None
    telegram_delivery_status: str | None = None
    delivery_attempted_at: dt.datetime | None = None
    legacy_recovered_at: dt.datetime | None = None
    reseller_access_state: str | None = None
    registration_deadline_at: dt.datetime | None = None
    registration_blocked: bool = False
    paid_at: dt.datetime | None
    deferred_until: dt.date | None = None
    defer_note: str | None = None
    created_at: dt.datetime | None


class InvoiceDetail(InvoiceOut):
    lines: list[InvoiceLineOut] = Field(default_factory=list)


class InvoiceEdit(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    usage_gb: float | None = Field(default=None, ge=0)
    price_per_gb: int | None = Field(default=None, ge=0)
    amount_toman: float | None = Field(default=None, ge=0)  # overrides usage*price


class InvoiceDefer(BaseModel):
    deferred_until: dt.date | None = None  # null clears the deferral
    defer_note: str | None = None


class BulkDefer(BaseModel):
    ids: list[int]
    deferred_until: dt.date | None = None  # null clears the deferral for the whole set
    defer_note: str | None = None


class BulkDeferResult(BaseModel):
    done: int
    skipped: list[dict]  # [{id, reason}] — invoices that couldn't be deferred


class GenerateRequest(BaseModel):
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")  # "YYYY-MM"
    panel_id: int | None = Field(default=None, gt=0)
    force: bool = False


class GenerateResult(BaseModel):
    period: str
    created: int
    updated: int
    skipped_existing: int
    zero_skipped: int
    total_amount_toman: float
    invoice_ids: list[int] = Field(default_factory=list)
    skipped_panels: list[str] = Field(default_factory=list)
    reconciled_zero: int = 0
    unbilled_subtrees: list[str] = Field(default_factory=list)


class SettlementEffect(BaseModel):
    invoice_id: int
    number: str
    period: str
    amount_toman: float
    reopens: bool


class ReversalOption(BaseModel):
    payment_id: int
    method: str
    effects: list[SettlementEffect]
    revision: str


class ReversalDecision(BaseModel):
    payment_id: int
    revision: str


class FinancialReviewCase(BaseModel):
    invoice_id: int
    number: str
    amount_toman: float
    status: str
    ledger_amount: float | None
    ledger_status: str | None
    payment_ids: list[int]
    receipt_total: float | None
    action: str
    revision: str


class FinancialReviewDecision(BaseModel):
    revision: str
    reason: str = Field(min_length=1, max_length=500)


class FinancialReviewPage(BaseModel):
    cases: list[FinancialReviewCase]
    next_after: int | None


class DraftDiscardResult(BaseModel):
    discarded: int
    period: str | None


class IssueSkip(BaseModel):
    id: int
    reason: str


class IssuePeriodResult(BaseModel):
    period: str
    issued: int
    skipped: list[IssueSkip]


class IssueInvoiceResult(BaseModel):
    id: int
    issued: bool


class InvoiceDeliveryResult(BaseModel):
    invoice_id: int
    delivery_status: str
    error: str | None


class DeliveryPeriodResult(BaseModel):
    period: str
    total: int
    sent: int
    unmatched: int
    failed: int
    blocked: int | None = None
    skipped: int | None = None


class InvoiceRecomputeResult(InvoiceOut):
    synced: bool
