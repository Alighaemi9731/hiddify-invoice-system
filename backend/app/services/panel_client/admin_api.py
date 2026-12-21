"""
Write adapter: Hiddify Admin REST API (v2). Used for enforcement (disable users,
zero an admin's limits) and restore. Needs the per-panel admin API key.

Endpoints (relative to https://<host>/<proxy_path>/api/v2/admin — the admin UUID is
NOT in the path; it travels in the Hiddify-API-Key header):
  PATCH /user/{uuid}/        body {"enable": false}
  PATCH /admin_user/{uuid}/  body {"max_users": 0, "max_active_users": 0}
Auth header: Hiddify-API-Key: <admin_api_key (the admin uuid)>
"""
from __future__ import annotations

import html
import logging
import re
import uuid as uuidlib
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from typing import Literal

import httpx

from app.services.panel_client.backup_json import BackupJsonClient
from app.services.panel_client.base import PanelClient, PanelData
from app.services.panel_maintenance import writable_panel

log = logging.getLogger("panel.admin_api")

# Flask-Admin mounts each model view under the LOWERCASED MODEL CLASS NAME, and Hiddify registers
# the admin view as `flaskadmin.add_view(AdminstratorAdmin(AdminUser, db.session))` — so the admin
# list lives at `/admin/adminuser/`, NOT at `/admin/admin/` (that path 404s with a JSON body, which
# is exactly how the lockout silently failed for every admin until 2026-07-31). The user list, by the
# same rule, is `/admin/user/`. Verified against a live v12 panel + the upstream source.
ADMIN_LIST_PATH = "/admin/adminuser/"


class UserLimitError(RuntimeError):
    """Raised when the panel rejects a create because the admin's max_users is reached."""


class AdminExistsError(RuntimeError):
    """The panel already has an admin with the uuid we tried to create ("The admin exists")."""


class AdminVerificationError(RuntimeError):
    """A create may have committed, but its identity/permissions were not verified.

    Callers must not invite a blind retry or hand out an unverified account's login link.
    Messages contain no remote payloads, URLs or credentials.
    """


# Match Hiddify 14's migrated agent defaults. These two subscription customizations are
# normal reseller actions; creating sub-admins or managing infrastructure is not.
AGENT_CAPABILITIES = {
    "add_sub_admins": False,
    "override_preferred_outbound": False,
    "add_extra_sublinks": True,
    "modify_user_extra": True,
    "modify_domains": False,
    "modify_outbounds": False,
}


class PanelAuthError(RuntimeError):
    """The panel refused the credentials we authenticated a WEB-UI request with.

    Hiddify answers an unauthenticated *page* request with `302 → login`, never a 4xx
    (`auth_before_request` → `logout_redirect`; only `/api/` paths get a JSON 403). A status-only
    `>= 400` check therefore reads the login redirect as a page worth scraping, and the failure
    surfaces as whatever the empty body lacks — which is how a **deleted admin** was reported for
    five retries as "Hiddify bulk user action has no CSRF token" (2026-08-06). Distinguishing it
    lets callers ask the real question ("does this admin still exist?") instead of retrying a
    credential that can never work.
    """


class PanelOperationError(RuntimeError):
    """A safe operation error for durable progress and operator reports."""

    def __init__(self, code: str, *, status: int | None = None, retryable: bool = False):
        self.code = code
        self.status = status
        self.retryable = retryable or status in (408, 429) or (status is not None and status >= 500)
        super().__init__(f"{code} (HTTP {status})" if status is not None else code)


PasswordOutcome = Literal["updated", "unchanged", "missing"]


def _password_document(response: httpx.Response, error: str) -> dict:
    if response.status_code != 200:
        raise PanelOperationError(error, status=response.status_code)
    try:
        body = response.json()
    except ValueError:
        raise PanelOperationError("password_invalid_response") from None
    if not isinstance(body, dict) or body.get("extension_version") != 1:
        raise PanelOperationError("password_invalid_response")
    return body


def _mask_key(key: str | None) -> str:
    """A uuid IS a credential on Hiddify — identify it in errors/logs by its prefix only."""
    return f"{key[:8]}…" if key else "<none>"


def _redirect_target(response: httpx.Response) -> str:
    return (response.headers.get("location") or "")[:200]


def _is_login_redirect(response: httpx.Response) -> bool:
    """Is this response Hiddify's login screen rather than a normal post-action redirect?

    `redirect_to_login()` sends `/<proxy_path>/?force=1&next=…`; a successful Flask-Admin action
    redirects back to the list URL we passed. `force=1` is the discriminator — without it a POST
    bounced to the login page would be recorded as a successful bulk write.
    """
    if not 300 <= response.status_code < 400:
        return False
    return "force=1" in _redirect_target(response)


def _tag_attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*=\s*["\']([^"\']*)["\']', tag, re.I)
    return m.group(1) if m else None


