#!/usr/bin/env bash
# ============================================================================
#  Hiddify Reseller Invoicing System — one-line installer (Phase 2)
#
#  Target: Ubuntu 24.04 / 26.04 (detects + adapts). Installs Docker, generates
#  a secure .env, and brings up the full stack behind Caddy (automatic HTTPS).
#
#  Usage (on a fresh server, as root):
#     bash deploy/install.sh
#  or non-interactive:
#     DOMAIN=panel.example.com ACME_EMAIL=you@mail.com ADMIN_PASSWORD=... bash deploy/install.sh
# ============================================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_DIR/.env"
. "$REPO_DIR/deploy/env.sh"

c() { printf "\033[1;36m%s\033[0m\n" "$*"; }
err() { printf "\033[1;31m%s\033[0m\n" "$*" >&2; }

# ---- 0. checks --------------------------------------------------------------
if [[ $EUID -ne 0 ]]; then err "Please run as root (sudo)."; exit 1; fi

if [[ -r /etc/os-release ]]; then
  . /etc/os-release
  c "Detected: ${PRETTY_NAME:-unknown}"
  if [[ "${ID:-}" != "ubuntu" ]]; then
    err "This installer targets Ubuntu. Continuing anyway in 3s…"; sleep 3
  fi
  case "${VERSION_ID:-}" in
    24.*|25.*|26.*) ;;
    *) err "Tested on Ubuntu 24.04/26.04; yours is ${VERSION_ID:-?}. Continuing…"; sleep 2 ;;
  esac
fi

# ---- 1. inputs --------------------------------------------------------------
# Fully non-interactive. By default NOTHING is asked: the panel's first-run wizard
# (in the browser) collects username/password/domain. Power users can still preseed
# DOMAIN/ADMIN_PASSWORD via env to skip the wizard.
DOMAIN="${DOMAIN:-}"
ACME_EMAIL="${ACME_EMAIL:-}"
ADMIN_USERNAME="${ADMIN_USERNAME:-owner}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"   # empty → setup wizard runs in the browser

# ---- Behind a TLS-passthrough relay? (auto-detected) ------------------------
# When this box ALSO runs an nginx SNI relay (deploy/relay.sh) that already owns host 80/443, Caddy
# cannot bind them. In that case the panel's Caddy publishes on localhost high ports and the relay
# forwards this panel's domain to it; Caddy still gets its own Let's Encrypt cert (TLS-ALPN-01 rides
# through the SNI passthrough). A domain is REQUIRED behind a relay (it routes by domain — no bare-IP).
#
# So the SAME install command works with or without a relay: we AUTO-DETECT the relay (a host nginx is
# running) and switch modes automatically — no need to pass BEHIND_RELAY. Set BEHIND_RELAY=1/0 to force.
if [[ -z "${BEHIND_RELAY:-}" ]]; then
  if systemctl is-active --quiet nginx 2>/dev/null; then
    BEHIND_RELAY=1
    c "Detected a host nginx (TLS relay) — installing the panel BEHIND it (Caddy on localhost ports)."
  else
    BEHIND_RELAY=0
  fi
fi
if [[ "$BEHIND_RELAY" == "1" ]]; then
  CADDY_HTTP_PUBLISH="${CADDY_HTTP_PUBLISH:-127.0.0.1:8080}"
  CADDY_HTTPS_PUBLISH="${CADDY_HTTPS_PUBLISH:-127.0.0.1:8443}"
  # A domain is required — passed now OR already in .env from a prior install (so a plain re-run /
  # in-panel update on an established relay box doesn't error just because DOMAIN wasn't re-passed).
  # Read it only when .env EXISTS: on a truly fresh relay box there is no .env yet, and `sed` on a
  # missing file returns non-zero, which under `set -euo pipefail` would abort the whole install.
  _existing_domain=""
  if [[ -f "$ENV_FILE" ]]; then
    _existing_domain="$(sed -n 's/^SERVER_DOMAIN=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
  fi
  if [[ -z "$DOMAIN" && -z "$_existing_domain" ]]; then
    err "This server runs a TLS relay, so the panel installs behind it and needs a DOMAIN (there is"
    err "no bare-IP access behind a relay). Re-run with e.g.:"
    err "  DOMAIN=panel.example.com ACME_EMAIL=you@mail.com sudo -E bash deploy/install.sh"
    err "(or force a direct install with BEHIND_RELAY=0 if that host nginx is unrelated.)"
    exit 1
  fi
