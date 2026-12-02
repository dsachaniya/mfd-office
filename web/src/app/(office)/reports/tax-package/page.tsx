"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { ScopeBar, useReportScope } from "@/components/report-scope";
import { Card, Empty, ErrorNote, Field, Loading, Notice, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, num, tone } from "@/lib/format";
import { DownloadLink, HeldSelect, Schedule112ATable, ScheduleCgTable } from "../tax-parts";
import type { GapRow, Held, TaxPackage } from "../types";

/** One investor's year for their return: the capital gains schedule, Schedule 112A and what is still held. */
export default function TaxPackagePage() {
  const scope = useReportScope();
  const [fy, setFy] = useState("");
  const [held, setHeld] = useState<Held>("all");
  // a return is one person's, so the package needs one client; the ARN switch does not apply
  const params = { client_id: scope.clientId, fy: fy || null, held };
  const { data, error, isLoading } = useQuery({
    queryKey: ["reports", "tax-package", scope.clientId, fy, held],
    queryFn: () => api.get<TaxPackage>("/reports/tax-package", params),
    enabled: scope.clientId != null,
  });
  const cg = data?.schedule_cg;
  const u = data?.unrealised;
  // each unexplained sale is also a warning; the notice below lists them once
  const gapMessages = new Set((data?.data_gaps ?? []).map((g) => g.message));
  const fileParams = { ...params, fy: data?.fy ?? params.fy };

  return (
    <>
      <PageHeader
        title="Tax package"
        hint={data ? `${data.client.name}${data.client.pan ? ` · PAN ${data.client.pan}` : ""} · FY ${data.fy} (assessment year ${data.assessment_year})` : "Capital gains for one investor's return"}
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
        {data?.disclaimer ?? "A working statement, not tax advice."} Grandfathering uses each fund&apos;s NAV on 31 Jan 2018; indexation applies to other funds
        sold long term before 23 Jul 2024.
      </Notice>
      <ErrorNote error={error} />
      {scope.clientId == null ? (
        <Empty>Choose one client: each investor files their own return.</Empty>
      ) : isLoading || !data || !cg || !u ? (
        !error && <Loading />
      ) : (
        <>
          {data.unexplained.sales > 0 && (
            <Notice>
              {data.unexplained.sales === 1 ? "One sale" : `${data.unexplained.sales} sales`} took {num(data.unexplained.units, 3)} more units than
              the purchases on file explain, with {inr(data.unexplained.sale_value)} of sale value. Those units have no cost, so they are not in the
              gains, Schedule CG or Schedule 112A. The files list them as lines marked &ldquo;Not worked out&rdquo;.
              <GapList gaps={data.data_gaps} />
            </Notice>
          )}
          {data.warnings
            .filter((w) => !gapMessages.has(w))
            .map((w) => (
              <Notice key={w}>{w}</Notice>
            ))}
          <div className="no-print mb-4 flex flex-wrap gap-2">
            <DownloadLink path="/reports/tax-package.xlsx" params={fileParams}>Workbook (XLSX)</DownloadLink>
            <DownloadLink path="/reports/tax-package.csv" params={fileParams}>Lots sold (CSV)</DownloadLink>
            <DownloadLink path="/reports/schedule-112a.csv" params={fileParams}>Schedule 112A (CSV for the return)</DownloadLink>
          </div>
          <StatGrid>
            <Stat label="Short-term gain" value={inr(cg.short_term)} tone={tone(cg.short_term)} sub="Losses not yet set off" />
            <Stat label="Long-term gain" value={inr(cg.long_term)} tone={tone(cg.long_term)} sub="After grandfathering and indexation" />
            <Stat label="112A exemption used" value={inr(cg.exemption_used)} sub={`Limit ${inr(cg.exemption_limit)} for the year`} />
            <Stat label="112A gain above the exemption" value={inr(cg.ltcg_112a_taxable)} tone={tone(cg.ltcg_112a_taxable)} />
          </StatGrid>
          <Card title={`Capital gains schedule · ${data.realised.lots} lots sold between ${fmtDate(data.start)} and ${fmtDate(data.end)}`} className="mb-5">
            <ScheduleCgTable lines={cg.lines} name={`schedule-cg-${data.fy}`} />
          </Card>
          <Card title="Schedule 112A (equity funds, long term)" className="mb-5">
            <Schedule112ATable rows={data.schedule_112a} name={`schedule-112a-${data.fy}`} />
          </Card>
          <h2 className="mb-3 text-[15px] font-semibold tracking-tight">Not sold yet · as on {fmtDate(data.as_on)}</h2>
          <StatGrid>
            <Stat label="Unrealised gain" value={inrShort(u.gain)} tone={tone(u.gain)} sub={`Short ${inr(u.short)} · long ${inr(u.long)}`} />
            <Stat label="ELSS locked in" value={inrShort(u.elss_locked.value)} sub={`Gain ${inr(u.elss_locked.gain)} · ${u.elss_locked.lots} lots`} />
            <Stat label="ELSS free to sell" value={inrShort(u.elss_free.value)} sub={`Gain ${inr(u.elss_free.gain)} · ${u.elss_free.lots} lots`} />
            <Stat label="Taxable if all sold today" value={inrShort(u.taxable_gain)} tone={tone(u.taxable_gain)} sub={data.held_label} />
          </StatGrid>
        </>
      )}
    </>
  );
}

/** The sales the history does not explain, one line each: fund, folio, date, units and sale value left out. */
function GapList({ gaps }: { gaps: GapRow[] }) {
  return (
    <ul className="mt-2 list-disc space-y-0.5 pl-5">
      {gaps.map((g, i) => (
        <li key={`${g.transaction_id ?? g.folio_no}-${g.date}-${i}`}>
          {g.scheme ?? "A fund"}
          {g.isin ? ` (${g.isin})` : ""}
          {g.folio_no ? `, folio ${g.folio_no}` : ""}: {fmtDate(g.date)}, {num(g.units, 3)} units
          {g.sale_value != null ? `, ${inr(g.sale_value)}` : ""}
        </li>
      ))}
    </ul>
  );
}
