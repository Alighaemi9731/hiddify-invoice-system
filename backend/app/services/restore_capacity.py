"""Short-lived Hiddify v14 active limits for one verified restore batch."""
from __future__ import annotations

from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.models import EnforcementAction, Panel, Reseller
from app.services.admin_capacity import capacity_lock_key
from app.services.panel_client.admin_api import AdminApiClient, PanelOperationError


class CleanupPending(Exception):
    """Stop the restore until the original quotas have been verified."""


class RestoreCapacity:
    def __init__(
        self, session: AsyncSession, action: EnforcementAction, client: AdminApiClient,
        panel: Panel, root: Reseller, progress: dict,
    ):
        self.session = session
        self.action = action
        self.client = client
        self.panel = panel
        self.root = root
        self.eligible: dict[str, Reseller] = {}
        self.progress = progress

    async def _save(self, pending: dict) -> None:
        if pending:
            self.progress["temporary_active_limits"] = pending
        else:
            self.progress.pop("temporary_active_limits", None)
            self.progress.pop("cleanup_attempts", None)
        flag_modified(self.action, "snapshot")
        await self.session.commit()

    async def _lock(self, changes: dict) -> None:
        # Same keys as manual increases. One transaction covers all ancestors and
        # ends when the cleanup checkpoint commits, even across a remote timeout.
        if self.session.get_bind().dialect.name == "postgresql":
            for item in sorted(changes.values(), key=lambda row: row["id"]):
                if not await self.session.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"),
                                                 {"k": capacity_lock_key(item["id"])}):
                    raise PanelOperationError("capacity_busy", retryable=True)

    async def _live_limit(self, uid: str, item: dict) -> int:
        row = await self.client.get_admin(self.panel, uid, api_key=self.panel.owner_uuid)
        if (not row or row.get("uuid") != uid or uid == self.panel.owner_uuid
                or row.get("mode") == "super_admin" or row.get("parent_admin_uuid") != item["parent"]
                or type(row.get("max_active_users")) is not int):
            raise PanelOperationError("activation_admin_unconfirmed")
        return row["max_active_users"]

    async def _cleanup(self, changes: dict) -> None:
        # Try every ancestor even if a child's panel read fails. Never overwrite
        # a third value: an operator may have edited the live limit independently.
        pending = {}
        for uid, item in reversed(list(changes.items())):
            try:
                current = await self._live_limit(uid, item)
                if current == item["raised"]:
                    await self.client.set_active_limit(self.panel, uid, item["before"])
                elif current != item["before"]:
                    pending[uid] = item
            except Exception:
                pending[uid] = item
        await self._save(pending)
        if pending:
            raise CleanupPending

    async def recover(self) -> None:
        pending = self.progress.get("temporary_active_limits")
        if pending:
            try:
                await self._lock(pending)
            except PanelOperationError as exc:
                raise CleanupPending from exc
            await self._cleanup(pending)

    @asynccontextmanager
    async def for_batch(self, owner: str, count: int):
        """v14 charges all disabled rows up front, even expired ones."""
        root = self.root.admin_uuid
        if owner not in self.eligible or root not in self.eligible:
            yield
            return
        tree = await self.client.activation_tree(self.panel, root)
        uid = owner
        changes: dict[str, dict] = {}
        seen: set[str] = set()
        while True:
            admin = self.eligible.get(uid)
            row = tree.get(uid)
            if (not admin or not row or uid in seen or admin.is_owner or admin.mode == "super_admin"
                    or not admin.parent_admin_uuid or admin.panel_id != self.panel.id
                    or row.get("parent_uuid") != (None if uid == root else admin.parent_admin_uuid)):
                raise PanelOperationError("activation_scope_unconfirmed")
            seen.add(uid)
            active = (row.get("stats") or {}).get("active")
            cap = (row.get("limits") or {}).get("max_active_users")
            if type(active) is not int or active < 0 or type(cap) is not int or cap <= 0:
                raise PanelOperationError("activation_capacity_unconfirmed")
            if active + count > cap:
                changes[uid] = {"id": admin.id, "parent": admin.parent_admin_uuid,
                                "before": cap, "raised": active + count}
            if uid == root:
                break
            uid = admin.parent_admin_uuid
        if not changes:
            yield
            return
        changes = dict(reversed(list(changes.items())))
        # Persist intent before the first PATCH. A terminated worker can resume
        # cleanup before even checking whether this restore is still permitted.
        await self._save(changes)
        started = {}
        try:
            await self._lock(changes)
            for uid, item in changes.items():
                if await self._live_limit(uid, item) != item["before"]:
                    raise PanelOperationError("activation_capacity_changed", retryable=True)
            for uid, item in changes.items():
                started[uid] = item
                await self.client.set_active_limit(self.panel, uid, item["raised"])
            yield
        finally:
            await self._cleanup(started)
