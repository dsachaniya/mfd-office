"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Badge, ErrorNote, Loading, Notice, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, num, tone } from "@/lib/format";
import { HeldSelect } from "../tax-parts";
import type { Held, TaxFields, UnrealisedPart } from "../types";

type LotRow = TaxFields & {
  client_id: number; client: string | null; scheme: string; category: string; folio_no: string; buy_date: string;
  days_held: number; units: number; buy_nav: number; nav: number; cost: number; value: number; gain: number;
  term: "short" | "long"; asset: "equity" | "other"; elss: boolean; locked: boolean; unlock_date: string | null;
};
type Notional = {
  as_on: string;
  rows: LotRow[];
  disclaimer: string;
  summary: {
    equity_short: number; equity_long: number; other_short: number; other_long: number; short: number; long: number;
    cost: number; value: number; gain: number; taxable_gain: number;
    elss_locked: UnrealisedPart; elss_free: UnrealisedPart; not_elss: UnrealisedPart;
  };
};

const columns: Column<LotRow>[] = [
  clientCol<LotRow>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio" },
  dateCol<LotRow>("buy_date", "Bought"),
  { key: "days_held", label: "Days held", align: "right" },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  { key: "buy_nav", label: "Buy NAV", align: "right", render: (r) => num(r.buy_nav, 4) },
  { key: "nav", label: "NAV now", align: "right", render: (r) => num(r.nav, 4) },
  moneyCol<LotRow>("cost", "Cost"),
  moneyCol<LotRow>("value", "Value today"),
  moneyCol<LotRow>("gain", "Notional gain", { signed: true }),
  moneyCol<LotRow>("taxable_gain", "Taxable if sold", { signed: true }),
  { key: "term", label: "Term if sold today", value: (r) => (r.term === "long" ? "Long term" : "Short term"), render: (r) => <Badge tone={r.term === "long" ? "blue" : "amber"}>{r.term === "long" ? "Long term" : "Short term"}</Badge> },
  { key: "asset", label: "Taxed as", value: (r) => (r.asset === "equity" ? "Equity" : "Non-equity") },
  {
    key: "locked",
    label: "ELSS",
    value: (r) => (r.elss ? (r.locked ? `Locked till ${r.unlock_date}` : "Free") : ""),
    render: (r) => (r.elss ? <Badge tone={r.locked ? "amber" : "green"}>{r.locked ? `Locked till ${fmtDate(r.unlock_date)}` : "Free"}</Badge> : "–"),
  },
];

export default function NotionalGainsPage() {
  const scope = useReportScope();
  const [held, setHeld] = useState<Held>("agent");
  const { data, error, isLoading } = useQuery({
    queryKey: ["reports", "notional-gains", ...scope.key, held],
    queryFn: () => api.get<Notional>("/reports/notional-gains", { ...scope.params, held }),
  });
  const s = data?.summary;

  return (
    <>
      <PageHeader title="Notional capital gains" hint={`What would be realised if every unit held were sold${data ? ` on ${fmtDate(data.as_on)}` : " today"}`} />
      <ScopeBar>
        <HeldSelect value={held} onChange={setHeld} />
      </ScopeBar>
      <Notice>
        Nothing here has been sold. Each purchase lot is valued at the latest NAV and its term is judged as of today, by the same rules as the
        capital gains report; equity units bought on or before 31 Jan 2018 are grandfathered in the taxable figure. ELSS units stay locked for
        three years from each purchase. Exit loads and taxes are not deducted. Not tax advice.
      </Notice>
      <ErrorNote error={error} />
      {isLoading || !data || !s ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            <Stat label="Short-term gain" value={inrShort(s.short)} tone={tone(s.short)} sub={`Equity ${inr(s.equity_short)} · other ${inr(s.other_short)}`} />
            <Stat label="Long-term gain" value={inrShort(s.long)} tone={tone(s.long)} sub={`Equity ${inr(s.equity_long)} · other ${inr(s.other_long)}`} />
            <Stat label="Total notional gain" value={inrShort(s.gain)} tone={tone(s.gain)} sub={`${data.rows.length} open lots`} />
            <Stat label="Value today" value={inrShort(s.value)} sub={`Cost ${inrShort(s.cost)}`} />
            <Stat label="ELSS locked in" value={inrShort(s.elss_locked.value)} sub={`Gain ${inr(s.elss_locked.gain)} · ${s.elss_locked.lots} lots`} />
            <Stat label="ELSS free to sell" value={inrShort(s.elss_free.value)} sub={`Gain ${inr(s.elss_free.gain)} · ${s.elss_free.lots} lots`} />
            <Stat label="Other funds" value={inrShort(s.not_elss.value)} sub={`Short ${inr(s.not_elss.short)} · long ${inr(s.not_elss.long)}`} />
            <Stat label="Taxable if all sold" value={inrShort(s.taxable_gain)} tone={tone(s.taxable_gain)} sub="After grandfathering" />
          </StatGrid>
          <DataTable
            rows={data.rows}
            columns={columns}
            rowKey={(r, i) => `${r.folio_no}-${r.buy_date}-${i}`}
            exportName="notional-capital-gains"
            searchable
            empty="No units are held for this selection."
          />
        </>
      )}
    </>
  );
}
