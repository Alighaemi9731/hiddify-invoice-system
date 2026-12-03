import { useEffect, useState, lazy, Suspense } from "react";
import { Routes, Route, Navigate, useLocation } from "react-router-dom";
import { Alert, Button, Box, CircularProgress } from "@mui/material";
import { useAuth } from "./auth/AuthContext";
import { getSetupStatus } from "./api/client";
// Layout is lazy so the pre-login entry doesn't drag in its import graph — notably
// framer-motion (~40 KB gz) via PageTransition. It only renders behind RequireAuth.
const Layout = lazy(() => import("./components/Layout"));
const PortalApp = lazy(() => import("./portal/PortalApp"));
// Login + Setup stay eager — they're the pre-auth entry points and must paint instantly
// with no chunk flash. Everything behind auth is lazy so each route (and the heavy chart
// libs) splits into its own chunk, keeping the initial bundle small.
import Login from "./pages/Login";
import Setup from "./pages/Setup";
const Dashboard = lazy(() => import("./pages/Dashboard"));
const Panels = lazy(() => import("./pages/Panels"));
const Resellers = lazy(() => import("./pages/resellers"));
const Invoices = lazy(() => import("./pages/Invoices"));
const Payments = lazy(() => import("./pages/Payments"));
const Debts = lazy(() => import("./pages/Debts"));
const Sales = lazy(() => import("./pages/Sales"));
const Followups = lazy(() => import("./pages/Followups"));
const StorefrontAnalytics = lazy(() => import("./pages/StorefrontAnalytics"));
const FinancialHistory = lazy(() => import("./pages/FinancialHistory"));
const Logs = lazy(() => import("./pages/Logs"));
const Broadcast = lazy(() => import("./pages/Broadcast"));
const AccountBackup = lazy(() => import("./pages/AccountBackup"));
const Help = lazy(() => import("./pages/Help"));
const Settings = lazy(() => import("./pages/Settings"));
const Tools = lazy(() => import("./pages/Tools"));
import { ReactNode } from "react";

function RequireAuth({ children }: { children: ReactNode }) {
  const { authed, loading, unavailable, retry } = useAuth();
  if (unavailable) return <Alert severity="warning" action={<Button onClick={retry}>تلاش مجدد</Button>}>بررسی نشست در حال حاضر ممکن نیست.</Alert>;
  if (loading)
    return (
      <Box sx={{ display: "grid", placeItems: "center", height: "100vh" }}>
        <CircularProgress />
      </Box>
    );
  if (!authed) return <Navigate to="/login" replace />;
  return <>{children}</>;
}

function Spinner() {
  return (
    <Box sx={{ display: "grid", placeItems: "center", height: "100vh" }}>
      <CircularProgress />
    </Box>
  );
}

export default function App() {
  const location = useLocation();
  // The reseller portal is a fully independent site (own auth + token). It must NOT be gated
  // by the owner's first-run setup wizard, so short-circuit before any owner-setup logic.
  const isPortal = location.pathname.startsWith("/portal");

  // Gate everything on the one-time setup state. Until the owner completes setup,
  // the wizard is shown for ANY path; afterwards it's never shown again.
  // setup_done is one-way (false → true, never back), so once observed true it's cached in
  // localStorage and the app paints immediately on later visits instead of blocking first
  // render on a network round trip. The status is still fetched in the background to keep
  // the cache honest (e.g. a restored-to-fresh install clears it).
  const [setupDone, setSetupDone] = useState<boolean | null>(() =>
    localStorage.getItem("setup_done") === "1" ? true : null
  );

  useEffect(() => {
    if (isPortal) return; // portal doesn't need the owner setup status
    let cancelled = false;
    // Retry a few times on transient errors so a brief backend hiccup on a fresh
    // install doesn't skip the setup wizard and strand the user on a login they can't use.
    const attempt = (n: number) => {
      getSetupStatus()
        .then((s) => {
          if (cancelled) return;
          if (s.setup_done) localStorage.setItem("setup_done", "1");
          else localStorage.removeItem("setup_done");
          setSetupDone(s.setup_done);
        })
        .catch(() => {
          if (cancelled) return;
          if (n > 0) setTimeout(() => attempt(n - 1), 1500);
          else setSetupDone((cur) => (cur === null ? true : cur)); // give up → show login
        });
    };
    attempt(4);
    return () => { cancelled = true; };
  }, [isPortal]);

  if (isPortal)
    return (
      <Suspense fallback={<Spinner />}>
        <PortalApp />
      </Suspense>
    );

  if (setupDone === null) return <Spinner />;
  if (!setupDone) return <Setup onDone={() => setSetupDone(true)} />;

  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route
        element={
          <RequireAuth>
            <Suspense fallback={<Spinner />}>
              <Layout />
            </Suspense>
          </RequireAuth>
        }
      >
        <Route path="/" element={<Dashboard />} />
        <Route path="/panels" element={<Panels />} />
        <Route path="/resellers" element={<Resellers />} />
        <Route path="/invoices" element={<Invoices />} />
        <Route path="/payments" element={<Payments />} />
        <Route path="/debts" element={<Debts />} />
        <Route path="/sales" element={<Sales />} />
        <Route path="/followups" element={<Followups />} />
        <Route path="/storefront-analytics" element={<StorefrontAnalytics />} />
        <Route path="/financial-history" element={<FinancialHistory />} />
        <Route path="/broadcast" element={<Broadcast />} />
        <Route path="/logs" element={<Logs />} />
        <Route path="/account" element={<AccountBackup />} />
        <Route path="/help" element={<Help />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/tools" element={<Tools />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}
