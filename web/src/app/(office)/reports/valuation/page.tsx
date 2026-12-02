"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Donut } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Card, ErrorNote, Field, Input, Loading, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, num, pct, today, tone } from "@/lib/format";
import type { HoldingRow } from "../types";

type Summary = {
  as_on: string; cost: number; value: number; gain: number; abs_return: number | null; xirr: number | null;
  holdings: number; clients: number; by_category: { name: string; value: number }[]; by_amc: { name: string; value: number }[];
};

const columns: Column<HoldingRow>[] = [
  clientCol<HoldingRow>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio" },
  { key: "category", label: "Category" },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  { key: "avg_cost", label: "Avg cost", align: "right", render: (r) => num(r.avg_cost, 4) },
  moneyCol<HoldingRow>("cost", "Cost"),
  { key: "nav", label: "NAV", align: "right", render: (r) => num(r.nav, 4) },
  { key: "nav_date", label: "NAV date", render: (r) => fmtDate(r.nav_date), className: "whitespace-nowrap" },
  moneyCol<HoldingRow>("value", "Value"),
  moneyCol<HoldingRow>("gain", "Gain", { signed: true }),
  {
    key: "abs_return", label: "Abs. return", align: "right",
    render: (r) => <span className={tone(r.abs_return)}>{pct(r.abs_return)}</span>,
    total: (rows) => {
      const cost = rows.reduce((a, r) => a + r.cost, 0);
      return cost ? pct((rows.reduce((a, r) => a + r.gain, 0) / cost) * 100) : "";
    },
  },
  { key: "xirr", label: "XIRR", align: "right", render: (r) => <span className={tone(r.xirr)}>{pct(r.xirr)}</span> },
];

export default function ValuationPage() {
  const scope = useReportScope();
  const [asOn, setAsOn] = useState("");
  const params = { ...scope.params, as_on: asOn || null };
  const holdings = useQuery({
    queryKey: ["portfolio", "holdings", ...scope.key, asOn],
    queryFn: () => api.get<HoldingRow[]>("/portfolio/holdings", params),
  });
  const summary = useQuery({
    queryKey: ["portfolio", "summary", ...scope.key, asOn],
    queryFn: () => api.get<Summary>("/portfolio/summary", params),
  });
  const s = summary.data;

  return (
    <>
      <PageHeader title="Valuation report" hint={`Unrealised position of every holding${s ? `, as on ${fmtDate(s.as_on)}` : ""}`} />
      <ScopeBar>
        <Field label="As on" hint="Blank means today">
          <Input type="date" aria-label="As on date" max={today()} value={asOn} onChange={(e) => setAsOn(e.target.value)} className="w-44" />
        </Field>
      </ScopeBar>
      <ErrorNote error={holdings.error ?? summary.error} />
      {holdings.isLoading || summary.isLoading ? (
        <Loading />
      ) : (
        s && holdings.data && (
          <>
            <StatGrid>
              <Stat label="Current value" value={inrShort(s.value)} sub={inr(s.value)} />
              <Stat label="Cost of units held" value={inrShort(s.cost)} sub={`${s.holdings} holdings · ${s.clients} investors`} />
              <Stat label="Unrealised gain" value={inrShort(s.gain)} tone={tone(s.gain)} sub={`Absolute ${pct(s.abs_return)}`} />
              <Stat label="XIRR" value={pct(s.xirr)} tone={tone(s.xirr)} sub="Money-weighted, a year" />
            </StatGrid>
            <div className="mb-5 grid gap-4 lg:grid-cols-2">
              <Card title="By category">
                <Donut data={s.by_category} />
              </Card>
              <Card title="By fund house">
                <Donut data={[...s.by_amc.slice(0, 7), { name: "Others", value: s.by_amc.slice(7).reduce((a, r) => a + r.value, 0) }]} />
              </Card>
            </div>
            <DataTable
              rows={holdings.data}
              columns={columns}
              rowKey={(r) => `${r.folio_id}-${r.scheme_id}`}
              exportName={`valuation-${s.as_on}`}
              searchable
              initialSort={{ key: "value", desc: true }}
              empty="No holdings for this selection."
            />
            <p className="mt-3 text-xs text-muted">
              XIRR counts every purchase, redemption and dividend of the holding, including units already sold. A past &ldquo;as on&rdquo; date
              values the units held that day at the NAV of that day.
            </p>
          </>
        )
      )}
    </>
  );
}