fi
# If not explicitly set (no BEHIND_RELAY, no CADDY_*_PUBLISH env), INHERIT any value already
# in .env, so a plain re-run or an in-panel update on a relay box doesn't silently revert the
# ports to 80/443 and re-collide with the relay. Falls back to 80/443 only when truly unset.
if [[ -z "${CADDY_HTTP_PUBLISH:-}" && -f "$ENV_FILE" ]]; then
  CADDY_HTTP_PUBLISH="$(sed -n 's/^CADDY_HTTP_PUBLISH=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
fi
if [[ -z "${CADDY_HTTPS_PUBLISH:-}" && -f "$ENV_FILE" ]]; then
  CADDY_HTTPS_PUBLISH="$(sed -n 's/^CADDY_HTTPS_PUBLISH=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
fi
CADDY_HTTP_PUBLISH="${CADDY_HTTP_PUBLISH:-80}"
CADDY_HTTPS_PUBLISH="${CADDY_HTTPS_PUBLISH:-443}"

rand() { openssl rand -base64 "${1:-48}" | tr -dc 'A-Za-z0-9' | cut -c1-"${2:-44}"; }

SERVER_IP="$(curl -fsSL https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"

# ---- 2. docker --------------------------------------------------------------
if ! command -v docker >/dev/null 2>&1; then
  c "Installing Docker…"
  apt-get update -y
  apt-get install -y ca-certificates curl gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  chmod a+r /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -y
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  systemctl enable --now docker
else
  c "Docker already installed."
fi

# ---- 3. .env ----------------------------------------------------------------
if [[ ! -f "$ENV_FILE" ]]; then
  c "Generating $ENV_FILE …"
  SECRET_KEY="$(rand 48 44)"
  DB_PASS="$(rand 24 24)"
  # One-time first-run setup token (F1): on a fresh install with no preseeded ADMIN_PASSWORD, the
  # browser wizard must present this token (printed below) to create the owner — so a scanner can't
  # claim ownership before the operator opens the page.
  SETUP_TOKEN="$(rand 48 44)"
  # Create the file 600 BEFORE writing any secret into it — otherwise there is a brief window
  # where the SECRET_KEY / DB password sit in a world-readable file (umask default) until the
  # chmod below. `install -m 600 /dev/null` makes an empty 0600 file first.
  install -m 600 /dev/null "$ENV_FILE"
  cat > "$ENV_FILE" <<EOF
APP_ENV=production
SECRET_KEY=$SECRET_KEY
ACCESS_TOKEN_EXPIRE_MINUTES=720

ADMIN_USERNAME=$ADMIN_USERNAME
ADMIN_PASSWORD=$ADMIN_PASSWORD
SETUP_BOOTSTRAP_TOKEN=$SETUP_TOKEN

POSTGRES_USER=invoice
POSTGRES_PASSWORD=$DB_PASS
POSTGRES_DB=invoice
POSTGRES_HOST=db
POSTGRES_PORT=5432
DATABASE_URL=postgresql+asyncpg://invoice:$DB_PASS@db:5432/invoice

# Domain + automatic HTTPS (Caddy)
SERVER_DOMAIN=$DOMAIN
ACME_EMAIL=$ACME_EMAIL

# Where Caddy is published on the host. Defaults grab 80/443. Behind a TLS relay
# these become 127.0.0.1:8080 / 127.0.0.1:8443 (set via BEHIND_RELAY=1).
CADDY_HTTP_PUBLISH=$CADDY_HTTP_PUBLISH
CADDY_HTTPS_PUBLISH=$CADDY_HTTPS_PUBLISH

# Bot / payments — set these from the panel Settings tab after first login,
# or fill them here before first boot.
TELEGRAM_BOT_TOKEN=
USDT_BEP20_ADDRESS=
USDT_BEP20_CONTRACT=0x55d398326f99059fF775485246999027B3197955
BSCSCAN_API_KEY=
USDT_MASTER_XPUB=
DEFAULT_PRICE_PER_GB_TOMAN=1000
TOMAN_PER_USDT=70000
EOF
  chmod 600 "$ENV_FILE"
  c "Generated SECRET_KEY + DB password (kept in $ENV_FILE, mode 600)."
else
  c "$ENV_FILE already exists — keeping it (SECRET_KEY + DB password preserved)."
fi

