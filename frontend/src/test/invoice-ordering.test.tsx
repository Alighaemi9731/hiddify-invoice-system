import { Blob as NodeBlob } from "node:buffer";
import { ThemeProvider } from "@mui/material";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import Invoices from "../pages/Invoices";
import { downloadCsvBlob } from "../csv";
import { makeTheme } from "../theme";
import { server } from "./setup";

vi.mock("../csv", () => ({ downloadCsvBlob: vi.fn() }));

describe("invoice month ordering", () => {
  // MSW passes the XHR Blob to Node's Response, which requires Blob.stream().
  beforeEach(() => vi.stubGlobal("Blob", NodeBlob));
  afterEach(() => vi.unstubAllGlobals());

  it("requests newest months first, keeps reseller scope in CSV, and allows manual sorting", async () => {
    const requests: URLSearchParams[] = [];
    const exports: URLSearchParams[] = [];
    const invoice = { id: 1, number: "10000001", reseller_id: 42, reseller_name: "Ali", panel_key: "p",
      period_label: "2026-01", amount_toman: 1000, usage_gb: 1, status: "paid" };
    const older = { ...invoice, id: 2, number: "10000002", period_label: "2025-12", amount_toman: 9000 };
    server.use(
      http.get("*/api/invoices/recovery-report", () => HttpResponse.json({})),
      http.get("*/api/invoices", ({ request }) => {
        requests.push(new URL(request.url).searchParams);
        return HttpResponse.json([invoice, older], { headers: { "X-Total-Count": "2", "X-Total-Amount-Toman": "10000" } });
      }),
      http.get("*/api/invoices/export.csv", ({ request }) => {
        exports.push(new URL(request.url).searchParams);
        return new HttpResponse("invoice,amount", { headers: { "Content-Type": "text/csv" } });
      }),
      http.get("*/api/resellers", () => HttpResponse.json([{ id: 42, name: "Ali", panel_key: "p" }])),
      http.get("*/api/ops/rates", () => HttpResponse.json({ effective: 100000 })),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(<ThemeProvider theme={makeTheme("light")}><QueryClientProvider client={client}>
      <Invoices />
    </QueryClientProvider></ThemeProvider>);
    const user = userEvent.setup();
    expect(await screen.findByText("10000001")).toBeInTheDocument();
    expect(requests[0].get("sort")).toBe("period_label");
    expect(requests[0].get("order")).toBe("desc");
    await user.type(screen.getByPlaceholderText("فاکتورهای یک نماینده (همهٔ ماه‌ها)"), "Ali");
    await user.click(await screen.findByRole("option", { name: "Ali — p" }));
    await waitFor(() => expect(requests[requests.length - 1]?.get("reseller_id")).toBe("42"));
    expect(requests[requests.length - 1]?.has("period")).toBe(false);
    expect(requests[requests.length - 1]?.get("sort")).toBe("period_label");
    expect(requests[requests.length - 1]?.get("order")).toBe("desc");
    // A smaller amount in the newer month still belongs ABOVE the older invoice.
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("2026-01");
    expect(rows[1]).toHaveTextContent("2025-12");
    await user.click(screen.getByText("خروجی همهٔ نتایج"));
    await waitFor(() => expect(downloadCsvBlob).toHaveBeenCalledWith("invoices.csv", expect.any(Blob)));
    const exported = exports[0];
    expect(exported.get("reseller_id")).toBe("42");
    expect(exported.has("period")).toBe(false);
    expect(exported.get("sort")).toBe("period_label");
    expect(exported.get("order")).toBe("desc");
    await user.click(screen.getByText("مبلغ (تومان)"));
    await waitFor(() => expect(requests[requests.length - 1]?.get("sort")).toBe("amount_toman"));
    expect(requests[requests.length - 1]?.get("order")).toBe("asc");
    await user.click(screen.getByText("مبلغ (تومان)"));
    await waitFor(() => expect(requests[requests.length - 1]?.get("order")).toBe("desc"));
    client.clear();
  });
});
