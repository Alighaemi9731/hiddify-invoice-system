import type { PortalInvoice, PortalPayment, PortalSummary, PortalSalesHistory, PortalPaymentOptions,
  PortalPaymentOptionsAll, PortalPaymentSubmission } from "../api/financialContracts";
export type { PortalInvoice, PortalPayment, PortalSummary } from "../api/financialContracts";
import { capacityRequest } from "../api/capacityRequest";
import axios from "axios";
import { portalQueryClient } from "../api/queryClient";

// Same base resolution as the owner client: undefined (local dev) → :8000, "" (prod build) →
// same-origin (Caddy proxies /api). The portal is a separate axios instance with its OWN token
// so a reseller session and an owner session never collide in one browser.
const _envBase = (import.meta as any).env?.VITE_API_BASE_URL;
const baseURL = _envBase === undefined ? "http://localhost:8000" : _envBase;

export const portalApi = axios.create({ baseURL, timeout: 120000 });

const PORTAL_TOKEN_KEY = "portal_token";
const PORTAL_TOKEN_TS_KEY = "portal_token_ts";
const SLIDE_AFTER_MS = 24 * 60 * 60 * 1000; // renew the 30-day session once it's a day old

export const getPortalToken = () => localStorage.getItem(PORTAL_TOKEN_KEY);
export const setPortalToken = (t: string | null) => {
  if (t) {
    localStorage.setItem(PORTAL_TOKEN_KEY, t);
    localStorage.setItem(PORTAL_TOKEN_TS_KEY, String(Date.now()));
  } else {
    localStorage.removeItem(PORTAL_TOKEN_KEY);
    localStorage.removeItem(PORTAL_TOKEN_TS_KEY);
  }
};

export const portalRefresh = () =>
  portalApi.post("/api/portal/auth/refresh").then((r) => r.data as { access_token: string });

portalApi.interceptors.request.use((config) => {
  const t = getPortalToken();
  if (t) config.headers.Authorization = `Bearer ${t}`;
  return config;
});

// Sliding renewal: after any successful call, if the stored token is more than a day old, trade
// it (once) for a fresh 30-day one so an active reseller never has to re-tap the bot. Best-effort
// — a failed refresh just leaves the current token, and the 401 interceptor handles a dead one.
let _refreshing = false;
function maybeSlide(url?: string) {
  if (_refreshing || !getPortalToken() || url?.includes("/auth/refresh")) return;
  const ts = Number(localStorage.getItem(PORTAL_TOKEN_TS_KEY) || 0);
  if (!ts || Date.now() - ts < SLIDE_AFTER_MS) return;
  const original = getPortalToken();
  _refreshing = true;
  portalRefresh()
    .then((d) => { if (getPortalToken() === original) setPortalToken(d.access_token); })
    .catch(() => {})
    .finally(() => { _refreshing = false; });
}

portalApi.interceptors.response.use(
  (r) => {
    maybeSlide(r.config?.url);
    return r;
  },
  (err) => {
    // A 401 means the reseller session expired/was revoked → drop it and bounce to the
    // login page (which tells them to re-tap the bot button). Never touch the owner token.
    if (err?.response?.status === 401 && getPortalToken() && err.config?.headers?.Authorization === `Bearer ${getPortalToken()}`) {
      portalQueryClient.clear();
      setPortalToken(null);
      if (!location.pathname.startsWith("/portal/login")) location.href = "/portal/login";
    }
    return Promise.reject(err);
  }
);

// ---- auth ----
export const portalExchange = (token: string) =>
  portalApi.post("/api/portal/auth/exchange", { token }).then((r) => r.data as { access_token: string });

// Resolve a SAFE portal destination for a login deep-link's `next` (server allow-lists + tenant-
// authorizes it). Called AFTER the token exchange so the bearer is set. A foreign/invalid `next`
// returns the dashboard target, never an error — so the client never open-redirects or learns of
// another tenant's shop. `next` may be null/"" (→ dashboard).
export const portalAuthorizeNext = (next: string | null) =>
  portalApi.post("/api/portal/authorize-next", { next: next || null })
    .then((r) => (r.data as { target: string }).target);

