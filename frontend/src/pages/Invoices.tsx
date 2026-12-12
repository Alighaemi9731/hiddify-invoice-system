import { useState, useEffect, useDeferredValue } from "react";
import {
  Autocomplete, Box, Button, Card, Checkbox, Chip, Dialog, DialogActions, DialogContent, DialogTitle,
  FormControlLabel, MenuItem, Select, Stack, Table, TableBody, TableCell, TableHead, TableRow,
  TextField, Typography, Divider, TablePagination, useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import DownloadIcon from "@mui/icons-material/esm/Download";
import SendIcon from "@mui/icons-material/esm/Send";
import PictureAsPdfIcon from "@mui/icons-material/esm/PictureAsPdf";
import CheckCircleIcon from "@mui/icons-material/esm/CheckCircle";
import UndoIcon from "@mui/icons-material/esm/Undo";
import EditIcon from "@mui/icons-material/esm/Edit";
import VisibilityIcon from "@mui/icons-material/esm/Visibility";
import ScheduleIcon from "@mui/icons-material/esm/Schedule";
import AutorenewIcon from "@mui/icons-material/esm/Autorenew";
import RestartAltIcon from "@mui/icons-material/esm/RestartAlt";
import DoDisturbIcon from "@mui/icons-material/esm/DoDisturb";
import ReceiptLongIcon from "@mui/icons-material/esm/ReceiptLong";
import PersonOffIcon from "@mui/icons-material/esm/PersonOff";
import SearchIcon from "@mui/icons-material/esm/Search";
import InputAdornment from "@mui/material/InputAdornment";
import { DataState } from "../components/DataState";
import InvoiceStatusChips, { INVOICE_LIST_STATUS_FA, wasInvoiceSent } from "../components/InvoiceStatusChips";
import InvoiceReversal from "../components/InvoiceReversal";
import SegmentedTabs from "../components/SegmentedTabs";
import TelegramLink, { telegramHref } from "../components/TelegramLink";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api, listInvoicesPaged, generateInvoices, sendInvoice, sendPeriod, markInvoicePaid,
  editInvoice, getInvoice, downloadInvoicePdf, getZeroInvoices, deferInvoice,
  listResellers, bulkDeferInvoices, discardDrafts, recomputeInvoice, revertInvoiceToDraft,
  cancelInvoice,
} from "../api/client";
import type { InvoiceDetail, InvoiceOut } from "../api/financialContracts";
import { useToast } from "../components/Toast";
import { useDialogState } from "../hooks/useDialogState";
import { useXsFullScreen } from "../responsive";
import { useToastMutation } from "../hooks/useToastMutation";
import { SortTh } from "../components/sortable";
import { MONEY_KEYS } from "../queryKeys";
import { currentPeriod } from "../components/StatCard";
import PeriodPicker from "../components/PeriodPicker";
import LiveRate from "../components/LiveRate";
import { fmtDate, fmtToman, fmtGb, fmtNum } from "../format";
import { nestedCardBg } from "../theme";
import RowActionsMenu, { RowActionIcons, RowAction } from "../components/RowActionsMenu";
import { downloadCsvBlob } from "../csv";
import { TableScrollArea, tablePageSx } from "../components/TablePage";
import { NumberField } from "../components/NumberField";

const OWED_STATES = ["sent", "overdue", "enforced"];
const SORT_LABELS = {
  period_label: "دوره", reseller_name: "نماینده", panel_key: "پنل",
  usage_gb: "مصرف", amount_toman: "مبلغ", list_status: "وضعیت",
};

