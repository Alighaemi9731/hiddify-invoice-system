import { ThemeProvider } from "@mui/material";
import { render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import AppShell from "../components/AppShell";
import { makeTheme } from "../theme";
import { setMatchMedia } from "./setup";

const items = [
  { to: "/", label: "داشبورد", icon: null, color: "#0071e3" },
  { to: "/invoices", label: "فاکتورها", icon: null, color: "#f59e0b" },
];

function renderAdmin() {
  const logout = vi.fn();
  render(
    <ThemeProvider theme={makeTheme("light")}>
      <MemoryRouter>
        <Routes>
          <Route element={<AppShell area="admin" items={items} account="test" version="1.0" onLogout={logout} />}>
            <Route index element={<div>آمار</div>} />
            <Route path="/invoices" element={<div>اسناد</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </ThemeProvider>
  );
  return logout;
}

describe("admin shell", () => {
  it("keeps the active row, header and account in sync across desktop navigation", async () => {
    setMatchMedia(query => query.includes("min-width:900px"));
    const user = userEvent.setup();
    const logout = renderAdmin();
    const menu = within(screen.getByRole("navigation", { name: "منوی مدیریت" }));
    expect(menu.getByText("v1.0")).toBeVisible();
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
    await user.click(screen.getByRole("button", { name: "بستن منو" }));
    await waitFor(() => expect(screen.queryByRole("navigation")).toBeNull());
    await user.click(screen.getByText("بیشتر"));
    const menu = within(screen.getByRole("navigation"));
    await user.click(menu.getByText("فاکتورها"));
    await waitFor(() => expect(screen.queryByRole("navigation")).toBeNull());
    expect(open).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("اسناد")).toBeInTheDocument();
  });
});
