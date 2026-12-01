# Hiddify Reseller Invoicing System

[![CI](https://github.com/Alighaemi9731/hiddify-invoice-system/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Alighaemi9731/hiddify-invoice-system/actions/workflows/ci.yml)

**Automated billing, payments, and enforcement for a multi-panel Hiddify VPN reseller
business.** Every month the system pulls usage from every Hiddify panel, computes each
reseller's invoice from the quota they actually sold, delivers it over Telegram, collects
crypto/card payments, and — if a reseller doesn't pay — runs a reminder → warning →
suspension cycle through the Hiddify Admin API, restoring service automatically on
payment. It replaces an error-prone manual desktop workflow with a fully audited,
self-hosted product.

Supports a fleet of Hiddify panels and their reseller hierarchies. Owner UI is **Persian (RTL)**;
all money is Toman with live crypto conversion.

**راهنمای فارسی:** [نصب، تنظیمات، امکانات و نگهداری](docs/OPERATIONS_FA.md) ·
[نصب مستقل افزونه هیدیفای](docs/PANEL_ADDON.md).

---

## What it does

### Billing engine
- **One rule, everywhere**: each reseller (with their whole sub-reseller subtree bundled)
  is billed for the **quota sold** — `Σ usage_limit_GB × price_per_GB` over services
  *created that Gregorian month* — with a configurable free-test threshold, per-reseller
  price overrides, and per-reseller exemptions.
- **Abuse-resistant metering**: reset-aware cumulative counters catch "reset usage daily"
  and "renew by editing quota" tricks and bill the missed volume as explicit extra line
  items, with per-user breakdowns sent to the reseller.
- **Safe regeneration**: one invoice per (reseller, period) — paid invoices are never
  recomputed, drafts are cheap to discard, and re-running a period can never duplicate or
  disturb settled accounting.
- **Durable financial ledger**: every invoice's money facts are mirrored to an
  append-style ledger that survives data wipes and panel/reseller removal.

### Payments
- USDT (BEP-20), TON, AVAX and card-to-card — each method individually toggleable.
- Live Toman rates (Tetherland/Wallex primary, CoinGecko-derived AVAX) with plausibility
  guards and manual fallback; every proof is tied to explicitly selected invoices and
  reviewed manually or automatically confirmed from a matching, recent on-chain TXID
  for USDT, TON or AVAX. Card transfers and screenshots require manual review.
- Confirm/reject is fully reversible, settles exactly the selected invoice set, and
  lifting a suspension on payment is a durable queued operation — not a request-path
  side effect.

### Telegram bots
- **Main bot** (owner + resellers): registration bound to the reseller's real panel
  link, channel/group membership gating, invoice delivery with per-node GB-only PDFs,
  a locked mistake-proof pay flow, sub-reseller management (suspend / freeze / GB caps /
  capacity bumps), interim current-month invoices, and an owner ops menu.
- **Storefront bots** (multi-tenant): every top-level reseller can run their *own*
  customer-facing shop bot — plans, wallet & top-ups, credit codes, auto-provisioning
  with QR, renewals, trials, broadcasts — supervised by one manager process that
  reconciles the fleet from the database.
- Both bots use docked reply-keyboard menus with FSM-locked flows: a flow always shows a
  cancel exit and the correct menu always returns when the flow ends.
- The main bot drains its previous polling task before rebuilding a failed Telegram
  session, keeping reconnects from leaving competing update receivers running.
- Storefront renewal notifications show the amount and package from that renewal's
  committed operation, including locked-price reservations and free admin renewals.
  The original purchase snapshot and later plan prices do not determine the receipt.

### Reseller web portal
- One-tap login from the bot via strictly single-use tokens (no passwords), RTL Persian
  UI, full storefront administration in the browser with a machine-verified guarantee of
  **parity** with the bot: every admin capability maps to the same audited command layer,
  so there is no portal-only mutation bypass.

### Enforcement (dunning)
- Configurable D+3 / D+5 / D+10 / D+30 reminder → warning → suspension timeline per issued,
  unpaid invoice, including undelivered invoices. Collection starts at issuance and
  is re-anchored when the owner grants a payment deadline. Once the debt that reached the
  suspension date is resolved, a newer unpaid invoice keeps its own grace period and service is
  restored. Telegram delivery is separate.
- Suspension and restore are **durable queue actions** processed in bounded, resumable
  chunks using Hiddify's native bulk operations — safe at thousands-of-users scale, with
  snapshots of prior limits for exact restore. `enforcement_enabled=false` selects
  **dry-run**; the current seed default is **true**. Review this setting before adding
  live panels; upgrades preserve saved values.
- A limits-only **freeze** mode stops a sub-reseller from creating/expanding users while
  keeping existing users online.

### Owner web panel
Dashboard (sales, collection, debtors) · Panels (sync health) · Resellers (list + tree
hierarchy, capacity meters) · Invoices · Payments · Debts · Sales · Financial history ·
Logs · Broadcast · Tools (user recovery, ops) · Backup/restore · Settings (every runtime
knob — schedules, pricing, texts, payment methods — editable live, secrets encrypted).

Capacity in the owner panel, reseller portal and capacity requests counts current panel users
across the reseller hierarchy. Historical user records remain available for billing.

Invoice lists default to billing month, newest first, in the owner panel, reseller portal,
Telegram history and payment pickers, financial history, payment details, receipts and CSV.
Same-month invoices use a stable ID order; owner table headers still allow custom sorting.

---

## Architecture

```mermaid
flowchart LR
    HP[Hiddify panels] -- backup JSON --> SYNC[Sync service]
    SYNC --> DB[(PostgreSQL 16)]
    DB --> ENGINE[Invoice engine + metering]
    ENGINE --> TG[Telegram bots]
    ENGINE --> WEB[Owner panel / reseller portal]
    TG -- payment proofs --> PAY[Payment verification]
    PAY --> DB
    DUN[Dunning scheduler] --> QUEUE[Durable enforcement queue]
    QUEUE -- Admin API --> HP
    CADDY[Caddy auto-HTTPS] --> WEB
    CADDY --> API[FastAPI backend]
```

| Component | Technology |
|---|---|
| Backend API + scheduler | Python 3.12, FastAPI, SQLAlchemy 2.0 (async), APScheduler, Alembic |
| Telegram bots | aiogram v3 (multi-bot storefront fleet + main bot in one container) |
| Database | PostgreSQL 16 (Docker volume, automated `pg_dump` backups) |
| Frontend | React + Vite + TypeScript, MUI (RTL, Vazirmatn), ECharts |
| PDFs | reportlab + arabic-reshaper + python-bidi (Persian RTL) |
| Ingress | Caddy — automatic HTTPS, SPA + API routing |
| Delivery | Docker Compose; checksum-verified immutable release archives |

```
backend/   FastAPI app: core (config/db/crypto/security), models, schemas, API routers,
           services (sync, invoice engine, metering, payments, dunning, enforcement,
           storefront, PDFs, backups), bot handlers, scheduler jobs, Alembic migrations
frontend/  Persian RTL SPA (owner panel + reseller/storefront portal)
deploy/    production compose, one-line installer, release packaging, rollback, updater
docs/      architecture, database, release process, versioning
```

---

## Installation

دو دستور مستقل داریم؛ دستور مناسب را روی سرور مربوط اجرا کنید:

| نصب | محل اجرا | اسکریپت |
|---|---|---|
| **سامانه فاکتور** | سرور مرکزی سامانه | `release-installer.sh` |
| **افزونه پنل** | هر سرور هیدیفای نسخه ۱۲.۰.۰ یا ۱۴.۲.۰ | `panel-addon-installer.sh` |

### نصب سامانه فاکتور — سرور مرکزی

Fresh Ubuntu server:

```bash
(set -e; d="$(mktemp -d)"; trap 'rm -rf "$d"' EXIT; cd "$d"; u="https://github.com/Alighaemi9731/hiddify-invoice-system/releases/latest/download"; curl -fsSLO "$u/release-installer.sh"; curl -fsSLO "$u/release-installer.sh.sha256"; sha256sum -c release-installer.sh.sha256; sudo bash release-installer.sh)
```

The installer asks nothing: it installs Docker, resolves one release tag, downloads its
immutable archive, **verifies the published SHA-256 before any code runs as root**, and
brings up the whole stack. Open the printed `http://<server-ip>` — the one-time setup
wizard first takes your domain and HTTPS activation token. Open the resulting
`https://<domain>` and enter the separate account setup token to create the owner account. Owner passwords
and authenticated API requests always require HTTPS (or a direct local connection).

- **Update** — from the panel («به‌روزرسانی سامانه», via a host-side systemd watcher) or
  `sudo bash deploy/release-installer.sh` on the server. Same verified-archive path.
- **Rollback** — `sudo bash deploy/rollback.sh vX.Y.Z` from the offline release cache,
  migration-aware (refuses a code-only rollback across a schema change).
- The database is **never** wiped by install, update, or rollback. Schema evolves through
  versioned Alembic migrations on boot, serialized by a Postgres advisory lock.
- Details: [`deploy/README.md`](deploy/README.md).

Hiddify 12.0.0 and 14.2.0 use different backup, bulk-action and password-restoration
contracts. See [panel compatibility](docs/HIDDIFY_COMPATIBILITY.md) and the
[upgrade runbook](docs/HIDDIFY_UPGRADE.md) before upgrading a panel. Passwordless
restoration requires the host add-on below.

### نصب افزونه پنل — روی هر سرور هیدیفای

همین دستور را روی هر پنل نصب‌شده و سالم اجرا کنید؛ نسخه مناسب خودکار انتخاب می‌شود:

```bash
(set -e; d="$(mktemp -d)"; trap 'rm -rf "$d"' EXIT; cd "$d"; u="https://github.com/Alighaemi9731/hiddify-invoice-system/releases/latest/download"; curl -fsSLO "$u/panel-addon-installer.sh"; curl -fsSLO "$u/panel-addon-installer.sh.sha256"; sha256sum -c panel-addon-installer.sh.sha256; sudo bash panel-addon-installer.sh)
```

نصب‌کننده بکاپ می‌گیرد، افزونه قفل/بازگردانی رمز را نصب و بارگذاری آن را بررسی
می‌کند. فقط سرویس پنل مدیریت برای بارگذاری افزونه ری‌استارت می‌شود. نصب مجدد
همان نسخه روی پنل آماده، ری‌استارت اضافی ندارد. هوک مشترک، پس از ارتقای ۱۲.۰.۰
به ۱۴.۲.۰ هم افزونه مناسب را خودکار انتخاب می‌کند.

بررسی بعد از نصب یا ارتقای هیدیفای:

```bash
sudo invoice-panel-addon --check
```

[راهنمای کامل افزونه، پیش‌نیازها، بکاپ و حذف](docs/PANEL_ADDON.md).

### First steps after install

1. **Settings** → set the Telegram bot token; `/start` the bot as owner.
2. Review enforcement before syncing live data: current seed defaults enable enforcement
   and the 72-hour registration grace. Set `enforcement_enabled=false` for dry-run and
   review `registration_enforcement_enabled`; existing saved settings survive updates.
3. **Settings** → pricing, payment methods (wallets/card), message templates, schedules.
4. **Panels** → add each Hiddify panel (admin link + API key), install/check its host
   add-on, run preflight, and sync.
5. **Invoices** → generate a period, review drafts, then issue. Issuance starts collection
   even if Telegram delivery fails. The scheduler automates the monthly run, reminders,
   syncs, rate refresh, and backups thereafter.

---

## Security model

- Secrets (panel keys, bot tokens, wallet data) are **Fernet-encrypted at rest**, masked
  on API reads, and never committed — bootstrap in `.env`, runtime config in the DB.
- Owner auth: bcrypt + CAPTCHA + rate limiting (proxy-aware) + optional TOTP 2FA and
  passkeys; JWTs carry a token epoch so a password change kills stolen tokens; setup is
  single-shot and race-proof.
- Portal/bot links are single-use, allow-listed, and server-authorized; payment txids are
  chain-validated and canonicalized; every mutation flows through audited commands.
- Releases are immutable, checksum-verified archives; CI runs hash-locked dependency
  installs, Ruff, mypy, the full test suite (including concurrency contract tests against
  real Postgres), frontend type-check/tests/build with a bundle budget, and validates the
  deploy stack. GitHub Actions are SHA-pinned.
- Encrypted-capable automatic backups (`pg_dump`) ship to the owner over Telegram;
  restore is atomic and self-sufficient across servers.

---

## Development

```bash
# Backend gate
cd backend && source .venv/bin/activate
ruff check app tests alembic && mypy app && python -m pytest

# Frontend gate
cd frontend && npx tsc --noEmit && npm test -- --run && npm run build
```

- Tests default to SQLite; concurrency-invariant tests are marked `pg_contract` and run
  against real PostgreSQL 16 in CI.
- **Single-branch policy**: all work lands directly on `main`; CI gates every push and
  releases are tagged only from green commits. No feature/release/bot branches, ever.
- Process docs: [`docs/RELEASE_PROCESS.md`](docs/RELEASE_PROCESS.md) ·
  [`docs/VERSIONING.md`](docs/VERSIONING.md)

## Documentation

| Document | Contents |
|---|---|
| [راهنمای فارسی](docs/OPERATIONS_FA.md) | نصب، شروع کار، امکانات، تغییر IP، به‌روزرسانی، بکاپ و عیب‌یابی |
| [Panel add-on](docs/PANEL_ADDON.md) | دستور مستقل افزونه هیدیفای ۱۲/۱۴، بررسی سلامت، بکاپ و حذف |
| [Panel compatibility](docs/HIDDIFY_COMPATIBILITY.md) | پشتیبانی دقیق نسخه‌ها، preflight و قراردادهای API |
| [Panel upgrade](docs/HIDDIFY_UPGRADE.md) | ارتقای مرحله‌ای هیدیفای و maintenance |
| [Broadcast](docs/BROADCAST.md) | فیلتر مخاطبان، پیش‌نمایش و ارسال هدفمند |
| [Monitoring](docs/MONITORING.md) | سلامت دیتابیس، زمان‌بند، بات‌ها و پایش بیرونی |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Full system design, data model, flows, diagrams |
| [`docs/DATABASE.md`](docs/DATABASE.md) | Schema evolution, migrations, backup/restore semantics |
| [`docs/RELEASE_PROCESS.md`](docs/RELEASE_PROCESS.md) | Release gate, packaging, deploy, smoke, rollback |
| [`docs/VERSIONING.md`](docs/VERSIONING.md) | MAJOR/MINOR/PATCH rules |
| [`deploy/README.md`](deploy/README.md) | Production stack internals, installer, updater |

---

*Private, single-operator production system. Not accepting external contributions.*

Targeted owner broadcasts support invoice-month ranges, multiple panels, debt/age/access filters,
recipient previews and CSV in both the panel and Telegram bot. See [broadcast guide](docs/BROADCAST.md).
