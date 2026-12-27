import { ThemeProvider } from "@mui/material";
import { render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import Layout from "../components/Layout";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { makeTheme } from "../theme";
import { setMatchMedia } from "./setup";

const logout = vi.fn();
vi.mock("../auth/AuthContext", () => ({ useAuth: () => ({ username: "test", logout }) }));
vi.mock("../api/client", () => ({ getInfo: async () => ({ version: "1.0" }) }));

function renderAdmin() {
  const client = new QueryClient();
  render(
    <ThemeProvider theme={makeTheme("light")}>
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <Routes>
            <Route element={<Layout />}>
              <Route index element={<div>آمار</div>} />
              <Route path="/invoices" element={<div>اسناد</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

describe("admin shell", () => {
  it("keeps the active row, header and account in sync across desktop navigation", async () => {
    setMatchMedia(query => query.includes("min-width:900px"));
    const user = userEvent.setup();
    renderAdmin();
    const menu = within(screen.getByRole("navigation", { name: "منوی مدیریت" }));
    expect(await menu.findByText("v1.0")).toBeVisible();
    const dashboard = menu.getByRole("button", { name: "داشبورد" });
    expect(within(dashboard).getByTestId("DashboardIcon")).toBeVisible();
    expect(dashboard.querySelector(".nav-icon")).toHaveStyle({ color: "#0071e3" });
    await user.click(menu.getByText("فاکتورها"));
    expect(menu.getByRole("button", { current: "page" })).toHaveTextContent("فاکتورها");
    expect(screen.getByRole("heading", { name: "فاکتورها" })).toBeVisible();
    expect(screen.getByText("اسناد")).toBeInTheDocument();
    await user.click(menu.getByRole("button", { name: "خروج" }));
    expect(logout).toHaveBeenCalledOnce();
  });

  it("lets both phone controls open the drawer and dismisses it on navigation", async () => {
    const user = userEvent.setup();
    renderAdmin();
    const open = screen.getByRole("button", { name: "باز کردن منو" });
    await user.click(open);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("navigation")).toBeNull());
    await user.click(screen.getByText("بیشتر"));
    const menu = within(screen.getByRole("navigation"));
    await user.click(menu.getByText("فاکتورها"));
    await waitFor(() => expect(screen.queryByRole("navigation")).toBeNull());
    expect(open).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("اسناد")).toBeInTheDocument();
  });
});
