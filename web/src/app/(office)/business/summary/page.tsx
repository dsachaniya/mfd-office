"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { Card, ErrorNote, Loading, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, pct, tone } from "@/lib/format";
import { useArn } from "@/lib/session";

type Flows = { purchase: number; sip: number; gross: number; redemption: number; net: number };
type Summary = {
  as_on: string; fy: string; fy_start: string; month_start: string;
  aum: number; cost: number; gain: number; abs_return: number | null; xirr: number | null;
  clients: number; investors: number; folios: number; holdings: number;
  sip_count: number; sip_monthly: number; sip_average: number | null; sip_investors: number; stp_count: number; swp_count: number;
  month: Flows; fy_to_date: Flows;
};

function FlowCard({ title, flows }: { title: string; flows: Flows }) {
  const lines: [string, number][] = [
    ["Lumpsum purchases", flows.purchase],
    ["SIP instalments", flows.sip],
    ["Gross sales", flows.gross],
    ["Redemptions and SWP", flows.redemption],
  ];
  return (
    <Card title={title}>
      <dl className="space-y-3 text-sm">
        {lines.map(([label, value]) => (
          <div key={label} className="flex justify-between">
            <dt className="text-muted">{label}</dt>
            <dd className="num">{label.startsWith("Redemptions") && value ? `− ${inr(value)}` : inr(value)}</dd>
          </div>
        ))}
        <div className="flex justify-between border-t border-line pt-3 font-semibold">
          <dt>Net sales</dt>
          <dd className={`num ${tone(flows.net)}`}>{inr(flows.net)}</dd>
        </div>
      </dl>
    </Card>
  );
}

export default function BusinessSummaryPage() {
  const { arnId } = useArn();
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "summary", arnId],
    queryFn: () => api.get<Summary>("/business/summary", { arn_id: arnId }),
  });
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  return (
    <>
      <PageHeader title="MF & SIP summary" hint={`${arnId ? "One ARN" : "All ARNs together"} · as on ${fmtDate(data.as_on)}`} />
      <StatGrid>
        <Stat label="Assets under management" value={inrShort(data.aum)} sub={inr(data.aum)} />
        <Stat label="Cost of units held" value={inrShort(data.cost)} sub={inr(data.cost)} />
        <Stat label="Unrealised gain" value={inrShort(data.gain)} tone={tone(data.gain)} sub={`Absolute ${pct(data.abs_return)} · XIRR ${pct(data.xirr)}`} />
        <Stat label="Investors" value={data.investors} sub={`of ${data.clients} clients · ${data.folios} folios · ${data.holdings} holdings`} />
        <Stat label="Running SIPs" value={data.sip_count} sub={`${data.sip_investors} investors`} />
        <Stat label="Monthly SIP book" value={inrShort(data.sip_monthly)} sub={inr(data.sip_monthly)} />
        <Stat label="Average SIP size" value={inr(data.sip_average)} />
        <Stat label="Running STP / SWP" value={`${data.stp_count} / ${data.swp_count}`} />
      </StatGrid>
      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <FlowCard title={`This month, from ${fmtDate(data.month_start)}`} flows={data.month} />
        <FlowCard title={`FY ${data.fy} to date, from ${fmtDate(data.fy_start)}`} flows={data.fy_to_date} />
      </div>
      <p className="text-xs text-muted">
        Sales count purchase and SIP transactions in funds bought through you; switches and STPs move money inside the book and are left
        out, and so are funds held elsewhere, CAS statements and reversed registrar rows. The SIP book adds the instalment of every running
        SIP.{" "}
        <Link href="/business/sip-book" className="text-brand hover:underline">
          Open the SIP book
        </Link>
        {" · "}
        <Link href="/business/opportunities" className="text-brand hover:underline">
          See the business opportunities
        </Link>
      </p>
    </>
  );
}
