"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Badge, ErrorNote, Field, Loading, PageHeader, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort } from "@/lib/format";

type Kind = "SIP" | "STP" | "SWP";
type SipRow = {
  id: number; client_id: number; client: string | null; kind: Kind; scheme: string; target_scheme: string | null;
  folio_no: string | null; amount: number; frequency: string; day: number; start_date: string; end_date: string | null;
  status: string; platform: string | null; installments: number; transacted: number; value: number;
};

const WORDS: Record<Kind, { done: string; hint: string }> = {
  SIP: { done: "Invested through SIP", hint: "Amount invested is the total of SIP instalments in the folio and scheme the SIP feeds." },
  STP: { done: "Transferred so far", hint: "Transferred so far is the total of STP-out transactions from the source scheme." },
  SWP: { done: "Withdrawn so far", hint: "Withdrawn so far is the total of SWP transactions from the scheme." },
};

function columns(kind: Kind): Column<SipRow>[] {
  return [
    clientCol<SipRow>(),
    { key: "scheme", label: kind === "STP" ? "From scheme" : "Scheme", className: "min-w-52" },
    ...(kind === "STP" ? [{ key: "target_scheme", label: "To scheme" } as Column<SipRow>] : []),
    { key: "folio_no", label: "Folio" },
    { key: "status", label: "Status", render: (r) => <Badge>{r.status}</Badge> },
    moneyCol<SipRow>("amount", "Amount"),
    { key: "frequency", label: "Frequency" },
    { key: "day", label: "Day", align: "right" },
    dateCol<SipRow>("start_date", "Start"),
    dateCol<SipRow>("end_date", "End"),
    { key: "platform", label: "Registered on", render: (r) => r.platform ?? "AMC" },
    { key: "installments", label: "Instalments", align: "right", total: true },
    moneyCol<SipRow>("transacted", WORDS[kind].done),
    moneyCol<SipRow>("value", "Holding value now", { total: false }),
  ];
}

export default function SipReportPage() {
  const scope = useReportScope();
  const [kind, setKind] = useState<Kind>("SIP");
  const [status, setStatus] = useState("");
  const { data, error, isLoading } = useQuery({
    queryKey: ["reports", "sips", ...scope.key],
    queryFn: () => api.get<SipRow[]>("/reports/sips", scope.params),
  });
  const all = data ?? [];
  const ofKind = all.filter((r) => r.kind === kind);
  const rows = ofKind.filter((r) => !status || r.status === status);
  const live = rows.filter((r) => r.status === "active");
  const count = (k: Kind) => all.filter((r) => r.kind === k).length;

  return (
    <>
      <PageHeader title="SIP / STP / SWP report" hint="Every systematic instruction on record, and what has gone through it" />
      <ScopeBar>
        <Field label="Status">
          <Select
            aria-label="Status"
            className="w-40"
            value={status}
            onChange={(e) => setStatus(e.target.value)}
            options={[{ value: "", label: "Any status" }, { value: "active", label: "Active" }, { value: "paused", label: "Paused" }, { value: "ceased", label: "Ceased" }]}
          />
        </Field>
      </ScopeBar>
      <ErrorNote error={error} />
      {isLoading ? (
        <Loading />
      ) : (
        <>
          <Tabs
            value={kind}
            onChange={setKind}
            tabs={(["SIP", "STP", "SWP"] as Kind[]).map((k) => ({ value: k, label: `${k} (${count(k)})` }))}
          />
          <StatGrid>
            <Stat label={`${kind}s listed`} value={rows.length} sub={`${live.length} active`} />
            <Stat label={`Active ${kind} amount`} value={inrShort(live.reduce((a, r) => a + r.amount, 0))} sub="Per instalment, all active added" />
            <Stat label={WORDS[kind].done} value={inrShort(rows.reduce((a, r) => a + r.transacted, 0))} sub={`${rows.reduce((a, r) => a + r.installments, 0)} instalments`} />
            <Stat label="Average active amount" value={live.length ? inr(live.reduce((a, r) => a + r.amount, 0) / live.length) : "–"} />
          </StatGrid>
          <DataTable
            key={kind}
            rows={rows}
            columns={columns(kind)}
            rowKey={(r) => r.id}
            exportName={`${kind.toLowerCase()}-report`}
            searchable
            empty={`No ${kind} matches this selection.`}
          />
          <p className="mt-3 text-xs text-muted">
            {WORDS[kind].hint} Holding value now is that whole holding today, lumpsum units included, so it is not totalled; two instructions on
            one holding show the same figures.
          </p>
        </>
      )}
    </>
  );
}
