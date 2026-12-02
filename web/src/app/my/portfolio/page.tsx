"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { ErrorNote, Loading, Notice, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, num, pct, tone } from "@/lib/format";
import { MemberSwitch, useFamily } from "./members";

type Holding = {
  client_id: number; client: string | null; folio_id: number; folio_no: string; scheme_id: number; scheme: string; amc: string | null;
  category: string; sub_category: string | null; units: number; avg_cost: number | null; cost: number; nav: number; nav_date: string | null;
  value: number; gain: number; abs_return: number | null; xirr: number | null;
};
type Summary = {
  as_on: string; cost: number; value: number; gain: number; abs_return: number | null; xirr: number | null; holdings: number;
  /** some holding is valued at a missing or old NAV while the fund's history is fetched */
  provisional?: boolean;
};

export default function MyPortfolioPage() {
  const { members } = useFamily();
  const [member, setMember] = useState<number | null>(null);
  const holdings = useQuery({ queryKey: ["my", "holdings", member], queryFn: () => api.get<Holding[]>("/portfolio/holdings", { client_id: member }) });
  const summary = useQuery({ queryKey: ["my", "summary", member], queryFn: () => api.get<Summary>("/portfolio/summary", { client_id: member }) });
  const family = members.length > 1;

  const columns: Column<Holding>[] = [
    {
      key: "scheme", label: "Scheme",
      render: (h) => (
        <>
          <span className="font-medium">{h.scheme}</span>
          <span className="block text-xs text-muted">{h.category}{h.sub_category ? ` · ${h.sub_category}` : ""}</span>
        </>
      ),
    },
    ...(family && member == null ? [{ key: "client", label: "Holder" } as Column<Holding>] : []),
    { key: "folio_no", label: "Folio" },
    { key: "units", label: "Units", align: "right", render: (h) => num(h.units, 3) },
    { key: "nav", label: "NAV", align: "right", render: (h) => <span title={h.nav_date ? `As on ${fmtDate(h.nav_date)}` : undefined}>{num(h.nav, 4)}</span> },
    { key: "cost", label: "Invested", align: "right", render: (h) => inr(h.cost), total: true, format: inr },
    { key: "value", label: "Value", align: "right", render: (h) => inr(h.value), total: true, format: inr },
    { key: "gain", label: "Gain", align: "right", render: (h) => <span className={tone(h.gain)}>{inr(h.gain)}</span>, total: true, format: inr },
    { key: "abs_return", label: "Return", align: "right", render: (h) => <span className={tone(h.abs_return)}>{pct(h.abs_return)}</span> },
    { key: "xirr", label: "XIRR", align: "right", render: (h) => <span className={tone(h.xirr)}>{pct(h.xirr)}</span> },
  ];
  const s = summary.data;

  return (
    <>
      <PageHeader title="Portfolio" hint={s ? `What you hold, valued at the latest NAV · as on ${fmtDate(s.as_on)}` : "What you hold, valued at the latest NAV"}>
        <MemberSwitch members={members} value={member} onChange={setMember} />
      </PageHeader>
      <ErrorNote error={holdings.error ?? summary.error} />
      {s?.provisional && <Notice>Some values use an older NAV while the fund&apos;s price history is fetched.</Notice>}
      {s && (
        <StatGrid>
          <Stat label="Current value" value={inrShort(s.value)} sub={`${s.holdings} holding${s.holdings === 1 ? "" : "s"}`} />
          <Stat label="Invested" value={inrShort(s.cost)} />
          <Stat label="Gain" value={inrShort(s.gain)} tone={tone(s.gain)} sub={`${pct(s.abs_return)} on cost`} />
          <Stat label="Return a year (XIRR)" value={pct(s.xirr)} tone={tone(s.xirr)} />
        </StatGrid>
      )}
      {holdings.isLoading ? (
        <Loading />
      ) : (
        <DataTable
          rows={holdings.data ?? []}
          columns={columns}
          rowKey={(h) => `${h.folio_id}:${h.scheme_id}`}
          exportName="my-portfolio"
          searchable
          initialSort={{ key: "value", desc: true }}
          empty="No holdings yet."
        />
      )}
    </>
  );
}
