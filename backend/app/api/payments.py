"""Payments: list, detail, (re)verify on-chain, manual confirm/reject/record."""
from __future__ import annotations

import os
import re
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.codes import decode_payment_code, payment_code
from app.core.db import get_session
from app.core.security import get_current_subject
from app.models import BotUser, Invoice, Payment, Reseller
from app.models.enums import PaymentStatus
from app.schemas.payment import (
    DepositCheckOut,
    InvoiceBrief,
    PaymentActionResult,
    PaymentOut,
)
from app.services import csv_export
from app.services import payments as payments_service

router = APIRouter(
    prefix="/api/payments", tags=["payments"], dependencies=[Depends(get_current_subject)]
)


def _equiv_str(
    method: str, toman: float | None, usdt: float | None, ton_rate: int, avax_rate: int
) -> str:
    """The invoice's crypto equivalent in the PAID currency — ONLY for crypto methods: TON for a
    TON payment, AVAX for an AVAX payment, USDT for a USDT payment. A card/screenshot/manual
    payment is in Toman, so no crypto equivalent is shown (the tooltip then has only the Toman)."""
    if not toman:
        return ""
    if method == "ton_txid":
        return f"{float(toman) / ton_rate:,.2f} GRAM" if ton_rate else ""
    if method == "avax_txid":
        return f"{float(toman) / avax_rate:,.4f} AVAX" if avax_rate else ""
    if method == "usdt_txid":
        return f"{float(usdt or 0):,.2f} USDT"
    return ""


def _briefs_for(
    p: Payment, inv_map: dict[int, Invoice], ton_rate: int, avax_rate: int
) -> list[InvoiceBrief]:
    """The covered invoices of a payment in billing-month order, newest first."""
    briefs: list[InvoiceBrief] = []
    covered = sorted(
        (inv_map[iid] for iid in payments_service._settled_ids(p) if iid in inv_map),
        key=lambda inv: (inv.period_start, inv.id), reverse=True,
    )
    for inv in covered:
        briefs.append(InvoiceBrief(
            id=inv.id, period=inv.period_label,
            amount_toman=float(inv.amount_toman or 0),
            equiv=_equiv_str(p.method.value, float(inv.amount_toman or 0),
                             float(inv.amount_usdt or 0), ton_rate, avax_rate),
        ))
    return briefs


def _to_out(
    p: Payment, reseller_name: str | None,
    *, briefs: list[InvoiceBrief],
    reseller_chat_id: int | None = None, reseller_username: str | None = None,
) -> PaymentOut:
    primary = next((b for b in briefs if b.id == p.invoice_id), briefs[0] if briefs else None)
    return PaymentOut(
        id=p.id, number=payment_code(p.id),
        reseller_id=p.reseller_id, reseller_name=reseller_name, invoice_id=p.invoice_id,
        reseller_chat_id=reseller_chat_id, reseller_username=reseller_username,
        invoice_period=primary.period if primary else None,
        invoice_amount_toman=primary.amount_toman if primary else 0,
        invoice_equiv=primary.equiv if primary else "",
        invoices=briefs, invoice_ids=[b.id for b in briefs],
        invoice_count=len(briefs) or 1,
        total_amount_toman=float(sum(b.amount_toman for b in briefs)),
        submitted_amount_toman=p.amount_toman,
        method=p.method.value, status=p.status.value, chain=p.chain, txid=p.txid,
        from_address=p.from_address, to_address=p.to_address, amount_usdt=float(p.amount_usdt),
        confirmations=p.confirmations, verified_at=p.verified_at, created_at=p.created_at, note=p.note,
        has_proof=bool(p.proof_path),
    )


async def _load_invoice_map(
    session: AsyncSession, payments_list: list[Payment]
) -> dict[int, Invoice]:
    """Batch-load every invoice referenced by any payment's set, in one query."""
    ids: set[int] = set()
    for p in payments_list:
        ids.update(payments_service._settled_ids(p))
    if not ids:
        return {}
    rows = (await session.execute(select(Invoice).where(Invoice.id.in_(ids)))).scalars().all()
    return {inv.id: inv for inv in rows}


# UI SortTh ids → columns. `invoice_period` and other derived fields are computed from
# the settled-invoice set and cannot be SQL-sorted; they fall back to created_at (the
# period correlates with submission time). `total_amount_toman` maps to the stored
# Toman amount.
_PAY_SORT = {
    "id": Payment.id,
    "reseller_name": Reseller.name,
    "method": Payment.method,
    "total_amount_toman": Payment.amount_toman,
    "confirmations": Payment.confirmations,
    "status": Payment.status,
    "created_at": Payment.created_at,
}