def _scrape_edit_form_fields(html_text: str) -> dict[str, str]:
    """Mirror a Flask-Admin edit <form>: return every current field value so we can resend it
    verbatim. Isolates the form block that carries `new_password` (the admin edit form), then reads
    inputs (skipping submit/button/file; a checkbox/radio only when `checked`), the selected <option>
    of each <select>, and each <textarea>'s body. Injecting one field into this mirror is the safest
    way to submit the form without inventing values that could overwrite name/limits/uuid."""
    block = None
    for m in re.finditer(r"<form\b[^>]*>(.*?)</form>", html_text, re.S | re.I):
        if "new_password" in m.group(1):
            block = m.group(1)
            break
    if block is None:
        return {}
    fields: dict[str, str] = {}
    for tag in re.finditer(r"<input\b[^>]*?>", block, re.I):
        t = tag.group(0)
        name = _tag_attr(t, "name")
        if not name:
            continue
        typ = (_tag_attr(t, "type") or "text").lower()
        if typ in ("submit", "button", "image", "file", "reset"):
            continue
        if typ in ("checkbox", "radio"):
            if re.search(r"\bchecked\b", t, re.I):
                fields[name] = html.unescape(_tag_attr(t, "value") or "y")
            continue
        fields[name] = html.unescape(_tag_attr(t, "value") or "")
    for sm in re.finditer(
        r'<select\b[^>]*?\bname\s*=\s*["\']([^"\']+)["\'][^>]*?>(.*?)</select>', block, re.S | re.I
    ):
        name, body = sm.group(1), sm.group(2)
        opt = re.search(
            r'<option\b[^>]*?\bselected\b[^>]*?\bvalue\s*=\s*["\']([^"\']*)["\']', body, re.I
        ) or re.search(
            r'<option\b[^>]*?\bvalue\s*=\s*["\']([^"\']*)["\'][^>]*?\bselected\b', body, re.I
        )
        if opt is None:
            opt = re.search(r'<option\b[^>]*?\bvalue\s*=\s*["\']([^"\']*)["\']', body, re.I)
        if opt is not None:
            fields[name] = html.unescape(opt.group(1))
    for tm in re.finditer(
        r'<textarea\b[^>]*?\bname\s*=\s*["\']([^"\']+)["\'][^>]*?>(.*?)</textarea>',
        block,
        re.S | re.I,
    ):
        fields[tm.group(1)] = html.unescape(tm.group(2))
    return fields


@dataclass(frozen=True)
class UserIdentity:
    """What the panel says about one end-user right now: its rowid and its owning admin."""

    panel_user_id: int | None
    added_by_uuid: str | None
    enabled: bool | None = None


@dataclass(frozen=True)
class RenewUserTarget:
    """Absolute, replayable panel state for one storefront renewal."""

    usage_limit_gb: float
    package_days: int
    prior_start_date: str | None

    @property
    def body(self) -> dict:
        return {
            "usage_limit_GB": self.usage_limit_gb,
            # CLEAN RESET: zero the consumed counter so a renewal is a FRESH plan (limit = the plan
            # sold, remaining = the whole plan) instead of the old cumulative `used + gb`, which
            # inflated the quota every cycle and over-billed the reseller. Auto-renew fires at
            # near-exhaustion, so resetting forfeits ~no volume. Hiddify accepts + persists this
            # (verified on prod). `start_date: None` restarts the day-clock on first connect.
            "current_usage_GB": 0,
            "package_days": self.package_days,
            "start_date": None,
            "enable": True,
        }