# Reconcile the relay/domain keys with THIS run's inputs even when .env was
# preserved from an earlier install. Without this, re-running with BEHIND_RELAY=1
# (or a new DOMAIN) on a box that already has a .env silently no-ops: the keys are
# absent, compose falls back to publishing 0.0.0.0:80/443, and Caddy collides with
# a co-located relay ("address already in use"). Idempotent upsert; secrets are
# never touched.
upsert_env() {  # <key> <value>   (values here never contain '|')
  local key="$1" val="$2"
  if grep -qE "^${key}=" "$ENV_FILE"; then
    sed -i "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  fi
}
upsert_env CADDY_HTTP_PUBLISH "$CADDY_HTTP_PUBLISH"
upsert_env CADDY_HTTPS_PUBLISH "$CADDY_HTTPS_PUBLISH"
[[ -n "$DOMAIN" ]] && upsert_env SERVER_DOMAIN "$DOMAIN"
[[ -n "$ACME_EMAIL" ]] && upsert_env ACME_EMAIL "$ACME_EMAIL"
chmod 600 "$ENV_FILE"

# ---- 4. up ------------------------------------------------------------------
c "Building and starting the stack (this can take a few minutes)…"
cd "$REPO_DIR"
COMPOSE="docker compose --env-file $ENV_FILE -f deploy/docker-compose.prod.yml"
# Clean rebuild to the latest release. `down` (WITHOUT -v) removes the old
# containers/network but KEEPS the named volumes — so the Postgres database
# (db_data) and Caddy certs survive across re-installs. Only the panel's
# «پاک‌سازی داده‌ها» wipes data.
$COMPOSE down --remove-orphans 2>/dev/null || true

# --- Guarantee the DB role password matches .env BEFORE the backend connects. ----------------
# A db_data volume from a PRIOR install keeps the password it was FIRST initialized with. If .env
# was later regenerated (e.g. a fresh install after an earlier failed attempt), the backend would
# fail with «password authentication failed for user "invoice"» and the stack would never come up
# (the exact trap that made retries so confusing). Bring up ONLY the database, then idempotently
# ALTER its role password to the current .env value via the container's local trust socket:
# a no-op on a fresh volume or when it already matches, and a self-heal when it has drifted.
DB_USER="$(sed -n 's/^POSTGRES_USER=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"; DB_USER="${DB_USER:-invoice}"
DB_NAME="$(sed -n 's/^POSTGRES_DB=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"; DB_NAME="${DB_NAME:-invoice}"
DB_PASS="$(sed -n 's/^POSTGRES_PASSWORD=//p' "$ENV_FILE" | tail -1 | tr -d '[:space:]')"
$COMPOSE up -d db
for _ in $(seq 1 30); do
  $COMPOSE exec -T db pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1 && break
  sleep 2
done
# Installer-generated passwords are alphanumeric (see rand()); only sync a safe value so the
# single-quoted SQL can't be broken. A hand-edited exotic password just skips the auto-sync.
if [[ "$DB_PASS" =~ ^[A-Za-z0-9]+$ ]]; then
  if printf "ALTER USER %s WITH PASSWORD '%s';\n" "$DB_USER" "$DB_PASS" \
       | $COMPOSE exec -T db psql -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 -q >/dev/null 2>&1; then
    c "Database role password is in sync with .env."
  else
    err "Could not pre-sync the DB role password (continuing; the database may still be starting)."
  fi
fi

$COMPOSE up -d --build --force-recreate

# ---- 5. in-panel updater (host-side watcher) --------------------------------
# Install/refresh a tiny systemd service that lets the panel's «به‌روزرسانی» button
# trigger this very script. The backend container is sandboxed (no Docker socket), so a
# host-side helper is the safe way to rebuild. Idempotent: re-running the installer
# updates the unit. Skipped gracefully if systemd isn't available.
if command -v systemctl >/dev/null 2>&1; then
  c "Installing the in-panel update watcher (systemd: hiddify-updater)…"
  mkdir -p "$REPO_DIR/update"
  cat > /etc/systemd/system/hiddify-updater.service <<UNIT
[Unit]
Description=Hiddify Invoice System — in-panel update watcher
After=docker.service network-online.target
Wants=docker.service

