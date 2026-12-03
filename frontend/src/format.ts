export const fmtToman = (n: number) =>
  `${Math.round(n || 0).toLocaleString("fa-IR")} تومان`;

// Show real (possibly fractional) GB — e.g. 0.5 GB must not round to "۱ گیگابایت".
export const fmtGb = (n: number) => {
  const v = n || 0;
  const s = Number.isInteger(v)
    ? v.toLocaleString("fa-IR")
    : v.toLocaleString("fa-IR", { maximumFractionDigits: 2 });
  return `${s} گیگابایت`;
};

export const fmtNum = (n: number) => (n || 0).toLocaleString("fa-IR");

export const fmtDate = (s?: string | null) => {
  if (!s) return "—";
  try {
    return new Date(s).toLocaleDateString("fa-IR");
  } catch {
    return s;
  }
};

// Gregorian date + time in Iran time (Asia/Tehran), e.g. "2026-06-04 16:14". Used where
// the exact moment matters (panel sync), so the owner sees a real wall-clock in their zone.
export const fmtDateTime = (s?: string | null) => {
  if (!s) return "—";
  try {
    const d = new Date(s);
    const date = d.toLocaleDateString("en-CA", { timeZone: "Asia/Tehran" }); // YYYY-MM-DD
    const time = d.toLocaleTimeString("en-GB", {
      timeZone: "Asia/Tehran", hour: "2-digit", minute: "2-digit",
    });
    return `${date} ${time}`;
  } catch {
    return s;
  }
};

export const INVOICE_STATUS_FA: Record<string, string> = {
  draft: "پیش‌نویس",
  sent: "ارسال‌شده",
  issued: "صادرشده",
  paid: "پرداخت‌شده",
  overdue: "سررسید گذشته",
  enforced: "مسدود",
  financial_blocked: "مسدود مالی",
  registration_blocked: "مسدود به‌دلیل عدم ثبت ربات",
  canceled: "لغوشده",
};

export const PAYMENT_STATUS_FA: Record<string, string> = {
  pending: "در انتظار",
  confirmed: "تأییدشده",
  rejected: "ردشده",
};

export const PAYMENT_METHOD_FA: Record<string, string> = {
  usdt_txid: "USDT (شناسهٔ تراکنش)",
  ton_txid: "گرام (GRAM)",
  avax_txid: "AVAX (شناسهٔ تراکنش)",
  manual: "دستی",
  screenshot: "رسید تصویری",
};

export const INVOICE_DELIVERY_FA: Record<string, string> = {
  delivered: "تحویل‌شده", undelivered: "تحویل‌نشده", unknown: "نسخهٔ تحویل نامشخص",
  not_applicable: "در انتظار صدور",
};
