"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Bars } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { dateCol, moneyCol } from "@/components/report-scope";
import { Badge, Card, ErrorNote, Field, Input, Loading, PageHeader, Stat, StatGrid, Tabs } from "@/components/ui";
import Link from "next/link";
import { api } from "@/lib/api";
import { inr, inrShort, monthLabel, num } from "@/lib/format";
import { useArn } from "@/lib/session";

type Side = { count: number; folios: number; amount: number; value: number };
type Row = {
  id: number; date: string; direction: "in" | "out"; rta: string; client_id: number | null; client: string | null; folio_no: string;
  scheme: string | null; scheme_code: string | null; category: string | null; from_arn: string | null; to_arn: string | null;
  units: number | null; amount: number | null; value: number | null;
};
type Month = { month: string; in: number; out: number; in_amount: number; out_amount: number };
type Changes = { start: string | null; end: string | null; in: Side; out: Side; net_amount: number; monthly: Month[]; rows: Row[] };
type Direction = "all" | "in" | "out";

const columns: Column<Row>[] = [
  dateCol<Row>("date", "Date"),
  { key: "direction", label: "", render: (r) => <Badge tone={r.direction === "in" ? "green" : "red"}>{r.direction === "in" ? "came in" : "went out"}</Badge>, mobile: "detail" },
  {
    key: "client", label: "Client",
    render: (r) => r.client_id ? <Link href={`/clients/${r.client_id}`} className="text-brand hover:underline">{r.client}</Link> : "Not matched",
  },
  { key: "folio_no", label: "Folio" },
  { key: "scheme", label: "Scheme", className: "min-w-52", render: (r) => r.scheme ?? r.scheme_code ?? "–" },
  { key: "from_arn", label: "From", mobile: "detail" },
  { key: "to_arn", label: "To", mobile: "detail" },
  { key: "rta", label: "Registrar", mobile: "detail" },
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3), mobile: "detail" },
  moneyCol<Row>("amount", "Value then"),
  moneyCol<Row>("value", "Value today"),
];

export default function BrokerChangePage() {
  const { arnId } = useArn();
  const [direction, setDirection] = useState<Direction>("all");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "broker-change", arnId, start, end],
    queryFn: () => api.get<Changes>("/business/broker-change", { arn_id: arnId, start, end }),
  });
  const rows = (data?.rows ?? []).filter((r) => direction === "all" || r.direction === direction);
  const monthly = (data?.monthly ?? []).map((m) => ({ ...m, label: monthLabel(m.month) }));

  return (
    <>
      <PageHeader title="Change of broker" hint={`Holdings that moved to you or away from you${arnId ? " · one ARN" : ""}`} />
      <div className="no-print mb-4 flex flex-wrap items-end gap-3">
        <Field label="From"><Input type="date" value={start} onChange={(e) => setStart(e.target.value)} className="w-44" /></Field>
        <Field label="To"><Input type="date" value={end} onChange={(e) => setEnd(e.target.value)} className="w-44" /></Field>
      </div>
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            <Stat label="Came in (TICOB)" value={data.in.count} sub={`${data.in.folios} folios · ${inrShort(data.in.value)} today`} tone="text-gain" />
            <Stat label="Went out (TOCOB)" value={data.out.count} sub={`${data.out.folios} folios · ${inrShort(data.out.value)} today`} tone={data.out.count ? "text-loss" : undefined} />
            <Stat label="Value in, then" value={inrShort(data.in.amount)} sub={inr(data.in.amount)} />
            <Stat label="Value out, then" value={inrShort(data.out.amount)} sub={inr(data.out.amount)} />
          </StatGrid>
          {monthly.length > 1 && (
            <Card title="Changes by month" className="mb-5">
              <Bars data={monthly} x="label" money={false} series={[{ key: "in", label: "Came in" }, { key: "out", label: "Went out", color: "#dc2626" }]} />
            </Card>
          )}
          <Tabs value={direction} onChange={setDirection} tabs={[
            { value: "all", label: `All (${data.rows.length})` },
            { value: "in", label: `Came in (${data.in.count})` },
            { value: "out", label: `Went out (${data.out.count})` },
          ]} />
          <DataTable key={direction} rows={rows} columns={columns} rowKey={(r) => r.id} exportName={`change-of-broker-${direction}`} searchable
            empty="No change of broker in the registrar files loaded so far." />
          <p className="mt-3 text-xs text-muted">
            Read from the registrars&apos; transaction feeds (CAMS and KFintech TICOB / TOCOB rows). A change of broker moves units already
            held, so it is never counted as a sale or a redemption. Value today is the units at the scheme&apos;s latest NAV.
          </p>
        </>
      )}
    </>
  );
}
