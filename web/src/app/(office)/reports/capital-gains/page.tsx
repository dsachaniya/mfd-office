"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Badge, Card, ErrorNote, Field, Loading, Notice, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, num, tone } from "@/lib/format";
import { DownloadLink, HeldSelect, Schedule112ATable, ScheduleCgTable } from "../tax-parts";
import type { CapitalGains, GainRow, GapRow, Held } from "../types";

type ClientSplit = CapitalGains["by_client"][number];

const gapColumns: Column<GapRow>[] = [
  clientCol<GapRow>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "isin", label: "ISIN", mobile: "hide" },
  { key: "folio_no", label: "Folio" },
  dateCol<GapRow>("date", "Sold"),
  { key: "type", label: "Type", value: (r) => r.type.replace(/_/g, " ") },
  { key: "units", label: "Units not explained", align: "right", render: (r) => num(r.units, 3) },
  moneyCol<GapRow>("sale_value", "Sale value left out"),
];

const columns: Column<GainRow>[] = [
  clientCol<GainRow>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio" },
  dateCol<GainRow>("buy_date", "Bought"),
  dateCol<GainRow>("sell_date", "Sold"),
  { key: "days_held", label: "Days held", align: "right" },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  moneyCol<GainRow>("cost", "Cost"),
  moneyCol<GainRow>("proceeds", "Sale value"),
  moneyCol<GainRow>("gain", "Gain", { signed: true }),
  {
    key: "cost_for_tax",
    label: "Cost for tax",
    align: "right",
    value: (r) => r.cost_for_tax,
    render: (r) => (
      <span title={r.grandfathered ? `Grandfathered: NAV ${num(r.fmv_nav, 4)} on 31 Jan 2018` : r.indexed ? "Indexed cost" : r.fmv_missing ? "No NAV on 31 Jan 2018 on file: actual cost used" : undefined}>
        {inr(r.cost_for_tax)}
        {r.grandfathered ? " ·G" : r.indexed ? " ·I" : r.fmv_missing ? " ·?" : ""}
      </span>
    ),
    total: true,
    format: inr,
  },
  moneyCol<GainRow>("taxable_gain", "Taxable gain", { signed: true }),
  { key: "term", label: "Term", value: (r) => (r.term === "long" ? "Long term" : "Short term"), render: (r) => <Badge tone={r.term === "long" ? "blue" : "amber"}>{r.term === "long" ? "Long term" : "Short term"}</Badge> },
  { key: "section", label: "Section", value: (r) => `${r.section} · ${r.rate}` },
];

const clientColumns: Column<ClientSplit>[] = [
  clientCol<ClientSplit>(),
  moneyCol<ClientSplit>("equity_short", "Equity STCG", { signed: true }),
  moneyCol<ClientSplit>("equity_long", "Equity LTCG", { signed: true }),
  moneyCol<ClientSplit>("other_short", "Non-equity STCG", { signed: true }),
  moneyCol<ClientSplit>("other_long", "Non-equity LTCG", { signed: true }),
  moneyCol<ClientSplit>("proceeds", "Sale value"),
  moneyCol<ClientSplit>("gain", "Total gain", { signed: true }),
  moneyCol<ClientSplit>("taxable_gain", "Taxable gain", { signed: true }),
  moneyCol<ClientSplit>("exemption_used", "112A exemption"),
  moneyCol<ClientSplit>("ltcg_112a_taxable", "112A above exemption", { signed: true }),
];

