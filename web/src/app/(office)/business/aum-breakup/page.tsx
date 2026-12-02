"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { Donut } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { moneyCol } from "@/components/report-scope";
import { Button, Card, ErrorNote, Input, Loading, PageHeader, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inrShort, pct, today } from "@/lib/format";
import { useArn } from "@/lib/session";

type Tab = "amc" | "scheme" | "client" | "family" | "category" | "arn" | "rta";
type Row = { id: number | string; name: string | null; aum: number; cost: number; gain: number; share: number | null; clients: number; holdings: number };
type Breakup = { as_on: string; total: number } & Record<Tab, Row[]>;

const TABS: { value: Tab; label: string; noun: string }[] = [
  { value: "amc", label: "AMC", noun: "Fund house" },
  { value: "scheme", label: "Scheme", noun: "Scheme" },
  { value: "client", label: "Client", noun: "Client" },
  { value: "family", label: "Family", noun: "Family" },
  { value: "category", label: "Category", noun: "Category" },
  { value: "arn", label: "ARN", noun: "ARN" },
  { value: "rta", label: "Registrar", noun: "Registrar" },
];
const TOP = 8;

function columns(tab: Tab, noun: string): Column<Row>[] {
  return [
    {
      key: "name", label: noun,
      render: (r) => tab === "client" ? <Link href={`/clients/${r.id}`} className="text-brand hover:underline">{r.name}</Link> : r.name,
    },
    moneyCol<Row>("aum", "AUM"),
    { key: "share", label: "Share", align: "right", render: (r) => pct(r.share), total: true, format: (n) => pct(n) },
    ...(tab === "client" ? [] : [{ key: "clients", label: "Investors", align: "right" } as Column<Row>]),
    { key: "holdings", label: "Holdings", align: "right", total: true },
    moneyCol<Row>("cost", "Cost"),
    moneyCol<Row>("gain", "Gain", { signed: true }),
  ];
}

export default function AumBreakupPage() {
  const { arnId } = useArn();
  const [tab, setTab] = useState<Tab>("amc");
  const [asOn, setAsOn] = useState("");
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "aum-breakup", arnId, asOn],
    queryFn: () => api.get<Breakup>("/business/aum-breakup", { arn_id: arnId, as_on: asOn }),
  });
  const picker = (
    <>
      <Input type="date" value={asOn || today()} max={today()} onChange={(e) => setAsOn(e.target.value === today() ? "" : e.target.value)}
        className="w-44" aria-label="AUM as on" />
      {asOn && <Button onClick={() => setAsOn("")}>Today</Button>}
    </>
  );
  if (isLoading) return <><PageHeader title="AUM breakup">{picker}</PageHeader><Loading /></>;
  if (error || !data) return <><PageHeader title="AUM breakup">{picker}</PageHeader><ErrorNote error={error ?? "No data"} /></>;
  const rows = data[tab];
  const noun = TABS.find((t) => t.value === tab)!.noun;
  const rest = rows.slice(TOP).reduce((a, r) => a + r.aum, 0);
  const slices = [...rows.slice(0, TOP).map((r) => ({ name: r.name ?? "–", value: r.aum })), ...(rest > 0 ? [{ name: `Other ${rows.length - TOP}`, value: rest }] : [])];

  return (
    <>
      <PageHeader title="AUM breakup" hint={`${inrShort(data.total)} as on ${fmtDate(data.as_on)}${arnId ? " · one ARN" : ""}`}>{picker}</PageHeader>
      <Tabs value={tab} onChange={setTab} tabs={TABS.map((t) => ({ value: t.value, label: `${t.label} (${data[t.value].length})` }))} />
      <Card title={rows.length > TOP ? `Top ${TOP} by AUM` : `By ${noun.toLowerCase()}`} className="mb-5">
        <Donut data={slices} height={240} />
      </Card>
      <DataTable
        key={tab}
        rows={rows}
        columns={columns(tab, noun)}
        rowKey={(r) => r.id}
        exportName={`aum-by-${tab}`}
        searchable
        initialSort={{ key: "aum", desc: true }}
      />
      <p className="mt-3 text-xs text-muted">
        Every tab adds up to the same AUM. A past day is valued with the units held then at each scheme&apos;s NAV on that day. A holding
        follows the ARN of its folio; clients with no family are grouped as &ldquo;No family&rdquo;. The registrar comes from the files a
        folio&apos;s transactions came in, or else from the fund house&apos;s scheme codes; &ldquo;Not known&rdquo; holds folios with neither.
        Investors are counted within each row, so they do not add up across rows.
      </p>
    </>
  );
}
