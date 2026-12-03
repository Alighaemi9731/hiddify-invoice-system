from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, Field, field_validator


class PanelCreate(BaseModel):
    key: str = Field(min_length=1, max_length=32)

    @field_validator("key")
    @classmethod
    def normalize_key(cls, value: str) -> str:
        """The key is a short human label shown everywhere a panel is named, so
        `FA1`, `fa1 ` and `fa1` must be the SAME panel — not three near-identical
        rows in the sales/invoice lists. Matches the lowercase key the panel-link
        parser suggests in the UI."""
        clean = value.strip().lower()
        if not clean:
            raise ValueError("key must not be blank")
        return clean
    name: str = ""
    host: str = Field(min_length=1, description="e.g. panel-01.example.com (no scheme)")
    proxy_path: str = Field(min_length=1, description="secret URL path segment")
    owner_uuid: str = Field(min_length=8, description="panel super-admin uuid")
    admin_api_key: str | None = None
    enabled: bool = True
    host_aliases: list[str] = Field(default_factory=list)  # old hosts (matcher-only)


class PanelUpdate(BaseModel):
    name: str | None = None
    host: str | None = None
    proxy_path: str | None = None
    owner_uuid: str | None = None
    admin_api_key: str | None = None
    enabled: bool | None = None
    host_aliases: list[str] | None = None  # old hosts (matcher-only); does NOT trigger a re-sync


class PanelMaintenanceUpdate(BaseModel):
    enabled: bool


class PanelOut(BaseModel):
    maintenance: bool = False
    id: int
    key: str
    name: str
    host: str
    host_aliases: list[str] = Field(default_factory=list)
    owner_uuid: str
    enabled: bool
    status: str
    source: str
    proxy_path_masked: str
    has_admin_api_key: bool
    last_synced_at: dt.datetime | None
    last_error: str | None
    backup_url: str
    resellers_count: int = 0
    end_users_count: int = 0


class SyncRunOut(BaseModel):
    id: int
    panel_id: int | None
    source: str
    status: str
    admin_count: int
    user_count: int
    error: str | None
    started_at: dt.datetime | None
    finished_at: dt.datetime | None


class SyncTestResult(BaseModel):
    ok: bool
    admin_count: int = 0
    user_count: int = 0
    error: str | None = None


class PanelSyncAccepted(BaseModel):
    status: str
    panel_id: int


class PanelSyncAllAccepted(BaseModel):
    status: str
    panels: int


class PanelPreflightOut(BaseModel):
    generation: int
    backup: bool
    bulk: bool
    password: bool | str
    ready: bool
    admins: int
    users: int
    deleted_users: int | None = None


class PanelMaintenanceOut(BaseModel):
    maintenance: bool
    preflight: PanelPreflightOut | None = None
