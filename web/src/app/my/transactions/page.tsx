"use client";

import { useQuery } from "@tanstack/react-query";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Input, Loading, Notice, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, num, titleCase, today } from "@/lib/format";
import { MemberSwitch, useFamily } from "../portfolio/members";

type Txn = {
  id: number; date: string; client: string | null; folio_no: string; scheme: string; category: string; type: string;
  amount: number; units: number; nav: number;
};

const TYPES = ["purchase", "sip", "redemption", "switch_in", "switch_out", "stp_in", "stp_out", "swp", "dividend_payout", "dividend_reinvest", "bonus"];
const MONEY_IN = ["purchase", "sip"];
const MONEY_OUT = ["redemption", "swp"];
/** Rows a registrar reversed or an opening balance retired; they carry no money of their own. */
const SPECIAL: Record<string, string> = { reversal: "Reversal", reversed: "Reversed", replaced: "Opening balance, replaced" };
const typeLabel = (t: string) => SPECIAL[t] ?? titleCase(t);

/** The SIPs the filter offers (GET /me/sips). */
type SipOption = {
  id: number; client: string | null; kind: string; scheme: string; amount: number; status: string; status_label: string; start_date: string;
};
type MySips = { active: SipOption[]; paused: SipOption[]; ceased: SipOption[] };

const yearAgo = () => {
  const d = new Date();
  d.setFullYear(d.getFullYear() - 1);
  return d.toISOString().slice(0, 10);
};

export default function MyTransactionsPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Transactions />
    </Suspense>
  );
}

function Transactions() {
  const { members } = useFamily();
  const params = useSearchParams();
  const router = useRouter();
  const path = usePathname();
  // ?sip=<id> (from the SIPs page) keeps one SIP's instalments, from the day it started
  const sipId = Number(params.get("sip")) || null;
  const [member, setMember] = useState<number | null>(null);
  const [start, setStart] = useState(() => (sipId ? "" : yearAgo()));
  const [end, setEnd] = useState(today);
  const [type, setType] = useState("");
  const sips = useQuery({ queryKey: ["my", "me-sips", null], queryFn: () => api.get<MySips>("/me/sips") });
  const sipOptions = [...(sips.data?.active ?? []), ...(sips.data?.paused ?? []), ...(sips.data?.ceased ?? [])];
  const sip = sipOptions.find((s) => s.id === sipId);
  const { data: rows = [], error, isLoading } = useQuery({
    queryKey: ["my", "transactions", member, start, end, type, sipId],
    queryFn: () => api.get<Txn[]>("/me/transactions", { client_id: sipId ? null : member, start, end, type: sipId ? null : type, sip_id: sipId }),
  });
  const pickSip = (id: string) => {
    const next = new URLSearchParams(params.toString());
    if (id) {
      next.set("sip", id);
      setStart("");
    } else {
      next.delete("sip");
      setStart(yearAgo());
    }
    const q = next.toString();
    router.replace(q ? `${path}?${q}` : path, { scroll: false });
  };
  const sipLabel = (s: SipOption) =>
    `${s.scheme}${family && s.client ? ` (${s.client.split(" ")[0]})` : ""} · ${inr(s.amount)}${s.kind !== "SIP" ? ` ${s.kind}` : ""}${s.status !== "active" ? ` · ${s.status_label.toLowerCase()}` : ""}`;
  const family = members.length > 1;
  const sum = (types: string[]) => rows.filter((t) => types.includes(t.type)).reduce((a, t) => a + t.amount, 0);

  const columns: Column<Txn>[] = [
    { key: "date", label: "Date", render: (t) => <span className="whitespace-nowrap">{fmtDate(t.date)}</span> },
    { key: "scheme", label: "Scheme", render: (t) => <span className="font-medium">{t.scheme}</span> },
    ...(family && member == null ? [{ key: "client", label: "Holder" } as Column<Txn>] : []),
    { key: "folio_no", label: "Folio" },
    { key: "type", label: "Type", render: (t) => <Badge tone={MONEY_IN.includes(t.type) ? "green" : MONEY_OUT.includes(t.type) ? "amber" : "grey"}>{typeLabel(t.type)}</Badge> },
    { key: "amount", label: "Amount", align: "right", render: (t) => inr(t.amount), total: true, format: inr },
    { key: "units", label: "Units", align: "right", render: (t) => num(t.units, 3) },
    { key: "nav", label: "NAV", align: "right", render: (t) => num(t.nav, 4) },
  ];

  return (
    <>
      <PageHeader
        title="Transactions"
        hint={`${rows.length} ${start ? `between ${fmtDate(start)} and ${fmtDate(end)}` : `up to ${fmtDate(end)}`} · invested ${inr(sum(MONEY_IN))} · withdrawn ${inr(sum(MONEY_OUT))}`}
      >
        {!sipId && <MemberSwitch members={members} value={member} onChange={setMember} />}
      </PageHeader>
      {sipId && (
        <Notice>
          <span className="flex flex-wrap items-center gap-2">
            <span>
              Instalments of {sip ? <strong className="font-medium">{sip.scheme}</strong> : "one SIP"}
              {sip ? `, started ${fmtDate(sip.start_date)}` : ""}.
            </span>
            <Button small variant="ghost" onClick={() => pickSip("")}>Show every transaction</Button>
          </span>
        </Notice>
      )}
      <ErrorNote error={error} />
      {isLoading ? (
        <Loading />
      ) : (
        <DataTable
          rows={rows}
          columns={columns}
          rowKey={(t) => t.id}
          exportName="my-transactions"
          searchable
          empty="No transactions in this period."
          toolbar={
            <>
              <Input type="date" aria-label="From" className="w-40" value={start} max={end} onChange={(e) => setStart(e.target.value)} />
              <Input type="date" aria-label="To" className="w-40" value={end} min={start || undefined} onChange={(e) => setEnd(e.target.value)} />
              {sipOptions.length > 0 && (
                <Select
                  aria-label="SIP"
                  className="w-64"
                  value={sipId ?? ""}
                  onChange={(e) => pickSip(e.target.value)}
                  options={[{ value: "", label: "Every SIP and purchase" }, ...sipOptions.map((s) => ({ value: s.id, label: sipLabel(s) }))]}
                />
              )}
              {!sipId && (
                <Select aria-label="Type" className="w-44" value={type} onChange={(e) => setType(e.target.value)} options={[{ value: "", label: "Every type" }, ...TYPES.map((t) => ({ value: t, label: titleCase(t) }))]} />
              )}
            </>
          }
        />
      )}
    </>
  );
}
