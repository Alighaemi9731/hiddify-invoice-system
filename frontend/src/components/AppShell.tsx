import { Suspense, useEffect, useRef, useState, type ReactNode } from "react";
import { Outlet, useLocation, useNavigate } from "react-router-dom";
import {
  AppBar, Box, CircularProgress, Drawer, IconButton, List, ListItemButton,
  ListItemIcon, ListItemText, Toolbar, Tooltip, Typography, useMediaQuery,
} from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import ReceiptLongIcon from "@mui/icons-material/esm/ReceiptLong";
import CloseIcon from "@mui/icons-material/esm/Close";
import LogoutIcon from "@mui/icons-material/esm/Logout";
import MenuIcon from "@mui/icons-material/esm/Menu";
import DarkModeIcon from "@mui/icons-material/esm/DarkModeOutlined";
import LightModeIcon from "@mui/icons-material/esm/LightModeOutlined";
import { useColorMode } from "../colorMode";
import { useResponsiveTableLabels } from "../responsive";
import { GLOSS_NAV_CHIP, GLOSS_NAV_SELECTED, SIDEBAR_AMBIENT } from "../themeTokens";
import BottomNav from "./BottomNav";
import ErrorBoundary from "./ErrorBoundary";
import { PageTransition } from "./motion";
import {
  bottomBarHeight, contentSx, desktopSidebarSx, headerSx, shellSx,
  sidebarDrawerSx, sidebarListSx, surfaceSx,
} from "./sidebarStyles";

interface Destination {
  to: string;
  label: string;
  icon: ReactNode;
  color: string;
  group?: string;
}

interface Props {
  area: "admin" | "portal";
  items: Destination[];
  account: string;
  onLogout: () => void;
  version?: string;
  actions?: ReactNode;
}

