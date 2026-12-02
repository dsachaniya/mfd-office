"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Card, Empty, ErrorNote, Loading, PageHeader, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort } from "@/lib/format";
import { MemberSwitch } from "../portfolio/members";

type SipRow = {
  id: number; client_id: number; client: string | null; kind: "SIP" | "STP" | "SWP"; scheme_id: number; scheme: string;
  category: string; target_scheme: string | null; folio_no: string | null; amount: number; frequency: string; day: number;
  start_date: string; end_date: string | null; status: string; status_label: string; ceased_on: string | null;
  ceased_reason: string | null; registered_with: string; bank: string | null; next_date: string | null; instalments: number; invested: number;
  last_instalment: string | null; bounces_12m: number; last_bounce: { date: string; reason: string | null } | null;
};
type Bounce = {
  id: number; sip_id: number | null; client_id: number; client: string | null; scheme: string | null; folio_no: string | null;
  kind: string; kind_label: string; date: string; amount: number | null; reason: string | null;
};
type MySips = {
  members: { id: number; name: string; me: boolean }[];
  active: SipRow[]; paused: SipRow[]; ceased: SipRow[]; bounced: Bounce[];
  totals: { active: number; sip_monthly: number; invested: number; bounced_12m: number };
};
type Tab = "active" | "paused" | "ceased" | "bounced";

const KIND_LABEL = { SIP: "SIP", STP: "Transfer (STP)", SWP: "Withdrawal (SWP)" } as const;

