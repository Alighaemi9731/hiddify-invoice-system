# Architecture

Hiddify Reseller Management & Invoicing System — production architecture.

## 1. Overview

The system automates what was previously a manual monthly process: read every Hiddify
panel, work out what each reseller sold, bill them, deliver the invoice on Telegram,
collect manually or automatically verified payments, and chase/suspend non-payers.

Design principles:

- **One source of usage truth:** each panel's backup JSON (read), snapshotted into Postgres.
- **Separate reads and writes:** sync reads panel backups; enforcement, reseller management,
  storefront provisioning, renewals and deletion use scoped panel write operations.
- **Bootstrap vs runtime config:** `.env` only bootstraps; the owner edits everything else from the web panel (stored in DB, secrets encrypted).
- **Separate workers:** API, scheduler and bot run in separate containers using shared
  application services and PostgreSQL; host systemd manages updating and external monitoring.

## 2. Components & data flow

```mermaid
flowchart LR
    subgraph Panels["Hiddify panels (12.0.0 / 14.2.0)"]
        P1[(Panel 1)]
        P2[(Panel N)]
    end

    subgraph Backend["Backend (FastAPI); scheduler = separate container since v1.100.2"]
        SYNC[Sync service<br/>PanelClient: backup-JSON adapter]
        DB[(PostgreSQL<br/>snapshots, invoices,<br/>payments, settings)]
        ENGINE[Invoice engine<br/>+ pricing Toman→USDT]
        PDF[PDF builder<br/>Persian / RTL]
        DUN[Dunning + enforcement<br/>PanelClient: admin-API adapter]
        PAY[Payment workflow<br/>manual review + on-chain TXID verification]
        API[REST API + JWT auth]
        SCHED[Scheduler<br/>monthly + daily jobs]
    end

    subgraph Clients
        WEB[Owner web panel<br/>React SPA · RTL · Persian]
        BOT[Telegram bot<br/>aiogram v3]
    end

    RESELLER([Reseller])
    CHAIN[(BSC / TON / Avalanche<br/>chain readers)]
    CHANNEL[[Announcement channel]]

    P1 -- backup JSON --> SYNC
    P2 -- backup JSON --> SYNC
    SYNC --> DB
    SCHED --> SYNC
    SCHED --> ENGINE
    SCHED --> DUN
    ENGINE --> DB
    ENGINE --> PDF
    DB --> API
    API --> WEB
    ENGINE -- invoice --> BOT
    DUN -- reminders/warnings --> BOT
    DUN -- disable users / zero limits --> P1
    BOT <--> RESELLER
    BOT -- membership check --> CHANNEL
    RESELLER -- chosen invoice + proof --> BOT
    BOT --> PAY
    PAY -. verify TXID .-> CHAIN
    PAY -- mark paid + auto-restore --> DUN
```

## 3. Monthly invoicing sequence

```mermaid
sequenceDiagram
    participant S as Scheduler
    participant SY as Sync
    participant E as Invoice engine
    participant B as Bot
    participant R as Reseller
    participant V as Payment review
    participant P as Hiddify panel

    S->>SY: sync all panels (start of month)
    SY->>P: GET backup JSON
    P-->>SY: admins + users
    SY->>SY: upsert resellers + end_user_snapshots
    S->>E: generate invoices for previous month
    E->>E: bundle sub-resellers; Σ usage_limit_GB of services created in month (skip 1GB); ×price; →USDT
    E->>E: issue invoice and start collection clock
    E->>B: attempt invoice delivery
    B->>R: invoice text + exact-invoice payment button
    Note over S,R: collection runs from issuance, even without delivery; D+3/5/10/30 (dry-run when enforcement_enabled=false)
    R->>B: choose invoice; submit TXID/receipt
    B->>V: create pending payment for that invoice
    V->>V: review proof or verify recent matching TXID on-chain
    Note over V: card/screenshots require manual review; TXID auto-confirm follows configured gates
    V-->>B: payment confirmed
    V->>S: queue durable restore if enforced
    S->>P: worker re-enables users and restores limits
    B->>R: payment confirmed
```

