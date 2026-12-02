"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Badge, Card, ErrorNote, Field, Loading, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inrShort, num } from "@/lib/format";

type Lot = {
  client_id: number; client: string | null; scheme: string; folio_no: string; buy_date: string; unlock_date: string;
  days_left: number; locked: boolean; units: number; cost: number; value: number; gain: number;
};
type Closed = {
  client_id: number; client: string | null; scheme: string; folio_no: string; maturity_date: string | null;
  days_left: number | null; units: number; cost: number; value: number; gain: number;
};
type Maturity = {
  as_on: string;
  elss: { rows: Lot[]; locked_value: number; free_value: number; total_value: number };
  closed_ended: Closed[];
};

const lotColumns: Column<Lot>[] = [
  clientCol<Lot>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio" },
  dateCol<Lot>("buy_date", "Bought"),
  dateCol<Lot>("unlock_date", "Unlocks"),
  { key: "locked", label: "Lock-in", value: (r) => (r.locked ? "Locked" : "Free"), render: (r) => <Badge tone={r.locked ? "amber" : "green"}>{r.locked ? "Locked" : "Free"}</Badge> },
  { key: "days_left", label: "Days left", align: "right", render: (r) => (r.locked ? r.days_left : "–") },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  moneyCol<Lot>("cost", "Cost"),
  moneyCol<Lot>("value", "Value now"),
  moneyCol<Lot>("gain", "Gain", { signed: true }),
];

const closedColumns: Column<Closed>[] = [
  clientCol<Closed>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio" },
  dateCol<Closed>("maturity_date", "Matures"),
  { key: "days_left", label: "Days left", align: "right" },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  moneyCol<Closed>("cost", "Cost"),
  moneyCol<Closed>("value", "Value now"),
  moneyCol<Closed>("gain", "Gain", { signed: true }),
];

export default function MaturityPage() {
  const scope = useReportScope();
  const [days, setDays] = useState("");
  const { data, error, isLoading } = useQuery({
    queryKey: ["reports", "maturity", ...scope.key, days],
    queryFn: () => api.get<Maturity>("/reports/maturity", { ...scope.params, days: days || null }),
  });
  const shown = data?.elss.rows ?? [];

  return (
    <>
      <PageHeader title="Maturity report" hint={`ELSS lock-in and closed-ended schemes${data ? `, as on ${fmtDate(data.as_on)}` : ""}`} />
      <ScopeBar>
        <Field label="Show">
          <Select
            aria-label="Period"
            className="w-56"
            value={days}
            onChange={(e) => setDays(e.target.value)}
            options={[{ value: "", label: "Everything held" }, ...[30, 60, 90, 180, 365].map((d) => ({ value: d, label: `Unlocking or maturing in ${d} days` }))]}
          />
        </Field>
      </ScopeBar>
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            <Stat label="ELSS value held" value={inrShort(data.elss.total_value)} sub="All ELSS lots" />
            <Stat label="Still locked" value={inrShort(data.elss.locked_value)} sub="Bought in the last 3 years" />
            <Stat label="Free to redeem" value={inrShort(data.elss.free_value)} sub="Lock-in over" />
            <Stat
              label={days ? `Unlocking in ${days} days` : "Lots listed"}
              value={days ? inrShort(shown.reduce((a, r) => a + r.value, 0)) : shown.length}
              sub={days ? `${shown.length} lots` : `${shown.filter((r) => r.locked).length} locked`}
            />
          </StatGrid>
          <Card title="ELSS lock-in, lot by lot" className="mb-5">
            <DataTable
              rows={shown}
              columns={lotColumns}
              rowKey={(r, i) => `${r.folio_no}-${r.buy_date}-${i}`}
              exportName="elss-lock-in"
              searchable
              initialSort={{ key: "unlock_date" }}
              empty={days ? `No ELSS lot unlocks in the next ${days} days.` : "No ELSS units held."}
            />
            <p className="mt-3 text-xs text-muted">
              Each purchase or SIP instalment is its own lot and unlocks three years after its date. The first three cards always cover
              every ELSS lot held, whatever the period chosen.
            </p>
          </Card>
          <Card title="Closed-ended schemes held">
            <DataTable
              rows={data.closed_ended}
              columns={closedColumns}
              rowKey={(r, i) => `${r.folio_no}-${i}`}
              exportName="closed-ended-maturity"
              empty={days ? `No closed-ended scheme matures in the next ${days} days.` : "No closed-ended scheme is held."}
            />
          </Card>
        </>
      )}
    </>
  );
}