export default function CapitalGainsPage() {
  const scope = useReportScope();
  const [fy, setFy] = useState("");
  const [held, setHeld] = useState<Held>("agent");
  const params = { ...scope.params, fy: fy || null, held };
  const { data, error, isLoading } = useQuery({
    queryKey: ["reports", "capital-gains", ...scope.key, fy, held],
    queryFn: () => api.get<CapitalGains>("/reports/capital-gains", params),
  });
  const s = data?.summary;
  const t = data?.taxable;
  const cg = data?.schedule_cg;
  const gaps = data?.data_gaps ?? [];
  const gapMessages = new Set(gaps.map((g) => g.message));
  const unexplained = data?.unexplained;

  return (
    <>
      <PageHeader
        title="Capital gains (realised)"
        hint={data ? `Units sold between ${fmtDate(data.start)} and ${fmtDate(data.end)}, first in first out` : "Units sold in a financial year"}
      />
      <ScopeBar>
        <Field label="Financial year">
          <Select
            aria-label="Financial year"
            className="w-36"
            value={fy || data?.fy || ""}
            onChange={(e) => setFy(e.target.value)}
            options={(data?.years ?? (fy ? [fy] : [])).map((y) => ({ value: y, label: `FY ${y}` }))}
          />
        </Field>
        <HeldSelect value={held} onChange={setHeld} />
      </ScopeBar>
      <Notice>
        {data?.disclaimer ?? "A working statement, not tax advice."} Equity units bought on or before 31 Jan 2018 are grandfathered at their NAV on that
        day (marked G); other funds sold long term before 23 Jul 2024 use indexed cost (marked I).
      </Notice>
      <ErrorNote error={error} />
      {isLoading || !data || !s || !t || !cg ? (
        !error && <Loading />
      ) : (
        <>
          {data.warnings
            .filter((w) => !gapMessages.has(w))
            .map((w) => (
              <Notice key={w}>{w}</Notice>
            ))}
          {unexplained && unexplained.sales > 0 && (
            <Notice>
              {unexplained.sales === 1 ? "One sale" : `${unexplained.sales} sales`} took {num(unexplained.units, 3)} more units than the purchases on
              file explain, with {inr(unexplained.sale_value)} of sale value. Those units have no cost, so they are not in the gains, Schedule CG or
              Schedule 112A below; see &ldquo;Sales the history does not explain&rdquo;.
            </Notice>
          )}
          <StatGrid>
            <Stat label="Equity · short term (111A)" value={inr(t.equity_short)} tone={tone(t.equity_short)} />
            <Stat label="Equity · long term (112A)" value={inr(t.equity_long)} tone={tone(t.equity_long)} sub={`Before grandfathering ${inr(s.equity_long)}`} />
            <Stat label="Non-equity · short term" value={inr(t.other_short)} tone={tone(t.other_short)} />
            <Stat label="Non-equity · long term" value={inr(t.other_long)} tone={tone(t.other_long)} sub={`Before indexation ${inr(s.other_long)}`} />
            <Stat
              label="112A exemption used"
              value={inr(cg.exemption_used)}
              sub={cg.investors > 1 ? `Up to ${inr(cg.exemption_limit)} for each of ${cg.investors} investors` : `Limit ${inr(cg.exemption_limit)} a year`}
            />
            <Stat label="112A gain above the exemption" value={inr(cg.ltcg_112a_taxable)} tone={tone(cg.ltcg_112a_taxable)} />
            <Stat
              label="Sale value"
              value={inr(s.proceeds)}
              sub={unexplained?.sale_value ? `Cost ${inr(s.cost)} · ${inr(unexplained.sale_value)} more not explained` : `Cost ${inr(s.cost)}`}
            />
            <Stat
              label="Net realised gain"
              value={inr(s.gain)}
              tone={tone(s.gain)}
              sub={`${data.rows.length} lots sold · taxable before the 112A exemption ${inr(t.gain)}`}
            />
          </StatGrid>
          <Card title="Capital gains schedule" className="mb-5">
            <ScheduleCgTable lines={cg.lines} name={`schedule-cg-${data.fy}`} />
          </Card>
          <Card
            title="Schedule 112A"
            className="mb-5"
            action={
              scope.clientId ? (
                <div className="flex flex-wrap gap-2">
                  <DownloadLink path="/reports/schedule-112a.csv" params={params}>CSV for the return</DownloadLink>
                </div>
              ) : (
                <span className="text-xs text-muted">Choose one client to download the return&apos;s CSV</span>
              )
            }
          >
            <Schedule112ATable rows={data.schedule_112a} name={`schedule-112a-${data.fy}`} />
          </Card>
          {gaps.length > 0 && (
            <Card title="Sales the history does not explain" className="mb-5">
              <p className="mb-3 text-sm text-muted">
                Each sale took more units than the purchases on file add up to, so those units have no cost and no gain and are not in the schedules
                above. An earlier purchase or opening balance is probably missing: add it, or work these units out by hand before filing.
              </p>
              <DataTable
                rows={gaps}
                columns={gapColumns}
                rowKey={(r, i) => `${r.folio_no}-${r.scheme}-${r.date}-${i}`}
                exportName={`capital-gains-not-explained-${data.fy}`}
              />
            </Card>
          )}
          {data.by_client.length > 1 && (
            <Card title="By client" className="mb-5">
              <DataTable
                rows={data.by_client}
                columns={clientColumns}
                rowKey={(r) => r.client_id}
                exportName={`capital-gains-by-client-${data.fy}`}
                initialSort={{ key: "gain", desc: true }}
              />
            </Card>
          )}
          <DataTable
            rows={data.rows}
            columns={columns}
            rowKey={(r, i) => `${r.folio_no}-${r.buy_date}-${r.sell_date}-${i}`}
            exportName={`capital-gains-${data.fy}`}
            searchable
            empty={`Nothing was sold in FY ${data.fy} for this selection.`}
          />
        </>
      )}
    </>
  );
}
