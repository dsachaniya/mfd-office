"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Badge, ErrorNote, Field, Input, Loading, Notice, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { inrShort, num, titleCase, today } from "@/lib/format";

type Txn = {
  id: number; date: string; client_id: number; client: string | null; folio_no: string; scheme: string; category: string;
  type: string; amount: number; units: number; nav: number; source: string;
};

const TYPES = ["purchase", "sip", "redemption", "switch_in", "switch_out", "stp_in", "stp_out", "swp", "dividend_payout", "dividend_reinvest", "bonus"];
const IN = new Set(["purchase", "sip"]);
const OUT = new Set(["redemption", "swp"]);
const LIMIT = 5000;
/** Rows a registrar reversed or an opening balance retired; they carry no money of their own. */
const SPECIAL: Record<string, string> = { reversal: "Reversal", reversed: "Reversed", replaced: "Opening balance, replaced" };
const typeLabel = (t: string) => SPECIAL[t] ?? titleCase(t);

/** The amount is totalled only when one type is chosen; a sum of purchases and redemptions together means nothing. */
const columns = (oneType: boolean): Column<Txn>[] => [
  dateCol<Txn>("date", "Date"),
  clientCol<Txn>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio" },
  { key: "type", label: "Type", value: (r) => typeLabel(r.type), render: (r) => <Badge tone={IN.has(r.type) ? "green" : OUT.has(r.type) ? "red" : "grey"}>{typeLabel(r.type)}</Badge> },
  moneyCol<Txn>("amount", "Amount", { total: oneType }),
  { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) },
  { key: "nav", label: "NAV", align: "right", render: (r) => num(r.nav, 4) },
  { key: "source", label: "Source", value: (r) => r.source.toUpperCase() },
];

export default function TransactionsPage() {
  const scope = useReportScope();
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [type, setType] = useState("");
  const [scheme, setScheme] = useState("");
  const { data, error, isLoading } = useQuery({
    queryKey: ["portfolio", "transactions", ...scope.key, start, end, type],
    queryFn: () => api.get<Txn[]>("/portfolio/transactions", { ...scope.params, start: start || null, end: end || null, type: type || null, limit: LIMIT }),
  });
  const text = scheme.trim().toLowerCase();
  const rows = (data ?? []).filter((r) => !text || r.scheme.toLowerCase().includes(text));
  const total = (set: Set<string>) => rows.filter((r) => set.has(r.type)).reduce((a, r) => a + r.amount, 0);

  return (
    <>
      <PageHeader title="Transaction history" hint="Every transaction on the book, newest first" />
      <ScopeBar>
        <Field label="From">
          <Input type="date" aria-label="From date" value={start} max={end || today()} onChange={(e) => setStart(e.target.value)} className="w-40" />
        </Field>
        <Field label="To">
          <Input type="date" aria-label="To date" value={end} min={start} max={today()} onChange={(e) => setEnd(e.target.value)} className="w-40" />
        </Field>
        <Field label="Type">
          <Select aria-label="Type" className="w-44" value={type} onChange={(e) => setType(e.target.value)} options={[{ value: "", label: "All types" }, ...TYPES.map((t) => ({ value: t, label: titleCase(t) }))]} />
        </Field>
        <Field label="Scheme">
          <Input aria-label="Scheme name contains" placeholder="Name contains…" value={scheme} onChange={(e) => setScheme(e.target.value)} className="w-52" />
        </Field>
      </ScopeBar>
      <ErrorNote error={error} />
      {isLoading ? (
        <Loading />
      ) : (
        <>
          {data?.length === LIMIT && (
            <Notice>Only the latest {LIMIT.toLocaleString("en-IN")} transactions are loaded, so the totals below are partial. Narrow the dates, the type or the client to see them all.</Notice>
          )}
          <StatGrid>
            <Stat label="Transactions" value={rows.length.toLocaleString("en-IN")} />
            <Stat label="Purchases and SIP" value={inrShort(total(IN))} />
            <Stat label="Redemptions and SWP" value={inrShort(total(OUT))} />
            <Stat label="Net invested" value={inrShort(total(IN) - total(OUT))} sub="Switches and STPs move money inside the book" />
          </StatGrid>
          <DataTable rows={rows} columns={columns(!!type)} rowKey={(r) => r.id} exportName="transactions" searchable empty="No transactions match these filters." />
        </>
      )}
    </>
  );
}
