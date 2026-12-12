import { ThemeProvider } from "@mui/material";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { expect, it } from "vitest";
import Invoices from "../pages/Invoices";
import { makeTheme } from "../theme";
import { server, setMatchMedia } from "./setup";

function renderInvoices() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<ThemeProvider theme={makeTheme("light")}><QueryClientProvider client={client}><Invoices /></QueryClientProvider></ThemeProvider>);
  return client;
}

const row = { reseller_name: "Ali", panel_key: "p", period_label: "2026-11", usage_gb: 1, amount_toman: 1000 };

it("shows draft, failed send and legacy successful send distinctly", async () => {
  const requests: URLSearchParams[] = [];
  server.use(
    http.get("*/api/invoices", ({ request }) => {
      requests.push(new URL(request.url).searchParams);
      return HttpResponse.json([
        { ...row, id: 1, number: "10000001", status: "sent", display_status: "draft",
          financial_status: "issued", message_delivery: "undelivered", telegram_delivery_status: "unmatched" },
        { ...row, id: 2, number: "10000002", status: "sent", message_delivery: "unknown", sent_at: "2026-11-03" },
        { ...row, id: 3, number: "10000003", status: "sent", message_delivery: "undelivered", sent_at: "2026-11-03" },
        { ...row, id: 4, number: "10000004", status: "draft", message_delivery: "not_applicable" },
        { ...row, id: 5, number: "10000005", status: "overdue", display_status: "draft", message_delivery: "undelivered" },
        { ...row, id: 6, number: "10000006", status: "enforced", display_status: "financial_blocked" },
        { ...row, id: 7, number: "10000007", status: "paid", message_delivery: "undelivered" },
        { ...row, id: 8, number: "10000008", status: "canceled" },
      ], { headers: { "X-Total-Count": "8" } });
    }),
    http.get("*/api/ops/rates", () => HttpResponse.json({ effective: 100000 })),
  );
  const client = renderInvoices();
  expect(await screen.findByText("10000001")).toBeInTheDocument();
  const invoice = (number: string) => within(screen.getByRole("row", { name: new RegExp(number) }));
  expect(invoice("10000001").getByText("در انتظار ارسال")).toBeVisible();
  expect(invoice("10000001").getByText("ارسال نشد: ربات نماینده وصل نیست")).toBeVisible();
  expect(invoice("10000002").getByText("ارسال‌شده")).toBeVisible();
  expect(invoice("10000003").getByText("ویرایش جدید ارسال نشده")).toBeVisible();
  expect(invoice("10000004").getByText("پیش‌نویس")).toBeVisible();
  expect(invoice("10000004").queryByRole("button", { name: "ثبت پرداخت" })).toBeNull();
  expect(invoice("10000005").getByText("سررسید گذشته")).toBeVisible();
  expect(invoice("10000006").getByText("مسدود")).toBeVisible();
  expect(invoice("10000007").getByText("پرداخت‌شده")).toBeVisible();
  expect(invoice("10000008").getByText("لغوشده")).toBeVisible();
  expect(invoice("10000008").queryByRole("button", { name: "ارسال" })).toBeNull();
  expect(screen.queryByText("نسخهٔ تحویل نامشخص")).toBeNull();
  const user = userEvent.setup();
  const filter = screen.getByRole("combobox", { name: "وضعیت فاکتور" });
  await user.click(filter);
  await user.click(screen.getByRole("option", { name: "در انتظار ارسال" }));
  await waitFor(() => expect(requests[requests.length - 1]?.get("financial_status")).toBe("awaiting_delivery"));
  await screen.findByText("10000001");
  await user.click(filter);
  await user.click(screen.getByRole("option", { name: "پیش‌نویس" }));
  await waitFor(() => expect(requests[requests.length - 1]?.get("financial_status")).toBe("draft"));
  client.clear();
});

it("keeps period controls, sort, selection and row operations available on phones", async () => {
  setMatchMedia((query) => query.includes("max-width"));
  const requests: URLSearchParams[] = [];
  const draft = { ...row, id: 1, number: "10000001", status: "draft" };
  const sent = { ...row, id: 2, number: "10000002", status: "sent", message_delivery: "delivered" };
  server.use(
    http.get("*/api/invoices", ({ request }) => {
      requests.push(new URL(request.url).searchParams);
      return HttpResponse.json([draft, sent]);
    }),
    http.get("*/api/invoices/2", () => HttpResponse.json({ ...sent, lines: [{ name: "سرویس آزمایشی", usage_gb: 1 }] })),
    http.get("*/api/ops/rates", () => HttpResponse.json({ effective: 100000 })),
    http.post("*/api/invoices/1/send", () => HttpResponse.json({ delivery_status: "blocked" })),
  );
  const client = renderInvoices();
  const user = userEvent.setup();
  await screen.findByRole("article", { name: "فاکتور 10000001" });
  const card = (number: string) => within(screen.getByRole("article", { name: `فاکتور ${number}` }));
  expect(screen.getByRole("combobox", { name: "ماه" })).toBeVisible();
  expect(screen.getByRole("combobox", { name: "وضعیت فاکتور" })).toBeVisible();
  expect(screen.getByRole("combobox", { name: "فاکتورهای یک نماینده در همهٔ ماه‌ها" })).toBeVisible();
  for (const name of ["ساخت پیش‌نویس‌ها", "ارسال فاکتورهای دوره", "حذف پیش‌نویس‌ها", "خروجی همهٔ نتایج"]) {
    expect(screen.getByRole("button", { name })).toBeEnabled();
  }
  await user.click(screen.getByRole("combobox", { name: "مرتب‌سازی فاکتورها" }));
  await user.click(screen.getByRole("option", { name: "مبلغ" }));
  await waitFor(() => expect(requests[requests.length - 1]?.get("sort")).toBe("amount_toman"));
  await user.click(await screen.findByRole("button", { name: "ترتیب صعودی، تغییر ترتیب" }));
  await waitFor(() => expect(requests[requests.length - 1]?.get("order")).toBe("desc"));

  await user.click(await screen.findByRole("checkbox", { name: "انتخاب همهٔ فاکتورهای صفحه" }));
  expect(screen.getByRole("checkbox", { name: "انتخاب فاکتور 10000001" })).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "انتخاب فاکتور 10000002" })).toBeChecked();
  await user.click(screen.getByRole("button", { name: "تمدید مهلت گروهی" }));
  expect(await screen.findByRole("dialog")).toHaveTextContent("۲ فاکتور");
  await user.click(screen.getByRole("button", { name: "انصراف" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

  expect(card("10000002").getByRole("button", { name: "ثبت پرداخت" })).toBeVisible();
  await user.click(card("10000002").getByRole("button", { name: "بیشتر" }));
  for (const name of ["ویرایش", "بازمحاسبه", "دانلود PDF", "ارسال مجدد", "لغو بدهی فاکتور", "مهلت پرداخت"]) {
    expect(screen.getByRole("menuitem", { name })).toBeVisible();
  }
  await user.keyboard("{Escape}");
  await user.click(card("10000002").getByRole("button", { name: "جزئیات" }));
  expect(await screen.findByText("سرویس آزمایشی")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "بستن" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await user.click(card("10000001").getByRole("button", { name: "ارسال" }));
  expect(await screen.findByText("ارسال نشد؛ نماینده ربات را مسدود کرده است")).toBeVisible();
  client.clear();
});
