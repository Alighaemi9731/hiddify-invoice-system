"""Regression coverage for the audit's observable data and delivery failures."""
import csv
import io
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage
from fastapi import HTTPException, Response
from sqlalchemy import event, select

from app.api import invoices, portal, reports
from app.core.portal_auth import ResellerContext
from app.models import (
    FinancialCorrection,
    FinancialRecord,
    InvoiceStatus,
    Payment,
    PaymentStatus,
    Reseller,
)
from app.models.enums import PaymentMethod
from app.schemas.invoice import ReversalDecision
from app.services import (
    backup,
    backup_envelope,
    backup_parts,
    broadcast_queue,
    financial_archive,
    financial_review,
    payments,
)
from tests.test_portal import _run, _seed


def test_reversal_requires_preview_and_reverts_the_entire_receipt(monkeypatch):
    async def body(session):
        reseller, other, first, second = await _seed(session, with_payments=False)
        first.status = second.status = InvoiceStatus.paid
        receipt = Payment(reseller_id=reseller.id, invoice_id=first.id, method=PaymentMethod.screenshot,
                          status=PaymentStatus.confirmed, settled_invoice_ids=f"{first.id},{second.id}")
        session.add(receipt)
        await session.flush()
        await payments._sync_settlements(session, receipt)
        await session.commit()
        monkeypatch.setattr(payments.notifier, "send_to_reseller", AsyncMock())
        with pytest.raises(HTTPException) as missing:
            await invoices.unmark_paid(first.id, session=session)
        assert missing.value.status_code == 409
        preview, = await invoices.unmark_preview(first.id, session)
        assert all(effect.reopens for effect in preview.effects)
        await invoices.unmark_paid(first.id, session, ReversalDecision(
            payment_id=receipt.id, revision=preview.revision))
        assert first.status == second.status == InvoiceStatus.sent
        assert receipt.status == PaymentStatus.rejected
        assert (await session.get(Reseller, other.id)) is other

    _run(body)


def test_financial_review_rejects_stale_preview_and_records_owner_decision():
    async def body(session):
        _, _, invoice, _ = await _seed(session, with_payments=False)
        result = await financial_review.review_page(session, 0, 100)
        row = next(r for r in result["cases"] if r.invoice_id == invoice.id)
        assert row.action == "repair_ledger"
        with pytest.raises(ValueError):
            await financial_review.apply(session, invoice.id, "old revision", "verified against receipt", "owner")
        await financial_review.apply(session, invoice.id, row.revision, "verified against receipt", "owner")
        correction = await session.scalar(select(FinancialCorrection))
        assert correction.actor == "owner" and correction.before["ledger_status"] is None
        assert (await session.scalar(select(FinancialRecord))).amount_toman == invoice.amount_toman

    _run(body)


def test_financial_review_flags_overlapping_receipts_and_expired_ledger_reference():
    async def body(session):
        reseller, _, first, second = await _seed(session, with_payments=False)
        first.status = second.status = InvoiceStatus.paid
        for invoice, count in [(first, 2), (second, 1)]:
            for _ in range(count):
                payment = Payment(reseller_id=invoice.reseller_id, invoice_id=invoice.id,
                                  status=PaymentStatus.confirmed, amount_toman=invoice.amount_toman)
                session.add(payment)
                await session.flush()
                await payments._sync_settlements(session, payment)
            await financial_archive.record(session, invoice, reseller=reseller if invoice == first else None,
                                           txid="archived-receipt", strict=True)
        await session.commit()
        cases = {case.invoice_id: case for case in (await financial_review.review_page(session, 0, 100))["cases"]}
        assert cases[first.id].action == "manual_review"
        assert cases[second.id].action == "repair_ledger"
        with pytest.raises(ValueError):
            await financial_review.apply(session, first.id, cases[first.id].revision, "matched invoices", "owner")
        await financial_review.apply(session, second.id, cases[second.id].revision, "matched invoices", "owner")
        record = await session.scalar(select(FinancialRecord).where(FinancialRecord.invoice_id == second.id))
        assert record.txid is None

    _run(body)


def test_sub_report_query_budget_is_independent_of_child_count():
    async def body(session):
        root, _, _, _ = await _seed(session, with_payments=False)
        connection = await session.connection()
        counts = []
        selects = 0

        def watch(_connection, _cursor, statement, _params, _context, _many):
            nonlocal selects
            selects += int(statement.lstrip().upper().startswith("SELECT"))

        event.listen(connection.sync_connection, "before_cursor_execute", watch)
        for expected, additional in [(1, 1), (10, 9), (100, 90)]:
            used = expected - additional
            session.add_all(Reseller(panel_id=root.panel_id, admin_uuid=f"child-{i}",
                parent_admin_uuid=root.admin_uuid, name=f"child {i}") for i in range(used, expected))
            await session.flush()
            ctx = ResellerContext(chat_id=root.bot_chat_id, resellers=[root])
            await portal.subs(ctx, session)  # Match the audit baseline with warm settings.
            selects = 0
            rows = await portal.subs(ctx, session)
            assert len(rows) == expected
            counts.append(selects)
        assert counts[0] == counts[1] == counts[2], counts

    _run(body)


