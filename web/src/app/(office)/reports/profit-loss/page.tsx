"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Card, ErrorNote, Loading, PageHeader, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { inrShort, num, pct, tone } from "@/lib/format";
import type { HoldingRow } from "../types";

type SchemeRow = { scheme_id: number; scheme: string; category: string; folios: number; investors: number; units: number; cost: number; value: number; gain: number; abs_return: number | null };
type View = "folio" | "scheme";

const returnCol = <T extends { cost: number; gain: number; abs_return: number | null }>(): Column<T> => ({
  key: "abs_return",
  label: "Abs. return",
  align: "right",
  render: (r) => <span className={tone(r.abs_return)}>{pct(r.abs_return)}</span>,
  total: (rows) => {
    const cost = rows.reduce((a, r) => a + r.cost, 0);
    return cost ? pct((rows.reduce((a, r) => a + r.gain, 0) / cost) * 100) : "";
  },
});

const folioColumns: Column<HoldingRow>[] = [
  clientCol<HoldingRow>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio" },
  { key: "category", label: "Category" },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  moneyCol<HoldingRow>("cost", "Cost"),
  moneyCol<HoldingRow>("value", "Value"),
  moneyCol<HoldingRow>("gain", "Gain / loss", { signed: true }),
  returnCol<HoldingRow>(),
  { key: "xirr", label: "XIRR", align: "right", render: (r) => <span className={tone(r.xirr)}>{pct(r.xirr)}</span> },
];

const schemeColumns: Column<SchemeRow>[] = [
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "category", label: "Category" },
  { key: "investors", label: "Investors", align: "right" },
  { key: "folios", label: "Folios", align: "right", total: true },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  moneyCol<SchemeRow>("cost", "Cost"),
  moneyCol<SchemeRow>("value", "Value"),
  moneyCol<SchemeRow>("gain", "Gain / loss", { signed: true }),
  returnCol<SchemeRow>(),
];

function byScheme(rows: HoldingRow[]): SchemeRow[] {
  const map = new Map<number, SchemeRow & { clients: Set<number> }>();
  for (const h of rows) {
    const s = map.get(h.scheme_id) ?? {
      scheme_id: h.scheme_id, scheme: h.scheme, category: h.category, folios: 0, investors: 0, units: 0, cost: 0, value: 0, gain: 0,
      abs_return: null, clients: new Set<number>(),
    };
    s.folios += 1;
    s.clients.add(h.client_id);
    s.units += h.units;
    s.cost += h.cost;
    s.value += h.value;
    s.gain += h.gain;
    map.set(h.scheme_id, s);
  }
  return [...map.values()].map(({ clients, ...s }) => ({ ...s, investors: clients.size, abs_return: s.cost ? (s.gain / s.cost) * 100 : null }));
}

const sum = (rows: { gain: number }[]) => rows.reduce((a, r) => a + r.gain, 0);

export default function ProfitLossPage() {
  const scope = useReportScope();
  const [view, setView] = useState<View>("folio");
  const { data, error, isLoading } = useQuery({
    queryKey: ["portfolio", "holdings", ...scope.key, ""],
    queryFn: () => api.get<HoldingRow[]>("/portfolio/holdings", scope.params),
  });
  const holdings = data ?? [];
  const schemes = byScheme(holdings);
  const list: { gain: number }[] = view === "folio" ? holdings : schemes;
  const up = list.filter((r) => r.gain >= 0);
  const down = list.filter((r) => r.gain < 0);
  const what = view === "folio" ? "folios" : "schemes";

  const table = (profit: boolean) => {
    const common = { searchable: true, initialSort: { key: "gain", desc: profit }, exportName: `${profit ? "profitable" : "loss-making"}-${what}` };
    const empty = profit ? `No ${what} in profit.` : `No ${what} at a loss.`;
    return view === "folio" ? (
      <DataTable {...common} rows={holdings.filter((r) => (profit ? r.gain >= 0 : r.gain < 0))} columns={folioColumns} rowKey={(r) => `${r.folio_id}-${r.scheme_id}`} empty={empty} />
    ) : (
      <DataTable {...common} rows={schemes.filter((r) => (profit ? r.gain >= 0 : r.gain < 0))} columns={schemeColumns} rowKey={(r) => r.scheme_id} empty={empty} />
    );
  };

  return (
    <>
      <PageHeader title="Profitable and loss-making folios" hint="Open holdings split by whether they are worth more than they cost" />
      <ScopeBar />
      <ErrorNote error={error} />
      {isLoading ? (
        <Loading />
      ) : (
        <>
          <Tabs value={view} onChange={setView} tabs={[{ value: "folio", label: "By folio and scheme" }, { value: "scheme", label: "Rolled up by scheme" }]} />
          <StatGrid>
            <Stat label={`In profit`} value={up.length} sub={`${what} · gain ${inrShort(sum(up))}`} tone="text-gain" />
            <Stat label={`At a loss`} value={down.length} sub={`${what} · loss ${inrShort(sum(down))}`} tone={down.length ? "text-loss" : ""} />
            <Stat label="Net unrealised gain" value={inrShort(sum(list))} tone={tone(sum(list))} />
            <Stat label="Share in profit" value={list.length ? pct((up.length / list.length) * 100, 1) : "–"} sub={`of ${list.length} ${what}`} />
          </StatGrid>
          <Card title={`In profit (${up.length})`} className="mb-5">
            {table(true)}
          </Card>
          <Card title={`At a loss (${down.length})`}>{table(false)}</Card>
          {view === "scheme" && (
            <p className="mt-3 text-xs text-muted">Rolled up, a scheme counts once: its folios in profit and at a loss are netted against each other.</p>
          )}
        </>
      )}
    </>
  );
}
