import { SIDEBAR_WIDTH } from "../themeTokens";

export const desktopSidebarSx = {
  width: SIDEBAR_WIDTH,
  flexShrink: 0,
  position: "sticky",
  top: 0,
  alignSelf: "flex-start",
  height: "100dvh",
} as const;

export const sidebarDrawerSx = {
  "& .MuiDrawer-paper": {
    width: SIDEBAR_WIDTH,
    maxWidth: "100%",
    height: "100dvh",
    overflow: "hidden",
  },
} as const;

export const sidebarContentSx = {
  position: "relative",
  zIndex: 1,
  display: "flex",
  flexDirection: "column",
  height: "100%",
  pt: "env(safe-area-inset-top)",
  pb: "env(safe-area-inset-bottom)",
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
