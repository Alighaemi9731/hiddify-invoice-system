import DashboardIcon from "@mui/icons-material/esm/DashboardOutlined";
import ReceiptLongIcon from "@mui/icons-material/esm/ReceiptLongOutlined";
import PaymentsIcon from "@mui/icons-material/esm/PaymentsOutlined";
import GroupIcon from "@mui/icons-material/esm/GroupOutlined";
import DnsIcon from "@mui/icons-material/esm/DnsOutlined";
import SupportAgentIcon from "@mui/icons-material/esm/SupportAgentOutlined";
import HelpOutlineIcon from "@mui/icons-material/esm/HelpOutline";
import StorefrontIcon from "@mui/icons-material/esm/StorefrontOutlined";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import AppShell from "../components/AppShell";
import { usePortalAuth } from "./PortalAuthContext";
import NotificationsBell from "./NotificationsBell";
import { listStorefronts, storefrontQueryKeys } from "./storefront/api";

const NAV = [
  { group: "حساب نمایندگی", to: "/portal", label: "داشبورد", icon: <DashboardIcon />, color: "#0071e3" },
  { to: "/portal/invoices", label: "فاکتورها", icon: <ReceiptLongIcon />, color: "#f59e0b" },
  { to: "/portal/payments", label: "پرداخت‌ها", icon: <PaymentsIcon />, color: "#10b981" },
  { group: "مدیریت", to: "/portal/subs", label: "زیرمجموعه‌ها", icon: <GroupIcon />, color: "#22c55e" },
  { to: "/portal/panels", label: "پنل‌ها و ظرفیت", icon: <DnsIcon />, color: "#0ea5e9" },
  { to: "/portal/storefront", label: "فروشگاه من", icon: <StorefrontIcon />, color: "#ec4899", storefront: true },
  { group: "راهنمایی و پشتیبانی", to: "/portal/support", label: "پشتیبانی", icon: <SupportAgentIcon />, color: "#a855f7" },
  { to: "/portal/help", label: "راهنما", icon: <HelpOutlineIcon />, color: "#06b6d4" },
];

export default function PortalLayout() {
  const navigate = useNavigate();
  const { resellers, logout } = usePortalAuth();
  const storefronts = useQuery({ queryKey: storefrontQueryKeys.all, queryFn: listStorefronts });
  const visibleNav = NAV.filter((item) => !item.storefront || !!storefronts.data?.length);

  return (
    <AppShell area="portal" items={visibleNav} account={resellers[0]?.name || "نماینده"}
      actions={<NotificationsBell />}
      onLogout={() => { logout(); navigate("/portal/login", { replace: true }); }} />
  );
}
