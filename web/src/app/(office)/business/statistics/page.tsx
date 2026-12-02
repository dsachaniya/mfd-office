"use client";

import { useQuery } from "@tanstack/react-query";
import { Bars } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { moneyCol } from "@/components/report-scope";
import { Card, ErrorNote, Loading, Notice, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { inrShort, monthLabel, tone } from "@/lib/format";
import { useArn } from "@/lib/session";

type Row = {
  month: string; new_clients: number; sips_started: number; sip_amount_started: number; sips_ceased: number;
  purchase: number; sip: number; gross: number; redemption: number; net: number; transactions: number;
};
type Stats = { start: string; end: string; rows: Row[]; clients_created_together: boolean; demo_data: boolean };

const count = (key: keyof Row & string, label: string): Column<Row> => ({ key, label, align: "right", total: true });
const columns: Column<Row>[] = [
  { key: "month", label: "Month", render: (r) => monthLabel(r.month), className: "whitespace-nowrap" },
  count("new_clients", "New clients"),
  count("sips_started", "New SIPs"),
  moneyCol<Row>("sip_amount_started", "New SIP amount"),
  count("sips_ceased", "SIPs ceased"),
  moneyCol<Row>("purchase", "Lumpsum purchases"),
  moneyCol<Row>("sip", "SIP inflow"),
  moneyCol<Row>("gross", "Gross purchases"),
  moneyCol<Row>("redemption", "Redemptions"),
  moneyCol<Row>("net", "Net sales", { signed: true }),
  count("transactions", "Transactions"),
];

export default function BusinessStatisticsPage() {
  const { arnId } = useArn();
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "statistics", arnId],
    queryFn: () => api.get<Stats>("/business/statistics", { arn_id: arnId, months: 12 }),
  });
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const rows = data.rows.map((r) => ({ ...r, label: monthLabel(r.month) }));
  const sum = (key: "new_clients" | "sips_started" | "sips_ceased" | "gross" | "redemption" | "net") => rows.reduce((a, r) => a + r[key], 0);

  return (
    <>
      <PageHeader title="Business statistics" hint={`Month by month for the last 12 months${arnId ? " · one ARN" : ""}`} />
      {data.demo_data && (
        <Notice>
          These are the demo firm&apos;s invented figures. Every client record was created on the same day (the demo firm is loaded in one
          go), so &ldquo;New clients&rdquo; shows them all in one month. Once your registrar files are loaded this page shows your own business.
        </Notice>
      )}
      <StatGrid>
        <Stat label="Gross purchases" value={inrShort(sum("gross"))} sub="Lumpsum + SIP, 12 months" />
        <Stat label="Redemptions" value={inrShort(sum("redemption"))} sub="Including SWP" />
        <Stat label="Net sales" value={inrShort(sum("net"))} tone={tone(sum("net"))} />
        <Stat label="SIPs registered / ceased" value={`${sum("sips_started")} / ${sum("sips_ceased")}`} sub={`${sum("new_clients")} new clients`} />
      </StatGrid>
      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="Sales and redemptions">
          <Bars
            data={rows}
            x="label"
            series={[{ key: "purchase", label: "Lumpsum" }, { key: "sip", label: "SIP" }, { key: "redemption", label: "Redemptions", color: "#dc2626" }]}
          />
        </Card>
        <Card title="SIPs registered and ceased">
          <Bars data={rows} x="label" money={false} series={[{ key: "sips_started", label: "Registered" }, { key: "sips_ceased", label: "Ceased", color: "#dc2626" }]} />
        </Card>
      </div>
      <DataTable rows={data.rows} columns={columns} rowKey={(r) => r.month} exportName="business-statistics" />
      <p className="mt-3 text-xs text-muted">
        {!data.demo_data && data.clients_created_together && "Every client was added on the same day (loaded from the registrar files at once), so New clients shows them in one month. "}
        New SIPs go by their registration date (the start date when it is not known). A ceased SIP is counted in the month it stopped.
        Only funds bought through you count; funds held elsewhere, CAS statements and reversed registrar rows are left out.
        Redemptions include SWP; transactions count every type, switches and dividends too. The current month is to date.
      </p>
    </>
  );
}