export default function Invoices() {
  const { node, show } = useToast();
  const theme = useTheme();
  const isMobile = useMediaQuery(theme.breakpoints.down("md"));
  const xsFull = useXsFullScreen();
  const [period, setPeriod] = useState(currentPeriod());
  const [status, setStatus] = useState("");
  const [search, setSearch] = useState("");
  const detailDlg = useDialogState<InvoiceDetail>();
  const editDlg = useDialogState<any>();
  const deferDlg = useDialogState<any>();
  const detail = detailDlg.data;
  const editRow = editDlg.data;
  const deferRow = deferDlg.data;
  const [tab, setTab] = useState(0);

  // "One reseller, all periods" mode: pick a reseller from the autocomplete → the list shows
  // EVERY invoice they have across every month (the backend list endpoint takes reseller_id
  // without a period), so you can act on all of them in one place. Null = the normal
  // period-scoped view.
  const [resellerFilter, setResellerFilter] = useState<{ id: number; name: string } | null>(null);
  const inResellerMode = !!resellerFilter;
  const [rInput, setRInput] = useState("");
  const rOptions = useQuery({
    queryKey: ["reseller-search", rInput],
    queryFn: () => listResellers({ q: rInput.trim() || undefined, limit: 30 }),
    enabled: rInput.trim().length >= 1,
  });

  // Server-side pagination (B4): the browser fetches ONE page; sorting, searching (by
  // reseller name or the public 8-digit invoice number — Persian digits normalized
  // server-side), filtering, count and money totals all happen in the database.
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(50);
  const [sortState, setSortState] = useState<{ key: string; dir: "asc" | "desc" }>(
    { key: "period_label", dir: "desc" },
  );
  const { key, dir } = sortState;
  const toggle = (k: string) =>
    setSortState((s) => (s.key === k ? { key: k, dir: s.dir === "asc" ? "desc" : "asc" } : { key: k, dir: "asc" }));
  const dq = useDeferredValue(search);
  const q = dq.trim();
  const listParams = (p: number) => ({
    ...(inResellerMode ? { reseller_id: resellerFilter!.id } : { period }),
    financial_status: status || undefined,
    q: q || undefined,
    sort: key, order: dir, limit: rowsPerPage, offset: p * rowsPerPage,
  });
  const listKey = (p: number) =>
    ["invoices", inResellerMode ? `r${resellerFilter!.id}` : period, status, q, key, dir, rowsPerPage, p];
  const { data: pageData, isLoading, isError, error, refetch } = useQuery({
    queryKey: listKey(page),
    queryFn: ({ signal }) => listInvoicesPaged(listParams(page), signal),
  });
  const data = pageData?.rows ?? [];
  const totalCount = pageData?.total ?? 0;
  const totalAmount = pageData?.totalAmount ?? 0;
  useEffect(() => {
    if (pageData && page > 0) setPage(Math.min(page, Math.max(0, Math.ceil(totalCount / rowsPerPage) - 1)));
  }, [pageData, page, totalCount, rowsPerPage]);
  // Prefetch the adjacent page so «بعدی» renders instantly.
  const qcPrefetch = useQueryClient();
  useEffect(() => {
    if ((page + 1) * rowsPerPage < totalCount)
      qcPrefetch.prefetchQuery({
        queryKey: listKey(page + 1),
        queryFn: ({ signal }) => listInvoicesPaged(listParams(page + 1), signal),
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pageData]);
  const { data: zero = [], isLoading: zeroLoading, error: zeroError, refetch: refetchZero } = useQuery({
    queryKey: ["zero-invoices", period],
    queryFn: () => getZeroInvoices(period),
    enabled: tab === 1 && !inResellerMode,
  });
  // Row selection for bulk actions (extend deadline). Cleared whenever the data context changes
  // so a stale selection from another month/reseller can't leak into a bulk action.
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  useEffect(() => { setPage(0); setSelectedIds(new Set()); }, [period, status, q, tab, key, dir, resellerFilter]);
  const pageIds = data.map((i) => i.id);
  const allPageSelected = pageIds.length > 0 && pageIds.every((id) => selectedIds.has(id));
  const somePageSelected = !allPageSelected && pageIds.some((id) => selectedIds.has(id));
  const toggleId = (id: number) => setSelectedIds((prev) => {
    const n = new Set(prev); n.has(id) ? n.delete(id) : n.add(id); return n;
  });
  const toggleAllPage = () => setSelectedIds((prev) => {
    const n = new Set(prev);
    if (allPageSelected) pageIds.forEach((id) => n.delete(id));
    else pageIds.forEach((id) => n.add(id));
    return n;
  });
  const mut = (fn: any, ok: any) =>
    useToastMutation({ show, mutationFn: fn, success: ok, invalidate: ["invoices", "zero-invoices"] });
  // Money-changing mutations must also refresh Payments/Dashboard/Debts (a mark-paid/unpay
  // here flips state those views show) — the same dependent set Payments.tsx uses.
  const moneyMut = <TVariables = void,>(fn: (vars: TVariables) => Promise<any>, ok: any) =>
    useToastMutation<any, TVariables>({ show, mutationFn: fn, success: ok, invalidate: MONEY_KEYS });

  const gen = mut(
    () => generateInvoices({ period }),
    (r: any) => {
      const parts = [`${r.created} پیش‌نویس جدید`];
      if (r.updated) parts.push(`${r.updated} پیش‌نویس بازمحاسبه‌شده`);
      if (r.skipped_existing) parts.push(`${r.skipped_existing} فاکتور ثبت‌شده بدون تغییر`);
      if (r.reconciled_zero) parts.push(`${r.reconciled_zero} پیش‌نویسِ صفرشده حذف شد`);
      let msg = `${parts.join(" • ")} (${fmtToman(r.total_amount_toman)})`;
      if (r.skipped_panels?.length) {
        msg += ` — ⚠️ برای ${r.skipped_panels.length} پنل به‌دلیل ناموفق‌بودن همگام‌سازی پیش‌نویسی ساخته نشد: ${r.skipped_panels.join("، ")}`;
      }
      return msg;
    },
  );
  const discard = mut(
    () => discardDrafts(period),
    (r: any) => (r.discarded ? `${r.discarded} پیش‌نویس حذف شد` : "پیش‌نویسی برای حذف وجود نداشت"),
  );
  const sendAll = moneyMut(() => sendPeriod(period), (r: any) => {
    if (!r.total) return "فاکتوری در صف ارسال این دوره نیست";
    const parts = [`${fmtNum(r.sent)} ارسال‌شده`];
    if (r.unmatched) parts.push(`${fmtNum(r.unmatched)} بدون اتصال به ربات`);
    if (r.blocked) parts.push(`${fmtNum(r.blocked)} با ربات مسدودشده`);
    if (r.failed) parts.push(`${fmtNum(r.failed)} خطای ارسال`);
    if (r.skipped) parts.push(`${fmtNum(r.skipped)} ردشده`);
    return [parts.join("، "), r.unmatched || r.blocked || r.failed ? "warning" : "success"];
  });
  const deliveryMessage = (r: any): string | [string, "warning"] => {
    if (r.delivery_status === "sent") return "فاکتور ارسال شد";
    if (r.delivery_status === "unmatched") return ["ارسال نشد؛ نماینده هنوز ربات را ثبت نکرده است", "warning"];
    if (r.delivery_status === "blocked") return ["ارسال نشد؛ نماینده ربات را مسدود کرده است", "warning"];
    return ["ارسال ناموفق بود؛ دوباره تلاش کنید", "warning"];
  };
  const sendOne = moneyMut((id: number) => sendInvoice(id), deliveryMessage);
  const pay = moneyMut((id: number) => markInvoicePaid(id), "به‌عنوان پرداخت‌شده ثبت شد");
  const recompute = moneyMut(
    (id: number) => recomputeInvoice(id),
    (r: any) => `بازمحاسبه شد: ${fmtGb(r.usage_gb)} — ${fmtToman(r.amount_toman)}` + (r.synced ? "" : " (همگام‌سازی پنل ناموفق بود؛ از دادهٔ قبلی محاسبه شد)"),
  );
  const [reversalId, setReversalId] = useState<number | null>(null);
  const toDraft = moneyMut((id: number) => revertInvoiceToDraft(id), "به پیش‌نویس بازگردانده شد");
  // Voiding removes debt, so the backend also lifts a suspension the invoice was holding up.
  const cancel = moneyMut((id: number) => cancelInvoice(id), "فاکتور لغو شد");
  // Takes the deadline as an argument so «حذف مهلت» can pass "" directly instead of relying on
  // a setState + setTimeout(0) landing before the mutation reads it (fragile under concurrent
  // React scheduling — the old code could submit the STALE deadline). Money-relevant (a defer
  // pauses dunning), so use the dependent invalidation set.
  // Shared by the single «مهلت پرداخت» row action and the bulk «تمدید مهلت گروهی» — when
  // deferRow.ids is set it's the bulk path (several invoices at once).
  const saveDefer = useToastMutation<any, string>({
    show,
    mutationFn: (until: string) => deferRow?.ids
      ? bulkDeferInvoices({ ids: deferRow.ids, deferred_until: until || null, defer_note: deferRow.defer_note || "" })
      : deferInvoice(deferRow.id, { deferred_until: until || null, defer_note: deferRow.defer_note || "" }),
    success: (d: any, until) => {
      if (deferRow?.ids) {
        const skipped = d?.skipped?.length || 0;
        return `مهلتِ ${fmtNum(d?.done || 0)} فاکتور اعمال شد` +
          (skipped ? ` — ${fmtNum(skipped)} فاکتور رد شد (قابلِ تعیین مهلت نبود)` : "");
      }
      return until ? "مهلت ثبت شد" : "مهلت حذف شد";
    },
    onSuccess: () => { if (deferRow?.ids) setSelectedIds(new Set()); deferDlg.close(); },
    invalidate: MONEY_KEYS,
  });
  const saveEdit = useToastMutation({
    show,
    mutationFn: (resend: boolean) => editInvoice(editRow.id, {
      usage_gb: Number(editRow.usage_gb), price_per_gb: Number(editRow.price_per_gb),
    }).then((r) => (resend ? sendInvoice(editRow.id) : r)),
    success: (result, resend) => {
      if (!resend) return "فاکتور ویرایش شد";
      const outcome = deliveryMessage(result);
      return Array.isArray(outcome) ? ["ویرایش ذخیره شد. " + outcome[0], outcome[1]] : "ویرایش ذخیره و فاکتور ارسال شد";
    },
    onSuccess: () => editDlg.close(),
    invalidate: MONEY_KEYS,
  });

  const exportCsv = useToastMutation({
    show,
    mutationFn: () => api.get<Blob>("/api/invoices/export.csv", { params: listParams(0), responseType: "blob" }),
    onSuccess: r => downloadCsvBlob("invoices.csv", r.data),
    success: "خروجی فاکتورها آماده شد",
  });

  const openDetail = useToastMutation({ show, mutationFn: getInvoice, onSuccess: detailDlg.openWith });
  const downloadPdf = useToastMutation({
    show,
    mutationFn: (i: Pick<InvoiceOut, "id" | "number">) => downloadInvoicePdf(i.id, i.number),
  });

  // The per-row operations as a single RowAction[] — one source of truth rendered as an icon
  // row on desktop (RowActionIcons) and as 1–2 labeled buttons + a ⋮ menu on mobile
  // (RowActionsMenu).
  const actionsFor = (i: InvoiceOut): RowAction[] => {
    const owed = OWED_STATES.includes(i.status);
    const sent = wasInvoiceSent(i);
    const canEdit = i.status === "draft" || owed;
    const acts: RowAction[] = [
      { key: "detail", label: "جزئیات", icon: <VisibilityIcon fontSize="small" />, disabled: openDetail.isPending, onClick: () => openDetail.mutate(i.id), primary: true },
    ];
    if (owed) acts.push({ key: "pay", label: "ثبت پرداخت", color: "success", icon: <CheckCircleIcon fontSize="small" />, disabled: pay.isPending, onClick: () => pay.mutate(i.id), primary: sent });
    if (i.status !== "canceled")
      acts.push({ key: "send", label: sent ? "ارسال مجدد" : "ارسال", color: "primary", icon: <SendIcon fontSize="small" />, disabled: sendOne.isPending, onClick: () => sendOne.mutate(i.id), primary: !sent && canEdit });
    if (canEdit)
      acts.push({ key: "edit", label: "ویرایش", icon: <EditIcon fontSize="small" />, onClick: () => editDlg.openWith({ ...i }) });
    if (i.status !== "paid")
      acts.push({ key: "recompute", label: "بازمحاسبه", tooltip: "بازمحاسبه از روی پنل (همگام‌سازی + به‌روزرسانی اعداد)", icon: <AutorenewIcon fontSize="small" />, disabled: recompute.isPending, onClick: () => confirm("پنل همگام‌سازی و اعداد این فاکتور از روی دادهٔ فعلی پنل به‌روز شود؟") && recompute.mutate(i.id) });
    acts.push({ key: "pdf", label: "دانلود PDF", icon: <PictureAsPdfIcon fontSize="small" />, disabled: downloadPdf.isPending, onClick: () => downloadPdf.mutate(i) });
    if (i.status !== "draft" && i.status !== "paid")
      acts.push({ key: "todraft", label: "بازگردانی به پیش‌نویس", tooltip: "بازگردانی به پیش‌نویس (برای آزمایش/اصلاح؛ از تاریخچهٔ مالی هم حذف می‌شود)", color: "warning", icon: <RestartAltIcon fontSize="small" />, disabled: toDraft.isPending, onClick: () => confirm("این فاکتور به «پیش‌نویس» بازگردانده شود؟ (وضعیت ارسال پاک و از تاریخچهٔ مالی حذف می‌شود)") && toDraft.mutate(i.id) });
    if (i.status === "paid")
      acts.push({ key: "unpay", label: "لغو پرداخت", color: "warning", icon: <UndoIcon fontSize="small" />, onClick: () => setReversalId(i.id) });
    // Void recorded debt and keep its entry in financial history.
    if (owed)
      acts.push({
        key: "cancel", label: "لغو بدهی فاکتور", color: "error", icon: <DoDisturbIcon fontSize="small" />,
        tooltip: "باطل‌کردن فاکتور: دیگر بدهی نیست و قابل پرداخت نیست، ولی در تاریخچهٔ مالی به‌عنوان «لغو» می‌ماند. اگر تنها بدهی این نماینده باشد، مسدودی‌اش هم برداشته می‌شود.",
        disabled: cancel.isPending,
        onClick: () => confirm(`فاکتور دورهٔ ${i.period_label} برای «${i.reseller_name}» لغو شود؟ بدهی آن حذف می‌شود و سابقهٔ فاکتور در تاریخچهٔ مالی می‌ماند.`) && cancel.mutate(i.id),
      });
    if (owed)
      acts.push({ key: "defer", label: i.deferred_until ? `مهلت تا ${i.deferred_until}` : "مهلت پرداخت", color: i.deferred_until ? "info" : undefined, icon: <ScheduleIcon fontSize="small" />, onClick: () => deferDlg.openWith({ id: i.id, deferred_until: i.deferred_until || "", defer_note: i.defer_note || "", name: i.reseller_name }) });
    return acts;
  };
  const showInvoices = inResellerMode || tab === 0;
  const emptyMessage = q || status ? "فاکتوری با این جستجو یا فیلتر پیدا نشد"
    : inResellerMode ? "این نماینده فاکتوری ندارد"
      : "برای این دوره فاکتوری وجود ندارد. برای شروع، پیش‌نویس‌های دوره را بسازید.";

  return (
    <Box sx={tablePageSx}>
      {reversalId !== null && <InvoiceReversal key={reversalId} id={reversalId} close={() => setReversalId(null)} />}
      <Stack direction={{ xs: "column", sm: "row" }} spacing={1} useFlexGap flexWrap="wrap"
        sx={{ mb: 1.5 }} alignItems={{ xs: "stretch", sm: "center" }}>
        {showInvoices && <TextField
          size="small"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="جستجو: نام نماینده یا شماره فاکتور"
          inputProps={{ "aria-label": "جستجوی فاکتور" }}
          sx={{ flex: { sm: "1 1 270px", md: "0 1 280px" }, minWidth: 0 }}
          InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon fontSize="small" /></InputAdornment> }}
        />}
        {!inResellerMode && <PeriodPicker value={period} onChange={setPeriod} />}
        <Autocomplete
          size="small"
          sx={{ flex: { sm: "1 1 230px", md: "0 1 250px" }, minWidth: 0 }}
          options={rOptions.data || []}
          // Search is server-side (with relevance ordering); don't let MUI re-filter the
          // fetched options client-side (it would hide server matches whose label doesn't
          // literally contain the typed text, and fights the async update).
          filterOptions={(x) => x}
          getOptionLabel={(o: any) => o?.name || ""}
          renderOption={(props, o: any) => (
            <li {...props} key={o.id}>{o.name}{o.panel_key ? ` — ${o.panel_key}` : ""}</li>
          )}
          isOptionEqualToValue={(o: any, v: any) => o.id === v.id}
          value={resellerFilter as any}
          onChange={(_, v: any) => setResellerFilter(v ? { id: v.id, name: v.name } : null)}
          onInputChange={(_, v) => setRInput(v)}
          loading={rOptions.isFetching}
          noOptionsText={rInput.trim() ? "نماینده‌ای یافت نشد" : "نام نماینده را وارد کنید"}
          renderInput={(params) => (
            <TextField {...params} inputProps={{ ...params.inputProps, "aria-label": "فاکتورهای یک نماینده در همهٔ ماه‌ها" }}
              placeholder="فاکتورهای یک نماینده (همهٔ ماه‌ها)" />
          )}
        />
        {showInvoices && <Select
          size="small"
          value={status}
          inputProps={{ "aria-label": "وضعیت فاکتور" }}
          displayEmpty
          onChange={(e) => setStatus(e.target.value)}
          renderValue={(v) => v ? INVOICE_LIST_STATUS_FA[v as keyof typeof INVOICE_LIST_STATUS_FA] : "همهٔ وضعیت‌ها"}
          sx={{ minWidth: 148, "& .MuiSelect-select": { py: "7px !important" } }}
        >
          <MenuItem value="">همهٔ وضعیت‌ها</MenuItem>
          {Object.entries(INVOICE_LIST_STATUS_FA).map(([k, v]) => <MenuItem key={k} value={k}>{v}</MenuItem>)}
        </Select>}
      </Stack>

      <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center" sx={{ mb: 1.5 }}>
        {!inResellerMode && <Stack role="group" aria-label="عملیات دوره" direction="row" spacing={1} useFlexGap
          flexWrap="wrap" sx={{ width: { xs: "100%", sm: "auto" }, "& > button": { flexGrow: { xs: 1, sm: 0 } } }}>
          <Button variant="outlined" onClick={() => {
            if (period >= currentPeriod() && !confirm(
              `دورهٔ ${period} هنوز تمام نشده است. پیش‌نویس‌ها فقط سرویس‌های ثبت‌شده تا امروز را حساب می‌کنند. ادامه می‌دهید؟`
            )) return;
            gen.mutate();
          }} disabled={isError || isLoading || gen.isPending}>ساخت پیش‌نویس‌ها</Button>
          <Button variant="outlined" color="warning" onClick={() => {
            if (confirm(`همهٔ پیش‌نویس‌های دورهٔ ${period} حذف شوند؟`)) discard.mutate();
          }} disabled={isError || isLoading || discard.isPending}>حذف پیش‌نویس‌ها</Button>
          <Button variant="contained" startIcon={<SendIcon />} disabled={isError || isLoading || sendAll.isPending}
            onClick={() => {
              if (confirm(`فاکتورهای آمادهٔ ارسال در دورهٔ ${period} به تلگرام فرستاده شوند؟ مهلت پرداخت پیش‌نویس‌ها با این عملیات شروع می‌شود، حتی اگر پیام نرسد.`))
                sendAll.mutate();
            }}>ارسال فاکتورهای دوره</Button>
        </Stack>}
        <Box sx={{ flexGrow: 1 }} />
        <LiveRate />
      </Stack>

      <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" sx={{ mb: 1.5 }} alignItems="center">
        {inResellerMode ? (
          <Chip
            color="primary"
            sx={{ maxWidth: "100%" }}
            onDelete={() => { setResellerFilter(null); setRInput(""); }}
            label={`همهٔ فاکتورهای «${resellerFilter!.name}» — ${fmtNum(totalCount)} فاکتور`}
          />
        ) : (
          <SegmentedTabs
            value={tab}
            onChange={setTab}
            tabs={[
              { label: "فاکتورها", icon: <ReceiptLongIcon fontSize="small" /> },
              { label: "نمایندگان با فاکتور صفر", icon: <PersonOffIcon fontSize="small" /> },
            ]}
          />
        )}
        {showInvoices && <Button size="small" variant="outlined" startIcon={<DownloadIcon />}
          onClick={() => exportCsv.mutate()} disabled={exportCsv.isPending || totalCount === 0} sx={{ marginInlineStart: { sm: "auto" } }}>
          خروجی همهٔ نتایج
        </Button>}
      </Stack>

      {!showInvoices ? (
        <DataState isLoading={zeroLoading} isError={Boolean(zeroError)} error={zeroError} onRetry={() => refetchZero()}>
        <Card sx={tablePageSx}>
          <Typography variant="body2" color="text.secondary" sx={{ p: 2, pb: 0 }}>
            {fmtNum(zero.length)} نماینده در دورهٔ {period} هیچ فروشی نداشته‌اند.
          </Typography>
          <TableScrollArea label="نمایندگان با فاکتور صفر">
          <Table size="small" stickyHeader className="resp-table">
            <TableHead>
              <TableRow>
                <TableCell>نماینده</TableCell><TableCell>پنل</TableCell>
                <TableCell>زیرمجموعه‌ها</TableCell><TableCell>ربات</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {zero.map((z: any) => (
                <TableRow key={z.reseller_id} hover>
                  <TableCell>{z.reseller_name}</TableCell>
                  <TableCell>{z.panel_key}</TableCell>
                  <TableCell>{fmtNum(z.sub_resellers)}</TableCell>
                  <TableCell>
                    <Stack direction="row" spacing={0.5} alignItems="center">
                      {z.registered ? <Chip size="small" color="success" label="متصل" /> : <Chip size="small" label="—" />}
                      {telegramHref(z.reseller_username, z.reseller_chat_id) && (
                        <TelegramLink username={z.reseller_username} chatId={z.reseller_chat_id} />
                      )}
                    </Stack>
                  </TableCell>
                </TableRow>
              ))}
              {zero.length === 0 && <TableRow><TableCell colSpan={4} align="center" sx={{ py: 4, color: "text.secondary" }}>همهٔ نماینده‌ها در این دوره فروش داشته‌اند</TableCell></TableRow>}
            </TableBody>
          </Table>
          </TableScrollArea>
        </Card>
        </DataState>
      ) : (
      <DataState isLoading={isLoading} isError={isError} error={error} onRetry={() => refetch()}>
      <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center" sx={{ mb: 1 }}>
        <Typography variant="body2" color="text.secondary">
          {fmtNum(totalCount)} فاکتور — مجموع: {fmtToman(totalAmount)}
        </Typography>
        <Box component="details" sx={{ typography: "body2", "& summary": { cursor: "pointer", color: "primary.main" } }}>
          <summary>معنی وضعیت‌ها</summary>
          <Typography variant="body2" color="text.secondary">
            پیش‌نویس هنوز بدهی ایجاد نکرده است. با زدن «ارسال»، مهلت پرداخت شروع می‌شود.
            «در انتظار ارسال» یعنی بدهی ثبت شده و پیام تلگرام هنوز نرسیده است.
            «لغوشده» یعنی بدهی حذف شده و سابقهٔ فاکتور در تاریخچهٔ مالی ثبت است.
          </Typography>
        </Box>
      </Stack>
      {isMobile && pageIds.length > 0 && (
        <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center" sx={{ mb: 0.5 }}>
          <Select size="small" inputProps={{ "aria-label": "مرتب‌سازی فاکتورها" }} value={key}
            renderValue={(value) => `مرتب‌سازی: ${SORT_LABELS[value as keyof typeof SORT_LABELS]}`}
            onChange={(e) => setSortState({ key: e.target.value, dir: e.target.value === "period_label" ? "desc" : "asc" })}
            sx={{ flex: "1 1 175px", minWidth: 0 }}>
            {Object.entries(SORT_LABELS).map(([field, label]) => <MenuItem key={field} value={field}>{label}</MenuItem>)}
          </Select>
          <Button size="small" variant="outlined" onClick={() => toggle(key)} aria-label={`ترتیب ${dir === "asc" ? "صعودی" : "نزولی"}، تغییر ترتیب`}>
            {dir === "asc" ? "صعودی" : "نزولی"}
          </Button>
          <FormControlLabel sx={{ m: 0, width: { xs: "100%", sm: "auto" } }} label="انتخاب همهٔ فاکتورهای صفحه"
            control={<Checkbox size="small" checked={allPageSelected} indeterminate={somePageSelected} onChange={toggleAllPage} />} />
        </Stack>
      )}
      {selectedIds.size > 0 && (
        <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap" alignItems="center" sx={{ mb: 1 }}>
          <Chip color="primary" label={`${fmtNum(selectedIds.size)} فاکتور انتخاب شد`}
            onDelete={() => setSelectedIds(new Set())} />
          <Button size="small" variant="contained" startIcon={<ScheduleIcon fontSize="small" />}
            onClick={() => deferDlg.openWith({ ids: [...selectedIds], deferred_until: "", defer_note: "" })}>
            تمدید مهلت گروهی
          </Button>
        </Stack>
      )}

      <Card sx={tablePageSx}>
        {!isMobile ? (
        <TableScrollArea label="فاکتورها">
        <Table size="small" stickyHeader sx={{ minWidth: 980 }}>
          <TableHead>
            <TableRow>
              <TableCell padding="checkbox">
                <Checkbox size="small" inputProps={{ "aria-label": "انتخاب همهٔ فاکتورهای صفحه" }} checked={allPageSelected}
                  indeterminate={somePageSelected}
                  onChange={toggleAllPage} />
              </TableCell>
              <TableCell>شماره</TableCell>
              <SortTh id="reseller_name" label="نماینده" sortKey={key} dir={dir} onSort={toggle} />
              <TableCell align="center">تلگرام</TableCell>
              <SortTh id="panel_key" label="پنل" sortKey={key} dir={dir} onSort={toggle} />
              {inResellerMode && <SortTh id="period_label" label="دوره" sortKey={key} dir={dir} onSort={toggle} />}
              <SortTh id="usage_gb" label="مصرف" sortKey={key} dir={dir} onSort={toggle} />
              <SortTh id="amount_toman" label="مبلغ (تومان)" sortKey={key} dir={dir} onSort={toggle} />
              <SortTh id="list_status" label="وضعیت" sortKey={key} dir={dir} onSort={toggle} />
              <TableCell align="left">عملیات</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {data.map((i) => (
              <TableRow key={i.id} hover selected={selectedIds.has(i.id)}>
                <TableCell padding="checkbox">
                  <Checkbox size="small" inputProps={{ "aria-label": `انتخاب فاکتور ${i.number}` }} checked={selectedIds.has(i.id)} onChange={() => toggleId(i.id)} />
                </TableCell>
                <TableCell sx={{ fontFamily: "monospace", whiteSpace: "nowrap" }} dir="ltr">{i.number}</TableCell>
                <TableCell>{i.reseller_name}</TableCell>
                <TableCell align="center"><TelegramLink username={i.reseller_username} chatId={i.reseller_chat_id} /></TableCell>
                <TableCell>{i.panel_key}</TableCell>
                {inResellerMode && <TableCell dir="ltr">{i.period_label}</TableCell>}
                <TableCell>{fmtGb(i.usage_gb)}</TableCell>
                <TableCell>{fmtToman(i.amount_toman)}</TableCell>
                <TableCell><InvoiceStatusChips invoice={i} /></TableCell>
                <TableCell align="left" sx={{ whiteSpace: "nowrap" }}><RowActionIcons actions={actionsFor(i)} /></TableCell>
              </TableRow>
            ))}
            {data.length === 0 && <TableRow><TableCell colSpan={inResellerMode ? 10 : 9} align="center" sx={{ py: 4, color: "text.secondary" }}>{emptyMessage}</TableCell></TableRow>}
          </TableBody>
        </Table>
        </TableScrollArea>
        ) : (
        // Mobile: the same rows/actions as the table, stacked as cards (resellers pattern).
        <Stack spacing={1.2} sx={{ p: 1.5 }}>
          {data.map((i) => (
            <Box component="article" aria-label={`فاکتور ${i.number}`} key={i.id} sx={{
              p: 1.5, borderRadius: 3, border: "1px solid", borderColor: selectedIds.has(i.id) ? "primary.main" : "divider",
              bgcolor: nestedCardBg,
            }}>
              <Stack direction="row" alignItems="flex-start" justifyContent="space-between" spacing={0.75} useFlexGap>
                <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
                  <Typography variant="body2" sx={{ fontWeight: 750 }}>{i.reseller_name}</Typography>
                  <Typography variant="caption" color="text.secondary" dir="ltr" sx={{ fontFamily: "monospace" }}>
                    {i.number}
                  </Typography>
                </Box>
                <Checkbox size="small" inputProps={{ "aria-label": `انتخاب فاکتور ${i.number}` }} checked={selectedIds.has(i.id)} onChange={() => toggleId(i.id)} />
              </Stack>
              <InvoiceStatusChips invoice={i} />
              <Stack direction="row" spacing={0.8} flexWrap="wrap" useFlexGap alignItems="center" sx={{ mt: 1 }}>
                <Chip size="small" variant="outlined" label={i.panel_key} />
                <Chip size="small" variant="outlined" label={`دورهٔ ${i.period_label}`} />
                <TelegramLink username={i.reseller_username} chatId={i.reseller_chat_id} />
              </Stack>
              <Box sx={{ mt: 1.2, display: "grid", gridTemplateColumns: "repeat(2, minmax(0, 1fr))", gap: 1, overflowWrap: "anywhere" }}>
                <Box>
                  <Typography variant="caption" color="text.secondary">مصرف</Typography>
                  <Typography variant="body2" sx={{ fontWeight: 700 }}>{fmtGb(i.usage_gb)}</Typography>
                </Box>
                <Box>
                  <Typography variant="caption" color="text.secondary">مبلغ</Typography>
                  <Typography variant="body2" sx={{ fontWeight: 700 }}>{fmtToman(i.amount_toman)}</Typography>
                </Box>
              </Box>
              <Box sx={{ mt: 1.2, pt: 1, borderTop: 1, borderColor: "divider" }}>
                <RowActionsMenu actions={actionsFor(i)} moreLabel="بیشتر" />
              </Box>
            </Box>
          ))}
          {data.length === 0 && (
            <Typography align="center" color="text.secondary" variant="body2" sx={{ py: 5 }}>
              {emptyMessage}
            </Typography>
          )}
        </Stack>
        )}
        {totalCount > 25 && page * rowsPerPage < totalCount && (
          <TablePagination
            component="div" count={totalCount} page={page}
            onPageChange={(_, p) => setPage(p)}
            rowsPerPage={rowsPerPage} rowsPerPageOptions={[25, 50, 100]}
            onRowsPerPageChange={(e) => { setRowsPerPage(parseInt(e.target.value, 10)); setPage(0); }}
            labelRowsPerPage="تعداد در صفحه:"
            labelDisplayedRows={({ from, to, count }) => `${from}–${to} از ${count}`}
          />
        )}
      </Card>
      </DataState>
      )}

      {/* Edit dialog */}
      <Dialog open={editDlg.open} onClose={editDlg.close} fullWidth maxWidth="xs" fullScreen={xsFull}>
        {editRow && (<>
          <DialogTitle>ویرایش فاکتور — {editRow.reseller_name}</DialogTitle>
          <DialogContent>
            <Stack spacing={2} sx={{ mt: 1 }}>
              <NumberField label="مصرف (گیگابایت)" allowDecimal value={String(editRow.usage_gb ?? "")}
                onChange={(value) => editDlg.setData({ ...editRow, usage_gb: value })} />
              <NumberField label="قیمت هر گیگابایت (تومان)" value={String(editRow.price_per_gb ?? "")}
                onChange={(value) => editDlg.setData({ ...editRow, price_per_gb: value })} />
              <Typography variant="body2" color="text.secondary">
                مبلغ جدید: {fmtToman(Number(editRow.usage_gb || 0) * Number(editRow.price_per_gb || 0))}
              </Typography>
            </Stack>
          </DialogContent>
          <DialogActions sx={{ flexWrap: "wrap" }}>
            <Button onClick={editDlg.close}>انصراف</Button>
            <Button onClick={() => saveEdit.mutate(false)} disabled={saveEdit.isPending}>ذخیره</Button>
            <Button variant="contained" onClick={() => saveEdit.mutate(true)} disabled={saveEdit.isPending}>
              {wasInvoiceSent(editRow) ? "ذخیره و ارسال مجدد" : "ذخیره و ارسال"}
            </Button>
          </DialogActions>
        </>)}
      </Dialog>

      {/* Defer dialog */}
      <Dialog open={deferDlg.open} onClose={deferDlg.close} fullWidth maxWidth="xs" fullScreen={xsFull}>
        {deferRow && (<>
          <DialogTitle>
            {deferRow.ids ? `تمدید مهلت گروهی — ${fmtNum(deferRow.ids.length)} فاکتور` : `مهلت پرداخت — ${deferRow.name}`}
          </DialogTitle>
          <DialogContent>
            <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
              {deferRow.ids
                ? "مهلت کامل پرداختِ فاکتورهای انتخاب‌شده از تاریخ انتخاب‌شده دوباره شروع می‌شود. فقط فاکتورهای دارای بدهی قابل تمدید هستند."
                : "مهلت کامل پرداخت از تاریخ انتخاب‌شده دوباره شروع می‌شود. فاکتورهای دیگر و دادهٔ پنل تغییری نمی‌کنند."}
            </Typography>
            <Stack spacing={2} sx={{ mt: 1 }}>
              <TextField type="date" label="شروع مهلت جدید" InputLabelProps={{ shrink: true }}
                value={deferRow.deferred_until || ""} onChange={(e) => deferDlg.setData({ ...deferRow, deferred_until: e.target.value })} />
              <TextField label="یادداشت (اختیاری)" value={deferRow.defer_note || ""}
                onChange={(e) => deferDlg.setData({ ...deferRow, defer_note: e.target.value })} />
            </Stack>
          </DialogContent>
          <DialogActions sx={{ flexWrap: "wrap" }}>
            <Button color="error" disabled={saveDefer.isPending} onClick={() => saveDefer.mutate("")}>حذف مهلت</Button>
            <Button onClick={deferDlg.close}>انصراف</Button>
            <Button variant="contained" onClick={() => saveDefer.mutate(deferRow.deferred_until)} disabled={saveDefer.isPending || !deferRow.deferred_until}>ثبت مهلت</Button>
          </DialogActions>
        </>)}
      </Dialog>

      {/* Detail dialog */}
      <Dialog open={detailDlg.open} onClose={detailDlg.close} fullWidth maxWidth="md" fullScreen={xsFull}>
        {detail && (<>
          <DialogTitle>فاکتور #{detail.number} — {detail.reseller_name} — دورهٔ {detail.period_label}</DialogTitle>
          <DialogContent sx={{ display: "flex", flexDirection: "column" }}>
            <Stack spacing={0.75} sx={{ mb: 1.5, flexShrink: 0 }}>
              <InvoiceStatusChips invoice={detail} />
              {detail.last_delivered_at && <Typography variant="body2">آخرین ارسال موفق: {fmtDate(detail.last_delivered_at)}</Typography>}
              {OWED_STATES.includes(detail.status) && detail.due_on && <Typography variant="body2">سررسید: {fmtDate(detail.due_on)}</Typography>}
              {detail.registration_blocked && OWED_STATES.includes(detail.status) && detail.display_status === "registration_blocked" && (
                <Typography variant="body2" color="text.secondary">دسترسی نماینده به‌دلیل تکمیل‌نشدن ثبت‌نام ربات محدود شده است.</Typography>
              )}
            </Stack>
            <Stack direction="row" spacing={1.5} useFlexGap sx={{ mb: 2, flexWrap: "wrap", flexShrink: 0 }}>
              <Typography variant="body2">مصرف کل: <b>{fmtGb(detail.usage_gb)}</b></Typography>
              <Typography variant="body2">قیمت هر گیگابایت: <b>{fmtNum(detail.price_per_gb)}</b></Typography>
              <Typography variant="body2">مبلغ: <b>{fmtToman(detail.amount_toman)}</b></Typography>
            </Stack>
            {detail.floor_applied && (
              <Chip size="small" color="warning" sx={{ mb: 2 }}
                label={`حداقل فروش اعمال شد (مبلغ واقعی مصرف: ${fmtToman(detail.base_amount_toman)})`} />
            )}
            <Divider sx={{ mb: 1 }} />
            <Typography variant="subtitle2" sx={{ mb: 1 }}>{fmtNum(detail.lines?.length)} سرویس</Typography>
            {/* Fill the remaining space on a full-screen mobile dialog (so the list runs to the
                bottom instead of a short 360px box with empty space below); cap it on desktop. */}
            <Box sx={{ overflow: "auto", flex: { xs: 1, sm: "unset" }, minHeight: 0, maxHeight: { xs: "none", sm: 360 } }}>
              <Table size="small" stickyHeader className="resp-table">
                <TableHead><TableRow><TableCell>نام</TableCell><TableCell>تاریخ ساخت</TableCell><TableCell>حجم</TableCell></TableRow></TableHead>
                <TableBody>
                  {detail.lines?.map((l: any, idx: number) => (
                    <TableRow key={idx}><TableCell>{l.name}</TableCell><TableCell dir="ltr">{l.start_date}</TableCell><TableCell>{fmtGb(l.usage_gb)}</TableCell></TableRow>
                  ))}
                </TableBody>
              </Table>
            </Box>
          </DialogContent>
          <DialogActions>
            <Button disabled={downloadPdf.isPending} onClick={() => downloadPdf.mutate(detail)} startIcon={<PictureAsPdfIcon />}>دانلود PDF</Button>
            <Button onClick={detailDlg.close}>بستن</Button>
          </DialogActions>
        </>)}
      </Dialog>
      {node}
    </Box>
  );
}