## 4. Reseller ↔ Telegram matching

The bot gates on **announcement-channel membership** (`getChatMember`), then asks the
reseller to paste their panel link, e.g.
`https://<host>/<path>/<uuid>/#<tag>`. The system parses **host + path + uuid**
(rest ignored): `path` identifies the panel, `uuid` matches `resellers.admin_uuid`,
`#tag` is stored as `link_tag`. On match we bind `bot_chat_id` so invoices/reminders
reach that reseller. `panel_telegram_id` (when the panel has it) is a secondary auto-match.

Database schema changes are versioned under `backend/alembic/versions`. On startup, fresh
databases migrate from the baseline to head. An older database without `alembic_version` is
stamped at the baseline only after all expected tables and columns are present; PostgreSQL
uses an advisory lock so the backend and bot cannot race the migration.

## 5. PanelClient interface

```mermaid
classDiagram
    class PanelClient {
        <<interface>>
        +fetch_backup(panel) PanelData
        +set_user_enabled(panel, user_uuid, enabled)
        +set_admin_limits(panel, admin_uuid, max_users, max_active_users)
    }
    class BackupJsonClient {
        +fetch_backup(panel) PanelData
    }
    class AdminApiClient {
        +set_user_enabled(...)
        +set_admin_limits(...)
    }
    PanelClient <|.. BackupJsonClient
    PanelClient <|.. AdminApiClient
```

Read path = `BackupJsonClient` (v12 `/admin/backup/backupfile/`, v14
`/api/v2/admin/backup/download/`; see [compatibility](HIDDIFY_COMPATIBILITY.md)). Write path =
`AdminApiClient` (Hiddify Admin REST API, needs the per-panel admin API key). Enforcement
uses the write path. New read/payment adapters should be introduced only with an implemented
workflow and migration, not as dormant enum values.

## 5b. Reseller web portal & storefront management surface

The reseller-facing SPA at `/portal/*` is fully independent of the owner app (own auth context,
own `portal_token`). A reseller reaches it from their Telegram bot: the bot mints a short-lived,
single-use login token (`portal_auth.create_portal_login_token`) inside an HTTPS URL; the SPA's
`/portal/login` posts it to `POST /api/portal/auth/exchange`, which consumes the token's `jti`
(via `portal_login_nonce`, strictly one-time) and returns a 30-day sliding reseller JWT
(`role=reseller`). Every `/api/portal/*` route depends on `get_current_reseller` (secure-transport
gate + a per-request reseller-row check, so unbinding a reseller revokes access immediately).

Resellers who run a per-reseller VPN storefront bot manage the whole shop from
`/api/portal/storefronts/*` (`portal_storefront.py`), which is backed by the SAME shared, audited,
idempotent command/query layer the storefront bot uses — `storefront_admin` (money + config mutations,
each one transaction with an idempotency claim + audit event), `storefront_customers`/`storefront_reporting`
(tenant-scoped reads), `storefront_provision` (panel I/O). A machine-readable parity inventory
(`backend/tests/fixtures/storefront_admin_parity.json`) plus `tests/test_storefront_parity.py` prove
every admin-bot capability has a portal equivalent and that no portal mutation handler bypasses the
shared layer with a direct session write (an AST no-bypass scan). The storefront-admin bot is a compact
inline home for the owner whose HTTPS button opens the portal directly; co-admins keep the full legacy
bot keyboard (no portal RBAC). Login/notification deep-links carry a `next` that is validated by a
strict default-deny allowlist (`app/core/portal_deeplink.validate_next`: only `/portal/storefront/{id}`
+ a registered SPA suffix; rejects schemes, `//`, backslashes, control chars, `..`, double-encoding) and
then tenant-authorized by `POST /api/portal/authorize-next` (`require_owned_storefront`), so a stale or
forged `next` degrades to the owner's dashboard with no open redirect and no cross-tenant existence leak.

## 6. Deployment

