"""Owner review of live invoices. Archived invoices deliberately survive deletion of their source."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.codes import invoice_code
from app.models import (
    FinancialCorrection,
    FinancialRecord,
    Invoice,
    InvoiceStatus,
    Payment,
    PaymentSettlement,
    PaymentStatus,
)
from app.schemas.invoice import FinancialReviewCase
from app.services import financial_archive, invoice_state, payments, settlement_review


def candidates():
    member = aliased(Invoice)
    other_link = aliased(PaymentSettlement)
    ledger = FinancialRecord
    covered_total = select(func.sum(member.amount_toman)).join(
        other_link, other_link.invoice_id == member.id
    ).where(other_link.payment_id == Payment.id).correlate(Payment).scalar_subquery()
    coverage = select(PaymentSettlement.payment_id).join(Payment).where(
        PaymentSettlement.invoice_id == Invoice.id, Payment.status == PaymentStatus.confirmed
    ).correlate(Invoice, ledger)
    receipt_count = coverage.with_only_columns(func.count(PaymentSettlement.payment_id)).scalar_subquery()
    return select(Invoice).outerjoin(ledger, ledger.invoice_id == Invoice.id).where(or_(
        and_(Invoice.status != InvoiceStatus.draft, ledger.id.is_(None)),
        and_(ledger.id.is_not(None), or_(Invoice.status == InvoiceStatus.draft,
             ledger.status != Invoice.status, ledger.amount_toman != Invoice.amount_toman)),
        and_(Invoice.status == InvoiceStatus.paid, ledger.id.is_not(None),
             coverage.where(ledger.txid.is_distinct_from(Payment.txid)).exists()),
        and_(Invoice.status == InvoiceStatus.paid, ~coverage.exists()),
        and_(Invoice.status != InvoiceStatus.paid, coverage.exists()),
        receipt_count > 1,
        coverage.where(Payment.amount_toman != covered_total).exists(),
    ))


def _money(amount) -> str | None:
    return format(Decimal(str(amount)), ".2f") if amount is not None else None


async def inspect_case(session: AsyncSession, inv: Invoice, receipts: list[Payment]) -> FinancialReviewCase | None:
    ledger = await session.scalar(select(FinancialRecord).where(FinancialRecord.invoice_id == inv.id)
                                   .execution_options(populate_existing=True))
    invalid_evidence = False
    details = []
    for pay in receipts:
        ids = payments._settled_ids(pay)
        covered = (await session.execute(select(Invoice.id, Invoice.amount_toman).where(Invoice.id.in_(ids))
                                         .order_by(Invoice.id))).all()
        total = sum((Decimal(str(amount)) for _, amount in covered), Decimal(0))
        invalid_evidence |= pay.amount_toman is None or total != pay.amount_toman or len(covered) != len(set(ids))
        details.append((pay.id, _money(pay.amount_toman), pay.txid, str(pay.verified_at),
                        [(iid, _money(amount)) for iid, amount in covered]))
    single_receipt = receipts[0] if len(receipts) == 1 else None
    ledger_matches = ledger is None if inv.status == InvoiceStatus.draft else (
        ledger is not None and ledger.status == inv.status.value and ledger.amount_toman == inv.amount_toman
        and (single_receipt is None or inv.status != InvoiceStatus.paid or ledger.txid == single_receipt.txid)
    )
    if invalid_evidence or len(receipts) > 1 or (inv.status == InvoiceStatus.paid and not receipts):
        action = "manual_review"
    elif receipts and inv.status != InvoiceStatus.paid:
        action = "restore_settlement" if len(receipts) == 1 and inv.status in invoice_state.OWED else "manual_review"
    elif not ledger_matches:
        action = "repair_ledger"
    else:
        return None
    facts = [inv.id, inv.status.value, _money(inv.amount_toman), str(inv.paid_at),
             (ledger.status, _money(ledger.amount_toman), ledger.txid) if ledger else None, details, action]
    return FinancialReviewCase(invoice_id=inv.id, number=invoice_code(inv.id), amount_toman=float(inv.amount_toman),
        status=inv.status.value, ledger_amount=float(ledger.amount_toman) if ledger else None,
        ledger_status=ledger.status if ledger else None, payment_ids=[p.id for p in receipts],
        receipt_total=float(receipts[0].amount_toman) if len(receipts) == 1 and receipts[0].amount_toman is not None else None,
        action=action, revision=hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest())


async def review_page(session: AsyncSession, after: int, limit: int):
    rows = (await session.scalars(candidates().where(Invoice.id > after).order_by(Invoice.id).limit(limit + 1))).all()
    result = []
    for invoice in rows[:limit]:
        case = await inspect_case(session, invoice, await settlement_review.covering_payments(session, invoice.id))
        if case is not None:
            result.append(case)
    return {"cases": result, "next_after": rows[limit - 1].id if len(rows) > limit else None}


async def apply(session: AsyncSession, invoice_id: int, revision: str, reason: str, actor: str) -> None:
    """Lock the reviewed evidence before executing the exact preview, one invoice per decision."""
    receipts = await settlement_review.covering_payments(session, invoice_id)
    if receipts:
        await session.execute(select(Payment).where(Payment.id.in_([p.id for p in receipts])).order_by(Payment.id)
                              .with_for_update().execution_options(populate_existing=True))
    ids = {invoice_id}
    for pay in receipts:
        ids.update(payments._settled_ids(pay))
    locked = await payments._lock_invoices(session, sorted(ids))
    inv = next((i for i in locked if i.id == invoice_id), None)
    if inv is None:
        raise ValueError("فاکتور پیدا نشد.")
    receipts = await settlement_review.covering_payments(session, invoice_id)
    case = await inspect_case(session, inv, receipts)
    if not reason.strip() or case is None or case.revision != revision or case.action == "manual_review":
        raise ValueError("شواهد تغییر کرده یا به بررسی دستی نیاز دارد. پیش‌نمایش را دوباره بگیرید.")
    if case.action == "restore_settlement":
        pay = receipts[0]
        inv.status = InvoiceStatus.paid
        inv.paid_at = pay.verified_at or pay.created_at
        await payments.request_settlement_restores(session, [inv])
    await financial_archive.record(session, inv, txid=receipts[0].txid if receipts else None,
                                   replace_txid=bool(receipts), strict=True)
    session.add(FinancialCorrection(invoice_id=inv.id, actor=actor, reason=reason.strip(), before=case.model_dump(),
        after={"status": inv.status.value, "amount_toman": float(inv.amount_toman), "ledger_status": inv.status.value},
        corrected_at=dt.datetime.now(dt.timezone.utc)))
    await session.commit()
