import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, Typography } from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { reversalPreview, unmarkInvoicePaid, type ReversalOption } from "../api/client";
import { fmtToman, PAYMENT_METHOD_FA } from "../format";
import { MONEY_KEYS } from "../queryKeys";
import { errMsg } from "./Toast";

export default function InvoiceReversal({ id, close }: { id: number; close: () => void }) {
  const cache = useQueryClient();
  const preview = useQuery({ queryKey: ["invoice-reversal", id], queryFn: () => reversalPreview(id),
    staleTime: 0, placeholderData: undefined });
  const reverse = useMutation({
    mutationFn: (option: ReversalOption) => unmarkInvoicePaid(id, option),
    onSuccess: () => { MONEY_KEYS.forEach(key => cache.invalidateQueries({ queryKey: [key] })); close(); },
    onError: () => { void preview.refetch(); },
  });
  return <Dialog open onClose={close} fullWidth maxWidth="sm" aria-labelledby="reversal-title">
    <DialogTitle id="reversal-title">بررسی اثر برگشت پرداخت</DialogTitle>
    <DialogContent><Stack spacing={2}>
      {preview.isFetching && <Typography>در حال بررسی تسویه‌ها…</Typography>}
      {preview.isError && <Alert severity="error" action={<Button onClick={() => preview.refetch()}>تلاش مجدد</Button>}>{errMsg(preview.error)}</Alert>}
      {reverse.isError && <Alert severity="error">{errMsg(reverse.error)}</Alert>}
      {preview.data?.length === 0 && <Alert severity="warning">پرداخت تأییدشده‌ای برای این فاکتور پیدا نشد. سابقهٔ مالی را بررسی کنید.</Alert>}
      {preview.data?.map(option => <Stack key={option.payment_id} spacing={0.5}>
        <Typography fontWeight={700}>{PAYMENT_METHOD_FA[option.method]} · پرداخت شمارهٔ {option.payment_id}</Typography>
        {option.effects.map(effect => <Typography key={effect.invoice_id}>
          فاکتور {effect.number} · {effect.period} · {fmtToman(effect.amount_toman)} · {effect.reopens ? "دوباره بدهکار می‌شود" : "وضعیت مالی حفظ می‌شود"}
        </Typography>)}
        <Button color="warning" disabled={reverse.isPending || preview.isFetching || preview.isError}
          onClick={() => reverse.mutate(option)}>تأیید برگشت این پرداخت</Button>
      </Stack>)}
    </Stack></DialogContent>
    <DialogActions><Button onClick={close}>بستن</Button></DialogActions>
  </Dialog>;
}