Production Compose runs `db`, `backend`, `scheduler`, `bot`, `frontend`, and `caddy`. The
backend, scheduler, and bot share the same code image and DB. Since v1.100.2 the scheduler is
its **own container** (`RUN_SCHEDULER=true`, exactly one replica) so a heavy job — panel sync,
monthly invoicing, backup — cannot contend with API requests for the event loop or the API's
connection pool; the backend container runs no scheduler jobs. Caddy provides same-origin API
routing and automatic TLS. Backend readiness calls `/health`, which executes `SELECT 1`; Caddy
does not start until that database-aware probe is healthy.

Production updates never execute a mutable branch script as root. Each GitHub Release
contains an application archive and SHA-256 file. The host updater resolves one exact tag,
verifies the archive, applies its tracked-file manifest, rebuilds, and runs
`deploy/smoke.sh`. Verified archives remain in `update/releases` and
`deploy/rollback.sh vX.Y.Z` reapplies a cached prior release without network access.

`deploy/docker-compose.staging.yml` is an isolated validation stack: separate named
volumes, localhost-only ingress, scheduler disabled, and no Telegram bot. It is suitable
for Playwright/workflow checks without touching production data or external chats.

## 7. Quality gates

Backend Docker and CI installs use pip-compiled, hash-locked manifests. Backend CI runs
`pip check`, Ruff, mypy, and pytest. The integrated workflow gate executes billing,
manual payment confirmation, financial-ledger persistence, and creation of a readable
database backup. Alembic drift is checked against a freshly migrated database.

Frontend installs use `npm ci`; CI also runs `npm audit`. Vite/Rolldown splits large
dependencies into bounded React, UI, data, animation, ECharts, and zrender chunks.
`npm run build` runs TypeScript checking and enforces the per-chunk ceiling in
`frontend/scripts/check-bundle.mjs` (currently **600 KiB**, and the same script bans the
`echarts-for-react` runtime). The largest chunk today is `vendor-charts` at ~553 KiB.

Repeating scheduler jobs use `IntervalTrigger` with a fixed Tehran-local epoch anchor.
This preserves true spacing for non-divisor values such as 7 hours or 17 minutes while
remaining stable across restarts. Monthly invoicing and daily dunning remain calendar cron
jobs. All schedule settings, including `rate_refresh_hours`, are live-applied. Each repeating
job carries its **own** anchor offset so that independent jobs do not fire on the same minute:
their memory peaks add, and a shared midnight epoch once put the scheduler at ~87% of its cap
four times a day. See [monitoring](MONITORING.md) for worker health and applied schedules.

The active enums intentionally contain only values produced by implemented workflows.
Migration `3f2a7c91b8e4` normalizes obsolete labels from older installations before the
application reads them.


### Scheduler configuration and monthly recovery

The scheduler container owns all triggers. A fixed 15-second reconciliation job reads committed
schedule settings from the shared database, reschedules only changed triggers, and publishes its
applied configuration and actual next execution times. API saves do not depend on an in-process
scheduler or a container restart. The authenticated `GET /api/settings/schedule` reports applied,
pending, or unavailable (worker snapshot older than 60 seconds); Settings shows this separately
from the saved values. Unchanged polls never move a pending execution or re-anchor interval jobs.

A fixed once-per-minute recovery job checks only the previous Gregorian billing month, after the
configured day/hour in the scheduler timezone (Asia/Tehran by default). `monthly_billing_runs`
persists attempts, completion and retry deadlines. A dedicated PostgreSQL session advisory lock
serializes cron/recovery workers across the sync/generation/delivery commits. Failed/partial runs
retry at five-minute intervals, up to three attempts, then remain visible for operator review.
Unregistered and bot-blocking recipients are reported without keeping the whole cycle retrying.
Successful cycles do not replay after restarts or a day/hour edit, and older months are not swept.

Financial issuance and Telegram delivery share an invoice-specific PostgreSQL advisory lock.
Automatic delivery rechecks that the invoice is draft/owed and has no successful first delivery;
paid/canceled/already-delivered invoices are skipped. Generation leaves issued accounting unchanged. As with any Telegram send, an abrupt crash after Telegram accepts a
message but before the database records it leaves an unavoidable delivery ambiguity; Telegram
provides no transactional idempotency key. An explicit manual resend remains intentional.