def test_ledger_csv_includes_2_001_filtered_rows():
    async def body(session):
        session.add_all(FinancialRecord(invoice_id=i, reseller_name="matching", amount_toman=10,
                        status="paid", period_label="2026-01") for i in range(1, 2002))
        session.add(FinancialRecord(invoice_id=3000, reseller_name="other", amount_toman=99,
                                    status="paid", period_label="2026-01"))
        await session.commit()
        response = await reports.export_financial_history(q="matching", session=session)
        output = b"".join([chunk async for chunk in response.body_iterator])
        rows = list(csv.reader(io.StringIO(output.decode("utf-8-sig"))))
        assert len(rows) == 2002
        assert sum(float(row[6]) for row in rows[1:]) == 20010

    _run(body)


def test_payment_history_pages_past_sixty():
    async def body(session):
        root, _, inv, _ = await _seed(session, with_payments=False)
        session.add_all(Payment(reseller_id=root.id, invoice_id=inv.id) for _ in range(61))
        await session.commit()
        response = Response()
        ctx = ResellerContext(chat_id=root.bot_chat_id, resellers=[root])
        page = await portal.list_payments(ctx, session, response, limit=60, offset=60)
        assert response.headers["X-Total-Count"] == "61"
        assert len(page) == 1

    _run(body)


def test_interrupted_broadcast_and_second_run_are_independent(monkeypatch):
    async def body(session):
        one = await broadcast_queue.enqueue(session, [(100, "first"), (101, "remaining")], 0)
        two = await broadcast_queue.enqueue(session, [(200, "second"), (201, "rejected"), (202, "lost")], 0)
        recipient = broadcast_queue.OwnerBroadcastRecipient
        interrupted = await session.get(recipient, (one, 0))
        interrupted.status = "sending"
        await session.commit()
        bot = AsyncMock()

        async def send(chat_id, text, **_kwargs):
            if chat_id == 201:
                raise TelegramBadRequest(SendMessage(chat_id=chat_id, text=text), "bad request")
            if chat_id == 202:
                raise TelegramNetworkError(SendMessage(chat_id=chat_id, text=text), "connection lost")

        bot.send_message.side_effect = send
        monkeypatch.setattr(broadcast_queue, "build_bot", AsyncMock(return_value=bot))
        notify = AsyncMock()
        monkeypatch.setattr(broadcast_queue.owner_notify, "notify_owner", notify)
        await broadcast_queue.process(session)
        await broadcast_queue.process(session)
        first = await broadcast_queue.status(session, one)
        second = await broadcast_queue.status(session, two)
        assert (first["sent"], first["unknown"], first["running"]) == (1, 1, False)
        assert (second["sent"], second["failed"], second["unknown"], second["running"]) == (1, 1, 1, False)
        assert {call.args[0] for call in bot.send_message.await_args_list} == {101, 200, 201, 202}
        assert notify.await_count == 2
        assert set(await session.scalars(select(recipient.body))) == {""}

    _run(body)


def test_backup_envelopes_and_multipart_integrity(tmp_path: Path):
    source = tmp_path / "source"
    source.write_bytes(b"sample snapshot" * 100_000)
    encrypted = tmp_path / "sealed"
    plain = tmp_path / "restored"
    def key(salt):
        return backup._derive_key("synthetic passphrase", salt)
    backup_envelope.encrypt(source, encrypted, key)
    pieces = backup_parts.split(encrypted, 700_000, "backup.zip")
    combined = tmp_path / "combined"
    mapping = {path.name: path for path in pieces}
    backup_parts.assemble(mapping, combined, 10_000_000)
    backup_envelope.decrypt(combined, plain, key, 10_000_000)
    assert plain.read_bytes() == source.read_bytes()
    with pytest.raises(ValueError):
        backup_envelope.decrypt(combined, plain, lambda salt: backup._derive_key("wrong", salt), 10_000_000)
    with pytest.raises(ValueError):
        backup_parts.assemble({p.name: p for p in pieces[1:]}, combined, 10_000_000)
    legacy = tmp_path / "legacy"
    legacy.write_bytes(backup._encrypt_archive(source.read_bytes(), "synthetic passphrase"))
    backup_envelope.decrypt_legacy(legacy, plain, key, tmp_path)
    assert plain.read_bytes() == source.read_bytes()


