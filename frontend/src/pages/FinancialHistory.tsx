import { useEffect, useState } from "react";
import {
  Box, Button, Card, Chip, InputAdornment, MenuItem, Select, Stack, Table, TableBody, TableCell,
  TableHead, TableRow, TextField, Typography,
} from "@mui/material";
import DownloadIcon from "@mui/icons-material/esm/Download";
import SearchIcon from "@mui/icons-material/esm/Search";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, getFinancialHistoryPaged } from "../api/client";
import { downloadCsv, downloadCsvBlob } from "../csv";
import { useToast, errMsg } from "../components/Toast";
import FinancialReview from "../components/FinancialReview";
import PeriodPicker from "../components/PeriodPicker";
import { DataState } from "../components/DataState";
import { TablePager } from "../components/TablePager";
import { fmtToman, fmtGb, fmtNum, fmtDate, INVOICE_STATUS_FA } from "../format";
import { TableScrollArea, tablePageSx } from "../components/TablePage";

const STATUS_COLOR: any = {
  draft: "default", sent: "info", paid: "success", overdue: "warning",
  enforced: "error", canceled: "default",
};

export default function FinancialHistory() {
  const [reviewOpen, setReviewOpen] = useState(false);
  const [period, setPeriod] = useState("");   // empty = all months
  const [q, setQ] = useState("");
  const [status, setStatus] = useState("");
  const [page, setPage] = useState(0);
  const [rpp, setRpp] = useState(50);
  useEffect(() => setPage(0), [period, q, status]);

  // Server-side pagination (B4): the ledger grows forever by design, so the browser
  // must never download it whole — one page per request; count and money sums come
  // from response headers computed over the FULL filtered set.
  const { data: pageData, isLoading, isError, refetch } = useQuery({
    queryKey: ["financial-history", period, q, status, rpp, page],
    queryFn: ({ signal }) => getFinancialHistoryPaged({
      period: period || undefined, q: q || undefined, status: status || undefined,
      limit: rpp, offset: page * rpp,
    }, signal),
  });
  const data = pageData?.rows ?? [];
  const totalCount = pageData?.total ?? 0;
  const paged = data;

  const total = pageData?.totalAmount ?? 0;
  const paid = pageData?.paidAmount ?? 0;

  const { node, show } = useToast();
  const exportAll = useMutation({
    mutationFn: () => api.get<Blob>("/api/reports/financial-history/export.csv", {
      params: { period: period || undefined, status: status || undefined, q: q.trim() || undefined },
      responseType: "blob",
    }),
    onSuccess: response => downloadCsvBlob("financial-history.csv", response.data),
    onError: error => show(errMsg(error), "error"),
  });

  const exportCsv = () => downloadCsv(
    "financial-history.csv",
    ["پنل", "نماینده", "UUID", "دوره", "مصرف (گیگابایت)", "قیمت هر گیگابایت", "مبلغ (تومان)", "وضعیت", "تاریخ پرداخت", "TXID"],
    data.map((r: any) => [
      r.panel_key, r.reseller_name, r.reseller_admin_uuid, r.period_label, r.usage_gb,
      r.price_per_gb, r.amount_toman, r.status, r.paid_at || "", r.txid || "",
    ]),
  );

  return (
    <Box sx={tablePageSx}>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        تاریخچهٔ دائمی مالی: مبلغ و وضعیت پرداختِ فاکتور هر نماینده در هر ماه.
        این سوابق حتی پس از «پاک‌سازی داده‌ها» یا حذف پنل یا نماینده حفظ می‌شوند.
      </Typography>
      {node}
      <Button onClick={() => setReviewOpen(true)}>بررسی سوابق مالی</Button>
      {reviewOpen && <FinancialReview close={() => setReviewOpen(false)} />}
      <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5} useFlexGap flexWrap={{ sm: "wrap" }}
        sx={{ mb: 2 }} alignItems="center">
        <PeriodPicker value={period} onChange={setPeriod} allowEmpty />
        <TextField size="small" value={q} placeholder="جستجوی نماینده…" onChange={(e) => setQ(e.target.value)}
          InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon fontSize="small" /></InputAdornment> }} />
        <Select
          size="small"
          value={status}
          displayEmpty
          onChange={(e) => setStatus(e.target.value)}
          renderValue={(v) => v ? INVOICE_STATUS_FA[v] : "همهٔ وضعیت‌ها"}
          sx={{ minWidth: 148, "& .MuiSelect-select": { py: "7px !important" } }}
        >
          <MenuItem value="">همهٔ وضعیت‌ها</MenuItem>
          {Object.entries(INVOICE_STATUS_FA).map(([k, v]) => <MenuItem key={k} value={k}>{v}</MenuItem>)}
        </Select>
        <Box sx={{ flexGrow: 1 }} />
        <Typography variant="body2" color="text.secondary">
          {fmtNum(data.length)} سطر — جمع {fmtToman(total)} — پرداخت‌شده {fmtToman(paid)}
        </Typography>
        <Button size="small" variant="outlined" onClick={() => exportAll.mutate()} disabled={exportAll.isPending || totalCount === 0}>خروجی همهٔ نتایج</Button>
        <Button size="small" variant="outlined" startIcon={<DownloadIcon />} onClick={exportCsv}
          disabled={data.length === 0}>CSV</Button>
      </Stack>
      <DataState isLoading={isLoading} isError={isError} onRetry={refetch}>
      <Card sx={tablePageSx}>
        <TableScrollArea label="تاریخچهٔ مالی">
          <Table size="small" stickyHeader className="resp-table" sx={{ minWidth: { sm: 720 } }}>
            <TableHead>
              <TableRow>
                <TableCell>پنل</TableCell>
                <TableCell>نماینده</TableCell>
                <TableCell>دوره</TableCell>
                <TableCell>مصرف</TableCell>
                <TableCell>مبلغ (تومان)</TableCell>
                <TableCell>وضعیت</TableCell>
                <TableCell>تاریخ پرداخت</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {paged.map((r: any) => (
                <TableRow key={r.id} hover>
                  <TableCell>{r.panel_key}</TableCell>
                  <TableCell>{r.reseller_name}</TableCell>
                  <TableCell dir="ltr">{r.period_label}</TableCell>
                  <TableCell>{fmtGb(r.usage_gb)}</TableCell>
                  <TableCell>{fmtToman(r.amount_toman)}</TableCell>
                  <TableCell>
                    <Chip size="small" color={STATUS_COLOR[r.status] || "default"}
                      label={INVOICE_STATUS_FA[r.status] || r.status} />
                  </TableCell>
                  <TableCell>{r.paid_at ? fmtDate(r.paid_at) : "—"}</TableCell>
                </TableRow>
              ))}
              {data.length === 0 && (
                <TableRow><TableCell colSpan={7} align="center" sx={{ py: 4, color: "text.secondary" }}>
                  هنوز سابقه‌ای ثبت نشده است
                </TableCell></TableRow>
              )}
            </TableBody>
          </Table>
        </TableScrollArea>
        <TablePager count={totalCount} page={page} rpp={rpp} onPage={setPage}
          onRpp={(v) => { setRpp(v); setPage(0); }} />
      </Card>
      </DataState>
    </Box>
  );
}
