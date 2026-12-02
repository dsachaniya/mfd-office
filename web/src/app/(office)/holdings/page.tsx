"use client";

import { useMutation } from "@tanstack/react-query";
import { Plus, RefreshCw } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { Button, ErrorNote, Loading, PageHeader, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort } from "@/lib/format";
import { useArn } from "@/lib/session";
import { DueText, HoldingForm, HoldingsTable, MarkPaid, type Upcoming, useBook, useRefresh } from "@/app/my/assets/kit";

type View = "due" | "policies" | "deposits" | "all";
const VIEWS: { value: View; label: string }[] = [
  { value: "due", label: "Coming up" },
  { value: "policies", label: "Policies" },
  { value: "deposits", label: "Deposits and savings" },
  { value: "all", label: "All holdings" },
];
const WHAT: Record<Upcoming["what"], string> = { premium: "Premium", maturity: "Maturity", money_back: "Money back" };
const DEPOSIT_KINDS = ["fd", "rd", "bond", "small_savings", "ppf", "epf", "nps"];

export default function HoldingsBook() {
  const { arnId } = useArn();
  const [clientId, setClientId] = useState<number | null>(null);
  const [days, setDays] = useState(60);
  const [view, setView] = useState<View>("due");
  const [adding, setAdding] = useState(false);
  const [newClient, setNewClient] = useState<number | null>(null);
  const refresh = useRefresh();
  const { data, error, isLoading } = useBook({ client_id: clientId, arn_id: arnId, days });
  const snapshot = useMutation({
    meta: { toast: "Net worth brought up to date" },
    mutationFn: () => api.post<{ written: number }>("/other-holdings/snapshot"),
    onSuccess: refresh,
  });

  const header = (
    <PageHeader title="Policies and deposits" hint="Every client's insurance, deposits, small savings and other holdings, with premiums and maturities coming up.">
      <ClientPicker value={clientId} onChange={setClientId} allLabel="All clients" />
      <Select
        aria-label="Period"
        className="w-40"
        value={days}
        onChange={(e) => setDays(Number(e.target.value))}
        options={[30, 60, 90, 180, 365].map((d) => ({ value: d, label: `Next ${d} days` }))}
      />
      <Button onClick={() => snapshot.mutate()} disabled={snapshot.isPending} title="Values are written into net worth every morning">
        <RefreshCw size={16} /> Update values
      </Button>
      <Button
        variant="primary"
        onClick={() => {
          setNewClient(clientId);
          setAdding(true);
        }}
      >
        <Plus size={16} /> Add holding
      </Button>
    </PageHeader>
  );
  const form = (
    <HoldingForm
      open={adding}
      onClose={() => setAdding(false)}
      holding={null}
      clientId={newClient}
      clientPicker={<ClientPicker value={newClient} onChange={setNewClient} className="w-full" />}
    />
  );

  if (isLoading) return <>{header}<Loading /></>;
  if (error || !data) return <>{header}<ErrorNote error={error ?? "No data"} /></>;
  const t = data.totals;
  const showClient = clientId == null;

  const dueColumns: Column<Upcoming>[] = [
    { key: "on", label: "Date", render: (e) => <DueText on={e.on} overdue={e.overdue} today={data.today} />, value: (e) => e.on, mobile: "detail" },
    { key: "what", label: "What", render: (e) => WHAT[e.what], value: (e) => WHAT[e.what] },
    {
      key: "name", label: "Holding", mobile: "title",
      render: (e) => (
        <div className="min-w-0">
          <div className="font-medium">{e.name}</div>
          <div className="truncate text-xs text-muted">{[e.kind_label, e.provider].filter(Boolean).join(" · ")}</div>
        </div>
      ),
      value: (e) => e.name,
    },
    {
      key: "client", label: "Client",
      render: (e) => <Link href={`/clients/${e.client_id}`} className="hover:text-brand">{e.client ?? "–"}</Link>,
      value: (e) => e.client,
    },
    { key: "amount", label: "Amount", align: "right", total: true, format: inr, mobile: "value", render: (e) => <span className="num">{inr(e.amount)}</span>, value: (e) => e.amount },
    {
      key: "actions", label: "",
      render: (e) => (e.payable ? <div className="flex justify-end"><MarkPaid id={e.holding_id} on={e.on} label={e.name} /></div> : null),
    },
  ];

  const policies = data.items.filter((h) => h.kind === "insurance");
  const deposits = data.items.filter((h) => DEPOSIT_KINDS.includes(h.kind));

  return (
    <>
      {header}
      <ErrorNote error={snapshot.error} />
      <StatGrid>
        <Stat
          label="Premiums due"
          value={t.premiums_due}
          sub={t.premiums_overdue ? `${t.premiums_overdue} overdue, not marked paid` : `In the next ${days} days`}
          tone={t.premiums_overdue ? "text-amber-700 dark:text-amber-300" : undefined}
        />
        <Stat label="Maturing" value={inrShort(t.maturing_value)} sub={`${t.maturing} maturit${t.maturing === 1 ? "y" : "ies"} and payouts`} />
        <Stat label="Policies" value={t.policies} sub={`${inrShort(t.annual_premium)} premium a year`} />
        <Stat label="Worth today" value={inrShort(t.value)} sub={`${t.count} holdings outside mutual funds`} />
      </StatGrid>

      <Tabs tabs={VIEWS} value={view} onChange={setView} />
      {view === "due" && (
        <DataTable
          rows={data.upcoming}
          columns={showClient ? dueColumns : dueColumns.filter((c) => c.key !== "client")}
          rowKey={(e) => `${e.holding_id}-${e.what}-${e.on}`}
          exportName="premiums-and-maturities"
          searchable={data.upcoming.length > 8}
          empty={`No premiums or maturities in the next ${days} days.`}
        />
      )}
      {view === "policies" && (
        <HoldingsTable rows={policies} today={data.today} showClient={showClient} exportName="insurance-policies" empty="No policies recorded." />
      )}
      {view === "deposits" && (
        <HoldingsTable rows={deposits} today={data.today} showClient={showClient} exportName="deposits-and-savings" empty="No deposits or savings schemes recorded." />
      )}
      {view === "all" && (
        <HoldingsTable rows={data.items} today={data.today} showClient={showClient} exportName="other-holdings" empty="Nothing recorded yet. Investors can add their own on their Insurance and deposits page." />
      )}
      <p className="mt-3 text-xs text-muted">
        Values reach each client&apos;s net worth (All my money, the net worth report) every morning and whenever a holding is saved.
        Premium and maturity alerts are on the Alerts page.
      </p>
      {form}
    </>
  );
}
