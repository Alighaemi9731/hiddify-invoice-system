import type { FinancialRecordOut, InvoiceDetail, InvoiceOut, PaymentOut } from "./financialContracts";
import { capacityRequest } from "./capacityRequest";
import axios from "axios";

import { queryClient } from "./queryClient";

// VITE_API_BASE_URL:
//   • undefined (local dev, var not set)  → talk to the dev backend on :8000
//   • "" (production build arg)            → same-origin (Caddy proxies /api). MUST
//     stay "" — NOT fall back to localhost, or the browser would call the wrong host.
const _envBase = (import.meta as any).env?.VITE_API_BASE_URL;
const baseURL = _envBase === undefined ? "http://localhost:8000" : _envBase;

// 20s default: on an unstable connection a stalled request must fail fast (and show the
// error/retry UI) instead of pinning a spinner for minutes. Genuinely long operations
// (backup, restore, invoice generation/sending, panel test) override per call below.
export const api = axios.create({ baseURL, timeout: 20000 });
const LONG_OP_MS = 300000; // 5 min ceiling for owner-triggered heavy operations

const TOKEN_KEY = "invoice_token";

export const getToken = () => localStorage.getItem(TOKEN_KEY);
export const setToken = (t: string | null) => {
  if (t) localStorage.setItem(TOKEN_KEY, t);
  else localStorage.removeItem(TOKEN_KEY);
};

api.interceptors.request.use((config) => {
  const t = getToken();
  if (t) config.headers.Authorization = `Bearer ${t}`;
  return config;
});

api.interceptors.response.use(
  (r) => r,
  (err) => {
    if (err?.response?.status === 401 && getToken() && err.config?.headers?.Authorization === `Bearer ${getToken()}`) {
      setToken(null);
      // Drop the whole react-query cache: after a re-login the app must refetch, not
      // serve pre-logout invoice/payment data (possibly another era of the account).
      queryClient.clear();
      if (!location.pathname.startsWith("/login")) location.href = "/login";
    }
    return Promise.reject(err);
  }
);