export default function AppShell({ area, items, account, onLogout, version, actions }: Props) {
  const theme = useTheme();
  const desktop = useMediaQuery(theme.breakpoints.up("md"));
  const [open, setOpen] = useState(false);
  const { mode, toggle } = useColorMode();
  const { pathname } = useLocation();
  const navigate = useNavigate();
  useResponsiveTableLabels();

  const admin = area === "admin";
  const dark = theme.palette.mode === "dark";
  const current = items.find(({ to }, index) =>
    pathname === to || (index > 0 && pathname.startsWith(`${to}/`))
  );
  const id = `${area}-navigation`;
  const modeLabel = mode === "dark" ? "حالت روشن" : "حالت تیره";
  const showBottomBar = admin && !desktop;

  // Only scroll the menu. A deep link must not move the document or its table.
  const listRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!desktop && !open) return;
    const list = listRef.current;
    const active = list?.querySelector('[aria-current="page"]');
    if (!list || !active) return;
    const bounds = list.getBoundingClientRect();
    const row = active.getBoundingClientRect();
    if (row.top < bounds.top || row.bottom > bounds.bottom) {
      list.scrollTop += row.top - bounds.top - (bounds.height - row.height) / 2;
    }
  }, [desktop, open, current]);

  const menu = (
    <Box component="nav" id={id} aria-label={admin ? "منوی مدیریت" : "منوی نمایندگان"}
      sx={{
        height: "100%", display: "flex", flexDirection: "column",
        backgroundImage: SIDEBAR_AMBIENT[theme.palette.mode],
      }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1.25, p: 2, flexShrink: 0 }}>
        <Box sx={{
          width: 40, height: 40, borderRadius: "14px", flexShrink: 0, color: "#fff",
          display: "grid", placeItems: "center",
          background: "linear-gradient(145deg, #5ab5ff 0%, #0071e3 100%)",
          boxShadow: "0 6px 18px -6px rgba(0,113,227,.55), inset 0 1.5px 0 rgba(255,255,255,.40)",
        }}>
          <ReceiptLongIcon />
        </Box>
        <Typography variant="subtitle1" sx={{ fontWeight: 800, flexGrow: 1 }}>
          {admin ? "سامانه فاکتور" : "پنلِ نماینده"}
        </Typography>
        {!desktop && (
          <IconButton aria-label="بستن منو" onClick={() => setOpen(false)}><CloseIcon /></IconButton>
        )}
      </Box>

      <List component="div" ref={listRef} sx={sidebarListSx}>
        {items.map((item, index) => {
          const selected = current === item;
          return (
            <Box key={item.to}>
              {item.group && (
                <Typography component="div" variant="caption" color="text.secondary"
                  sx={{ px: 1.5, pt: index ? 1.75 : 0, pb: 0.5, fontWeight: 700 }}>
                  {item.group}
                </Typography>
              )}
              <ListItemButton selected={selected} aria-current={selected ? "page" : undefined}
                onClick={() => { navigate(item.to); setOpen(false); }}
                sx={{
                  borderRadius: "14px", minHeight: 44, px: 1.5, py: 0.5,
                  color: "text.primary", border: "1px solid transparent",
                  "&:hover:not(.Mui-selected)": {
                    bgcolor: dark ? "rgba(255,255,255,.05)" : "rgba(255,255,255,.38)",
                  },
                  "&.Mui-selected": {
                    bgcolor: dark ? "rgba(255,255,255,.07)" : "rgba(255,255,255,.60)",
                    backgroundImage: GLOSS_NAV_SELECTED,
                    borderColor: dark ? "rgba(255,255,255,.10)" : "rgba(255,255,255,.78)",
                    boxShadow: dark
                      ? "inset 0 1px 0 rgba(255,255,255,.14), 0 2px 12px -6px rgba(0,0,0,.45)"
                      : "inset 0 1px 0 rgba(255,255,255,.96), 0 2px 12px -6px rgba(0,0,0,.18)",
                    "&:hover": { bgcolor: dark ? "rgba(255,255,255,.10)" : "rgba(255,255,255,.76)" },
                  },
                }}>
                <ListItemIcon sx={{ minWidth: 34, color: selected ? "primary.main" : "inherit", "& svg": { fontSize: 19 } }}>
                  {item.icon}
                </ListItemIcon>
                <ListItemText primary={item.label}
                  primaryTypographyProps={{ fontWeight: selected ? 750 : 500, fontSize: 14.5 }} />
                {selected && <Box sx={{ width: 6, height: 6, borderRadius: "50%", bgcolor: "primary.main" }} />}
              </ListItemButton>
            </Box>
          );
        })}
      </List>

      <Box sx={{
        flexShrink: 0, display: "flex", alignItems: "center", gap: 1.25, mx: 1.75, mt: 1,
        py: 1.5, borderTop: "1px solid", borderColor: "divider",
      }}>
        <Box aria-hidden sx={{
          display: "grid", placeItems: "center", borderRadius: "50%", width: 38, height: 38,
          bgcolor: "action.selected", fontWeight: 700,
        }}>
          {Array.from(account.trim())[0]?.toUpperCase()}
        </Box>
        <Box sx={{ minWidth: 0, flex: 1 }}>
          <Typography noWrap title={account} variant="body2" fontWeight={700}><bdi>{account}</bdi></Typography>
          <Typography variant="caption" color="text.secondary">
            {admin ? "مدیریت نمایندگان" : "مدیریت فروش و فاکتورها"}
            {version && <> · <bdi dir="ltr">v{version}</bdi></>}
          </Typography>
        </Box>
        <Tooltip title="خروج">
          <IconButton aria-label="خروج" onClick={onLogout} sx={{ "&:hover": { color: "error.main" } }}>
            <LogoutIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      </Box>
    </Box>
  );

  return (
    <Box sx={shellSx}>
      {desktop ? (
        <Box sx={[surfaceSx, desktopSidebarSx]}>{menu}</Box>
      ) : (
        <Drawer variant="temporary" anchor="right" open={open} onClose={() => setOpen(false)}
          ModalProps={{ keepMounted: true }} sx={sidebarDrawerSx} PaperProps={{ sx: surfaceSx }}>
          {menu}
        </Drawer>
      )}

      <Box component="main" sx={{
        flexGrow: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: "var(--shell-gap)",
        pb: showBottomBar ? `calc(${bottomBarHeight}px + var(--shell-gap))` : 0,
      }}>
        <AppBar position="sticky" elevation={0} color="transparent" sx={[surfaceSx, headerSx]}>
          <Toolbar sx={{ gap: 1, px: { xs: 1, md: 2 } }}>
            {!desktop ? (
              <IconButton onClick={() => setOpen(true)} aria-label="باز کردن منو" aria-expanded={open} aria-controls={id}>
                <MenuIcon />
              </IconButton>
            ) : current && (
              <Box sx={{
                width: 34, height: 34, display: "grid", placeItems: "center", borderRadius: "14px",
                bgcolor: alpha(current.color, dark ? 0.22 : 0.14), color: current.color,
                backgroundImage: GLOSS_NAV_CHIP, "& svg": { fontSize: 19 },
              }}>
                {current.icon}
              </Box>
            )}
            <Typography variant="h6" component="h1" noWrap sx={{ flexGrow: 1, fontWeight: 800, minWidth: 0 }}>
              {current?.label}
            </Typography>
            {actions}
            <Tooltip title={modeLabel}>
              <IconButton onClick={toggle} aria-label={modeLabel}>
                {mode === "dark" ? <LightModeIcon /> : <DarkModeIcon />}
              </IconButton>
            </Tooltip>
          </Toolbar>
        </AppBar>

        <Box sx={contentSx}>
          <ErrorBoundary>
            <Suspense fallback={<Box sx={{ display: "grid", placeItems: "center", py: 12 }}><CircularProgress /></Box>}>
              <PageTransition fill={admin}>
                <Outlet />
              </PageTransition>
            </Suspense>
          </ErrorBoundary>
        </Box>
      </Box>
      {showBottomBar && <BottomNav onMore={() => setOpen(true)} />}
    </Box>
  );
}
