import type { ReactNode } from "react";
import { TableContainer } from "@mui/material";

// Apply this to the page and table card so the table receives the space left by the controls.
export const tablePageSx = {
  display: { md: "flex" },
  flexDirection: "column",
  flexGrow: 1,
  minWidth: 0,
} as const;

export function TableScrollArea({ label, children }: { label: string; children: ReactNode }) {
  return (
    <TableContainer
      role="region"
      aria-label={label}
      tabIndex={0}
      sx={{
        flex: { md: "1 0 0" },
        minHeight: { md: "10rem" },
        // Rows must not contribute to the page's intrinsic height on desktop. A short
        // viewport can still scroll the page if the controls and minimum table don't fit.
        contain: { md: "size" },
        overscrollBehaviorX: "contain",
        "&:focus-visible": { outlineOffset: -2 },
      }}
    >
      {children}
    </TableContainer>
  );
}
