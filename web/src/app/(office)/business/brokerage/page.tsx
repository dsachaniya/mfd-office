"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { Bars } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { moneyCol } from "@/components/report-scope";
import { Button, Card, Empty, ErrorNote, Field, Input, Loading, PageHeader, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort, monthLabel, pct } from "@/lib/format";
import { useArn } from "@/lib/session";
import { LinesTab, LostTab, ReconciliationTab } from "./recon";

type Row = { id: number | null; name: string | null; amount: number; aum: number | null; yield: number | null; share: number | null };
type Month = { month: string; amount: number; trail: number; upfront: number; aum: number | null; yield: number | null };
type Tab = "amc" | "scheme" | "client" | "arn";
type View = "received" | "recon" | "lost" | "lines";
type Brokerage = {
  first_month: string | null; last_month: string | null; start: string | null; end: string | null; months: number;
  total: number; monthly_average: number | null; average_aum: number | null; yield: number | null; monthly: Month[];
  by_amc: Row[]; by_scheme: Row[]; by_client: Row[]; by_arn: Row[];
};

const VIEWS: { value: View; label: string }[] = [
  { value: "received", label: "Received" },
  { value: "recon", label: "Expected and received" },
  { value: "lost", label: "Lost brokerage" },
  { value: "lines", label: "Clawbacks and unpaid" },
];
const TABS: { value: Tab; label: string }[] = [
  { value: "amc", label: "By AMC" },
  { value: "scheme", label: "By scheme" },
  { value: "client", label: "By client" },
  { value: "arn", label: "By ARN" },
];
const yieldCol = <T extends { yield: number | null }>(): Column<T> => ({ key: "yield", label: "Yield a year", align: "right", render: (r) => pct(r.yield, 3) });

const monthColumns: Column<Month>[] = [
  { key: "month", label: "Month", render: (r) => monthLabel(r.month), className: "whitespace-nowrap" },
  moneyCol<Month>("trail", "Trail"),
  moneyCol<Month>("upfront", "Upfront"),
  moneyCol<Month>("amount", "Brokerage"),
  moneyCol<Month>("aum", "AUM it was paid on", { total: false }),
  yieldCol<Month>(),
];

function columns(tab: Tab): Column<Row>[] {
  return [
    {
      key: "name", label: TABS.find((t) => t.value === tab)!.label.replace("By ", "").replace(/^\w/, (c) => c.toUpperCase()),
      render: (r) => tab === "client" && r.id ? <Link href={`/clients/${r.id}`} className="text-brand hover:underline">{r.name}</Link> : r.name,
    },
    moneyCol<Row>("amount", "Brokerage"),
    { key: "share", label: "Share", align: "right", render: (r) => pct(r.share), total: true, format: (n) => pct(n) },
    moneyCol<Row>("aum", "Average AUM"),
    yieldCol<Row>(),
  ];
}

/** The month eleven months before a "YYYY-MM" month, so the two span twelve months. */
function twelveBefore(month: string | undefined): string | undefined {
  if (!month) return undefined;
  const [y, m] = month.split("-").map(Number);
  const d = new Date(Date.UTC(y, m - 12, 1));
  return d.toISOString().slice(0, 7);
}

