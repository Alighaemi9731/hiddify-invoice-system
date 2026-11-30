import { useEffect, useState } from "react";
import {
  Box, Card, Chip, Stack, Table, TableBody, TableCell, TableHead,
  TableRow, TableSortLabel, Typography,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { getSales } from "../api/client";
import { currentPeriod } from "../components/StatCard";
import PeriodPicker from "../components/PeriodPicker";
import { TablePager } from "../components/TablePager";
import { fmtToman, fmtGb, fmtNum, INVOICE_STATUS_FA } from "../format";
import { DataState } from "../components/DataState";
import { TableScrollArea, tablePageSx } from "../components/TablePage";

const STATUS_COLOR: any = { draft: "default", sent: "info", paid: "success", overdue: "warning", enforced: "error", canceled: "default" };

export default function Sales() {
  const [period, setPeriod] = useState(currentPeriod());
  const [sort, setSort] = useState("amount");
  const [order, setOrder] = useState<"asc" | "desc">("desc");
  const { data = [], isLoading, isError, refetch } = useQuery({
    queryKey: ["sales", period, sort, order],
    queryFn: () => getSales({ period, sort, order }),
  });
  const total = data.reduce((s: number, r: any) => s + r.amount_toman, 0);
  const totalGb = data.reduce((s: number, r: any) => s + r.usage_gb, 0);
  const [page, setPage] = useState(0);
  const [rpp, setRpp] = useState(50);
  useEffect(() => setPage(0), [period, sort, order]);
  const paged = data.slice(page * rpp, page * rpp + rpp);

  const head = (id: string, label: string) => (
    <TableCell sortDirection={sort === id ? order : false}>
      <TableSortLabel active={sort === id} direction={sort === id ? order : "desc"}
        onClick={() => { setSort(id); setOrder(sort === id && order === "desc" ? "asc" : "desc"); }}>
        {label}
      </TableSortLabel>
    </TableCell>
  );

  return (
    <Box sx={tablePageSx}>
      <Stack direction="row" spacing={2} sx={{ mb: 2, flexWrap: "wrap", rowGap: 1 }} alignItems="center">
        <PeriodPicker value={period} onChange={setPeriod} />
        <Box sx={{ flexGrow: 1 }} />
        <Typography variant="body2" color="text.secondary">
          {fmtNum(data.length)} فاکتور — {fmtGb(totalGb)} — جمع {fmtToman(total)}
        </Typography>
      </Stack>
      <DataState isLoading={isLoading} isError={isError} onRetry={refetch}>
      <Card sx={tablePageSx}>
        <TableScrollArea label="فروش نمایندگان">
        <Table size="small" stickyHeader className="resp-table" sx={{ minWidth: { sm: 640 } }}>
          <TableHead>
            <TableRow>
              {head("name", "نماینده")}
              <TableCell>پنل</TableCell>
              {head("usage", "مصرف")}
              {head("amount", "مبلغ (تومان)")}
              <TableCell>وضعیت</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {paged.map((r: any) => (
              <TableRow key={r.invoice_id} hover>
                <TableCell>{r.reseller_name}</TableCell>
                <TableCell>{r.panel_key}</TableCell>
                <TableCell>{fmtGb(r.usage_gb)}</TableCell>
                <TableCell>{fmtToman(r.amount_toman)}</TableCell>
                <TableCell><Chip size="small" color={STATUS_COLOR[r.status]} label={INVOICE_STATUS_FA[r.status]} /></TableCell>
              </TableRow>
            ))}
            {data.length === 0 && <TableRow><TableCell colSpan={5} align="center" sx={{ py: 4, color: "text.secondary" }}>برای این دوره فروشی ثبت نشده است</TableCell></TableRow>}
          </TableBody>
        </Table>
        </TableScrollArea>
        <TablePager count={data.length} page={page} rpp={rpp} onPage={setPage}
          onRpp={(v) => { setRpp(v); setPage(0); }} />
      </Card>
      </DataState>
    </Box>
  );
}