# A search term that may be an on-chain hash — or a copied fragment of one (the table only
# shows the first 14 chars). The txid alphabet only (BSC `0x…` hex, TON hex/base64), with a
# 6-char floor so a short reseller name never probes the hash column.
_TXID_FRAGMENT_RE = re.compile(r"[0-9A-Za-z_+/=-]{6,80}")


def _ascii_digits(s: str) -> str:
    out = []
    for ch in s:
        if "\u06f0" <= ch <= "\u06f9":
            out.append(chr(ord(ch) - 0x06F0 + ord("0")))
        elif "\u0660" <= ch <= "\u0669":
            out.append(chr(ord(ch) - 0x0660 + ord("0")))
        else:
            out.append(ch)
    return "".join(out)


@router.get("", response_model=list[PaymentOut], responses={200: {"headers": {"X-Total-Count": {"schema": {"type": "integer"}}}}})
async def list_payments(
    response: Response,
    status: PaymentStatus | None = None,
    reseller_id: int | None = None,
    q: str | None = Query(None, description="search: tracking number (#id), reseller name or txid"),
    sort: str = Query("created_at"),
    order: str = Query("desc"),
    limit: int = Query(200, le=2000),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> list[PaymentOut]:
    """Server-side pagination; full filtered count in `X-Total-Count` (additive header)."""
    filters: list[ColumnElement[bool]] = []
    if status is not None:
        filters.append(Payment.status == status)
    if reseller_id is not None:
        filters.append(Payment.reseller_id == reseller_id)
    if isinstance(q, str) and q.strip():
        raw = q.strip()
        needle = _ascii_digits(raw.lstrip("#"))
        ors: list[ColumnElement[bool]] = [Reseller.name.ilike(f"%{raw}%")]
        if needle.isdigit():
            ids = [int(needle)] if len(needle) < 8 else []
            decoded = decode_payment_code(needle)  # the public «شمارهٔ پیگیری»
            if decoded is not None:
                ids.append(decoded)
            if ids:
                ors.append(Payment.id.in_(ids))
        if _TXID_FRAGMENT_RE.fullmatch(raw):
            # Case-insensitive on purpose: BSC hashes are stored lowercased, TON base64 keeps
            # its case, and the owner pastes whatever the explorer or the bot showed them.
            ors.append(Payment.txid.ilike(f"%{raw}%"))
        filters.append(or_(*ors))

    if "X-Total-Count" not in response.headers:
        total = (
            await session.execute(
                select(func.count())
                .select_from(Payment)
                .outerjoin(Reseller, Payment.reseller_id == Reseller.id)
                .where(*filters)
            )
        ).scalar_one()
        response.headers["X-Total-Count"] = str(total)

    col = _PAY_SORT.get(sort, Payment.created_at)
    query = (
        select(Payment, Reseller.name, Reseller.bot_chat_id, BotUser.username)
        .outerjoin(Reseller, Payment.reseller_id == Reseller.id)
        .outerjoin(BotUser, BotUser.telegram_id == Reseller.bot_chat_id)
        .where(*filters)
        .order_by(col.asc() if order == "asc" else col.desc(), Payment.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(query)).all()
    from app.services import rates

    ton_rate = await rates.get_ton_toman(session)
    avax_rate = await rates.get_avax_toman(session)
    inv_map = await _load_invoice_map(session, [p for p, *_ in rows])
    return [
        _to_out(p, name, briefs=_briefs_for(p, inv_map, ton_rate, avax_rate),
                reseller_chat_id=chat_id, reseller_username=username)
        for p, name, chat_id, username in rows
    ]


@router.get("/export.csv", response_class=StreamingResponse, responses=csv_export.CSV_RESPONSE)
async def export_payments(
    status: PaymentStatus | None = None, reseller_id: int | None = None, q: str | None = None,
    sort: str = "created_at", order: str = "desc", session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    async def page(reader, response, offset):
        return await list_payments(response, status=status, reseller_id=reseller_id, q=q, sort=sort,
                                   order=order, limit=csv_export.PAGE_SIZE, offset=offset, session=reader)

    return csv_export.stream(session, "payments.csv",
        ["شماره", "نماینده", "روش", "مبلغ (تومان)", "زنجیره", "TXID", "وضعیت", "تاریخ", "دوره‌های فاکتور"],
        page, lambda r: [r.number, r.reseller_name, r.method, r.total_amount_toman, r.chain, r.txid,
                         r.status, r.created_at, "، ".join(i.period for i in r.invoices if i.period)])


@router.get("/{payment_id}/deposit-check", response_model=DepositCheckOut, response_model_exclude_unset=True)
async def deposit_check(payment_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Read the actual on-chain deposit for this payment's txid (TON via toncenter, USDT/BEP-20 via
    a public BSC RPC node) and compare it to the invoice amount — a decision aid for MANUAL
    confirmation. Best-effort; never auto-confirms. Returns {'available': False, 'kind': 'none'}
    when there's no txid or the chain can't be read. `kind` ∈ {'ton','usdt','none'}."""
    from app.services import payments as payments_service

    p = await session.get(Payment, payment_id)
    if not p:
        raise HTTPException(404, "Payment not found")
    return await payments_service.deposit_check(session, p)


@router.get("/{payment_id}", response_model=PaymentOut)
async def get_payment(payment_id: int, session: AsyncSession = Depends(get_session)) -> PaymentOut:
    p = await session.get(Payment, payment_id)
    if not p:
        raise HTTPException(404, "Payment not found")
    reseller = await session.get(Reseller, p.reseller_id)
    username = None
    if reseller and reseller.bot_chat_id:
        bu = (await session.execute(
            select(BotUser).where(BotUser.telegram_id == reseller.bot_chat_id)
        )).scalars().first()
        username = bu.username if bu else None
    from app.services import rates

    ton_rate = await rates.get_ton_toman(session)
    avax_rate = await rates.get_avax_toman(session)
    inv_map = await _load_invoice_map(session, [p])
    return _to_out(p, reseller.name if reseller else None,
                   briefs=_briefs_for(p, inv_map, ton_rate, avax_rate),
                   reseller_chat_id=reseller.bot_chat_id if reseller else None,
                   reseller_username=username)


@router.post("/{payment_id}/verify", response_model=PaymentActionResult)
async def verify(payment_id: int, session: AsyncSession = Depends(get_session)) -> PaymentActionResult:
    if not await session.get(Payment, payment_id):
        raise HTTPException(404, "Payment not found")
    r = await payments_service.verify_payment(session, payment_id, notify_reseller=True)
    return PaymentActionResult(status=r.status, paid=r.paid, message=r.detail or r.message_fa)


@router.post("/{payment_id}/confirm", response_model=PaymentActionResult)
async def confirm(
    payment_id: int, session: AsyncSession = Depends(get_session), reviewed_total: Decimal | None = None,
) -> PaymentActionResult:
    """Confirm the payment for ALL invoices it covers (a payment may settle several at once)."""
    if not await session.get(Payment, payment_id):
        raise HTTPException(404, "Payment not found")
    r = await payments_service.confirm_manually(session, payment_id, reviewed_total=reviewed_total)
    if r.detail == "amount_changed":
        raise HTTPException(409, r.message_fa)
    return PaymentActionResult(status=r.status, paid=r.paid, message=r.message_fa)


@router.post("/{payment_id}/reject", response_model=PaymentActionResult)
async def reject(payment_id: int, session: AsyncSession = Depends(get_session)) -> PaymentActionResult:
    if not await session.get(Payment, payment_id):
        raise HTTPException(404, "Payment not found")
    r = await payments_service.reject_payment(session, payment_id)
    return PaymentActionResult(status=r.status, paid=r.paid, message=r.message_fa)


@router.delete("/{payment_id}", response_model=PaymentActionResult)
async def delete_payment(
    payment_id: int, session: AsyncSession = Depends(get_session)
) -> PaymentActionResult:
    """Delete a payment row (e.g. test-data cleanup). A confirmed payment's invoice is reverted
    to owed first so accounting stays consistent."""
    ok = await payments_service.delete_payment(session, payment_id)
    if not ok:
        raise HTTPException(404, "Payment not found")
    return PaymentActionResult(status="deleted", paid=False, message="پرداخت حذف شد.")


@router.get("/{payment_id}/proof")
async def proof(payment_id: int, session: AsyncSession = Depends(get_session)) -> FileResponse:
    """Serve the deposit screenshot a reseller sent (method=screenshot)."""
    p = await session.get(Payment, payment_id)
    if not p:
        raise HTTPException(404, "Payment not found")
    if not p.proof_path or not os.path.exists(p.proof_path):
        raise HTTPException(404, "No proof image for this payment")
    # Defense-in-depth: only ever serve a file that resolves INSIDE the proofs directory, so a
    # tampered proof_path (e.g. "/etc/passwd") can't turn this into arbitrary file disclosure.
    proof_dir = os.path.realpath("data/payment_proofs")
    if not os.path.realpath(p.proof_path).startswith(proof_dir + os.sep):
        raise HTTPException(404, "No proof image for this payment")
    return FileResponse(p.proof_path, media_type="image/jpeg",
                        filename=f"proof_{payment_id}.jpg")


