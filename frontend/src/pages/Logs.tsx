import { useEffect, useState } from "react";
import {
  Box, Card, Chip, Table, TableBody, TableCell, TableHead, TableRow,
} from "@mui/material";
import ForumIcon from "@mui/icons-material/esm/Forum";
import BlockIcon from "@mui/icons-material/esm/Block";
import { useQuery } from "@tanstack/react-query";
import { getDeliveryLog, getEnforcementActions } from "../api/client";
import { DataState } from "../components/DataState";
import { TablePager } from "../components/TablePager";
import SegmentedTabs from "../components/SegmentedTabs";
import { fmtDate, fmtDateTime, fmtNum } from "../format";
import { TableScrollArea, tablePageSx } from "../components/TablePage";

const DELIV_STATUS: any = { sent: ["ارسال‌شده", "success"], failed: ["ناموفق", "error"], blocked: ["مسدود", "error"], unmatched: ["بدون ربات", "warning"] };
const KIND_FA: any = { invoice: "فاکتور", reminder1: "یادآوری ۱", reminder2: "یادآوری ۲", warning: "اخطار", payment_ack: "تأیید پرداخت", generic: "عمومی" };
const ENF_STATUS: any = {
  dry_run: ["آزمایشی", "info"],
  planned: ["در صف", "default"],
  running: ["در حال اجرا", "info"],
  partial: ["ناتمام", "warning"],
  done: ["انجام‌شده", "success"],
  failed: ["ناموفق", "error"],
  reverted: ["بازگردانده", "warning"],
};
const ACTION_FA: Record<string, string> = {
  disable_users: "مسدودسازی",
  restore: "بازگردانی",
  freeze: "توقف ساخت کاربر",
  delete_admin: "حذف آبشاری",
};
const REASON_FA: Record<string, string> = {
  unknown_limits: "سقف قبلی نیاز به بررسی دارد",
  active_user_limit: "سقف کاربران فعال در پنل کافی نیست",
  password_extension: "افزونهٔ تغییر رمز پنل نیاز به بررسی دارد",
  panel_auth: "پنل درخواست را به دلیل مجوز دسترسی رد کرد",
  operation_incomplete: "عملیات نیاز به بررسی دارد",
};

const ENFORCEMENT_COUNTS = [
  ["users_failed", "کاربر با وضعیت تأییدنشده"],
  ["users_missing", "کاربر غایب یا جابه‌جاشده"],
  ["users_policy_skipped", "کاربر دارای محدودیت مستقل"],
  ["limits_changed", "سقف تأییدشده"],
  ["admins_failed", "سقف تأییدنشده"],
  ["admins_missing", "ادمین غایب در مرحلهٔ سقف"],
  ["limits_unknown", "سقف نامعلوم"],
  ["login_done", "تغییر لینک ورود تأییدشده"],
  ["login_unchanged", "لینک ورود از قبل در وضعیت مورد انتظار"],
  ["login_failed", "لینک ورود تأییدنشده"],
  ["login_missing", "ادمین غایب در مرحلهٔ ورود"],
] as const;

function EnforcementDetails({ progress }: {
  progress?: Record<string, number | string | string[] | null> | null;
}) {
  if (!progress) return null;
  const counts = ENFORCEMENT_COUNTS.flatMap(([key, label]) => {
    const n = progress[key];
    return typeof n === "number" && n > 0 ? [`${fmtNum(n)} ${label}`] : [];
  });
  const reasons = Array.isArray(progress.reason_codes)
    ? progress.reason_codes.map(code => REASON_FA[code]).filter(Boolean)
    : [];
  const retry = progress.retry_not_before;
  return (
    <Box sx={{ mt: 0.5, color: "text.secondary", overflowWrap: "anywhere" }}>
      {counts.map(count => <Box key={count}>{count}</Box>)}
      {reasons.map(reason => <Box key={reason}>{reason}</Box>)}
      {typeof retry === "number" && (
        <Box>تلاش بعدی پس از {fmtDateTime(new Date(retry * 1000).toISOString())}</Box>
      )}
    </Box>
  );
}