class AdminApiClient(PanelClient):
    def __init__(self, timeout: float = 90.0) -> None:
        # Hiddify reapplies the whole proxy config on each user PATCH, which can take a
        # while on a busy panel — keep a generous timeout so disabling users doesn't fail.
        self.timeout = timeout
        # Numeric ids are volatile. This map lives only for this client/pass and is
        # populated by fresh per-target reads, never persisted across queue retries.
        self._user_targets: dict[tuple[str, int], str] = {}
        self.activation_capacity: Callable[[str, int], AbstractAsyncContextManager] | None = None

    def _headers(self, panel, api_key: str | None = None) -> dict:  # noqa: ANN001
        # In Hiddify v2 the API key IS an admin's uuid. `api_key` lets a caller act AS a
        # specific admin (needed because the panel only lets you edit a user if you're the
        # super-admin OR the user's own creator). Falls back to the configured key / owner.
        key = api_key or panel.admin_api_key or panel.owner_uuid
        if not key:
            raise RuntimeError(f"Panel '{panel.key}' has no admin API key / owner uuid")
        return {"Hiddify-API-Key": key, "Accept": "application/json"}

    async def fetch_backup(self, panel) -> PanelData:  # noqa: ANN001
        """Use the same validated, dual-generation backup contract as scheduled sync."""
        return await BackupJsonClient(timeout=self.timeout).fetch_backup(panel)

    @writable_panel
    async def set_user_enabled(  # noqa: ANN001
        self, panel, user_uuid: str, enabled: bool, *, api_key: str | None = None
    ) -> None:
        url = f"{panel.admin_api_base}/user/{user_uuid}/"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.patch(
                url, headers=self._headers(panel, api_key), json={"enable": enabled}
            )
            # Surface the panel's actual response body on error (status code alone is
            # rarely enough to diagnose why a disable was rejected).
            if resp.status_code >= 400:
                raise RuntimeError(f"PATCH user {resp.status_code}: {resp.text[:300]}")

    @writable_panel
    async def create_user(  # noqa: ANN001
        self, panel, *, name: str, gb: float, days: int, api_key: str | None = None,
        user_uuid: str | None = None,
    ) -> str:
        """Create ONE end-user via the v2 admin API and return its uuid.

        Authenticate AS the reseller (api_key = their admin_uuid): the panel then sets the new
        user's `added_by_uuid` to that admin automatically, so it's billed/owned correctly. The
        POST runs `quick_apply_users` server-side, so the user works immediately (no manual apply).
        We supply our own uuid4 so we know the sub-link without parsing the response. A panel
        rejection for the admin's max_users is surfaced as `UserLimitError`."""
        uid = user_uuid or str(uuidlib.uuid4())
        url = f"{panel.admin_api_base}/user/"
        body = {
            "uuid": uid,
            "name": name,
            "usage_limit_GB": float(gb),
            "package_days": int(days),
            "enable": True,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, headers=self._headers(panel, api_key), json=body)
        if resp.status_code < 400:
            try:
                data = resp.json()
                if isinstance(data, dict) and data.get("uuid"):
                    return str(data["uuid"])
            except Exception:  # noqa: BLE001 — response may not be JSON; our uuid is authoritative
                pass
            return uid
        text = resp.text[:300]
        low = text.lower()
        if resp.status_code in (400, 403) and any(
            k in low for k in ("max", "limit", "quota", "exceed", "ظرفیت", "حداکثر")
        ):
            raise UserLimitError(text)
        raise RuntimeError(f"POST user {resp.status_code}: {text}")

    async def get_user_identity(  # noqa: ANN001
        self, panel, user_uuid: str, *, api_key: str | None = None
    ) -> UserIdentity | None:
        """Hiddify's numeric id **and current owning admin** for ONE user via `GET /user/{uuid}/`.

        Used by enforcement to resolve only the reseller's TARGET users (the bulk action needs
        numeric rowids) instead of downloading the entire panel user list — far gentler on large
        panels. Returns None if the user is absent on the panel (404) so the caller skips it; other
        HTTP errors raise so the caller's retry path handles them.

        `added_by_uuid` rides along free of charge because a queued action carries a user→owner map
        FROZEN at queue time, and ownership moves: deleting a sub-admin in Hiddify re-parents its
        users to the parent. Acting on the frozen map would then disable a user that now belongs to
        somebody else entirely."""
        url = f"{panel.admin_api_base}/user/{user_uuid}/"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=self._headers(panel, api_key))
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise RuntimeError(f"GET user {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("GET user returned an invalid record; absence is unconfirmed")
        if data.get("uuid") != user_uuid:
            raise RuntimeError("GET user returned a different UUID; refusing ambiguous identity")
        uid = data.get("id")
        if type(uid) is int and uid > 0:
            self._user_targets[(panel.admin_api_base, uid)] = user_uuid
        owner = data.get("added_by_uuid")
        return UserIdentity(
            panel_user_id=uid if type(uid) is int and uid > 0 else None,
            added_by_uuid=str(owner).strip().lower() if owner else None,
            enabled=data.get("enable") if isinstance(data.get("enable"), bool) else None,
        )

    async def get_user_id(  # noqa: ANN001
        self, panel, user_uuid: str, *, api_key: str | None = None
    ) -> int | None:
        """The numeric id alone — see `get_user_identity`."""
        identity = await self.get_user_identity(panel, user_uuid, api_key=api_key)
        if identity is not None and (identity.panel_user_id is None or identity.panel_user_id <= 0):
            raise RuntimeError("GET user has no usable numeric id; user is not proven absent")
        return identity.panel_user_id if identity else None

    async def admin_exists(  # noqa: ANN001
        self, panel, admin_uuid: str, *, api_key: str | None = None
    ) -> bool | None:
        """Does this admin still exist on the panel? True / False (definitively gone) / None (unknown).

        The three-valued answer is the point: "gone" must never be inferred from a timeout or a 500,
        because acting on a wrong "gone" would silently cancel a real suspension. Only Hiddify's own
        404 counts — and on `/api/` paths a rejected key aborts with **403**, not 404
        (`redirect_to_login` → `json_abort(403)`), so a 404 cannot be our own credentials failing.
        Authenticates with the panel key by default: asking a deleted admin about itself is exactly
        the request that can't work."""
        url = f"{panel.admin_api_base}/admin_user/{admin_uuid}/"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(url, headers=self._headers(panel, api_key))
        except Exception:  # noqa: BLE001 — unreachable panel says nothing about the admin
            return None
        if resp.status_code == 404:
            return False
        if resp.status_code >= 400:
            return None
        return True

    async def get_user(  # noqa: ANN001
        self, panel, user_uuid: str, *, api_key: str | None = None
    ) -> dict | None:
        """Live read of ONE end-user via `GET /user/{uuid}/` — the full record (used by the storefront
        «my services» live view: current_usage_GB, usage_limit_GB, remaining_day, …). Returns the parsed
        dict, or None if the user is absent (404). Other HTTP errors raise."""
        url = f"{panel.admin_api_base}/user/{user_uuid}/"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=self._headers(panel, api_key))
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise RuntimeError(f"GET user {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        if not isinstance(data, dict) or data.get("uuid") != user_uuid:
            raise RuntimeError("GET user returned an invalid record; absence is unconfirmed")
        return data

    @writable_panel
    async def patch_user(  # noqa: ANN001
        self, panel, user_uuid: str, body: dict, *, api_key: str | None = None
    ) -> None:
        """PATCH one user (usage_limit_GB / package_days / start_date / enable / …) via
        `PATCH /user/{uuid}/`. Tolerates the Hiddify v12 quirk where the PATCH applies but returns a
        non-2xx: re-GET and accept if every field we sent actually took effect."""
        url = f"{panel.admin_api_base}/user/{user_uuid}/"
        body = dict(body)
        if "start_date" in body and "package_days" not in body:
            current = await self.get_user(panel, user_uuid, api_key=api_key)
            if current is None:
                raise RuntimeError("Panel user not found")
            if "deleted" not in current:  # v12 only applies start_date inside its package_days branch.
                if current.get("package_days") is None:
                    raise RuntimeError("Panel has no package duration for date update")
                body["package_days"] = current["package_days"]
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.patch(url, headers=self._headers(panel, api_key), json=body)
            if resp.status_code < 400:
                return
            try:
                check = await client.get(url, headers=self._headers(panel, api_key))
                if check.status_code < 400:
                    d = check.json()
                    if isinstance(d, dict) and all(d.get(k) == v for k, v in body.items()):
                        return
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"PATCH user {resp.status_code}: {resp.text[:300]}")

    @writable_panel
    async def delete_user(  # noqa: ANN001
        self, panel, user_uuid: str, *, api_key: str | None = None
    ) -> None:
        """Delete ONE end-user. Hiddify v2 has no single-user DELETE, so resolve the numeric id (as the
        owning admin) and use the native bulk action. A missing user (already gone) is a no-op.

        The SAME `api_key` must travel to BOTH calls. Resolving the id as the owning admin but then
        deleting as the super-admin would throw away the panel-side scoping that is our second line
        of defence against a stale/foreign numeric id — the exact hole that let one reseller's
        suspension disable 305 other resellers' users (M-incident 2026-07-18). Deletion is
        unrecoverable, so here the id must fail closed, not merely be believed."""
        uid = await self.get_user_id(panel, user_uuid, api_key=api_key)
        if uid is None:
            return
        await self.bulk_delete_users(panel, [uid], api_key=api_key)

    async def prepare_renew_user(  # noqa: ANN001
        self, panel, user_uuid: str, *, gb: int, days: int, api_key: str | None = None
    ) -> RenewUserTarget:
        """Read and calculate the absolute renewal target without mutating the panel.

        CLEAN RESET: the target quota is exactly the plan `gb` (from ZERO usage — see
        `RenewUserTarget.body`), NOT the old cumulative `used + gb`. So a renewed config reads as the
        plan it sold, the quota never compounds across renewals, and the reseller invoice is correct
        at the source (the billing cap then becomes a harmless no-op for cleanly-renewed configs).
        The panel row is still read here only to capture `prior_start_date` for the durable
        reconciler's applied-check."""
        data = await self.get_user(panel, user_uuid, api_key=api_key)
        if data is None:
            raise RuntimeError("panel user not found")
        raw_start = data.get("start_date")
        return RenewUserTarget(
            usage_limit_gb=round(float(gb), 3),
            package_days=int(days),
            prior_start_date=(str(raw_start)[:32] if raw_start not in (None, "") else None),
        )

    @writable_panel
    async def apply_renew_user_target(  # noqa: ANN001
        self, panel, user_uuid: str, target: RenewUserTarget, *, api_key: str | None = None
    ) -> None:
        """Apply a previously persisted absolute target; safe to retry during crash recovery."""
        await self.patch_user(panel, user_uuid, target.body, api_key=api_key)

    @writable_panel
    async def renew_user(  # noqa: ANN001
        self, panel, user_uuid: str, *, gb: int, days: int, api_key: str | None = None
    ) -> None:
        """Backward-compatible prepare+apply wrapper for non-durable callers and adapter tests."""
        target = await self.prepare_renew_user(
            panel, user_uuid, gb=gb, days=days, api_key=api_key)
        await self.apply_renew_user_target(panel, user_uuid, target, api_key=api_key)

    async def get_user_ids(self, panel) -> dict[str, int]:  # noqa: ANN001
        """Return Hiddify's internal numeric id for every visible user (WHOLE panel — heavy).

        NOTE: no longer on the enforcement hot path (it 503s on large panels); enforcement now
        resolves ids per-target via `get_user_id`. Kept for ad-hoc use / fallback.
        The numeric ids are required by Hiddify's own Flask-Admin bulk action endpoint.
        """
        url = f"{panel.admin_api_base}/user/"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=self._headers(panel))
            resp.raise_for_status()
            data = resp.json()
        if not isinstance(data, list):
            raise RuntimeError("Hiddify user list returned a non-list response")
        result: dict[str, int] = {}
        for row in data:
            if not isinstance(row, dict):
                continue
            uuid = row.get("uuid")
            user_id = row.get("id")
            if uuid and isinstance(user_id, int):
                result[str(uuid)] = user_id
                self._user_targets[(panel.admin_api_base, user_id)] = str(uuid)
        return result

    async def _user_bulk_action(  # noqa: ANN001
        self, panel, user_ids: list[int], action: str, *, api_key: str | None = None
    ) -> None:
        """Run Hiddify's native Flask-Admin user-list bulk `action` (enable/disable/delete) on the
        given numeric rowids in ONE POST.

        Hiddify has no bulk endpoint in its public v2 REST API. Its own user-list UI does provide
        bulk actions that update all selected rows in one SQL statement, update the core clients
        server-side, and invoke quick_apply_users only once per batch — so this is far gentler on
        the panel than per-user REST calls (each of which quick_applies).

        ALWAYS pass `api_key` = the uuid of the admin that OWNS these users. Hiddify then applies
        the action within that admin's own scope, so a rowid that is not theirs simply does not
        match and nothing happens to it. Running this as the super-admin (the old behaviour) is what
        turned a wrong-id bug into 305 disabled users belonging to ~20 other resellers: the panel
        had no reason to refuse. With the owning admin's key the panel itself is the second line of
        defence, independent of any id correctness on our side."""
        if not user_ids:
            return
        list_url = f"{panel.proxy_base}/admin/user/"
        action_url = f"{panel.proxy_base}/admin/user/action/"
        headers = self._headers(panel, api_key)
        headers["User-Agent"] = "invoice-system-bulk-enforcement/1"
        key = headers["Hiddify-API-Key"]
        async with httpx.AsyncClient(
            timeout=max(self.timeout, 300.0),
            follow_redirects=False,
            headers=headers,
        ) as client:
            page = await client.get(list_url)
            if page.status_code == 404:
                await self._json_user_bulk_action(panel, user_ids, action, api_key=api_key)
                return
            if page.status_code >= 400:
                raise RuntimeError(
                    f"Hiddify bulk user page {page.status_code}: {page.text[:300]}"
                )
            if 300 <= page.status_code < 400:
                # NOT a page: Hiddify bounced us to its login screen because it could not resolve
                # the key we sent to an admin (`AdminUser.by_uuid(key) is None`) — the admin was
                # deleted, or the uuid we hold is stale. Say that, instead of blaming the CSRF
                # token that an empty redirect body was never going to contain.
                raise PanelAuthError(
                    f"Hiddify rejected the admin key {_mask_key(key)} for the bulk user page "
                    f"({page.status_code} → {_redirect_target(page)})"
                )
            match = re.search(
                r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
                page.text,
            )
            if match is None:
                raise RuntimeError(
                    "Hiddify bulk user action has no CSRF token (the page loaded but carries no "
                    "action form — panel template changed?)"
                )
            csrf_token = html.unescape(match.group(1))
            response = await client.post(
                action_url,
                data={
                    "csrf_token": csrf_token,
                    "url": list_url,
                    "action": action,
                    "rowid": [str(user_id) for user_id in user_ids],
                },
            )
            if response.status_code >= 400:
                raise RuntimeError(
                    f"Hiddify bulk user action {response.status_code}: {response.text[:300]}"
                )
            if _is_login_redirect(response):
                # Flask-Admin redirects to the list on success, so a 3xx here normally means "done".
                # A 3xx to the LOGIN page means the session died between the two requests and the
                # action never ran — accepting it would record an untouched batch as disabled.
                raise PanelAuthError(
                    f"Hiddify rejected the admin key {_mask_key(key)} on the bulk action POST "
                    f"({response.status_code} → {_redirect_target(response)})"
                )

    async def _json_user_bulk_action(
        self, panel, user_ids: list[int], action: str, *, api_key: str | None,
    ) -> None:
        """v14 UUID bulk API. Only freshly resolved targets, scoped to their actual owner."""
        targets = []
        turning_on = 0
        for numeric_id in user_ids:
            uid = self._user_targets.get((panel.admin_api_base, numeric_id))
            if not uid:
                raise RuntimeError("Bulk target was not resolved in this pass")
            current = await self.get_user_identity(panel, uid, api_key=api_key)
            if current is None or current.panel_user_id != numeric_id:
                raise RuntimeError("Bulk target identity changed; retry with fresh targets")
            if not api_key or not current.added_by_uuid or current.added_by_uuid.lower() != api_key.lower():
                raise RuntimeError("Bulk target owner mismatch; refusing unscoped write")
            if current.enabled is False:
                turning_on += 1
            targets.append(uid)
        async with httpx.AsyncClient(timeout=max(self.timeout, 300), follow_redirects=False) as client:
            # A read-only capability probe before the first mutation. 401/403 is never a downgrade.
            probe = await client.get(f"{panel.admin_api_base}/users/{targets[0]}/",
                                     headers=self._headers(panel, api_key))
            if probe.status_code != 200:
                raise PanelOperationError("bulk_capability_unavailable", status=probe.status_code)
            if probe.json().get("user", {}).get("uuid") != targets[0]:
                raise PanelOperationError("bulk_target_unconfirmed", retryable=True)
            write_error: Exception | None = None
            capacity = (self.activation_capacity(api_key, turning_on)
                        if action == "enable" and turning_on and api_key and self.activation_capacity
                        else nullcontext())
            async with capacity:
                try:
                    response = await client.post(
                        f"{panel.admin_api_base}/users/bulk/", headers=self._headers(panel, api_key),
                        json={"action": action, "uuids": targets},
                    )
                except httpx.TransportError as exc:
                    write_error = exc
                    response = None
            if response is not None and response.status_code != 200:
                code = "bulk_user_write"
                if response.status_code == 400 and action == "enable":
                    try:
                        detail = response.json()
                    except ValueError:
                        detail = None
                    if isinstance(detail, dict) and str(detail.get("message", "")).startswith(
                        "Active user limit reached:"
                    ):
                        code = "active_user_limit_reached"
                error = PanelOperationError(code, status=response.status_code)
                if not error.retryable:
                    raise error
                write_error = error
            elif response is not None:
                try:
                    outcome = response.json()
                except ValueError:
                    outcome = None
                if not isinstance(outcome, dict) or outcome.get("count") != len(targets):
                    write_error = PanelOperationError("bulk_user_result_unconfirmed", retryable=True)
        for uid in targets:
            # Owner credentials prove scope above; the owner key verifies existence after delete.
            row = await self.get_user(panel, uid, api_key=panel.owner_uuid)
            matches = row is None if action == "delete" else (
                row is not None and row.get("enable") is (action == "enable")
            )
            if not matches:
                if write_error is not None:
                    raise write_error
                raise PanelOperationError("bulk_user_readback_unverified", retryable=True)

    @writable_panel
    async def bulk_set_users_enabled(  # noqa: ANN001
        self, panel, user_ids: list[int], enabled: bool, *, api_key: str | None = None
    ) -> None:
        """Bulk enable/disable users via Hiddify's native Flask-Admin action (one apply per batch).
        Pass `api_key` = the OWNING admin's uuid so the panel confines the action to their users."""
        await self._user_bulk_action(
            panel, user_ids, "enable" if enabled else "disable", api_key=api_key)

    @writable_panel
    async def bulk_delete_users(  # noqa: ANN001
        self, panel, user_ids: list[int], *, api_key: str | None = None
    ) -> None:
        """Bulk DELETE users via Hiddify's native Flask-Admin action (one quick_apply per batch).
        Used by the cascade admin-deletion; far gentler than per-user REST deletes. Pass `api_key`
        = the OWNING admin's uuid — deletion is unrecoverable, so panel-side scoping matters most
        here."""
        await self._user_bulk_action(panel, user_ids, "delete", api_key=api_key)

    @writable_panel
    async def create_admin(  # noqa: ANN001
        self, panel, *, name: str, api_key: str, parent_admin_uuid: str,
        admin_uuid: str | None = None, max_users: int = 100, max_active_users: int = 100,
    ) -> str:
        """Create ONE admin (a reseller) via `POST /api/v2/admin/admin_user/` and return its uuid.

        `api_key` is REQUIRED and must be the panel's verified super-admin (`panel.owner_uuid`).
        The owner-bot passes that same identity as `parent_admin_uuid`; the isolated contract
        probe can explicitly select an existing child parent, which is verified before POST.
        Hiddify's `AdminUser.add_or_update` parents the new admin on the
        uuid we send — and, when we send none, on whatever account the API key belongs to. The
        header fallback in `_headers` is `panel.admin_api_key`, which may be a DIFFERENT admin;
        parenting a new reseller under it would make it a SUB-reseller (barred from registering in
        the bot, and billed inside that other reseller's bundle). Never pass a guessed parent
        either: an unknown uuid makes Hiddify create a phantom admin named "unknown"
        (`by_uuid(create=True)`).

        `name`, `mode`, `can_add_admin` and `lang` are all REQUIRED by the panel's `AdminSchema`;
        a body missing any of them is rejected. We supply our own uuid4 so the caller can write
        the local row (and the admin link) without trusting the response shape. Before POST,
        read the owner schema: presence of `capabilities` advertises the v14 contract (even
        when null); v12 has no such field and receives only legacy fields. A failed probe
        never falls back to a legacy write. After POST, re-read the requested account and
        require its identity, hierarchy, limits and permissions to match before returning.

        NOTE — deliberately no password. A fresh admin's password is empty (Hiddify's own
        `gen_password` is commented out in `before_insert`), and `auth_before_request` logs out any
        UUID-link visit when `account.password != ""`. Setting one here would hand the reseller a
        panel link that cannot open. Passwords stay the enforcement lockout's business
        (`set_admin_password`)."""
        uid = (admin_uuid or str(uuidlib.uuid4())).strip().lower()
        owner = (panel.owner_uuid or "").strip().lower()
        parent = parent_admin_uuid.strip().lower()
        if not owner or api_key.strip().lower() != owner or not parent or parent == uid:
            raise RuntimeError("Admin creation requires the panel owner and an explicit parent")
        actor = await self.get_admin(panel, owner, api_key=api_key)
        if (not isinstance(actor, dict) or str(actor.get("uuid", "")).lower() != owner
                or actor.get("mode") != "super_admin"):
            raise RuntimeError("Cannot verify the admin creation actor")
        has_capabilities = "capabilities" in actor
        if has_capabilities and actor["capabilities"] is not None and not isinstance(actor["capabilities"], dict):
            raise RuntimeError("Invalid admin capabilities contract")
        if parent != owner:
            parent_row = await self.get_admin(panel, parent, api_key=api_key)
            if not isinstance(parent_row, dict) or str(parent_row.get("uuid", "")).lower() != parent:
                raise RuntimeError("Cannot verify the admin creation parent")
        url = f"{panel.admin_api_base}/admin_user/"
        body = {
            "uuid": uid,
            "name": name,
            "mode": "agent",
            "can_add_admin": False,
            "lang": "fa",
            "parent_admin_uuid": parent,
            "max_users": int(max_users),
            "max_active_users": int(max_active_users),
        }
        if has_capabilities:
            body["capabilities"] = dict(AGENT_CAPABILITIES)
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, headers=self._headers(panel, api_key), json=body)
        except httpx.HTTPError:
            raise AdminVerificationError("Admin creation response unconfirmed; inspect before retrying") from None
        if not 200 <= resp.status_code < 300:
            if resp.status_code in (400, 409) and "exist" in resp.text[:300].lower():
                raise AdminExistsError("The admin already exists")
            # A server error/redirect can follow a committed write. Do not suggest a retry.
            raise AdminVerificationError(f"Admin creation unconfirmed (HTTP {resp.status_code})")
        try:
            created = await self.get_admin(panel, uid, api_key=api_key)
        except Exception:  # noqa: BLE001 — the write may already have committed
            raise AdminVerificationError("Admin creation readback failed") from None
        expected = {**body, "uuid": uid}
        if not isinstance(created, dict) or any(created.get(k) != v for k, v in expected.items()
                                                if k not in ("capabilities", "lang")):
            raise AdminVerificationError("Created admin identity, hierarchy or limits did not match")
        if created.get("can_add_admin") is not False:
            raise AdminVerificationError("Created admin management restriction did not match")
        if has_capabilities:
            capabilities = created.get("capabilities")
            if not isinstance(capabilities, dict) or any(
                capabilities.get(k) is not v for k, v in AGENT_CAPABILITIES.items()
            ):
                raise AdminVerificationError("Created admin capabilities did not match")
        elif "capabilities" in created:
            raise AdminVerificationError("Admin capabilities contract changed during creation")
        return uid

    async def get_admin(  # noqa: ANN001
        self, panel, admin_uuid: str, *, api_key: str | None = None
    ) -> dict | None:
        """Return the full admin_user object, or None on error."""
        url = f"{panel.admin_api_base}/admin_user/{admin_uuid}/"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=self._headers(panel, api_key))
            if resp.status_code >= 400:
                return None
            return resp.json()

    async def get_server_status(  # noqa: ANN001
        self, panel, *, api_key: str | None = None
    ) -> dict | None:
        """Hiddify's own traffic accounting for the admin we authenticate AS — the `usage_history`
        half of `GET /server_status/`. Returns the raw dict, or None if the admin can't be read.

        This is the ONLY way to reach the panel's `daily_usage` table: it is absent from the backup
        JSON (`dump_db_to_dict` never passes `dump_id=True`) and from the admin-user API
        (`AdminSchema` has no `id` field). Pass `api_key = <that reseller's admin_uuid>` and the
        panel answers for THAT admin — the endpoint accepts `Role.agent`, and it aggregates over
        `recursive_sub_admins_ids()`, so sub-resellers are already rolled up into their parent.
        (The `?admin_id=` query param would need a numeric id we neither store nor can obtain.)

        Returns None rather than raising for a 4xx: on `/api/` paths Hiddify aborts a rejected key
        with **403** and an absent admin with 404, and a scan across hundreds of resellers must
        treat "this one can't be read" as a row-level fact, not an aborted run. Transport errors
        still raise, so the caller can tell a dead panel from a dead admin.
        """
        url = f"{panel.admin_api_base}/server_status/"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(url, headers=self._headers(panel, api_key))
        # A page-style login bounce means the key was refused; never scrape it for numbers.
        if 300 <= resp.status_code < 400 or resp.status_code >= 400:
            return None
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001 — a non-JSON body is a refusal, not usage data
            return None
        if not isinstance(data, dict):
            return None
        history = data.get("usage_history")
        return history if isinstance(history, dict) else None

    async def activation_tree(self, panel, root: str) -> dict[str, dict]:  # noqa: ANN001
        """Only the restoring root's live subtree. Never persist the raw admin response."""
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
            response = await client.get(f"{panel.admin_api_base}/admins/", headers=self._headers(panel, root))
        if response.status_code != 200:
            raise PanelOperationError("activation_tree_unavailable", status=response.status_code)
        data = response.json()
        if not isinstance(data, dict) or data.get("me_uuid") != root or data.get("read_only"):
            raise PanelOperationError("activation_tree_unconfirmed")
        rows = data.get("admins")
        if not isinstance(rows, list):
            raise PanelOperationError("activation_tree_unconfirmed")
        tree = {row["uuid"]: row for row in rows if isinstance(row, dict) and row.get("uuid")}
        if len(tree) != len(rows) or root not in tree:
            raise PanelOperationError("activation_tree_unconfirmed")
        return tree

    @writable_panel
    async def set_active_limit(self, panel, uid: str, limit: int) -> None:  # noqa: ANN001
        await self._patch_admin(panel, uid, {"max_active_users": limit}, api_key=panel.owner_uuid, verify=True)

    async def get_admin_limits(  # noqa: ANN001
        self, panel, admin_uuid: str, *, api_key: str | None = None
    ) -> tuple[int | None, int | None]:
        """Return (max_users, max_active_users) for an admin, or (None, None)."""
        d = await self.get_admin(panel, admin_uuid, api_key=api_key)
        if not isinstance(d, dict) or d.get("uuid") != admin_uuid.lower():
            return (None, None)
        mu, mau = d.get("max_users"), d.get("max_active_users")
        return (mu, mau) if type(mu) is int and type(mau) is int else (None, None)

    async def _patch_admin(  # noqa: ANN001
        self, panel, admin_uuid: str, body: dict, *, api_key: str | None = None, verify: bool = False
    ) -> None:
        """PATCH an admin_user with arbitrary fields, tolerating the Hiddify v12 bug where
        the PATCH applies but returns HTTP 500 ("name 'admins' is not defined"). On a non-2xx
        we re-GET and accept the change if every field we sent actually took effect."""
        url = f"{panel.admin_api_base}/admin_user/{admin_uuid}/"
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            write_error: httpx.TransportError | None = None
            try:
                resp = await client.patch(url, headers=self._headers(panel, api_key), json=body)
            except httpx.TransportError as exc:
                if not verify:
                    raise
                write_error = exc
                resp = None
            if resp is not None and resp.is_success and not verify:
                return
            try:
                check = await client.get(url, headers=self._headers(panel, api_key))
                if check.status_code < 400:
                    d = check.json()
                    if isinstance(d, dict) and (
                        not verify or d.get("uuid") == admin_uuid.lower()
                    ) and all(d.get(k) == v for k, v in body.items()):
                        return
            except Exception:  # noqa: BLE001
                pass
            if write_error is not None:
                raise write_error
            assert resp is not None
            raise PanelOperationError(
                "admin_limits_unverified" if verify else "admin_patch_unverified",
                status=resp.status_code, retryable=resp.is_success,
            )

    @writable_panel
    async def set_can_add_admin(  # noqa: ANN001
        self, panel, admin_uuid: str, can_add_admin: bool, *, api_key: str | None = None
    ) -> None:
        """Turn an admin's ability to create sub-admins on/off (Hiddify `can_add_admin`)."""
        await self._patch_admin(panel, admin_uuid, {"can_add_admin": can_add_admin}, api_key=api_key)

    @writable_panel
    async def set_admin_limits(  # noqa: ANN001
        self, panel, admin_uuid: str, max_users: int, max_active_users: int,
        *, api_key: str | None = None,
    ) -> None:
        # KNOWN Hiddify v12 bug: the admin_user PATCH applies the change but then crashes on
        # `return admins` (undefined) → HTTP 500. _patch_admin verifies via GET and accepts it.
        await self._patch_admin(
            panel, admin_uuid,
            {"max_users": max_users, "max_active_users": max_active_users},
            api_key=api_key, verify=True,
        )

    @writable_panel
    async def set_admin_password(  # noqa: ANN001
        self, panel, admin_uuid: str, password: str, *, api_key: str | None = None,
        before_lock_write: Callable[[], Awaitable[None]] | None = None,
        lock_write_started: bool = False,
    ) -> PasswordOutcome:
        """Change a password and prove its effect on the UUID link from a fresh session.

        The suspension worker records intent before changing an open link. An account that
        already had a password belongs to its existing authentication policy.
        """
        if admin_uuid.lower() == panel.owner_uuid.lower():
            raise PanelOperationError("password_owner_protected")
        clearing = password == ""
        headers = self._headers(panel, api_key or panel.owner_uuid)
        headers["User-Agent"] = "invoice-system-admin-lockout/1"
        list_url = f"{panel.proxy_base}{ADMIN_LIST_PATH}"
        async with httpx.AsyncClient(
            timeout=max(self.timeout, 120.0), follow_redirects=False, headers=headers
        ) as client:
            search = await client.get(list_url, params={"search": admin_uuid})
            if search.status_code == 404:
                return await self._json_admin_password(
                    panel, admin_uuid, password, before_lock_write, lock_write_started,
                )
            if search.status_code != 200:
                raise PanelOperationError("password_legacy_list", status=search.status_code)
            ids = re.findall(rf'{ADMIN_LIST_PATH}edit/\?[^"\']*?\bid=(\d+)', search.text)
            unique_ids = set(ids)
            if not unique_ids:
                if await self.admin_exists(panel, admin_uuid, api_key=panel.owner_uuid) is False:
                    return "missing"
                raise PanelOperationError("password_legacy_target_unconfirmed", retryable=True)
            if len(unique_ids) != 1:
                raise PanelOperationError("password_legacy_ambiguous")

            row_id = unique_ids.pop()
            edit_url = f"{list_url}edit/"
            page = await client.get(edit_url, params={"id": row_id})
            if page.status_code != 200:
                if page.status_code == 404 and await self.admin_exists(
                    panel, admin_uuid, api_key=panel.owner_uuid,
                ) is False:
                    return "missing"
                raise PanelOperationError("password_legacy_form", status=page.status_code)
            fields = _scrape_edit_form_fields(page.text)
            if "new_password" not in fields or "csrf_token" not in fields:
                raise PanelOperationError("password_legacy_invalid_form")
            if (fields.get("uuid") or "").strip().lower() != admin_uuid.strip().lower():
                raise PanelOperationError("password_legacy_form_for_another_admin")
            if clearing or before_lock_write is not None:
                login_works = await self.admin_link_login_works(panel, admin_uuid)
                if login_works == clearing:
                    return "updated" if lock_write_started else "unchanged"
            fields["new_password"] = password
            if clearing:
                fields["invoice_clear_password"] = "1"
            if before_lock_write is not None and not lock_write_started:
                await before_lock_write()
            write_error: Exception | None = None
            try:
                resp = await client.post(edit_url, params={"id": row_id}, data=fields)
                if resp.status_code >= 400 or _is_login_redirect(resp):
                    write_error = PanelOperationError("password_legacy_write", status=resp.status_code)
                elif resp.status_code < 300 and re.search(
                    r'alert-danger|is-invalid|has-error', resp.text, re.I
                ):
                    write_error = PanelOperationError("password_legacy_form_validation")
            except httpx.TransportError as exc:
                write_error = exc
            if write_error is not None and (
                isinstance(write_error, PanelOperationError) and not write_error.retryable
            ):
                if write_error.status == 404 and await self.admin_exists(
                    panel, admin_uuid, api_key=panel.owner_uuid,
                ) is False:
                    return "missing"
                raise write_error
        if await self.admin_link_login_works(panel, admin_uuid) != clearing:
            if write_error is not None:
                raise write_error
            raise PanelOperationError("password_legacy_clear_unverified" if clearing
                                      else "password_link_unverified", retryable=not clearing)
        return "updated"

    async def _json_admin_password(  # noqa: ANN001
        self, panel, admin_uuid: str, password: str,
        before_lock_write: Callable[[], Awaitable[None]] | None,
        lock_write_started: bool,
    ) -> PasswordOutcome:
        base = f"{panel.admin_api_base}/invoice"
        url = f"{base}/admin-password/{admin_uuid}/"
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
            headers = self._headers(panel, panel.owner_uuid)

            async def read_target() -> bool | None:
                response = await client.get(url, headers=headers)
                if response.status_code == 404:
                    capability = await client.get(f"{base}/capabilities/", headers=headers)
                    if _password_document(capability, "password_extension_unavailable").get(
                        "password_set_clear"
                    ) is not True:
                        raise PanelOperationError("password_extension_unavailable")
                    if await self.admin_exists(panel, admin_uuid, api_key=panel.owner_uuid) is False:
                        return None
                    raise PanelOperationError("password_target_unconfirmed", retryable=True)
                body = _password_document(response, "password_target_read")
                if body.get("uuid") != admin_uuid.lower() or not isinstance(body.get("has_password"), bool):
                    raise PanelOperationError("password_invalid_response")
                return body["has_password"]

            has_password = await read_target()
            if has_password is None:
                return "missing"
            if has_password == bool(password) and (not password or before_lock_write is not None):
                if await self.admin_link_login_works(panel, admin_uuid) != (not password):
                    raise PanelOperationError("password_link_unverified", retryable=True)
                return "updated" if lock_write_started else "unchanged"

            if before_lock_write is not None and not lock_write_started:
                await before_lock_write()
            write_error: Exception | None = None
            try:
                response = await client.patch(url, headers=headers, json={"password": password})
                if response.status_code != 200:
                    raise PanelOperationError("password_extension_write", status=response.status_code)
                try:
                    _password_document(response, "password_extension_write")
                except PanelOperationError:
                    raise PanelOperationError("password_write_unconfirmed", retryable=True) from None
            except (PanelOperationError, httpx.TransportError) as exc:
                write_error = exc
            if isinstance(write_error, PanelOperationError) and not write_error.retryable:
                if write_error.status == 404 and await read_target() is None:
                    return "missing"
                raise write_error
            after = await read_target()
            if after is None:
                return "missing"
            if after != bool(password):
                if write_error is not None:
                    raise write_error
                raise PanelOperationError("password_readback_unverified", retryable=True)
            if write_error is not None and password and has_password:
                # Presence alone cannot prove replacement of one non-empty value by another.
                raise write_error
        if await self.admin_link_login_works(panel, admin_uuid) != (not password):
            raise PanelOperationError("password_link_unverified", retryable=True)
        return "updated"

    async def admin_link_login_works(self, panel, admin_uuid: str) -> bool:  # noqa: ANN001
        """A recognized dashboard or login challenge; transport errors are indeterminate."""
        url = httpx.URL(panel.admin_link(admin_uuid))
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
            for _ in range(8):
                response = await client.get(url, headers={"User-Agent": "Mozilla/5.0 invoice-system"})
                if not response.is_redirect:
                    break
                location = response.headers.get("location")
                if not location:
                    raise PanelOperationError("password_link_redirect")
                target = url.join(location)
                if (target.scheme, target.host, target.port) != (url.scheme, url.host, url.port):
                    raise PanelOperationError("password_link_redirect")
                url = target
            else:
                raise PanelOperationError("password_link_redirect")
        if response.status_code != 200:
            raise PanelOperationError("password_link_response", status=response.status_code)
        login_form = re.search(
            r"""name=["'](?:secret_textbox|password_textbox|username|password)["']""", response.text
        )
        if url.params.get("force") == "1" or login_form:
            return False
        if "/admin/" in url.path:
            return True
        raise PanelOperationError("password_link_unverified", retryable=True)

    @writable_panel
    async def delete_admin(  # noqa: ANN001
        self, panel, admin_uuid: str, *, api_key: str | None = None
    ) -> None:
        """Delete ONE admin via `DELETE /api/v2/admin/admin_user/{uuid}/`.

        This does NOT cascade: Hiddify answers 500 with MySQL 1451
        (`FOREIGN KEY (parent_admin_id) REFERENCES admin_user(id)`) while the admin still has
        sub-admins, so callers must delete a subtree deepest-first (see
        `enforcement._delete_order`). Leftover users are reassigned to the caller, so the cascade
        deletes all subtree users FIRST. 404 (already gone) is tolerated, which makes retries
        idempotent; the panel refuses to delete the super-admin/self (we never target those)."""
        url = f"{panel.admin_api_base}/admin_user/{admin_uuid}/"
        async with httpx.AsyncClient(timeout=max(self.timeout, 120.0)) as client:
            resp = await client.delete(url, headers=self._headers(panel, api_key))
        if resp.status_code == 404:
            return
        if resp.status_code >= 400:
            raise RuntimeError(f"DELETE admin_user {resp.status_code}: {resp.text[:300]}")
