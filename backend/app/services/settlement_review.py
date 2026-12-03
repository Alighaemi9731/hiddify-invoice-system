"""Preview the exact financial effect of reversing one confirmed payment."""
import hashlib
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.codes import invoice_code
from app.models import Invoice, InvoiceStatus, Payment, PaymentSettlement, PaymentStatus
from app.schemas.invoice import ReversalOption, SettlementEffect
from app.services import payments


async def covering_payments(session: AsyncSession, invoice_id: int) -> list[Payment]:
    linked = select(PaymentSettlement.payment_id).where(PaymentSettlement.invoice_id == invoice_id)
    return list((await session.scalars(select(Payment).where(
        Payment.status == PaymentStatus.confirmed,
        (Payment.invoice_id == invoice_id) | Payment.id.in_(linked),
    ).order_by(Payment.id).execution_options(populate_existing=True))).all())


async def reversal_option(session: AsyncSession, payment: Payment, *, lock: bool = False) -> ReversalOption:
    ids = payments._settled_ids(payment)
    if lock:
        rows = await payments._lock_invoices(session, ids)
    else:
        rows = list((await session.scalars(select(Invoice).where(Invoice.id.in_(ids)).order_by(Invoice.id))).all())
    others = await payments._other_confirmed_settlements(session, ids, payment.id)
    effects = [SettlementEffect(invoice_id=i.id, number=invoice_code(i.id), period=i.period_label,
        amount_toman=float(i.amount_toman), reopens=i.status == InvoiceStatus.paid and i.id not in others)
        for i in rows]
    state = [payment.id, payment.status.value, ids, [e.model_dump() for e in effects],
             {invoice_id: other.id for invoice_id, other in others.items()}]
    revision = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    return ReversalOption(payment_id=payment.id, method=payment.method.value, effects=effects, revision=revision)