// ---- permanent address /portal/u/<uuid> ----
// Public config for the stable entry page. The response is identical for a real and a made-up
// uuid, so it can't be used to discover whether a uuid exists or whose it is.
export const portalEntryConfig = (uuid: string) =>
  portalApi.get("/api/portal/auth/entry", { params: { uuid } })
    .then((r) => r.data as { bot_username: string });

// Sign in on the permanent address by proving the Telegram account. The server verifies Telegram's
// signature AND that the account owns this uuid — pasting somebody else's uuid always fails.
export const portalTelegramLogin = (uuid: string, auth: Record<string, unknown>) =>
  portalApi.post("/api/portal/auth/telegram", { uuid, auth })
    .then((r) => r.data as { access_token: string });

export interface PortalReseller {
  id: number;
  name: string;
  admin_uuid: string;
  panel_key: string;
  link_tag: string | null;
  enforcement_state: string;
}
export const portalMe = () =>
  portalApi.get("/api/portal/me").then((r) => r.data as { chat_id: number; resellers: PortalReseller[] });

// ---- dashboard ----
export const portalSummary = (period?: string) =>
  portalApi.get<PortalSummary>("/api/portal/summary", { params: { period } }).then((r) => r.data);

export interface PortalMonthlySales {
  months: { label: string; amount_toman: number; gb: number; new_services: number }[];
  summary: { current_toman: number; previous_toman: number; delta_pct: number | null };
}
export const portalSalesByMonth = (months = 6) =>
  portalApi.get<PortalSalesHistory>("/api/portal/sales-by-month", { params: { months } })
    .then((r) => r.data as PortalMonthlySales);

// ---- invoices ----
export const portalInvoices = () =>
  portalApi.get<PortalInvoice[]>("/api/portal/invoices").then((r) => r.data);

