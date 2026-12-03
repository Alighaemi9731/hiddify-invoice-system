from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class SettingOut(BaseModel):
    key: str
    value: Any
    is_secret: bool
    group: str
    has_value: bool


class SettingUpdate(BaseModel):
    key: str = Field(min_length=1, max_length=64)
    value: Any


class SettingsBulkUpdate(BaseModel):
    items: list[SettingUpdate] = Field(min_length=1, max_length=200)


class SettingUpdateResult(BaseModel):
    status: str
    key: str


class SettingsBulkResult(BaseModel):
    status: str
    updated: int


class MonthlyRunStatus(BaseModel):
    period: str
    status: str
    attempts: int
    started_at: datetime | None
    finished_at: datetime | None
    next_attempt_at: datetime | None


class ScheduleState(BaseModel):
    status: str
    desired: dict[str, int | str | bool]
    active: dict[str, int | str | bool] | None
    checked_at: str | None
    applied_at: str | None
    timezone: str
    next_invoice_at: str | None
    next_recovery_check_at: str | None
    monthly_run: MonthlyRunStatus | None