export default function BrokeragePage() {
  const { arnId } = useArn();
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [view, setView] = useState<View>("received");
  const { data } = useQuery({
    queryKey: ["business", "brokerage", arnId, from, to],
    queryFn: () => api.get<Brokerage>("/business/brokerage", { arn_id: arnId, start: from ? `${from}-01` : null, end: to ? `${to}-01` : null }),
    placeholderData: (prev) => prev,
  });
  const min = data?.first_month?.slice(0, 7);
  const max = data?.last_month?.slice(0, 7);
  const params = { arn_id: arnId, start: from ? `${from}-01` : null, end: to ? `${to}-01` : null };
  // the reconciliation tabs show twelve months up to the last month brokerage was received for
  const recon = view !== "received";
  const firstShown = recon ? twelveBefore(to || max) : min;

  return (
    <>
      <PageHeader title="Brokerage" hint={`What fund houses paid you, what your rate cards say they should have, and where brokerage was lost${arnId ? " · one ARN" : ""}`}>
        <Link href="/business/brokerage/rates"><Button>Rate cards</Button></Link>
        <Link href="/business/brokerage/import"><Button>Brokerage files</Button></Link>
      </PageHeader>
      <Tabs value={view} onChange={setView} tabs={VIEWS} />
      <div className="no-print mb-4 flex flex-wrap items-end gap-3">
        <Field label="From month">
          <Input type="month" aria-label="From month" className="w-44" value={from || firstShown || ""} min={recon ? undefined : min} max={to || max} onChange={(e) => setFrom(e.target.value)} />
        </Field>
        <Field label="To month">
          <Input type="month" aria-label="To month" className="w-44" value={to || max || ""} min={from || (recon ? undefined : min)} max={recon ? undefined : max} onChange={(e) => setTo(e.target.value)} />
        </Field>
        {(from || to) && (
          <Button onClick={() => { setFrom(""); setTo(""); }}>{view === "received" ? "All months" : "Last twelve months"}</Button>
        )}
      </div>
      {view === "received" && <Received from={from} to={to} />}
      {view === "recon" && <ReconciliationTab params={params} />}
      {view === "lost" && <LostTab params={params} />}
      {view === "lines" && <LinesTab params={params} />}
    </>
  );
}

/** Brokerage received, month by month and split by AMC, scheme, client and ARN. */
function Received({ from, to }: { from: string; to: string }) {
  const { arnId } = useArn();
  const [tab, setTab] = useState<Tab>("amc");
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "brokerage", arnId, from, to],
    queryFn: () => api.get<Brokerage>("/business/brokerage", { arn_id: arnId, start: from ? `${from}-01` : null, end: to ? `${to}-01` : null }),
    placeholderData: (prev) => prev,
  });
  const monthly = (data?.monthly ?? []).map((m) => ({ ...m, label: monthLabel(m.month) }));

  return (
    <>
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : !data.months ? (
        <Empty>No brokerage is recorded for these months.</Empty>
      ) : (
        <>
          <StatGrid>
            <Stat label="Brokerage received" value={inrShort(data.total)} sub={`${inr(data.total)} · ${data.months} months`} />
            <Stat label="Average a month" value={inr(data.monthly_average)} />
            <Stat label="Average AUM it was paid on" value={inrShort(data.average_aum)} />
            <Stat label="Yield a year" value={pct(data.yield, 3)} sub="Brokerage ÷ AUM × 12" />
          </StatGrid>
          <Card title="Brokerage each month" className="mb-5">
            <Bars data={monthly} x="label" stacked series={[{ key: "trail", label: "Trail" }, { key: "upfront", label: "Upfront" }]} />
          </Card>
          <Tabs value={tab} onChange={setTab} tabs={TABS} />
          <div className="mb-5">
            <DataTable
              key={tab}
              rows={data[`by_${tab}`]}
              columns={columns(tab)}
              rowKey={(r, i) => r.id ?? `none-${i}`}
              exportName={`brokerage-by-${tab}`}
              searchable
              initialSort={{ key: "amount", desc: true }}
            />
          </div>
          <Card title="Month by month">
            <DataTable rows={[...data.monthly].reverse()} columns={monthColumns} rowKey={(r) => r.month} exportName="brokerage-monthly" />
          </Card>
          <p className="mt-3 text-xs text-muted">
            Yield is the brokerage on rows that carry an AUM, divided by that AUM and multiplied by 12; it is a run rate, not what a fund house
            has agreed to pay. Average AUM is the AUM on those rows summed and divided by the months shown.
          </p>
        </>
      )}
    </>
  );
}