// Fetch the PDF WITH the auth header (a plain link would 401), then open it in a new tab.
export async function openPortalInvoicePdf(invoiceId: number) {
  const res = await portalApi.get(`/api/portal/invoices/${invoiceId}/pdf`, { responseType: "blob" });
  const url = URL.createObjectURL(res.data as Blob);
  window.open(url, "_blank");
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

// ---- payments ----
export const portalPayments = (offset: number, limit: number, signal?: AbortSignal) =>
  portalApi.get<PortalPayment[]>("/api/portal/payments", { params: { offset, limit }, signal })
    .then(r => ({ rows: r.data, total: Number(r.headers["x-total-count"] ?? r.data.length) }));

// ---- panels ----
export interface PortalPanel {
  reseller_id: number;
  name: string;
  panel_key: string;
  panel_name: string;
  link: string;
  previous_link: string | null;
}
export const portalPanels = () =>
  portalApi.get("/api/portal/panels").then((r) => r.data as PortalPanel[]);

// ---- sub-resellers ----
export interface PortalSub {
  id: number;
  name: string;
  panel_key: string;
  parent_name: string;
  users: number;
  enabled_users: number;
  max_users: number | null;
  can_add_admin: boolean;
  enforcement_state: string;
  gb_cap: number | null;
  current_gb: number;
  cap_pct: number | null;
  this_month_amount: number;
  months: { label: string; amount_toman: number; gb: number }[];
}
export const portalSubs = () =>
  portalApi.get("/api/portal/subs").then((r) => r.data as PortalSub[]);

// Download a sub-reseller's GB-only invoice PDF for a period (auth header required → fetch as blob).
export async function openPortalSubPdf(subId: number, period: string) {
  const res = await portalApi.get(`/api/portal/subs/${subId}/pdf`, {
    params: { period }, responseType: "blob",
  });
  const url = URL.createObjectURL(res.data as Blob);
  window.open(url, "_blank");
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
export const portalSubSalesByDay = (subId: number, period?: string) =>
  portalApi.get(`/api/portal/subs/${subId}/sales-by-day`, { params: { period } })
    .then((r) => r.data as { day: number; date: string; amount_toman: number }[]);

export const portalBumpSub = (subId: number, amount: number) =>
  capacityRequest("portal", subId, amount, key => portalApi.post<{ max_users: number; max_active_users: number }>(
    `/api/portal/subs/${subId}/bump-limits`, { amount }, { headers: { "Idempotency-Key": key } }).then(r => r.data));
export const portalSubCanAddAdmin = (subId: number, enabled: boolean) =>
  portalApi.post(`/api/portal/subs/${subId}/can-add-admin`, { enabled })
    .then((r) => r.data as { ok: boolean; can_add_admin: boolean });

// ---- my capacity ----
export interface PortalCapacity {
  reseller_id: number;
  name: string;
  panel_key: string;
  used: number;
  max: number | null;
  can_add_admin: boolean;
}
export const portalCapacity = () =>
  portalApi.get("/api/portal/capacity").then((r) => r.data as PortalCapacity[]);
export const portalRequestCapacity = (body: { reseller_id: number; amount?: number; note?: string }) =>
  portalApi.post("/api/portal/capacity/request", body).then((r) => r.data as { ok: boolean });

// ---- payment proof ----
export async function openPortalPaymentProof(paymentId: number) {
  const res = await portalApi.get(`/api/portal/payments/${paymentId}/proof`, { responseType: "blob" });
  const url = URL.createObjectURL(res.data as Blob);
  window.open(url, "_blank");
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

// ---- notifications (derived feed) ----
export interface PortalNotification {
  key: string;
  type: string;
  at: string | null;
  title: string;
  severity: "info" | "success" | "warning" | "error";
}
export const portalNotifications = () =>
  portalApi.get("/api/portal/notifications").then((r) => r.data as { events: PortalNotification[] });

// ---- actions (P2) ----
export const portalPayOptions = (invoiceId: number) =>
  portalApi.get<PortalPaymentOptions>("/api/portal/pay/options", { params: { invoice_id: invoiceId } })
    .then((r) => r.data);

// All payable invoices + summed totals + methods, for the «pay all» dialog (one transfer
// settles every payable invoice). Shaped like PayOptions but with a list + totals.
export const portalPayOptionsAll = () =>
  portalApi.get<PortalPaymentOptionsAll>("/api/portal/pay/options-all").then((r) => r.data);

export const portalPayTxid = (
  body: { invoice_id?: number; invoice_ids?: number[]; expected_toman?: number; pay_all?: boolean; txid: string; chain: string },
) => portalApi.post<PortalPaymentSubmission>("/api/portal/pay/txid", body).then((r) => r.data);
export const portalPayScreenshot = (invoiceIds: number[], file: File, expectedToman?: number, payAll = false) => {
  const fd = new FormData();
  if (expectedToman !== undefined) fd.append("expected_toman", String(expectedToman));
  fd.append("pay_all", String(payAll));
  fd.append("invoice_ids", invoiceIds.join(","));
  fd.append("file", file);
  return portalApi
    .post<PortalPaymentSubmission>("/api/portal/pay/screenshot", fd, { headers: { "Content-Type": "multipart/form-data" } })
    .then((r) => r.data);
};

export const portalSetSubCap = (subId: number, gb: number) =>
  portalApi.post(`/api/portal/subs/${subId}/cap`, { gb }).then((r) => r.data as { ok: boolean; gb_cap: number | null });
export const portalSuspendSub = (subId: number) =>
  portalApi.post(`/api/portal/subs/${subId}/suspend`).then((r) => r.data as { status: string; error: string | null });
export const portalFreezeSub = (subId: number) =>
  portalApi.post(`/api/portal/subs/${subId}/freeze`).then((r) => r.data as { status: string; error: string | null });
export const portalRestoreSub = (subId: number) =>
  portalApi.post(`/api/portal/subs/${subId}/restore`).then((r) => r.data as { status: string; error: string | null });

export const portalSupport = (text: string) =>
  portalApi.post("/api/portal/support", { text }).then((r) => r.data as { ok: boolean });
