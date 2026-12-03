"""HTTP contracts for scheduled operation results and backup delivery."""
from pydantic import BaseModel, ConfigDict

from app.schemas.invoice import DeliveryPeriodResult, GenerateResult


class OperationStatus(BaseModel):
    status: str
    message: str


class UpdateRequestResult(OperationStatus):
    current_version: str


class BackupDeliveryResult(BaseModel):
    status: str
    filename: str
    size: int | None = None
    files: int | None = None


class RestoreResult(BaseModel):
    status: str
    db_kind: str
    restored: bool
    note: str | None = None


class BroadcastAccepted(BaseModel):
    job_id: str
    status: str
    total: int
    unregistered: int


class PanelMigrationAccepted(BroadcastAccepted):
    previous_host: str


class BroadcastOptions(BaseModel):
    periods: list[str]


class BroadcastStatus(BaseModel):
    job_id: str | None = None
    running: bool
    total: int
    sent: int
    blocked: int
    failed: int
    unknown: int | None = None
    pending: int | None = None
    sending: int | None = None
    unregistered: int
    started_at: str | None
    finished_at: str | None
    duration_s: float | None
    no_bot: bool | None = None


class MigrationPreview(BaseModel):
    total: int
    unregistered: int
    new_host: str
    previous_host: str
    aliases: list[str]
    sample_new_link: str
    sample_previous_link: str


class RatesRefreshed(BaseModel):
    rate: int | None
    ton: int | None
    avax: int | None
    effective: int | None
    ton_effective: int | None
    avax_effective: int | None


class RatesSnapshot(BaseModel):
    mode: str
    source: str
    effective: int | None
    usdt_manual: int
    usdt_auto: int
    usdt_auto_at: str
    ton_mode: str
    ton_effective: int | None
    ton_auto: int
    ton_manual: int
    ton_enabled: bool
    avax_mode: str
    avax_effective: int | None
    avax_auto: int
    avax_manual: int
    avax_enabled: bool
    stale: bool


class MonthlyResult(BaseModel):
    period: str
    synced_panels: int | None = None
    generated: GenerateResult
    delivery: DeliveryPeriodResult | None = None


class TrialQuotaResult(BaseModel):
    checked: int
    reset: int
    skipped: int
    failed: int


class BroadcastRunSummary(BaseModel):
    job_id: str
    started_at: str
    running: bool


class DomainResult(BaseModel):
    ok: bool
    error: str | None = None
    domain: str | None = None
    url: str | None = None
    persisted_env: bool | None = None
    detail: str | None = None
    message: str | None = None


class SetupResult(BaseModel):
    setup_done: bool
    domain_applied: bool
    domain: str | None = None
    url: str | None = None
    detail: str | None = None
    message: str | None = None


class DunningResult(BaseModel):
    skipped: str | None = None
    date: str | None = None
    enforced_resellers: list[str] | None = None
    reminder1: int | None = None
    reminder2: int | None = None
    warning: int | None = None
    reminder1_sent: int | None = None
    reminder2_sent: int | None = None
    warning_sent: int | None = None
    enforced: int | None = None
    enforced_dry: int | None = None
    enforcement_queued: int | None = None
    deferred: int | None = None
    on_hold: int | None = None


class EnforcementQueueResult(BaseModel):
    picked: int
    done: int
    partial: int
    failed: int
    skipped: int
    patched_users: int
    failed_users: int
    patched_admins: int
    restored_users: int
    restored_admins: int
    restore_queued: int
    reverted_midflight: int
    obsolete: int
    panels: int
    already_running: int | None = None


class BelowCostPlan(BaseModel):
    plan_id: int
    gb: int
    days: int
    price_toman: int
    floor_toman: int


class BelowCostShop(BaseModel):
    shop_id: int
    reseller_id: int
    reseller_name: str
    bot_username: str | None
    cost_per_gb: int
    enabled_ok: int
    will_close: bool
    already_closed: bool
    reachable: bool
    below: list[BelowCostPlan]


class BelowCostReport(BaseModel):
    shops_affected: int
    plans_affected: int
    shops_would_close: int
    resellers_unreachable: int
    uncovered_toman: int
    already_swept_shops: int
    pending_notices: int
    shops: list[BelowCostShop]


class BelowCostSweep(BaseModel):
    dry_run: bool
    shops: int
    failed: int
    would_disable: int | None = None
    would_close: int | None = None
    would_notify: int | None = None
    disabled: int | None = None
    closed: int | None = None
    notified: int | None = None
    shops_detail: list[BelowCostShop] | None = None


class TrialResetReport(BaseModel):
    period: str
    enabled: bool
    active_shops: int
    pending_shops: int
    shops: list[str]


class TrialResetSweep(BaseModel):
    period: str
    shops: int
    customers: int
    notified: int
    already: int
    failed: int
    dry_run: bool
    pending_shops: int | None = None
    skipped: str | None = None


class TrafficRow(BaseModel):
    panel_id: int | None
    panel_key: str
    reseller_name: str
    admin_uuid: str
    reseller_id: int | None = None
    sub_count: int | None = None
    reachable: bool | None = None
    yesterday_gb: float
    yesterday_online: int
    last_30d_gb: float
    total_users: int
    quota_gb: float
    counter_gb: float
    counter_ratio: float | None
    ratio: float | None
    flagged: bool
    panel_share_pct: float | None
    potential_toman: int | None = None


class TrafficSkippedPanel(BaseModel):
    panel_key: str
    reason: str


class TrafficScan(BaseModel):
    day: str | None = None
    scanned_at: str | None = None
    resellers_scanned: int
    flagged: int
    unreachable: int | None = None
    panels_skipped: int | None = None
    total_traffic_yesterday_gb: float | None = None
    skipped_panels_detail: list[TrafficSkippedPanel] | None = None
    rows: list[TrafficRow]


class TrafficProgress(BaseModel):
    running: bool
    scanned: int | None = None
    total: int | None = None
    panels_total: int | None = None
    panel: str | None = None
    result: TrafficScan | None = None
    error: str | None = None


class TrafficStart(BaseModel):
    status: str
    total: int
    panels: int | None = None
    running: bool | None = None
    scanned: int | None = None
    panels_total: int | None = None
    panel: str | None = None
    result: TrafficScan | None = None
    error: str | None = None


class ChannelGuardResult(BaseModel):
    skipped: str | None = None
    checked: int | None = None
    in_channel_non_reseller: int | None = None
    kicked: int | None = None
    grace: int | None = None
    dry_run: bool | None = None
    error: str | None = None


class UpdateStatus(BaseModel):
    model_config = ConfigDict(extra="allow")
    phase: str
    current_version: str
    updater_installed: bool
    message: str | None = None
    version: str | None = None
    ts: str | None = None