[Service]
Type=simple
Environment=REPO_DIR=$REPO_DIR
Environment=UPDATE_DIR=$REPO_DIR/update
ExecStart=/usr/bin/env bash $REPO_DIR/deploy/updater.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  chmod +x "$REPO_DIR/deploy/updater.sh" 2>/dev/null || true
  systemctl daemon-reload
  if [[ "${IN_PANEL_UPDATE:-0}" == "1" ]] && systemctl is-active --quiet hiddify-updater; then
    systemctl enable hiddify-updater >/dev/null 2>&1 || true
  else
    systemctl enable --now hiddify-updater >/dev/null 2>&1 \
      && systemctl restart hiddify-updater >/dev/null 2>&1 || true
  fi
  c "Update watcher active — the panel can now self-update."

  # External health monitor (Wave 7): probes the public /health from the HOST every
  # 2 minutes and Telegram-alerts the owner on consecutive failures — the app's own
  # alerting runs inside the containers it is meant to watch. Runbook: docs/MONITORING.md
  c "Installing the external health monitor (systemd: hiddify-healthwatch)…"
  cat > /etc/systemd/system/hiddify-healthwatch.service <<UNIT
[Unit]
Description=Hiddify Invoice System — external health probe
After=docker.service network-online.target

[Service]
Type=oneshot
Environment=REPO_DIR=$REPO_DIR
EnvironmentFile=-/etc/hiddify-healthwatch.env
ExecStart=/usr/bin/env bash $REPO_DIR/deploy/healthwatch.sh
UNIT
  cat > /etc/systemd/system/hiddify-healthwatch.timer <<UNIT
[Unit]
Description=Run the Hiddify Invoice health probe every 2 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
AccuracySec=30s

[Install]
WantedBy=timers.target
UNIT
  chmod +x "$REPO_DIR/deploy/healthwatch.sh" 2>/dev/null || true
  systemctl daemon-reload
  systemctl enable --now hiddify-healthwatch.timer >/dev/null 2>&1 || true
  c "Health monitor active (hiddify-healthwatch.timer, every 2 min)."
else
  err "systemd not found — the in-panel «به‌روزرسانی» button won't work (update from the terminal instead)."
fi

# English banner — terminals render LTR, so RTL Persian looks scrambled here.
VER="$(cat "$REPO_DIR/VERSION" 2>/dev/null || echo "")"
# If a domain was configured on a prior install (kept in .env), the panel lives at
# https://<domain> and the bare IP redirects there — point the user at the domain.
EXISTING_DOMAIN="$(read_env_value SERVER_DOMAIN "$ENV_FILE")"
if [[ -n "$EXISTING_DOMAIN" ]]; then
  URL="https://$EXISTING_DOMAIN"
else
  URL="http://$SERVER_IP"
fi

SETUP_TOKEN_ENV="$(read_env_value SETUP_BOOTSTRAP_TOKEN "$ENV_FILE")"
TOKEN_LINE=""
if [[ -n "$ADMIN_PASSWORD" ]]; then
  LOGIN_NOTE="Log in with the username/password you set (user: $ADMIN_USERNAME)."
elif [[ -n "$EXISTING_DOMAIN" ]]; then
  LOGIN_NOTE="Already set up — log in with your existing username/password (your data was kept)."
else
  LOGIN_NOTE="First run: activate your domain/HTTPS with the setup token, then create the owner on HTTPS."
  # F1: the wizard requires this one-time token so nobody can claim ownership before you.
  [[ -n "$SETUP_TOKEN_ENV" ]] && TOKEN_LINE="  Setup token (enter it on the first-run page): $SETUP_TOKEN_ENV"
fi
if [[ -z "$ADMIN_PASSWORD" && -n "$SETUP_TOKEN_ENV" ]]; then
  TLS_SETUP_TOKEN="$(printf 'invoice-setup-tls:%s' "$SETUP_TOKEN_ENV" | sha256sum | cut -d' ' -f1)"
  TOKEN_LINE="  HTTPS activation token (HTTP/IP page): $TLS_SETUP_TOKEN
  Account setup token (enter ONLY on the HTTPS page): $SETUP_TOKEN_ENV"
fi

c "Running post-deploy smoke checks…"
bash "$REPO_DIR/deploy/smoke.sh"

cat <<DONE

────────────────────────────────────────────────────────────
  Installation complete${VER:+  (v$VER)}.

  Open in your browser:
      $URL

  $LOGIN_NOTE
${TOKEN_LINE:+$TOKEN_LINE
}  After login, set your Bot token, USDT wallet and BscScan key under Settings.

  Manage from the server (run as root):
      Update :  cd $REPO_DIR && sudo bash deploy/release-installer.sh
      Rollback:  cd $REPO_DIR && sudo bash deploy/rollback.sh vX.Y.Z
      Logs   :  cd $REPO_DIR && docker compose --env-file .env -f deploy/docker-compose.prod.yml logs -f
      Restart:  cd $REPO_DIR && docker compose --env-file .env -f deploy/docker-compose.prod.yml restart
────────────────────────────────────────────────────────────
DONE
