import { Chip, Stack, Tooltip } from "@mui/material";
import { fmtDate, INVOICE_DELIVERY_FA, INVOICE_STATUS_FA } from "../format";

type Props = { status: string; display_status?: string; financial_status?: string;
  message_delivery?: string; last_delivered_at?: string | null };

export default function InvoiceStatusChips({ invoice }: { invoice: Props }) {
  const financial = invoice.financial_status || invoice.display_status || invoice.status;
  const delivery = invoice.message_delivery;
  const last = invoice.last_delivered_at;
  return <Stack direction="row" spacing={0.5} flexWrap="wrap" useFlexGap>
    <Chip size="small" label={INVOICE_STATUS_FA[financial] || financial}
      color={financial === "paid" ? "success" : financial === "enforced" ? "error" : "default"} />
    {delivery && delivery !== "not_applicable" && <Tooltip title={last ? "آخرین تحویل موفق " + fmtDate(last) : ""}>
      <Chip size="small" variant="outlined" label={INVOICE_DELIVERY_FA[delivery] || delivery} />
    </Tooltip>}
  </Stack>;
}
