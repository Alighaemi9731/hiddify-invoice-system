"""Persistent owner broadcast recipients and panel capacity operations."""
import datetime as dt

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class OwnerBroadcastRun(Base):
    __tablename__ = "owner_broadcast_runs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    parse_mode: Mapped[str | None] = mapped_column(String(16))
    unregistered: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class OwnerBroadcastRecipient(Base):
    __tablename__ = "owner_broadcast_recipients"

    run_id: Mapped[str] = mapped_column(ForeignKey("owner_broadcast_runs.id", ondelete="CASCADE"), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), index=True)


class CapacityChange(Base):
    __tablename__ = "capacity_changes"

    reseller_id: Mapped[int] = mapped_column(ForeignKey("resellers.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    amount: Mapped[int] = mapped_column(Integer)
    start_users: Mapped[int] = mapped_column(Integer)
    start_active: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))
