import { alpha, type Theme } from "@mui/material/styles";
import { CHROME_BLUR, CHROME_SIDEBAR_BG, CHROME_SIDEBAR_BORDER, SIDEBAR_WIDTH } from "../themeTokens";

const gutter = { xs: "10px", md: "16px" };
const top = "calc(var(--shell-gap) + env(safe-area-inset-top))";
const bottom = "calc(var(--shell-gap) + env(safe-area-inset-bottom))";
const menuHeight = `calc(100dvh - ${top} - ${bottom})`;
export const bottomBarHeight = 60;

// Drawer is portalled to body and needs its own copy of the gutter.
export const shellSx = {
  "--shell-gap": gutter,
  "--header-height": { xs: "56px", sm: "64px" },
  "--below-header": `calc(${top} + var(--header-height) + var(--shell-gap))`,
  display: "flex", minHeight: "100dvh", gap: "var(--shell-gap)",
  pt: top, pb: bottom,
  px: "calc(var(--shell-gap) + max(env(safe-area-inset-left), env(safe-area-inset-right)))",
} as const;

export const surfaceSx = ({ palette }: Theme) => ({
  borderRadius: "18px",
  border: `1px solid ${CHROME_SIDEBAR_BORDER[palette.mode]}`,
  boxShadow: palette.mode === "dark"
    ? "0 8px 24px -12px rgba(0,0,0,.65), inset 0 1px 0 rgba(255,255,255,.14)"
    : "0 6px 22px -10px rgba(0,0,0,.18), inset 0 1px 0 rgba(255,255,255,.96)",
});

const menuSx = {
  width: SIDEBAR_WIDTH, top, height: menuHeight, backgroundImage: "none",
  borderRadius: "24px", overflow: "hidden",
} as const;

export const desktopSidebarSx = {
  ...menuSx,
  flexShrink: 0, position: "sticky", alignSelf: "flex-start",
  backdropFilter: CHROME_BLUR, WebkitBackdropFilter: CHROME_BLUR,
  backgroundColor: (t: Theme) => CHROME_SIDEBAR_BG[t.palette.mode],
} as const;

export const sidebarDrawerSx = {
  "--shell-gap": gutter,
  "& .MuiDrawer-paper": {
    ...menuSx,
    insetInlineStart: "calc(var(--shell-gap) + env(safe-area-inset-right))",
    maxWidth: "calc(100% - 2 * var(--shell-gap) - env(safe-area-inset-left) - env(safe-area-inset-right))",
  },
} as const;

export const sidebarContentSx = {
  position: "relative",
  zIndex: 1,
  display: "flex",
  flexDirection: "column",
  height: "100%",
  "& > :not(.MuiList-root)": { flexShrink: 0 },
} as const;

export const sidebarListSx = {
  py: 1,
  flex: "1 1 auto",
  minHeight: 0,
  overflowX: "hidden",
  overflowY: "auto",
  overscrollBehaviorY: "contain",
} as const;

export const mainSx = {
  flexGrow: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: "var(--shell-gap)",
} as const;

export const adminMainSx = {
  ...mainSx,
  pb: { xs: `calc(${bottomBarHeight}px + var(--shell-gap))`, md: 0 },
} as const;

export const headerSx = {
  top,
  "& .MuiToolbar-root": { minHeight: "calc(var(--header-height) - 2px)" },
} as const;

export const contentSx = (t: Theme) => ({
  ...surfaceSx(t),
  borderRadius: { xs: "18px", md: "24px" },
  backgroundColor: alpha(t.palette.background.paper, t.palette.mode === "dark" ? 0.48 : 0.55),
  display: "flex", flexDirection: "column", flexGrow: 1, minWidth: 0,
  p: { xs: 1, md: 2 },
});

export const bottomBarSx = {
  position: "fixed", bottom,
  insetInline: "calc(var(--shell-gap) + max(env(safe-area-inset-left), env(safe-area-inset-right)))",
  height: bottomBarHeight,
} as const;
