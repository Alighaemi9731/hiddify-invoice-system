import { Chip, Stack, Typography } from "@mui/material";
import type { InvoiceOut } from "../api/financialContracts";
import { INVOICE_STATUS_FA } from "../format";

type StatusFields = Pick<InvoiceOut, "status" | "message_delivery" | "telegram_delivery_status"> &
  Partial<Pick<InvoiceOut, "sent_at" | "last_delivered_at">>;

export const INVOICE_LIST_STATUS_FA = {
  draft: INVOICE_STATUS_FA.draft,
  awaiting_delivery: "در انتظار ارسال",
  sent: INVOICE_STATUS_FA.sent,
  overdue: INVOICE_STATUS_FA.overdue,
  enforced: INVOICE_STATUS_FA.enforced,
  paid: INVOICE_STATUS_FA.paid,
  canceled: INVOICE_STATUS_FA.canceled,
};
const DELIVERY_ERRORS: Record<string, string> = {
  unmatched: "ربات نماینده وصل نیست",
  blocked: "نماینده ربات را مسدود کرده",
  failed: "خطا در ارسال تلگرام",
};

export function wasInvoiceSent(invoice: StatusFields): boolean {
  return Boolean(invoice.sent_at || invoice.last_delivered_at) || invoice.message_delivery === "delivered" ||
    invoice.message_delivery === "unknown";
}

function deliveryNote(invoice: StatusFields) {
  if (invoice.message_delivery !== "undelivered") return null;
  const reason = DELIVERY_ERRORS[invoice.telegram_delivery_status ?? ""];

  if (wasInvoiceSent(invoice)) {
    return reason ? `ویرایش جدید ارسال نشده: ${reason}` : "ویرایش جدید ارسال نشده";
  }
  if (reason) return `ارسال نشد: ${reason}`;
  return invoice.status === "sent" ? "قابل پرداخت است" : "به تلگرام ارسال نشده";
}

export default function InvoiceStatusChips({ invoice, showDelivery = true }: {
  invoice: StatusFields;
  showDelivery?: boolean;
}) {
  const sent = wasInvoiceSent(invoice);
  const status = invoice.status === "sent" && !sent ? "awaiting_delivery" : invoice.status;
  const isOwed = ["sent", "overdue", "enforced"].includes(invoice.status);
  const note = showDelivery && isOwed ? deliveryNote(invoice) : null;
  const label = status === "awaiting_delivery"
    ? (showDelivery ? INVOICE_LIST_STATUS_FA.awaiting_delivery : "در انتظار پرداخت")
    : INVOICE_STATUS_FA[status] || status;
  return <Stack spacing={0.25} alignItems="flex-start" sx={{ minWidth: 0 }}>
    <Chip size="small" label={label}
      color={status === "paid" ? "success" : status === "enforced" ? "error" :
        status === "overdue" || status === "awaiting_delivery" ? "warning" : "default"} />
    {note && <Typography variant="caption" color="text.secondary">{note}</Typography>}
  </Stack>;
}
