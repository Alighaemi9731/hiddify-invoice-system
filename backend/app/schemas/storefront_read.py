"""Public response contracts for the storefront customer and wallet views."""

import datetime as dt

from pydantic import BaseModel


class SFCustomerListItem(BaseModel):
    id: int
    telegram_id: int
    name: str | None
    username: str | None
    banned: bool
    free_trial_used: bool
    wallet_balance_toman: int
    last_seen_at: dt.datetime | None
    created_at: dt.datetime
    has_service: bool


class SFCustomerServiceCounts(BaseModel):
    total: int
    active: int
    by_status: dict[str, int]


class SFCustomerDetail(BaseModel):
    id: int
    telegram_id: int
    name: str | None
    username: str | None
    banned: bool
    free_trial_used: bool
    wallet_balance_toman: int
    net_ltv_toman: int
    last_seen_at: dt.datetime | None
    created_at: dt.datetime
    service_counts: SFCustomerServiceCounts


class SFLedgerRow(BaseModel):
    id: int
    kind: str
    amount_toman: int
    status: str
    method: str | None
    order_id: int | None
    txid: str | None
    chain: str | None
    note: str | None
    created_at: dt.datetime
    decided_at: dt.datetime | None


class SFOrderSnapshot(BaseModel):
    used_gb: float
    limit_gb: float
    start_date: dt.date | None
    enabled: bool
    last_online: dt.datetime | None


class SFOrderCard(BaseModel):
    id: int
    customer_id: int
    label: str | None
    status: str
    is_trial: bool
    gb: float
    days: int
    price_toman: int
    created_at: dt.datetime
    last_renewed_at: dt.datetime | None
    live_refreshed_at: dt.datetime | None
    snapshot: SFOrderSnapshot | None
    freshness: str


class SFTopupCustomerRef(BaseModel):
    id: int
    telegram_id: int
    name: str | None
    username: str | None


class SFTopupListItem(BaseModel):
    id: int
    customer: SFTopupCustomerRef
    amount_toman: int
    requested_amount_toman: int | None
    status: str
    method: str | None
    chain: str | None
    txid: str | None
    has_proof: bool
    created_at: dt.datetime
    decided_at: dt.datetime | None


class SFTopupDetail(SFTopupListItem):
    note: str | None
    credit_code_id: int | None


class SFCreditCode(BaseModel):
    id: int
    code: str
    kind: str
    percent_off: float | None
    amount_toman: int | None
    max_bonus_toman: int | None
    min_topup_toman: int
    is_gift: bool
    max_uses: int | None
    per_customer_limit: int | None
    used_count: int
    enabled: bool
    archived: bool
    archived_at: dt.datetime | None
    starts_at: dt.datetime | None
    expires_at: dt.datetime | None
    created_at: dt.datetime | None


class SFCreditCodesPage(BaseModel):
    items: list[SFCreditCode]
    next_cursor: str | None
    config_version: int


class SFCreditUsage(BaseModel):
    code: SFCreditCode
    total_redemptions: int
    unique_customers: int
    total_bonus_toman: int
    config_version: int


class SFCreditRedemption(BaseModel):
    id: int
    customer_id: int
    wallet_txn_id: int | None
    bonus_toman: int
    created_at: dt.datetime | None


class SFCreditRedemptionsPage(BaseModel):
    items: list[SFCreditRedemption]
    next_cursor: str | None
    config_version: int


class SFBroadcastJob(BaseModel):
    id: int
    kind: str
    segment: str | None
    status: str
    text: str
    total: int
    sent: int
    blocked: int
    failed: int
    pending: int
    created_at: dt.datetime | None
    canceled_at: dt.datetime | None


class SFBroadcastsPage(BaseModel):
    items: list[SFBroadcastJob]
    next_cursor: str | None
    config_version: int


class SFKeysetPage[T](BaseModel):
    items: list[T]
    next_cursor: str | None


class SFOrderCustomer(SFTopupCustomerRef):
    banned: bool


class SFOrderDetail(SFOrderCard):
    customer: SFOrderCustomer


class SFOrderLiveStatus(BaseModel):
    ok: bool
    used_gb: float | None = None
    limit_gb: float | None = None
    remaining_days: int | None = None


class SFOrderRefresh(BaseModel):
    status: SFOrderLiveStatus
    freshness: str


class SFTopupsPage(SFKeysetPage[SFTopupListItem]):
    total_hint: int | None


class SFAudiencePreview(BaseModel):
    segment: str
    count: int
    over_cap: bool
    sample: list[SFTopupCustomerRef]
    config_version: int


class SFBroadcastDetail(BaseModel):
    job: SFBroadcastJob
    config_version: int