// Fetch the PDF WITH the auth header (a plain link would 401), then open it.
export async function openInvoicePdf(invoiceId: number) {
  const res = await api.get(`/api/invoices/${invoiceId}/pdf`, { responseType: "blob", timeout: 60000 });
  const url = URL.createObjectURL(res.data as Blob);
  window.open(url, "_blank");
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

// ---- meta ----
export const getInfo = () =>
  api.get("/api/info").then((r) => r.data as { name: string; version: string; env: string });

// ---- setup (first-run wizard) ----
export const getSetupStatus = () =>
  api.get("/api/setup/status").then((r) => r.data as { setup_done: boolean; domain: string; https_enabled: boolean; token_required?: boolean });
export const doSetup = (body: { username: string; password: string; token?: string; domain?: string; acme_email?: string }) =>
  api.post("/api/setup", body).then((r) => r.data);
export const prepareSetupDomain = (body: { domain: string; token: string; acme_email?: string }) =>
  api.post("/api/setup/domain", body, { timeout: 60000 }).then((r) => r.data);

// ---- auth ----
export const getCaptcha = () =>
  api.get("/api/auth/captcha").then((r) => r.data as { captcha_id: string; image: string });

export async function login(payload: {
  username: string; password: string; captcha_id: string; captcha_answer: string; totp_code?: string;
}) {
  const { data } = await api.post("/api/auth/login", payload);
  return data as { access_token: string };
}
export const getMe = () => api.get("/api/auth/me").then((r) => r.data);

// ---- Passkey (WebAuthn / Face ID) ----
export const passkeyRegisterBegin = () =>
  api.post("/api/auth/passkey/register/begin").then((r) => r.data as { handle: string; options: any });
export const passkeyRegisterComplete = (body: { handle: string; credential: any; name?: string }) =>
  api.post("/api/auth/passkey/register/complete", body).then((r) => r.data);
export const passkeyLoginBegin = () =>
  api.post("/api/auth/passkey/login/begin").then((r) => r.data as { handle: string; options: any });
export const passkeyLoginComplete = (body: { handle: string; credential: any }) =>
  api.post("/api/auth/passkey/login/complete", body).then((r) => r.data as { access_token: string });
export const passkeyList = () =>
  api.get("/api/auth/passkey/list").then((r) => r.data as { id: number; name: string; created_at: string }[]);
export const passkeyDelete = (id: number) =>
  api.delete(`/api/auth/passkey/${id}`).then((r) => r.data);

// ---- 2FA ----
export const totpSetup = () => api.post("/api/auth/2fa/setup").then((r) => r.data);
export const totpEnable = (code: string) => api.post("/api/auth/2fa/enable", { code }).then((r) => r.data);
export const totpDisable = (current_password: string) =>
  api.post("/api/auth/2fa/disable", { current_password }).then((r) => r.data);

// ---- panels ----
export const listPanels = () => api.get("/api/panels").then((r) => r.data);
export const createPanel = (b: any) => api.post("/api/panels", b).then((r) => r.data);
export const updatePanel = (id: number, b: any) => api.patch(`/api/panels/${id}`, b).then((r) => r.data);
// `force` is required when the delete would remove real (non-draft) invoices, or a payment that
// also settles another reseller's invoice; the API answers 409 with the blast radius first, and
// the caller re-asks before retrying with force. A drafts-only or empty panel deletes directly.
export const deletePanel = (id: number, force = false) =>
  api.delete(`/api/panels/${id}`, { params: force ? { force: true } : {} });
export const syncPanel = (id: number) => api.post(`/api/panels/${id}/sync`).then((r) => r.data);
export const syncAllPanels = () => api.post("/api/panels/sync-all").then((r) => r.data);
export const testPanel = (id: number) =>
  api.post(`/api/panels/${id}/test`, null, { timeout: 120000 }).then((r) => r.data);

// ── User recovery (restore users a panel backup-rollback removed) ─────────────
export interface RecoveryUser {
  panel_id: number;
  user_uuid: string;
  name: string;
  added_by_uuid: string | null;
  admin_name: string | null;
  has_admin: boolean;
  gb: number;
  days: number;
  start_date: string | null;
  current_usage_gb: number;
  enable: boolean;
  last_seen_at: string | null;
  created_at: string | null;
}
export interface RecoveryCluster {
  key: string;
  last_seen_at: string;
  count: number;
  drop_size: number;
  had_failure: boolean;
  users: RecoveryUser[];
}
export interface RecoveryPanel {
  panel_id: number;
  panel_key: string;
  panel_last_synced_at: string | null;
  total_lost: number;
  clusters: RecoveryCluster[];
}
export interface RecoveryResult {
  created: any[];
  skipped: any[];
  errors: any[];
  counts: { created: number; skipped: number; errors: number };
}
export const recoveryCandidates = (panelIds: number[], lookbackDays = 7) =>
  api
    .get("/api/recovery/candidates", {
      params: { panel_ids: panelIds.join(","), lookback_days: lookbackDays },
      timeout: 120000,
    })
    .then((r) => r.data as RecoveryPanel[]);
export const recoveryRestore = (
  users: { panel_id: number; user_uuid: string }[],
  dryRun = false,
) =>
  api
    .post("/api/recovery/restore", { users, dry_run: dryRun }, { timeout: LONG_OP_MS })
    .then((r) => r.data as RecoveryResult);

// ---- resellers ----
export interface ResellerRow {
  id: number;
  panel_id: number;
  panel_key: string;
  admin_uuid: string;
  name: string;
  parent_admin_uuid: string | null;
  mode: string;
  is_owner: boolean;
  comment: string | null;
  exclude_from_billing: boolean;
  price_per_gb: number | null;
  effective_price_per_gb: number;
  min_sale_toman: number | null;
  bot_chat_id: number | null;
  username: string | null;
  panel_telegram_id: number | null;
  link_tag: string | null;
  registered: boolean;
  enforcement_state: string;
  registration_deadline_at?: string | null;
  registration_blocked?: boolean;
  restriction_reason?: string | null;
  panel_max_users: number | null;
  panel_max_active_users: number | null;
  can_add_admin: boolean;
  storefront_enabled: boolean;
  storefront_monthly_fee_toman: number | null;
  users_count: number;
  active_users_count: number;
  capacity_pct: number;
  last_seen_at: string | null;
}

export interface ResellerTreeRow extends ResellerRow {
  children: ResellerTreeRow[];
  descendant_count: number;
  cycle_detected: boolean;
}

export const listResellers = (params: any = {}) =>
  api.get("/api/resellers", { params }).then((r) => r.data as ResellerRow[]);
export const getResellerTree = (params: any = {}) =>
  api.get("/api/resellers/tree", { params }).then((r) => r.data as ResellerTreeRow[]);

export interface AbsentReseller {
  id: number;
  panel_id: number;
  panel_key: string;
  admin_uuid: string;
  name: string;
  last_seen_at: string | null;
  users_count: number;
  sub_resellers: number;
  has_nondraft_invoices: boolean;
  has_payments: boolean;
}
export const listAbsentResellers = (params: { panel_id?: number } = {}) =>
  api.get("/api/resellers/absent", { params }).then((r) => r.data as AbsentReseller[]);
export const deleteAbsentReseller = (id: number, force = false) =>
  api
    .delete(`/api/resellers/${id}/absent`, { params: force ? { force: true } : {} })
    .then((r) => r.data);
export const updateReseller = (id: number, b: any) =>
  api.patch(`/api/resellers/${id}`, b).then((r) => r.data);
export const enforceReseller = (id: number, dry_run?: boolean) =>
  api.post(`/api/resellers/${id}/enforce`, null, { params: { dry_run } }).then((r) => r.data);
export const restoreReseller = (id: number) =>
  api.post(`/api/resellers/${id}/restore`).then((r) => r.data);
export const bumpResellerLimits = (id: number, amount: number) =>
  capacityRequest("owner", id, amount, key =>
    api.post(`/api/resellers/${id}/bump-limits`, { amount }, { headers: { "Idempotency-Key": key } }).then(r => r.data));
export const setResellerCanAddAdmin = (id: number, enabled: boolean) =>
  api.post(`/api/resellers/${id}/can-add-admin`, { enabled }).then((r) => r.data);
export const unbindResellerTelegram = (id: number) =>
  api.post(`/api/resellers/${id}/unbind-telegram`).then((r) => r.data);

// ---- tools (rare/special owner operations) ----
export interface ToolsEndUser {
  id: number;
  panel_id: number;
  panel_key: string;
  user_uuid: string;
  name: string;
  added_by_uuid: string | null;
  reseller_name: string;
  usage_limit_gb: number;
  current_usage_gb: number;
  start_date: string | null;
  enable: boolean;
  present_on_panel: boolean;
}
export const searchEndUsers = (q: string) =>
  api.get("/api/tools/end-users", { params: { q } }).then((r) => r.data as ToolsEndUser[]);
export const removeEndUser = (id: number) =>
  api.post(`/api/tools/end-users/${id}/remove`).then((r) => r.data);

export interface AdminDeleteScope {
  reseller_id: number;
  name: string;
  admin_uuid: string;
  panel_key: string;
  is_owner: boolean;
  sub_reseller_count: number;
  user_count: number;
}
export const previewAdminDelete = (id: number) =>
  api.get(`/api/tools/admin/${id}/delete-preview`).then((r) => r.data as AdminDeleteScope);
export const deleteAdminCascade = (id: number) =>
  api.post(`/api/tools/admin/${id}/delete`).then((r) => r.data as AdminDeleteScope & { queued: boolean; action_id: number });

// ---- invoices ----
export type InvoiceListItem = InvoiceOut;

export const listInvoices = (params: any = {}) =>
  api.get<InvoiceListItem[]>("/api/invoices", { params }).then((r) => r.data);
export const getInvoice = (id: number) => api.get<InvoiceDetail>(`/api/invoices/${id}`).then((r) => r.data);
export const generateInvoices = (b: any) =>
  api.post("/api/invoices/generate", b, { timeout: LONG_OP_MS }).then((r) => r.data);
export const discardDrafts = (period?: string) =>
  api.post("/api/invoices/discard-drafts", null, { params: { period } }).then((r) => r.data);
export const issueInvoice = (id: number) =>
  api.post(`/api/invoices/${id}/issue`).then((r) => r.data);
export const issuePeriod = (period: string) =>
  api.post("/api/invoices/issue-period", null, { params: { period }, timeout: LONG_OP_MS }).then((r) => r.data);
export const invoiceRecoveryReport = () =>
  api.get("/api/invoices/recovery-report").then((r) => r.data);
export const sendInvoice = (id: number) =>
  api.post(`/api/invoices/${id}/send`, null, { timeout: 60000 }).then((r) => r.data);
export const sendPeriod = (period: string) =>
  api.post("/api/invoices/send-period", null, { params: { period }, timeout: LONG_OP_MS }).then((r) => r.data);
export const markInvoicePaid = (id: number) => api.post(`/api/invoices/${id}/mark-paid`).then((r) => r.data);
export interface ReversalOption {
  payment_id: number; method: string; revision: string;
  effects: { invoice_id: number; number: string; period: string; amount_toman: number; reopens: boolean }[];
}
export const reversalPreview = (id: number) =>
  api.get<ReversalOption[]>(`/api/invoices/${id}/unmark-preview`).then(r => r.data);
export const unmarkInvoicePaid = (id: number, decision?: ReversalOption) =>
  api.post(`/api/invoices/${id}/unmark-paid`, decision && {
    payment_id: decision.payment_id, revision: decision.revision,
  }).then(r => r.data);
export const editInvoice = (id: number, body: any) => api.patch(`/api/invoices/${id}`, body).then((r) => r.data);
export const recomputeInvoice = (id: number) =>
  api.post(`/api/invoices/${id}/recompute`, null, { timeout: 120000 }).then((r) => r.data);
export const revertInvoiceToDraft = (id: number) => api.post(`/api/invoices/${id}/revert-to-draft`).then((r) => r.data);
export const cancelInvoice = (id: number) => api.post(`/api/invoices/${id}/cancel`).then((r) => r.data);
export const deferInvoice = (id: number, body: { deferred_until: string | null; defer_note?: string }) =>
  api.post(`/api/invoices/${id}/defer`, body).then((r) => r.data);
export const bulkDeferInvoices = (body: { ids: number[]; deferred_until: string | null; defer_note?: string }) =>
  api.post(`/api/invoices/bulk-defer`, body).then((r) => r.data as { done: number; skipped: { id: number; reason: string }[] });

// ---- server-side pagination (Wave 3 / B4) ----
// List endpoints return one page + the FULL filtered count in the X-Total-Count header.
export interface Paged<T> { rows: T[]; total: number; totalAmount?: number; paidAmount?: number }
async function pagedGet<T>(url: string, params: any, signal?: AbortSignal): Promise<Paged<T>> {
  const r = await api.get(url, { params, signal });
  const rows = r.data as T[];
  const t = parseInt(String((r.headers as any)?.["x-total-count"] ?? ""), 10);
  const a = parseInt(String((r.headers as any)?.["x-total-amount-toman"] ?? ""), 10);
  const pd = parseInt(String((r.headers as any)?.["x-paid-amount-toman"] ?? ""), 10);
  return { rows, total: Number.isFinite(t) ? t : rows.length,
           totalAmount: Number.isFinite(a) ? a : undefined,
           paidAmount: Number.isFinite(pd) ? pd : undefined };
}
export const listInvoicesPaged = (params: any = {}, signal?: AbortSignal) =>
  pagedGet<InvoiceListItem>("/api/invoices", params, signal);
export const listPaymentsPaged = (params: any = {}, signal?: AbortSignal) =>
  pagedGet<PaymentOut>("/api/payments", params, signal);
export const getFinancialHistoryPaged = (params: any = {}, signal?: AbortSignal) =>
  pagedGet<FinancialRecordOut>("/api/reports/financial-history", params, signal);

// ---- payments ----
export const listPayments = (params: any = {}) =>
  api.get("/api/payments", { params }).then((r) => r.data);
export const confirmPayment = (id: number, reviewedTotal?: number) =>
  api.post(`/api/payments/${id}/confirm`, null, { params: { reviewed_total: reviewedTotal } }).then((r) => r.data);
export const rejectPayment = (id: number) => api.post(`/api/payments/${id}/reject`).then((r) => r.data);
export const deletePayment = (id: number) => api.delete(`/api/payments/${id}`).then((r) => r.data);
// Manual-confirm aid: the actual on-chain deposit (TON or USDT/BEP-20) vs the invoice amount.
export const depositCheck = (id: number) =>
  api.get(`/api/payments/${id}/deposit-check`, { timeout: 45000 }).then((r) => r.data);
export const refreshRate = () => api.post("/api/ops/refresh-rate", null, { timeout: 45000 }).then((r) => r.data);

export interface RatesInfo {
  mode: "auto" | "manual";
  source: "wallex" | "tetherland";
  effective: number;
  usdt_auto: number;
  usdt_auto_at: string;
  usdt_manual: number;
  ton_mode: "auto" | "manual";
  ton_effective: number;
  ton_auto: number;
  ton_manual: number;
  ton_enabled: boolean;
  stale: boolean;
}
export const getRates = (): Promise<RatesInfo> =>
  api.get("/api/ops/rates").then((r) => r.data);
// Fetch the deposit screenshot (authenticated) as a blob and open it in a new tab.
export const openPaymentProof = async (id: number) => {
  const r = await api.get(`/api/payments/${id}/proof`, { responseType: "blob" });
  const url = URL.createObjectURL(r.data);
  window.open(url, "_blank");
};

// ---- reports ----
export interface DashboardPanelSales {
  panel_id: number;
  panel_key: string;
  invoices: number;
  usage_gb: number;
  amount_toman: number;
}

export interface DashboardSalesRow {
  invoice_id: number;
  reseller_id: number;
  reseller_name: string;
  panel_key: string;
  usage_gb: number;
  amount_toman: number;
  status: string;
}

export interface DashboardSummary {
  period: string;
  previous_period: string;
  panels: number;
  active_panels: number;
  healthy_panels: number;
  resellers: number;
  billable_resellers: number;
  registered_resellers: number;
  invoices_total: number;
  period_invoices: number;
  period_billed_toman: number;
  previous_period_billed_toman: number;
  period_paid_toman: number;
  outstanding_toman: number;
  outstanding_resellers: number;
  status_counts: { status: string; count: number }[];
  sales_by_panel: DashboardPanelSales[];
  top_resellers: DashboardSalesRow[];
}

export const getDashboard = (period?: string) =>
  api.get("/api/reports/dashboard", { params: { period } })
    .then((r) => r.data as DashboardSummary);

// ---- reseller follow-up board (churn segmentation + snooze-able work queue) ----
// Nothing here sends a message: the owner DMs the reseller themselves and only records that
// they did, so the same person stops resurfacing on the next pass.
export type CrmSegment =
  | "suspended" | "frozen" | "debtor" | "unregistered" | "never_active" | "onboarding"
  | "churned" | "dormant" | "declining" | "growing" | "healthy";

export interface CrmBoardRow {
  reseller_id: number; reseller_name: string; admin_uuid: string;
  panel_id: number; panel_key: string;
  segment: CrmSegment; sub_resellers: number; registered: boolean;
  value_at_risk_toman: number;
  mtd_services: number; mtd_gb: number; projected_gb: number; avg_prev_gb: number;
  last_sale_date: string | null; days_since_last_sale: number | null; account_age_days: number;
  outstanding_toman: number; outstanding_count: number; oldest_unpaid_period: string | null;
  last_touch_at: string | null; touch_count: number;
  snoozed_until: string | null; muted: boolean; note: string; due: boolean;
  trend_gb: number[];
}
export interface CrmSummary {
  counts: Record<string, number>;
  total: number; due: number; snoozed: number; muted: number;
  snooze_default_days: number; generated_at: string;
}
export interface CrmMonthPoint { label: string; gb: number; services: number; amount_toman: number }
export interface CrmFollowupRow {
  id: number; reseller_id: number | null; reseller_name: string; reseller_admin_uuid: string;
  panel_key: string; segment: string; note: string; snoozed_until: string | null;
  muted: boolean; actor: string; created_at: string;
}
export interface CrmResellerDetail {
  row: CrmBoardRow; months: CrmMonthPoint[]; followups: CrmFollowupRow[];
}
export interface CrmFollowupBody {
  note?: string; snooze_days?: number | null; snooze_until?: string | null;
  muted?: boolean; pinned_note?: string | null;
}

export const getCrmBoardPaged = (params: any = {}, signal?: AbortSignal) =>
  pagedGet<CrmBoardRow>("/api/crm/board", params, signal);
export const getCrmSummary = (signal?: AbortSignal) =>
  api.get("/api/crm/summary", { signal }).then((r) => r.data as CrmSummary);
export const getCrmReseller = (id: number, signal?: AbortSignal) =>
  api.get(`/api/crm/reseller/${id}`, { signal }).then((r) => r.data as CrmResellerDetail);
export const logCrmFollowup = (id: number, body: CrmFollowupBody) =>
  api.post(`/api/crm/reseller/${id}/followup`, body).then((r) => r.data);
export const logCrmFollowupsBulk = (body: CrmFollowupBody & { reseller_ids: number[] }) =>
  api.post("/api/crm/followups/bulk", body).then((r) => r.data);
export const clearCrmSnooze = (id: number) =>
  api.delete(`/api/crm/reseller/${id}/snooze`).then((r) => r.data);

// ---- storefront-bot analytics (fleet-wide, owner side) ----
export interface SalesWindow {
  gross_toman: number; reversals_toman: number; net_toman: number; orders: number;
  purchase_count: number; purchase_toman: number;
  renewal_count: number; renewal_toman: number;
  unknown_count: number; unknown_toman: number;
}
export interface StorefrontShopRow {
  shop_id: number; reseller_id: number; reseller_name: string; panel_key: string;
  bot_username: string | null; enabled: boolean; status: string; shop_closed: boolean;
  health_error_class: string | null; plans: number; customers: number; new_customers: number;
  active_customers_30d: number; services_active: number; expiring_3d: number;
  net_sales_toman: number; orders: number; today_net_toman: number;
  wallet_liability_toman: number; pending_topups_count: number; pending_topups_toman: number;
  last_sale_at: string | null; created_at: string | null;
}
/** A shop whose bot token is dead: kept out of the operational table, listed on its own. */
export interface StorefrontRevokedShop {
  shop_id: number; reseller_id: number; reseller_name: string; panel_key: string;
  bot_username: string | null; customers: number; revoked_at: string | null;
}
export interface StorefrontAnalytics {
  period: string; period_start: string; period_end: string; previous_period: string;
  generated_at: string;
  bots: {
    total: number; enabled: number; disabled: number; active: number; errored: number;
    revoked: number;
    closed: number; selling: number; without_plans: number; trial_enabled: number;
    channel_locked: number; panel_unhealthy: number; new_in_period: number;
    eligible_resellers: number;
  };
  customers: {
    total: number; new_today: number; new_in_period: number; active_7d: number;
    active_30d: number; banned: number; buyers_in_period: number;
    repeat_buyers_in_period: number; wallet_liability_toman: number;
    avg_order_toman: number; arppu_toman: number;
  };
  services: {
    total: number; pending: number; provisioned: number; renewing: number; disabled: number;
    failed: number; deleted: number; active: number; trials_active: number;
    trials_in_period: number; expiring_3d: number; expiring_7d: number; expired: number;
    high_usage: number; quota_gb: number; used_gb: number; autorenew_armed: number;
  };
  topups: {
    pending_count: number; pending_toman: number; confirmed_count: number;
    confirmed_toman: number; rejected_count: number;
    by_method: { method: string; count: number; amount_toman: number }[];
  };
  credits: { redemptions: number; bonus_toman: number; active_codes: number };
  operations: {
    pending: number; in_progress: number; done: number; failed: number; reversed: number;
    failed_24h: number;
  };
  trial: { trial_customers: number; converted_customers: number; rate: number | null };
  sales_today: SalesWindow;
  sales_yesterday: SalesWindow;
  sales_7d: SalesWindow;
  sales_30d: SalesWindow;
  sales_period: SalesWindow;
  sales_previous_period: SalesWindow;
  daily: {
    date: string; day: number; net_toman: number; orders: number;
    new_customers: number; topups_toman: number;
  }[];
  top_plans: { gb: number; days: number; orders: number; amount_toman: number }[];
  shops: StorefrontShopRow[];
  revoked_shops: StorefrontRevokedShop[];
}

export const getStorefrontAnalytics = (period?: string, refresh?: boolean) =>
  api.get("/api/storefront-analytics", { params: { period, refresh: refresh || undefined } })
    .then((r) => r.data as StorefrontAnalytics);
export const getSalesByDay = (period?: string) =>
  api.get("/api/reports/sales-by-day", { params: { period } }).then((r) => r.data);
export const getSales = (params: any = {}) => api.get("/api/reports/sales", { params }).then((r) => r.data);
export const getDebts = () => api.get("/api/reports/debts").then((r) => r.data);
export const getZeroInvoices = (period?: string) =>
  api.get("/api/reports/zero-invoices", { params: { period } }).then((r) => r.data);
export const getDeliveryLog = (params: any = {}) =>
  api.get("/api/reports/delivery-log", { params }).then((r) => r.data);
export const getEnforcementActions = () =>
  api.get("/api/reports/enforcement-actions").then((r) => r.data);
export const getFinancialHistory = (params: any = {}) =>
  api.get("/api/reports/financial-history", { params }).then((r) => r.data);

// ---- operations ----
export interface BroadcastFilters {
  panel_ids?: number[]; period_from?: string; period_to?: string;
  access_state?: "active" | "frozen" | "enforced";
  min_debt?: number; max_debt?: number; min_age_days?: number; max_age_days?: number;
  exclude_pending?: boolean; search?: string; excluded_reseller_ids?: number[];
}
export interface BroadcastBody {
  text?: string; audience?: string; panel_id?: number; threshold?: number;
  filters?: BroadcastFilters; preview_token?: string;
}
export const broadcastOptions = () =>
  api.get("/api/ops/broadcast/options").then((r) => r.data as { periods: string[] });
export const broadcastMessage = (body: BroadcastBody) =>
  api.post("/api/ops/broadcast", body).then((r) => r.data);
export const broadcastPreview = (body: BroadcastBody) =>
  api.post("/api/ops/broadcast/preview", body).then((r) => r.data);
export const broadcastJobs = () =>
  api.get<{ job_id: string; started_at: string; running: boolean }[]>("/api/ops/broadcast/jobs").then(r => r.data);
export const broadcastStatus = (jobId?: string) =>
  api.get(jobId ? `/api/ops/broadcast/status/${jobId}` : "/api/ops/broadcast/status").then((r) => r.data);
export const panelMigrationPreview = (body: { panel_id: number; previous_host?: string }) =>
  api.post("/api/ops/broadcast/panel-migration/preview", body).then((r) => r.data);
export const panelMigration = (body: { panel_id: number; previous_host?: string }) =>
  api.post("/api/ops/broadcast/panel-migration", body).then((r) => r.data);
export const highVolumeUsers = (params: { threshold?: number; panel_id?: number; this_month_only?: boolean }) =>
  api.get("/api/reports/high-volume-users", { params }).then((r) => r.data);
export const highVolumeWarn = (body: { threshold?: number; panel_id?: number; this_month_only?: boolean; root_reseller_ids?: number[] }) =>
  api.post("/api/reports/high-volume-users/warn", body).then((r) => r.data);
export type HighVolumeDeleteRow = {
  snapshot_id: number; user_uuid: string; name: string; panel_key: string;
  status: string; purged: boolean; error: string | null;
};
export type HighVolumeDeleteResult = {
  deleted: number; already_absent: number; purged: number;
  skipped: number; failed: number; meters_deleted: number;
  rows: HighVolumeDeleteRow[];
};
/** Deletes the users on their Hiddify panel, then purges them from billing. Panel failures purge
 *  nothing. Long-running (two panel round-trips per user) — callers should send small batches. */
export const highVolumeDelete = (body: { snapshot_ids: number[]; threshold?: number }) =>
  api.post("/api/reports/high-volume-users/delete", body, { timeout: LONG_OP_MS })
    .then((r) => r.data as HighVolumeDeleteResult);
// ── Traffic audit («بررسی مصرف غیرعادی») ────────────────────────────────────────
export type TrafficAuditRow = {
  panel_key: string; panel_id: number | null; reseller_name: string; admin_uuid: string;
  sub_count: number; reachable: boolean;
  yesterday_gb: number; yesterday_online: number; last_30d_gb: number; total_users: number;
  quota_gb: number; counter_gb: number; counter_ratio: number | null;
  ratio: number | null; flagged: boolean;
  gb_per_user_day: number | null; panel_share_pct: number | null;
};
export type TrafficAuditReport = {
  day?: string | null; scanned_at?: string | null;
  resellers_scanned: number; flagged: number; unreachable?: number;
  panels_skipped?: number; total_traffic_yesterday_gb?: number;
  skipped_panels_detail?: { panel_key: string; reason: string }[];
  rows: TrafficAuditRow[];
};
export type TrafficAuditStatus = {
  running: boolean; scanned?: number; total?: number; panels_total?: number;
  panel?: string | null; result?: TrafficAuditReport | null; error?: string | null;
};
/** Starts the scan and returns immediately — the work is backgrounded and polled via
 *  `trafficAuditStatus`, so this deliberately does NOT need LONG_OP_MS. */
export const trafficAuditRun = (params?: { panel_id?: number }) =>
  api.post("/api/ops/traffic-audit/run", null, { params }).then((r) => r.data);
export const trafficAuditStatus = () =>
  api.get("/api/ops/traffic-audit/status").then((r) => r.data as TrafficAuditStatus);
/** The last STORED scan — instant. Also the only way to see the daily job's result, since that
 *  runs in the scheduler container and never reaches the API's in-memory status. */
export const trafficAuditLatest = () =>
  api.get("/api/ops/traffic-audit/latest").then((r) => r.data as TrafficAuditReport);

export const runChannelGuard = () => api.post("/api/ops/channel-guard").then((r) => r.data);
export const setDomain = (domain: string, acme_email?: string) =>
  api.post("/api/ops/set-domain", { domain, acme_email }).then((r) => r.data);
export const restartService = () => api.post("/api/ops/restart").then((r) => r.data);
export const updateSystem = () => api.post("/api/ops/update").then((r) => r.data);
export const getUpdateStatus = () => api.get("/api/ops/update-status").then((r) => r.data);
// Lightweight liveness/version probe with a SHORT timeout, used while polling through an
// update (the backend bounces mid-rebuild). A short timeout keeps the poll loop responsive
// instead of hanging on the default 120s when a request stalls during the restart.
export const pingInfo = (timeoutMs = 4000) =>
  api.get("/api/info", { timeout: timeoutMs }).then((r) => r.data as { version: string });

// ---- account ----
export const updateAccount = (body: { current_password: string; new_username?: string; new_password?: string }) =>
  api.post("/api/auth/account", body).then((r) => r.data);

// ---- backup ----
export async function downloadBackup() {
  const res = await api.get("/api/ops/backup/download", { responseType: "blob", timeout: LONG_OP_MS });
  const url = URL.createObjectURL(res.data as Blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "invoice-backup.zip";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
export const sendBackupToTelegram = () =>
  api.post("/api/ops/backup/send", null, { timeout: LONG_OP_MS }).then((r) => r.data);
export const wipeData = () => api.post("/api/ops/wipe-data", { confirm: "DELETE" }).then((r) => r.data);
export const restoreBackup = (files: File[], passphrase?: string) => {
  const fd = new FormData();
  if (files.length === 1) fd.append("file", files[0]);
  else files.forEach(file => fd.append("files", file));
  if (passphrase) fd.append("passphrase", passphrase);
  return api
    .post("/api/ops/backup/restore", fd, { headers: { "Content-Type": "multipart/form-data" }, timeout: LONG_OP_MS })
    .then((r) => r.data);
};

// ---- settings ----
export const listSettings = () => api.get("/api/settings").then((r) => r.data);
export type ScheduleStatusData = {
  status: "applied" | "pending" | "unavailable";
  desired: { invoice_day: number; invoice_hour: number };
  active: { invoice_day: number; invoice_hour: number } | null;
  checked_at: string | null;
  applied_at: string | null;
  timezone: string;
  next_invoice_at: string | null;
  next_recovery_check_at: string | null;
  monthly_run: { period: string; status: string; attempts: number; next_attempt_at: string | null } | null;
};
export const getScheduleStatus = (): Promise<ScheduleStatusData> =>
  api.get("/api/settings/schedule").then((r) => r.data);
export const updateSettings = (items: { key: string; value: any }[]) =>
  api.patch("/api/settings", { items }).then((r) => r.data);