def test_financial_openapi_contract():
    from app.main import app
    from app.openapi_client import destination, render

    schema = app.openapi()
    paths = schema["paths"]
    invoice = paths["/api/invoices"]["get"]["responses"]["200"]
    assert "X-Total-Amount-Toman" in invoice["headers"]
    assert "application/pdf" in paths["/api/invoices/{invoice_id}/pdf"]["get"]["responses"]["200"]["content"]
    assert "text/csv" in paths["/api/payments/export.csv"]["get"]["responses"]["200"]["content"]
    assert paths["/api/portal/summary"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert destination().read_text(encoding="utf-8") == render(schema["components"]["schemas"])
    for path, methods in paths.items():
        for operation in methods.values():
            for code, response in operation["responses"].items():
                if code.startswith("2"):
                    result = response.get("content", {}).get("application/json", {}).get("schema", {})
                    value = result.get("items", result)
                    assert not (value.get("type") == "object" and value.get("additionalProperties") is True
                                and not value.get("properties")), (path, code)


def test_capacity_retry_recovers_the_same_increment(monkeypatch):
    from app.services import admin_capacity

    async def body(session):
        reseller, _, _, _ = await _seed(session, with_payments=False)
        client = AsyncMock()
        client.get_admin_limits.return_value = (None, 900)
        monkeypatch.setattr(admin_capacity, "AdminApiClient", lambda: client)
        monkeypatch.setattr(admin_capacity, "_authorized_key", AsyncMock(return_value="local-fixture"))
        with pytest.raises(ValueError):
            await admin_capacity.bump_limits(session, reseller, 100, request_key="first")
        client.set_admin_limits.assert_not_awaited()

        live = (900, 900)
        async def read(*_args, **_kwargs):
            return live
        async def write(_panel, _admin, max_users, max_active, **_kwargs):
            nonlocal live
            live = (max_users, max_active)
            if max_users == 1000:
                raise TimeoutError("simulated lost acknowledgement")
        client.get_admin_limits.side_effect = read
        client.set_admin_limits.side_effect = write
        with pytest.raises(TimeoutError):
            await admin_capacity.bump_limits(session, reseller, 100, request_key="first")
        assert await admin_capacity.bump_limits(session, reseller, 100, request_key="first") == (1000, 1000)
        assert await admin_capacity.bump_limits(session, reseller, 100, request_key="second") == (1100, 1100)
        assert client.set_admin_limits.await_count == 2

    _run(body)


def test_monthly_cycle_does_not_issue_an_old_draft_from_a_failed_panel(monkeypatch):
    import datetime as dt

    from app.models import EndUserSnapshot, Invoice, Panel, PanelStatus
    from app.services import monthly_billing

    async def body(session):
        root, other, _, draft = await _seed(session, with_payments=False)
        first = await session.get(Panel, root.panel_id)
        first.status = PanelStatus.ok
        first.last_synced_at = dt.datetime.now(dt.timezone.utc)
        broken = Panel(key="unavailable", host="bad.invalid", owner_uuid="own", proxy_path_enc="",
                       status=PanelStatus.error, last_synced_at=first.last_synced_at)
        session.add(broken)
        await session.flush()
        other.panel_id = draft.panel_id = broken.id
        draft.status, draft.period_label = InvoiceStatus.draft, "2026-10"
        draft.period_start, draft.period_end = dt.date(2026, 10, 1), dt.date(2026, 10, 31)
        session.add(EndUserSnapshot(panel_id=first.id, user_uuid="active", added_by_uuid=root.admin_uuid,
                    start_date=dt.date(2026, 10, 6), usage_limit_gb=10, last_synced_at=first.last_synced_at))
        await session.commit()
        monkeypatch.setattr(monthly_billing.sync_service, "sync_all", AsyncMock())
        monkeypatch.setattr(monthly_billing.owner_notify, "notify_owner", AsyncMock())
        monkeypatch.setattr(monthly_billing.delivery, "build_bot", AsyncMock(return_value=None))
        result = await monthly_billing.run_due(session, now=dt.datetime(2026, 11, 6, 12, tzinfo=dt.timezone.utc))
        assert result["status"] == "retry"
        assert draft.status == InvoiceStatus.draft and draft.issued_at is None
        fresh = await session.scalar(select(Invoice).where(Invoice.period_label == "2026-10", Invoice.reseller_id == root.id))
        assert fresh is not None and fresh.issued_at is not None
        assert await session.scalar(select(FinancialRecord).where(FinancialRecord.invoice_id == draft.id)) is None

    _run(body)


def test_payment_restore_intent_survives_an_interruption_after_the_commit(monkeypatch):
    from app.models import PaymentRestoreRequest
    from tests.test_payment_multi_reseller_restore import (
        _restore_targets,
        _seed_two_panels,
    )

    async def body(session):
        (root, inv), (other, second) = await _seed_two_panels(session)
        result = await payments.submit_reseller_payment(session, reseller_ids={root.id},
                                                        invoice_ids=[inv.id], screenshot=True)
        if result.payment is None:
            payment = await payments.record_manual_payment(session, inv)
            payment.status = PaymentStatus.pending
            await session.commit()
        else:
            payment = result.payment
        processor = payments.process_settlement_restores
        with monkeypatch.context() as interruption:
            interruption.setattr(payments, "process_settlement_restores", AsyncMock(side_effect=RuntimeError("stop")))
            with pytest.raises(RuntimeError, match="stop"):
                await payments.confirm_manually(session, payment.id)
        assert inv.status == InvoiceStatus.paid and second.status in payments._OWED
        assert await session.get(PaymentRestoreRequest, root.id) is not None
        assert other.id not in await _restore_targets(session)
        await processor(session)
        assert root.id in await _restore_targets(session)
        assert await session.get(PaymentRestoreRequest, root.id) is None

    _run(body)
