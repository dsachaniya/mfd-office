"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { Opportunities } from "@/app/(office)/reports/opportunities/view";
import { Bars, Donut } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol } from "@/components/report-scope";
import { Badge, Card, ErrorNote, Field, Input, Loading, PageHeader, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, monthLabel, pct } from "@/lib/format";
import { useArn } from "@/lib/session";

type View = "lists" | "redemptions" | "cross_sell";

// ---------------------------------------------------------------- redemptions

type Group = { id: number | string; name: string | null; amount: number; count: number; full_exits: number; clients: number; share: number | null };
type Redemption = {
  txn_id: number; date: string; type: string; client_id: number; client: string | null; folio_no: string | null; scheme: string | null;
  category: string | null; amount: number; full_exit: boolean;
};
type Redemptions = {
  start: string; end: string; total: number; count: number; redemption: number; swp: number; clients: number; full_exits: number;
  gross_sales: number; redemption_ratio: number | null; monthly: Group[]; by_category: Group[]; by_amc: Group[]; by_client: Group[];
  rows: Redemption[];
};

const groupColumns = (noun: string): Column<Group>[] => [
  { key: "name", label: noun },
  { ...moneyCol<Group>("amount", "Redeemed"), mobile: "value" },
  { key: "share", label: "Share", align: "right", render: (r) => pct(r.share, 1), mobile: "detail" },
  { key: "count", label: "Transactions", align: "right", total: true, mobile: "detail" },
  { key: "full_exits", label: "Full exits", align: "right", total: true, mobile: "detail" },
];
const clientGroupColumns: Column<Group>[] = [
  { key: "name", label: "Client", render: (r) => <Link href={`/clients/${r.id}`} className="text-brand hover:underline">{r.name ?? `Client ${r.id}`}</Link> },
  ...groupColumns("").slice(1),
];
const redemptionColumns: Column<Redemption>[] = [
  dateCol<Redemption>("date", "Date"),
  clientCol<Redemption>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "category", label: "Category", mobile: "detail" },
  { key: "type", label: "Type", render: (r) => (r.type === "swp" ? "SWP" : "Redemption"), mobile: "detail" },
  { key: "full_exit", label: "", render: (r) => (r.full_exit ? <Badge tone="red">full exit</Badge> : ""), value: (r) => (r.full_exit ? "full exit" : ""), mobile: "detail" },
  moneyCol<Redemption>("amount", "Amount"),
];

function RedemptionAnalysis() {
  const { arnId } = useArn();
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [by, setBy] = useState<"category" | "amc" | "client">("category");
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "redemptions", arnId, start, end],
    queryFn: () => api.get<Redemptions>("/business/redemptions", { arn_id: arnId, start, end }),
  });
  const monthly = (data?.monthly ?? []).map((m) => ({ ...m, label: monthLabel(String(m.id)) }));
  const groups = data ? (by === "category" ? data.by_category : by === "amc" ? data.by_amc : data.by_client) : [];

  return (
    <>
      <PageHeader title="Redemption analysis" hint={data ? `${fmtDate(data.start)} to ${fmtDate(data.end)}${arnId ? " · one ARN" : ""}` : undefined}>
        <Field label="From"><Input type="date" value={start} onChange={(e) => setStart(e.target.value)} className="w-40" /></Field>
        <Field label="To"><Input type="date" value={end} onChange={(e) => setEnd(e.target.value)} className="w-40" /></Field>
      </PageHeader>
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            <Stat label="Redeemed" value={inrShort(data.total)} sub={`${data.count} transactions · SWP ${inrShort(data.swp)}`} tone={data.total ? "text-loss" : undefined} />
            <Stat label="Against gross sales" value={pct(data.redemption_ratio, 1)} sub={`Gross sales ${inrShort(data.gross_sales)}`} />
            <Stat label="Clients who redeemed" value={data.clients} />
            <Stat label="Full exits" value={data.full_exits} sub="Holdings emptied" />
          </StatGrid>
          <div className="mb-5 grid gap-4 lg:grid-cols-2">
            <Card title="Redeemed by month">
              <Bars data={monthly} x="label" series={[{ key: "amount", label: "Redeemed", color: "#dc2626" }]} />
            </Card>
            <Card title="By category">
              <Donut data={data.by_category.map((g) => ({ name: g.name ?? "Other", value: g.amount }))} />
            </Card>
          </div>
          <Tabs value={by} onChange={setBy} tabs={[
            { value: "category", label: "By category" }, { value: "amc", label: "By fund house" }, { value: "client", label: "By client" },
          ]} />
          <DataTable key={by} rows={groups} rowKey={(r) => String(r.id)} exportName={`redemptions-by-${by}`}
            columns={by === "client" ? clientGroupColumns : groupColumns(by === "amc" ? "Fund house" : "Category")} />
          <Card title="Every redemption" className="mt-5">
            <DataTable rows={data.rows} columns={redemptionColumns} rowKey={(r) => r.txn_id} exportName="redemptions" searchable
              empty="No redemption in this period." />
          </Card>
          <p className="mt-3 text-xs text-muted">
            Redemptions and SWP in funds bought through you; switches move money inside the book and are left out. A full exit is a
            redemption that left the holding with no units. The period is the last 12 months unless you choose dates.
          </p>
        </>
      )}
    </>
  );
}