export default function Logs() {
  const [tab, setTab] = useState(0);
  const [page, setPage] = useState(0);
  const [rpp, setRpp] = useState(50);
  useEffect(() => setPage(0), [tab]);
  const dq = useQuery({ queryKey: ["delivery-log"], queryFn: () => getDeliveryLog({ limit: 500 }) });
  const aq = useQuery({ queryKey: ["enforcement-actions"], queryFn: getEnforcementActions });
  const deliveries = dq.data ?? [];
  const actions = aq.data ?? [];
  const rows = tab === 0 ? deliveries : actions;
  const paged = rows.slice(page * rpp, page * rpp + rpp);
  const pager = (
    <TablePager count={rows.length} page={page} rpp={rpp} onPage={setPage}
      onRpp={(v) => { setRpp(v); setPage(0); }} />
  );

  return (
    <Box sx={tablePageSx}>
      <Box sx={{ mb: 2 }}>
        <SegmentedTabs
          value={tab}
          onChange={setTab}
          tabs={[
            { label: "گزارش ارسال پیام‌ها", icon: <ForumIcon fontSize="small" /> },
            { label: "گزارش مسدودسازی", icon: <BlockIcon fontSize="small" /> },
          ]}
        />
      </Box>

      {tab === 0 && (
        <DataState isLoading={dq.isLoading} isError={dq.isError} onRetry={dq.refetch}>
        <Card sx={tablePageSx}>
          <TableScrollArea label="گزارش ارسال پیام‌ها">
            <Table size="small" stickyHeader className="resp-table" sx={{ minWidth: { sm: 640 } }}>
              <TableHead><TableRow>
                <TableCell>نماینده</TableCell><TableCell>نوع</TableCell><TableCell>وضعیت</TableCell>
                <TableCell>خطا</TableCell><TableCell>زمان</TableCell>
              </TableRow></TableHead>
              <TableBody>
                {paged.map((d: any) => {
                  const [lbl, color] = DELIV_STATUS[d.status] || [d.status, "default"];
                  return (
                    <TableRow key={d.id} hover>
                      <TableCell>{d.reseller_name || "—"}</TableCell>
                      <TableCell>{KIND_FA[d.kind] || d.kind}</TableCell>
                      <TableCell><Chip size="small" color={color} label={lbl} /></TableCell>
                      <TableCell sx={{ color: "text.secondary", fontSize: 12 }}>
                        <Box sx={{ overflowWrap: "anywhere" }}>{d.error || ""}</Box>
                      </TableCell>
                      <TableCell>{fmtDate(d.created_at)}</TableCell>
                    </TableRow>
                  );
                })}
                {deliveries.length === 0 && <TableRow><TableCell colSpan={5} align="center" sx={{ py: 4, color: "text.secondary" }}>گزارشی ثبت نشده است</TableCell></TableRow>}
              </TableBody>
            </Table>
          </TableScrollArea>
          {pager}
        </Card>
        </DataState>
      )}

      {tab === 1 && (
        <DataState isLoading={aq.isLoading} isError={aq.isError} onRetry={aq.refetch}>
        <Card sx={tablePageSx}>
          <TableScrollArea label="گزارش مسدودسازی">
            <Table size="small" stickyHeader className="resp-table" sx={{ minWidth: { sm: 640 } }}>
              <TableHead><TableRow>
                <TableCell>نماینده</TableCell><TableCell>اقدام</TableCell><TableCell>وضعیت</TableCell>
                <TableCell>تعداد کاربر</TableCell><TableCell>زمان</TableCell>
              </TableRow></TableHead>
              <TableBody>
                {paged.map((a: any) => {
                  const [lbl, color] = ENF_STATUS[a.status] || [a.status, "default"];
                  return (
                    <TableRow key={a.id} hover>
                      <TableCell>{a.reseller_name || "—"}</TableCell>
                      <TableCell>
                        {ACTION_FA[a.action] || a.action}{a.dry_run ? " (آزمایشی)" : ""}
                        <Box sx={{ color: "text.secondary" }}>عملیات {fmtNum(a.id)}</Box>
                      </TableCell>
                      <TableCell sx={{ verticalAlign: "top" }}>
                        <Chip size="small" color={color} label={lbl} />
                        <EnforcementDetails progress={a.progress} />
                      </TableCell>
                      <TableCell>{fmtNum(a.affected_count)}</TableCell>
                      <TableCell>{fmtDate(a.created_at)}</TableCell>
                    </TableRow>
                  );
                })}
                {actions.length === 0 && <TableRow><TableCell colSpan={5} align="center" sx={{ py: 4, color: "text.secondary" }}>گزارشی ثبت نشده است</TableCell></TableRow>}
              </TableBody>
            </Table>
          </TableScrollArea>
          {pager}
        </Card>
        </DataState>
      )}
    </Box>
  );
}
