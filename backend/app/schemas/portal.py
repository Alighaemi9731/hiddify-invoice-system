"""Wire responses for the portal's invoice, reporting and payment workflows."""
import datetime as dt

from pydantic import BaseModel


class PortalEstimate(BaseModel):
    amount_toman: int
    gb: float
    users: int


class PortalResellerEstimate(PortalEstimate):
    id: int
    name: str
    panel_key: str


class PortalOutstanding(BaseModel):
    amount_toman: int
    count: int


class PortalDailySales(BaseModel):
    day: int
    date: dt.date
    amount_toman: int


class PortalSummary(BaseModel):
    period: str
    estimate: PortalEstimate
    per_reseller: list[PortalResellerEstimate]
    outstanding: PortalOutstanding
    reseller_count: int
    trend: list[PortalDailySales]


class PortalMonthlySales(BaseModel):
    label: str
    amount_toman: int
    gb: float
    new_services: int


class PortalSalesComparison(BaseModel):
    current_toman: int
    previous_toman: int
    delta_pct: int | None


class PortalSalesHistory(BaseModel):
    months: list[PortalMonthlySales]
    summary: PortalSalesComparison


class PaymentQuoteInvoice(BaseModel):
    id: int
    number: str
    period_label: str
    amount_toman: float
    amount_usdt: float


class PortalInvoice(BaseModel):
    id: int
    number: str
    period_label: str
    amount_toman: float
    panel_key: str
    usage_gb: float
    status: str
    display_status: str
    financial_status: str
    message_delivery: str
    content_version: int
    delivered_version: int | None
    last_delivered_at: dt.datetime | None
    issued_at: dt.datetime | None
    due_on: dt.date | None
    enforcement_on: dt.date | None
    owed: bool
    deferred_until: dt.date | None
    created_at: dt.datetime | None


class PortalPayment(BaseModel):
    id: int
    number: str
    method: str
    status: str
    chain: str
    txid: str | None
    amount_toman: float
    invoice_period: str | None
    invoice_count: int
    has_proof: bool
    created_at: dt.datetime | None
    verified_at: dt.datetime | None


class PortalPaymentMethods(BaseModel):
    usdt: bool
    card: bool
    ton: bool
    avax: bool
    screenshot: bool
    wallet: str
    card_number: str
    card_holder: str
    ton_address: str
    avax_address: str
    amount_ton: float | None
    amount_avax: float | None


class PortalPaymentOptions(BaseModel):
    invoice: PaymentQuoteInvoice
    methods: PortalPaymentMethods
    payable: bool
    pending: bool


class PortalPaymentOptionsAll(BaseModel):
    invoices: list[PaymentQuoteInvoice]
    invoice_ids: list[int]
    count: int
    total_amount_toman: float
    total_amount_usdt: float
    methods: PortalPaymentMethods


class PortalPaymentSubmission(BaseModel):
    status: str
    message: str
    number: str | None
    auto_confirmed: bool | None = None


class PortalSubMonth(BaseModel):
    label: str
    amount_toman: int
    gb: float


class PortalSub(BaseModel):
    id: int
    name: str
    panel_key: str
    parent_name: str
    users: int
    enabled_users: int
    max_users: int | None
    can_add_admin: bool | None
    enforcement_state: str
    gb_cap: int
    current_gb: float
    cap_pct: int
    this_month_amount: int
    months: list[PortalSubMonth]


class PortalToken(BaseModel):
    access_token: str
    token_type: str = "bearer"


class PortalEntry(BaseModel):
    bot_username: str


class PortalDestination(BaseModel):
    target: str


class PortalAccount(BaseModel):
    id: int
    name: str
    admin_uuid: str
    panel_key: str
    link_tag: str | None
    enforcement_state: str


class PortalIdentity(BaseModel):
    chat_id: int
    resellers: list[PortalAccount]


class PortalSuccess(BaseModel):
    ok: bool


class PortalCapResult(PortalSuccess):
    gb_cap: int | None


class PortalAdminResult(PortalSuccess):
    can_add_admin: bool


class PortalRestrictionResult(BaseModel):
    status: str
    error: str | None


class PortalLimitResult(BaseModel):
    max_users: int
    max_active_users: int


class PortalOwnCapacity(BaseModel):
    reseller_id: int
    name: str
    panel_key: str
    used: int
    max: int | None
    can_add_admin: bool


class PortalNotification(BaseModel):
    key: str
    type: str
    at: str | None
    title: str
    severity: str


class PortalNotifications(BaseModel):
    events: list[PortalNotification]


class PortalPanel(BaseModel):
    reseller_id: int
    name: str
    panel_key: str
    panel_name: str
    link: str
    previous_link: str | None
