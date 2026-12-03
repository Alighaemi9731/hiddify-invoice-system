"""Use independent transactions to exercise invoice/payment and delivery concurrency."""
import asyncio
import datetime as dt
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from app.models import FinancialRecord, Invoice, Panel, Reseller
from app.models.enums import InvoiceStatus, PanelStatus, SyncStatus
from app.services import (
    delivery,
    invoice_presentation,
    invoicing,
    issuance,
    payments,
    sync,
)
from tests.pg_barrier import make_engine, requires_pg


async def _seed(session):
    now = dt.datetime.now(dt.timezone.utc)
    suffix = uuid.uuid4().hex[:12]
    panel = Panel(key=f"audit-{suffix}", host="synthetic.invalid", proxy_path_enc="", owner_uuid="own",
                  status=PanelStatus.ok, last_synced_at=now)
    session.add(panel)
    await session.flush()
    reseller = Reseller(panel_id=panel.id, admin_uuid=suffix, name="Synthetic")
    session.add(reseller)
    await session.flush()
    first = Invoice(panel_id=panel.id, reseller_id=reseller.id, amount_toman=6000, period_label="2026-04",
                    period_start=dt.date(2026, 4, 1), period_end=dt.date(2026, 4, 30),
                    issued_at=now, status=InvoiceStatus.sent)
    other = Invoice(panel_id=panel.id, reseller_id=reseller.id, amount_toman=10000, period_label="2026-05",
                    period_start=dt.date(2026, 5, 1), period_end=dt.date(2026, 5, 31))
    session.add_all([first, other])
    await session.commit()
    return panel, reseller, first, other


async def _remove(factory, panel, ids):
    async with factory() as session:
        await session.execute(delete(FinancialRecord).where(FinancialRecord.invoice_id.in_(ids)))
        await session.execute(delete(Reseller).where(Reseller.panel_id == panel.id))
        await session.execute(delete(Panel).where(Panel.id == panel.id))
        await session.commit()


@pytest.mark.pg_contract
@requires_pg
def test_payment_committed_during_panel_sync_prevents_recompute(monkeypatch):
    async def run():
        engine, factory = make_engine()
        syncing, release = asyncio.Event(), asyncio.Event()

        async def mock_sync(session, panel):
            await session.commit()
            syncing.set()
            await release.wait()
            return SimpleNamespace(status=SyncStatus.success)

        monkeypatch.setattr(sync, "sync_panel", mock_sync)
        async with factory() as session:
            panel, _, invoice, other = await _seed(session)

        async def recalculate():
            async with factory() as session:
                cached = await session.get(Invoice, invoice.id)
                return await invoicing.recompute_invoice(session, cached)

        try:
            task = asyncio.create_task(recalculate())
            await asyncio.wait_for(syncing.wait(), 4)
            try:
                async with factory() as session:
                    row = await session.get(Invoice, invoice.id, with_for_update=True)
                    pay = await payments.record_manual_payment(session, row)
                    row.status = InvoiceStatus.paid
                    await invoicing.financial_archive.record(session, row, strict=True)
                    await session.commit()
                    assert pay.amount_toman == 6000
            finally:
                release.set()
            with pytest.raises(ValueError, match="paid invoice"):
                await asyncio.wait_for(task, 4)
            async with factory() as session:
                row = await session.get(Invoice, invoice.id)
                ledger = await session.scalar(select(FinancialRecord).where(FinancialRecord.invoice_id == invoice.id))
                assert row.status == InvoiceStatus.paid and row.amount_toman == ledger.amount_toman == 6000
                assert ledger.status == "paid"
        finally:
            await _remove(factory, panel, [invoice.id, other.id])
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.pg_contract
@requires_pg
def test_delivery_releases_billing_and_older_attempt_cannot_stamp_new_content(monkeypatch):
    async def run():
        engine, factory = make_engine()
        sending, finish = asyncio.Event(), asyncio.Event()
        async with factory() as session:
            panel, reseller, invoice, other = await _seed(session)
            reseller.bot_chat_id = 1234567
            await session.commit()

        async def fake_send(*_args, **_kwargs):
            sending.set()
            await finish.wait()
            return [42]

        bot = AsyncMock()
        monkeypatch.setattr(delivery, "send_invoice_content", fake_send)

        async def send():
            async with factory() as session:
                return await delivery.send_invoice(session, invoice.id, bot=bot)

        try:
            task = asyncio.create_task(send())
            await asyncio.wait_for(sending.wait(), 4)
            try:
                async with factory() as session:
                    assert await asyncio.wait_for(issuance.issue_invoice(session, other.id), 3)
                    row = await session.get(Invoice, invoice.id, with_for_update=True)
                    row.amount_toman, row.content_version = 10000, 2
                    await session.commit()
            finally:
                finish.set()
            result = await asyncio.wait_for(task, 4)
            assert result.invoice_version == 1
            async with factory() as session:
                row = await session.get(Invoice, invoice.id)
                assert invoice_presentation.delivery_fields(row)["message_delivery"] == "undelivered"
                assert row.sent_at is None and row.delivered_version is None
        finally:
            await _remove(factory, panel, [invoice.id, other.id])
            await engine.dispose()

    asyncio.run(run())