/** The investor's systematic plans: running, paused, stopped, and instalments that bounced. */
export default function MySipsPage() {
  const [member, setMember] = useState<number | null>(null);
  const [tab, setTab] = useState<Tab | null>(null);
  const { data, error, isLoading } = useQuery({
    queryKey: ["my", "me-sips", member],
    queryFn: () => api.get<MySips>("/me/sips", { client_id: member }),
  });
  const members = (data?.members ?? []).map((m) => ({ id: m.id, name: m.name, is_family_head: false }));
  const family = members.length > 1 && member == null;
  // open on bounces when the home page linked there
  const shown: Tab = tab ?? (typeof window !== "undefined" && window.location.hash === "#bounced" && data?.bounced.length ? "bounced" : "active");

  const who: Column<SipRow>[] = family ? [{ key: "client", label: "Holder", mobile: "detail" }] : [];
  const base: Column<SipRow>[] = [
    {
      key: "scheme", label: "Fund", className: "min-w-56", mobile: "title",
      render: (r) => (
        <span className="block min-w-0">
          <span className="block font-medium">{r.scheme}</span>
          <span className="text-xs text-muted">
            {r.kind !== "SIP" ? `${KIND_LABEL[r.kind]}${r.target_scheme ? ` to ${r.target_scheme}` : ""} · ` : ""}
            {r.folio_no ? `Folio ${r.folio_no}` : r.registered_with}
          </span>
        </span>
      ),
      value: (r) => r.scheme,
    },
    ...who,
    { key: "amount", label: "Amount", align: "right", mobile: "value", render: (r) => <span className="num">{inr(r.amount)}</span> },
    { key: "frequency", label: "How often", render: (r) => `${r.frequency}, day ${r.day}` },
  ];
  const activeCols: Column<SipRow>[] = [
    ...base,
    { key: "next_date", label: "Next instalment", render: (r) => (r.next_date ? fmtDate(r.next_date) : "–") },
    { key: "instalments", label: "Paid so far", align: "right", render: (r) => <span className="num">{r.instalments} · {inrShort(r.invested)}</span>, value: (r) => r.invested },
    { key: "bank", label: "Bank", render: (r) => r.bank ?? "–", mobile: "hide" },
    {
      key: "bounces_12m", label: "Bounced (12 months)", align: "right",
      render: (r) => (r.bounces_12m ? <span title={r.last_bounce?.reason ?? undefined}><Badge tone="red">{`${r.bounces_12m} bounced`}</Badge></span> : "–"),
    },
    { key: "history", label: "", mobile: "detail", render: (r) => <Link href={`/my/transactions?sip=${r.id}`} className="whitespace-nowrap text-brand">Instalments</Link>, value: () => "" },
  ];
  const ceasedCols: Column<SipRow>[] = [
    ...base,
    { key: "start_date", label: "Started", render: (r) => fmtDate(r.start_date) },
    {
      key: "status_label", label: "What happened",
      render: (r) => <Badge tone={r.status === "rejected" ? "red" : r.status === "expired" ? "green" : "grey"}>{r.status_label}</Badge>,
    },
    { key: "ceased_on", label: "Ended", render: (r) => (r.ceased_on ?? r.end_date ? fmtDate(r.ceased_on ?? r.end_date) : "–") },
    { key: "ceased_reason", label: "Why", render: (r) => r.ceased_reason ?? "–", mobile: "detail" },
    { key: "instalments", label: "Paid", align: "right", render: (r) => <span className="num">{r.instalments} · {inrShort(r.invested)}</span>, value: (r) => r.invested },
    { key: "history", label: "", mobile: "detail", render: (r) => <Link href={`/my/transactions?sip=${r.id}`} className="whitespace-nowrap text-brand">Instalments</Link>, value: () => "" },
  ];
  const bounceCols: Column<Bounce>[] = [
    { key: "scheme", label: "Fund", className: "min-w-56", mobile: "title", render: (b) => <span className="font-medium">{b.scheme ?? `Folio ${b.folio_no ?? "–"}`}</span>, value: (b) => b.scheme ?? b.folio_no },
    ...(family ? [{ key: "client", label: "Holder", mobile: "detail" } as Column<Bounce>] : []),
    { key: "date", label: "Date", render: (b) => <span className="whitespace-nowrap">{fmtDate(b.date)}</span> },
    { key: "kind_label", label: "What happened", render: (b) => <Badge tone="red">{b.kind_label}</Badge> },
    { key: "amount", label: "Amount", align: "right", mobile: "value", render: (b) => <span className="num">{inr(b.amount)}</span> },
    { key: "reason", label: "Reason given", render: (b) => b.reason ?? "Not given", mobile: "detail" },
  ];

  return (
    <>
      <PageHeader title="SIPs" hint="Running, paused and stopped plans, from your fund houses' records">
        <MemberSwitch members={members} value={member} onChange={setMember} />
      </PageHeader>
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            <Stat label="Running" value={String(data.totals.active)} sub={data.paused.length ? `${data.paused.length} paused` : "plans"} />
            <Stat label="Monthly SIPs" value={inr(data.totals.sip_monthly)} sub="Into funds each month" />
            <Stat label="Put in by SIP" value={inrShort(data.totals.invested)} sub="Instalments on file" />
            <Stat label="Bounced" value={String(data.totals.bounced_12m)} sub="In the last 12 months" tone={data.totals.bounced_12m ? "text-loss" : undefined} />
          </StatGrid>
          <Tabs<Tab>
              value={shown}
              onChange={setTab}
              tabs={[
                { value: "active", label: `Running (${data.active.length})` },
                ...(data.paused.length ? [{ value: "paused" as Tab, label: `Paused (${data.paused.length})` }] : []),
                { value: "ceased", label: `Stopped (${data.ceased.length})` },
                { value: "bounced", label: `Bounced (${data.bounced.length})` },
              ]}
            />
          <div id="bounced" className="scroll-mt-20">
            {shown === "active" && (
              <DataTable rows={data.active} columns={activeCols} rowKey={(r) => r.id} exportName="my-sips" empty="No SIP is running." />
            )}
            {shown === "paused" && (
              <DataTable rows={data.paused} columns={activeCols} rowKey={(r) => r.id} exportName="my-paused-sips" empty="Nothing is paused." />
            )}
            {shown === "ceased" && (
              <DataTable rows={data.ceased} columns={ceasedCols} rowKey={(r) => r.id} exportName="my-stopped-sips" empty="No SIP has stopped or completed." />
            )}
            {shown === "bounced" &&
              (data.bounced.length ? (
                <>
                  <Card className="mb-4">
                    <p className="text-sm text-muted">
                      An instalment bounces when the bank does not pay it, usually because the balance was short or the mandate was not in place.
                      Keep enough in the linked account before the next date; if it keeps happening, raise a{" "}
                      <Link href="/my/requests" className="text-brand">request</Link> and the office will look into it.
                    </p>
                  </Card>
                  <DataTable rows={data.bounced} columns={bounceCols} rowKey={(b) => b.id} exportName="my-sip-bounces" />
                </>
              ) : (
                <Empty>No instalment has bounced in the last 12 months.</Empty>
              ))}
          </div>
        </>
      )}
    </>
  );
}
