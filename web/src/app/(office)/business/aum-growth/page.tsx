"use client";

import { useQuery } from "@tanstack/react-query";
import { Bars, Trend } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { moneyCol } from "@/components/report-scope";
import { Card, ErrorNote, Loading, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inrShort, monthLabel, pct, tone } from "@/lib/format";
import { useArn } from "@/lib/session";

type Point = {
  date: string; aum: number; inflow: number; outflow: number; net: number; change: number | null; change_pct: number | null;
  yoy_change: number | null; yoy_pct: number | null; market: number | null;
};
type Change = { since: string; change: number | null; pct: number | null };
type Growth = { points: Point[]; aum: number; mom: Change; yoy: Change; net_flow_12m: number };

const signedPct = (key: "change_pct" | "yoy_pct", label: string): Column<Point> => ({
  key, label, align: "right", render: (r) => <span className={tone(r[key])}>{pct(r[key])}</span>,
});

const columns: Column<Point>[] = [
  { key: "date", label: "As on", render: (r) => fmtDate(r.date), className: "whitespace-nowrap" },
  moneyCol<Point>("aum", "AUM", { total: false }),
  moneyCol<Point>("inflow", "Purchases + SIP"),
  moneyCol<Point>("outflow", "Redemptions + SWP"),
  moneyCol<Point>("net", "Net flow", { signed: true }),
  moneyCol<Point>("market", "Market movement", { signed: true }),
  moneyCol<Point>("change", "Change in AUM", { signed: true }),
  signedPct("change_pct", "Month on month"),
  signedPct("yoy_pct", "Year on year"),
];

export default function AumGrowthPage() {
  const { arnId } = useArn();
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "aum-growth", arnId],
    queryFn: () => api.get<Growth>("/business/aum-growth", { arn_id: arnId, months: 24 }),
  });
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const points = data.points.map((p, i) => ({ ...p, month: i === data.points.length - 1 ? "Now" : monthLabel(p.date) }));

  return (
    <>
      <PageHeader title="AUM growth" hint={`Month-end AUM for 24 months${arnId ? " · one ARN" : ""}`} />
      <StatGrid>
        <Stat label="AUM today" value={inrShort(data.aum)} />
        <Stat label="Month on month" value={pct(data.mom.pct)} tone={tone(data.mom.pct)} sub={`${inrShort(data.mom.change)} since ${fmtDate(data.mom.since)}`} />
        <Stat label="Year on year" value={pct(data.yoy.pct)} tone={tone(data.yoy.pct)} sub={`${inrShort(data.yoy.change)} since ${fmtDate(data.yoy.since)}`} />
        <Stat label="Net flow, last 12 months" value={inrShort(data.net_flow_12m)} tone={tone(data.net_flow_12m)} sub="Purchases + SIP − redemptions" />
      </StatGrid>
      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="AUM at each month end">
          <Trend data={points} x="month" series={[{ key: "aum", label: "AUM" }]} />
        </Card>
        <Card title="Net flow each month">
          <Bars data={points} x="month" series={[{ key: "net", label: "Net flow" }]} />
        </Card>
      </div>
      <DataTable rows={[...data.points].reverse()} columns={columns} rowKey={(r) => r.date} exportName="aum-growth" />
      <p className="mt-3 text-xs text-muted">
        Each point is the units held that day at that day&rsquo;s NAV. The last row is today, so its flows cover the month so far. The flows
        are your own sales, as on Business statistics. Market movement is the change in AUM that the net flow does not explain. It also
        takes in dividends paid out, holdings that came to you by a change of broker, opening balances from a first registrar file and
        rows added from an investor&rsquo;s CAS.
      </p>
    </>
  );
}