Exempt resellers' descendants are intentionally unbilled and do not count as orphaned
subtrees. After repairing a failed cycle, an operator may invoke `monthly_billing.run_due`
with `retry_failed=True` for one explicit retry. This preserves the cumulative attempt count,
records `manual_retry` in the result, and never replays a completed cycle.

## Financial issuance and incomplete registration

`draft` means calculated but not financially issued. The legacy database/API value `sent` now
means issued and unpaid. The compact invoice UI projects this separately as described below. `issued_at` records financial
issuance, `collection_started_at` starts the collection clock, and `sent_at` records only the first
successful Telegram delivery. Resends never reset any of these timestamps. Reversing a payment
restarts only `collection_started_at`; an explicit deferral still restarts the cycle from its date.
The warning and enforcement day settings determine `due_on` and `enforcement_on` from that clock,
using the Tehran calendar. Delivery has its own status and attempt timestamp on the invoice.

The monthly job issues drafts into the financial ledger before attempting delivery. The existing
«ارسال» action issues first even if Telegram delivery fails; the issue-only API stays compatible.
Unregistered, blocked, and failed deliveries cannot leave issued debt outside dunning. A bounded
worker catch-up sends up to 20 undelivered owed invoices per tick, only to registered recipients;
failed/blocked attempts are throttled to hourly. A successful delivery is never automatically resent.

A resumable, session-locked startup recovery (`billing_issuance_recovery_v1`) issues positive
historical drafts with invoice delivery failure evidence and no successful invoice delivery.
It preserves stored amounts/lines and gives the full current collection cycle starting at recovery,
never the historical billing month. Existing first-successful delivery clocks remain unchanged.
Unproven drafts and exempt/non-root accounts stay in a review report exposed at
`GET /api/invoices/recovery-report`; recovery never invents missing months or backdates debt.

Existing unregistered billable roots get one full current enforcement cycle from upgrade for
registration. Newly discovered roots get `registration_grace_hours` (72 by default), evaluated by
the enforcement worker only after a healthy panel sync. Owners, exempt roots, and sub-resellers
are not independently required to register. `registration_enforcement_enabled` controls this
policy; the existing global real/dry-run switch still controls panel writes. Registration-only
suspension uses the existing resumable snapshot/restore worker and is stored separately from
financial delinquency. Payment cannot bypass incomplete registration, and linking a bot cannot
release an independent financial suspension. The bot and portal remain available for registration
and payment while panel service is suspended.


## Invoice state, Telegram delivery and verified end-user removal

Invoice lists and CSV show the financial state and delivery of the current content version.
`issued` is the financial projection of the stored `sent` value. An issued invoice can be
`undelivered` while its collection clock runs. `last_delivered_at` records the most recent
successful delivery, including a previous version. Older successes with no known content version
display `unknown`. Clients can filter export and list data by `financial_status` and
`message_delivery`. The legacy `display_status` and `status` filters retain their existing
semantics. Discarding drafts affects only genuinely unissued records.

Preparing a delivery captures a versioned snapshot. Rendering and Telegram calls run after the
billing transaction commits. The final update checks that the snapshot still matches the invoice.
Approved corrections to historical financial records require a current preview and a reason.
They record the owner, time and before/after state in the same transaction.

Hiddify v14 soft deletes users and retains their records in backups. A successful operator removal
now stores `(panel_id, user_uuid, removed_at)` in `end_user_removals` atomically with the local
snapshot/meter purge, after verifying absence with the explicit super-admin key. Malformed success
responses or missing numeric IDs cannot prove absence. Deletion shares sync's per-panel write lock;
a backup fetched before removal cannot recreate it. Later tombstones are ignored for deliberately
purged users. A later live backup proving an actual restore/recreation clears that marker and bills
the service normally. Ordinary deletions outside this workflow retain the existing terminal-usage
billing rules. High-volume warnings also honor `panel_deleted`, even on a freshly synced snapshot.
