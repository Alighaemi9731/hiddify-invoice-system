import { useState } from "react";
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, TextField, Typography } from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { fmtToman, INVOICE_STATUS_FA } from "../format";
import { MONEY_KEYS } from "../queryKeys";
import { DataState } from "./DataState";
import { errMsg } from "./Toast";

type Review = { invoice_id: number; number: string; amount_toman: number; status: string;
  ledger_amount: number | null; ledger_status: string | null; payment_ids: number[];
  receipt_total: number | null; action: "manual_review" | "restore_settlement" | "repair_ledger"; revision: string };

export default function FinancialReview({ close }: { close: () => void }) {
  const [after, setAfter] = useState(0);
  const [decision, setDecision] = useState<Review | null>(null);
  const [reason, setReason] = useState("");
  const cache = useQueryClient();
  const page = useQuery({ queryKey: ["financial-review", after], placeholderData: undefined, staleTime: 0,
    queryFn: () => api.get<{ cases: Review[]; next_after: number | null }>("/api/invoices/financial-review", { params: { after } }).then(r => r.data) });
  const approve = useMutation({ mutationFn: (row: Review) => api.post(`/api/invoices/${row.invoice_id}/financial-review`, { revision: row.revision, reason }),
    onSuccess: () => { setDecision(null); setReason(""); setAfter(0);
      ["financial-review", "financial-history", ...MONEY_KEYS].forEach(key => cache.invalidateQueries({ queryKey: [key] })); },
    onError: () => { setDecision(null); void page.refetch(); },
  });
  return <Dialog open onClose={close} fullWidth maxWidth="sm" aria-labelledby="review-title">
    <DialogTitle id="review-title">بررسی مغایرت سوابق مالی</DialogTitle><DialogContent dividers>
    <DataState isLoading={page.isLoading} isError={page.isError} error={page.error} onRetry={() => page.refetch()}>
      <Stack spacing={2}>
        {approve.isError && <Alert severity="error">{errMsg(approve.error)}</Alert>}
        {page.data?.cases.length === 0 && <Typography>در این بخش مغایرتی پیدا نشد.</Typography>}
        {page.data?.cases.map(row => <Stack key={row.invoice_id} spacing={0.75}>
          <Typography fontWeight={700}>فاکتور {row.number} · {INVOICE_STATUS_FA[row.status]} · {fmtToman(row.amount_toman)}</Typography>
          <Typography>دفتر مالی · {row.ledger_status ? INVOICE_STATUS_FA[row.ledger_status] : "بدون ردیف"} · {row.ledger_amount === null ? "—" : fmtToman(row.ledger_amount)}</Typography>
          <Typography>رسیدهای تأییدشده · {row.payment_ids.join("، ") || "بدون رسید"} {row.receipt_total != null && ` · ${fmtToman(row.receipt_total)}`}</Typography>
          {row.action === "manual_review" ? <Alert severity="warning">برای تعیین مبلغ یا وضعیت صحیح، رسید و سوابق حسابداری را بررسی کنید.</Alert>
          : <Button onClick={() => {setDecision(row); setReason("");}}>{row.action === "restore_settlement" ? "بررسی بازگرداندن فاکتور به پرداخت‌شده" : "بررسی تطبیق دفتر با وضعیت و مبلغ فاکتور"}</Button>}
          {decision?.revision === row.revision && <>
            <TextField label="دلیل اصلاح" value={reason} onChange={e => setReason(e.target.value)} inputProps={{ maxLength: 500 }} />
            <Button disabled={!reason.trim() || approve.isPending} onClick={() => approve.mutate(row)}>تأیید اصلاح همین فاکتور</Button></>}
        </Stack>)}
      </Stack>
    </DataState></DialogContent>
    <DialogActions>{after > 0 && <Button onClick={() => setAfter(0)}>از ابتدا</Button>}
      {page.data?.next_after != null && <Button onClick={() => {setDecision(null); setAfter(page.data!.next_after!);}}>ادامهٔ بررسی</Button>}
      <Button onClick={close}>بستن</Button></DialogActions>
  </Dialog>;
}
