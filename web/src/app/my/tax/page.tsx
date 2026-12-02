"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { DownloadLink, Schedule112ATable, ScheduleCgTable } from "@/app/(office)/reports/tax-parts";
import type { GapRow, TaxPackage } from "@/app/(office)/reports/types";
import { Card, ErrorNote, Field, Loading, Notice, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, num, tone } from "@/lib/format";
import { useFamily } from "../portfolio/members";

/** The investor's capital gains for a financial year and the Schedule 112A file for their return. Each
 *  person files their own return, so a family head picks one member at a time. Every fund the investor
 *  holds counts, bought through the distributor or elsewhere. */
export default function MyTaxPage() {
  const { me, members } = useFamily();
  const [member, setMember] = useState<number | null>(null);
  const [fy, setFy] = useState("");
  const clientId = member ?? me?.client_id ?? null;
  const params = { client_id: clientId, fy: fy || null, held: "all" };
  const { data, error, isLoading } = useQuery({
    queryKey: ["my", "tax-package", clientId, fy],
    queryFn: () => api.get<TaxPackage>("/reports/tax-package", params),
    enabled: clientId != null,
  });
  const cg = data?.schedule_cg;
  const u = data?.unrealised;
  // each unexplained sale is also a warning; the notice below lists them once
  const gapMessages = new Set((data?.data_gaps ?? []).map((g) => g.message));
  const fileParams = { ...params, fy: data?.fy ?? params.fy };

  return (
    <>
      <PageHeader
        title="Tax"
        hint={data ? `${data.client.name} · FY ${data.fy} (assessment year ${data.assessment_year})` : "Capital gains for your income tax return"}
      >
        <div className="flex w-full flex-wrap gap-2 lg:w-auto">
          {members.length > 1 && (
            <Field label="Whose return" className="w-full lg:w-auto">
              <Select
                aria-label="Whose return"
                className="w-56"
                value={clientId ?? ""}
                onChange={(e) => setMember(Number(e.target.value))}
                options={members.map((m) => ({ value: m.id, label: m.name }))}
              />
            </Field>
          )}
          <Field label="Financial year" className="w-full lg:w-auto">
            <Select
              aria-label="Financial year"
              className="w-36"
              value={fy || data?.fy || ""}
              onChange={(e) => setFy(e.target.value)}
              options={(data?.years ?? (fy ? [fy] : [])).map((y) => ({ value: y, label: `FY ${y}` }))}
            />
          </Field>
        </div>
      </PageHeader>
      <Notice>
        {data?.disclaimer ?? "A working statement, not tax advice."} Check it with your tax adviser or chartered accountant before you file.
        It counts every fund on file for you, including ones held elsewhere that you added.
      </Notice>
      <ErrorNote error={error} />
      {isLoading || !data || !cg || !u ? (
        !error && <Loading />
      ) : (
        <>
          {data.unexplained.sales > 0 && (
            <Notice>
              Some of what you sold in this year is not in the figures below: {data.unexplained.sales === 1 ? "one sale" : `${data.unexplained.sales} sales`} took {num(data.unexplained.units, 3)} more units than
              the purchases on file explain, with {inr(data.unexplained.sale_value)} of sale value. Those units have no cost, so they are not in the
              gains, Schedule CG or Schedule 112A; ask your distributor to add the missing purchase. The files list them as lines marked &ldquo;Not worked out&rdquo;.
              <GapList gaps={data.data_gaps} />
            </Notice>
          )}
          {data.warnings
            .filter((w) => !gapMessages.has(w))
            .map((w) => (
              <Notice key={w}>{w}</Notice>
            ))}
          <div className="no-print mb-4 flex flex-wrap gap-2">
            <DownloadLink path="/reports/schedule-112a.csv" params={fileParams}>Schedule 112A (CSV for the return)</DownloadLink>
            <DownloadLink path="/reports/tax-package.xlsx" params={fileParams}>Full workings (Excel)</DownloadLink>
            <DownloadLink path="/reports/tax-package.csv" params={fileParams}>Every sale (CSV)</DownloadLink>
          </div>
          <StatGrid>
            <Stat label="Short-term gain" value={inr(cg.short_term)} tone={tone(cg.short_term)} sub="Losses not yet set off" />
            <Stat label="Long-term gain" value={inr(cg.long_term)} tone={tone(cg.long_term)} sub="After grandfathering and indexation" />
            <Stat label="Tax-free equity gain used" value={inr(cg.exemption_used)} sub={`Limit ${inr(cg.exemption_limit)} a year (section 112A)`} />
            <Stat label="Equity gain above the limit" value={inr(cg.ltcg_112a_taxable)} tone={tone(cg.ltcg_112a_taxable)} />
          </StatGrid>
          <Card title={`What you sold · ${data.realised.lots} lots between ${fmtDate(data.start)} and ${fmtDate(data.end)}`} className="mb-5">
            <ScheduleCgTable lines={cg.lines} name={`my-capital-gains-${data.fy}`} />
          </Card>
          <Card title="Schedule 112A (equity funds held over a year)" className="mb-5">
            <p className="mb-3 text-xs text-muted">
              The income tax return asks for these rows one by one. Download the CSV above and upload it in the return&apos;s Schedule 112A.
            </p>
            <Schedule112ATable rows={data.schedule_112a} name={`my-schedule-112a-${data.fy}`} />
          </Card>
          <h2 className="mb-3 text-[15px] font-semibold tracking-tight">Not sold yet · as on {fmtDate(data.as_on)}</h2>
          <StatGrid>
            <Stat label="Gain on paper" value={inrShort(u.gain)} tone={tone(u.gain)} sub={`Short ${inr(u.short)} · long ${inr(u.long)}`} />
            <Stat label="ELSS still locked" value={inrShort(u.elss_locked.value)} sub={`${u.elss_locked.lots} lots`} />
            <Stat label="ELSS free to sell" value={inrShort(u.elss_free.value)} sub={`${u.elss_free.lots} lots`} />
            <Stat label="Taxable if all sold today" value={inrShort(u.taxable_gain)} tone={tone(u.taxable_gain)} />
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