// ---------------------------------------------------------------- cross-sell

type Single = { client_id: number; client: string | null; mobile: string | null; email: string | null; category: string; aum: number; schemes: number; missing: string[] };
type CrossSell = { as_on: string; investors: number; count: number; by_category: { name: string; count: number }[]; rows: Single[] };

const singleColumns: Column<Single>[] = [
  clientCol<Single>(),
  { key: "mobile", label: "Mobile", mobile: "detail" },
  { key: "email", label: "Email", mobile: "detail" },
  { key: "category", label: "Holds only", render: (r) => <Badge tone="blue">{r.category}</Badge> },
  { key: "missing", label: "Could add", render: (r) => r.missing.join(", "), value: (r) => r.missing.join(", "), mobile: "detail" },
  { key: "schemes", label: "Schemes", align: "right", mobile: "detail" },
  moneyCol<Single>("aum", "AUM"),
];

function CrossSellList() {
  const { arnId } = useArn();
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "cross-sell", arnId],
    queryFn: () => api.get<CrossSell>("/business/cross-sell", { arn_id: arnId }),
  });
  return (
    <>
      <PageHeader title="Cross-sell" hint={`Clients whose holding with you is all in one category${data ? `, as on ${fmtDate(data.as_on)}` : ""}${arnId ? " · one ARN" : ""}`} />
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            <Stat label="Single-category clients" value={data.count} sub={`of ${data.investors} investors`} />
            {data.by_category.slice(0, 3).map((c) => (
              <Stat key={c.name} label={`Only ${c.name}`} value={c.count} sub={inr(data.rows.filter((r) => r.category === c.name).reduce((a, r) => a + r.aum, 0))} />
            ))}
          </StatGrid>
          <DataTable rows={data.rows} columns={singleColumns} rowKey={(r) => r.client_id} exportName="cross-sell" searchable
            initialSort={{ key: "aum", desc: true }} empty="Every investor holds more than one category." />
          <p className="mt-3 text-xs text-muted">
            Categories are the scheme master&apos;s (Equity, Debt, Hybrid, Other). Only funds bought through you count, so a client may hold
            the missing category elsewhere: their own view shows it.
          </p>
        </>
      )}
    </>
  );
}

export default function OpportunitiesPage() {
  const [view, setView] = useState<View>("lists");
  return (
    <>
      <Tabs value={view} onChange={setView} tabs={[
        { value: "lists", label: "Lists to act on" }, { value: "redemptions", label: "Redemptions" }, { value: "cross_sell", label: "Cross-sell" },
      ]} />
      {view === "lists" ? <Opportunities /> : view === "redemptions" ? <RedemptionAnalysis /> : <CrossSellList />}
    </>
  );
}
