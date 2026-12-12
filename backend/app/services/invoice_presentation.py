"""One familiar invoice status in the UI, without changing its collection clock."""
from sqlalchemy import String, and_, case, cast, func, or_, select

from app.models import EnforcementAction, Invoice, Reseller
from app.models.enums import EnforcementActionType, EnforcementState, InvoiceStatus


def restriction_expression():  # noqa: ANN201
    """Original live suspension cause; reassertions are only maintenance of that cause."""
    return (
        select(case(
            (EnforcementAction.invoice_id.is_not(None), "financial_blocked"),
            (EnforcementAction.snapshot["restriction_reason"].as_string() == "registration",
             "registration_blocked"),
            else_="enforced",
        ))
        .where(
            EnforcementAction.reseller_id == Reseller.id,
            EnforcementAction.action == EnforcementActionType.disable_users,
            EnforcementAction.dry_run.is_(False),
            func.coalesce(EnforcementAction.snapshot["reassert"].as_boolean(), False).is_(False),
        )
        .order_by(EnforcementAction.id.desc()).limit(1)
        .correlate(Reseller).scalar_subquery()
    )


def status_expression():  # noqa: ANN201
    """Shared projection for rows, filters, totals and CSV (SQLite and PostgreSQL)."""
    source = restriction_expression()
    return case(
        (Invoice.status.in_([InvoiceStatus.paid, InvoiceStatus.canceled]), cast(Invoice.status, String)),
        (and_(Invoice.status == InvoiceStatus.enforced,
              Reseller.enforcement_state == EnforcementState.enforced),
         func.coalesce(source, case(
             (Reseller.registration_blocked.is_(True), "registration_blocked"),
             else_="enforced",
         ))),
        (and_(Reseller.enforcement_state == EnforcementState.enforced,
              Reseller.registration_blocked.is_(True)), "registration_blocked"),
        (Invoice.sent_at.is_(None), "draft"),
        else_=cast(Invoice.status, String),
    )



def financial_expression():
    return case((Invoice.status == InvoiceStatus.sent, "issued"), else_=cast(Invoice.status, String))


def list_status_expression():
    """Split open invoices by whether any version reached Telegram."""
    was_sent = or_(
        Invoice.sent_at.is_not(None),
        Invoice.latest_delivery_at.is_not(None),
        func.coalesce(Invoice.delivered_version == Invoice.content_version, False),
    )
    return case(
        (Invoice.status == InvoiceStatus.sent, case((was_sent, "sent"), else_="awaiting_delivery")),
        else_=cast(Invoice.status, String),
    )


def delivery_expression():
    return case(
        (Invoice.status == InvoiceStatus.draft, "not_applicable"),
        (Invoice.delivered_version == Invoice.content_version, "delivered"),
        (and_(Invoice.sent_at.is_not(None), Invoice.delivered_version.is_(None),
              Invoice.delivery_attempt_version.is_(None), Invoice.content_version == 1), "unknown"),
        else_="undelivered",
    )


def delivery_fields(inv: Invoice) -> dict:
    if inv.status == InvoiceStatus.draft:
        status = "not_applicable"
    elif inv.delivered_version == inv.content_version:
        status = "delivered"
    elif inv.sent_at and inv.delivered_version is None and inv.delivery_attempt_version is None and inv.content_version == 1:
        status = "unknown"
    else:
        status = "undelivered"
    return {
        "financial_status": "issued" if inv.status == InvoiceStatus.sent else inv.status.value,
        "message_delivery": status,
        "content_version": inv.content_version,
        "delivered_version": inv.delivered_version,
        "last_delivered_at": inv.latest_delivery_at or inv.sent_at,
    }

async def restriction_reasons(session, reseller_ids: list[int]) -> dict[int, str]:  # noqa: ANN001
    if not reseller_ids:
        return {}
    rows = (await session.execute(select(Reseller.id, restriction_expression()).where(
        Reseller.id.in_(reseller_ids), Reseller.enforcement_state == EnforcementState.enforced,
    ))).all()
    return {rid: reason for rid, reason in rows if reason}


def financial_label(value: str | None, *, was_sent: bool = False) -> str:
    if value == "issued":
        return "ارسال‌شده" if was_sent else "در انتظار ارسال"
    return {"draft": "پیش‌نویس", "overdue": "سررسید گذشته",
            "paid": "پرداخت‌شده", "enforced": "مسدود", "canceled": "لغوشده"}.get(value or "", "")


def delivery_label(value: str | None, *, was_sent: bool = False) -> str:
    if value == "undelivered":
        return "ویرایش جدید ارسال نشده" if was_sent else "ارسال نشده"
    return {"delivered": "ارسال‌شده", "unknown": "ارسال قبلی ثبت شده"}.get(value or "", "")
