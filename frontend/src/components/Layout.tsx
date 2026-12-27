import DashboardIcon from "@mui/icons-material/esm/DashboardOutlined";
import DnsIcon from "@mui/icons-material/esm/DnsOutlined";
import GroupIcon from "@mui/icons-material/esm/GroupOutlined";
import ReceiptLongIcon from "@mui/icons-material/esm/ReceiptLongOutlined";
import PaymentsIcon from "@mui/icons-material/esm/PaymentsOutlined";
import MoneyOffIcon from "@mui/icons-material/esm/MoneyOffOutlined";
import BarChartIcon from "@mui/icons-material/esm/BarChartOutlined";
import TrackChangesIcon from "@mui/icons-material/esm/TrackChangesOutlined";
import StorefrontIcon from "@mui/icons-material/esm/StorefrontOutlined";
import AccountBalanceIcon from "@mui/icons-material/esm/AccountBalanceOutlined";
import HistoryIcon from "@mui/icons-material/esm/HistoryOutlined";
import CampaignIcon from "@mui/icons-material/esm/CampaignOutlined";
import ManageAccountsIcon from "@mui/icons-material/esm/ManageAccountsOutlined";
import HelpOutlineIcon from "@mui/icons-material/esm/HelpOutline";
import BuildIcon from "@mui/icons-material/esm/BuildOutlined";
import SettingsIcon from "@mui/icons-material/esm/SettingsOutlined";
import { useQuery } from "@tanstack/react-query";
import { useAuth } from "../auth/AuthContext";
import { getInfo } from "../api/client";
import AppShell from "./AppShell";

const NAV = [
  { group: "مدیریت", to: "/", label: "داشبورد", icon: <DashboardIcon />, color: "#0071e3" },
  { to: "/panels", label: "پنل‌ها", icon: <DnsIcon />, color: "#0ea5e9" },
  { to: "/resellers", label: "نمایندگان", icon: <GroupIcon />, color: "#22c55e" },
  { group: "امور مالی", to: "/invoices", label: "فاکتورها", icon: <ReceiptLongIcon />, color: "#f59e0b" },
  { to: "/payments", label: "پرداخت‌ها", icon: <PaymentsIcon />, color: "#10b981" },
  { to: "/debts", label: "بدهی‌ها", icon: <MoneyOffIcon />, color: "#f43f5e" },
  { to: "/sales", label: "فروش نمایندگان", icon: <BarChartIcon />, color: "#30d158" },
  { to: "/followups", label: "پیگیری", icon: <TrackChangesIcon />, color: "#a855f7" },
  { to: "/storefront-analytics", label: "آنالیز فروشگاه‌ها", icon: <StorefrontIcon />, color: "#bf5af2" },
  { to: "/financial-history", label: "تاریخچهٔ مالی", icon: <AccountBalanceIcon />, color: "#14b8a6" },
  { group: "سامانه", to: "/broadcast", label: "پیام همگانی", icon: <CampaignIcon />, color: "#ec4899" },
  { to: "/logs", label: "گزارش‌ها", icon: <HistoryIcon />, color: "#0891b2" },
  { to: "/account", label: "حساب و پشتیبان", icon: <ManageAccountsIcon />, color: "#3b82f6" },
  { to: "/tools", label: "ابزارها", icon: <BuildIcon />, color: "#8b5cf6" },
  { to: "/settings", label: "تنظیمات", icon: <SettingsIcon />, color: "#64748b" },
  { to: "/help", label: "راهنما", icon: <HelpOutlineIcon />, color: "#06b6d4" },
];

export default function Layout() {
  const { username, logout } = useAuth();
  const { data: info } = useQuery({ queryKey: ["app-info"], queryFn: getInfo, staleTime: 600000 });

  return <AppShell area="admin" items={NAV} account={username || "owner"} onLogout={logout} version={info?.version} />;
}
