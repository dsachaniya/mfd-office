"use client";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { useState } from "react";
import { Bars, Trend } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol } from "@/components/report-scope";
import { Badge, Card, ErrorNote, Loading, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, monthLabel } from "@/lib/format";
import { useArn } from "@/lib/session";

type State = "running" | "forthcoming" | "paused" | "ceased" | "expired" | "rejected";
type SipRow = {
  sip_id: number; client_id: number; client: string | null; mobile: string | null; scheme_id: number; scheme: string; category: string;
  folio_no: string | null; amount: number; frequency: string; day: number; start_date: string; end_date: string | null;
  registered_on: string | null; ceased_on: string | null; last_paid: string | null; ceased_reason: string | null; source: string; state: State;
  new_this_month: boolean; maturing: boolean;
};
type NoSip = { client_id: number; client: string | null; mobile: string | null; email: string | null; aum: number; had_sip: boolean };
type Missing = {
  sip_id: number; client_id: number; client: string | null; mobile: string | null; scheme: string; folio_no: string | null; amount: number;
  frequency: string; day: number; missed: string[]; missed_count: number; due_count: number; last_paid: string | null; checked_to: string;
  bounce_reason: string | null; bounce_date: string | null;
};
type Tally = { count: number; amount: number };
type Point = { date: string; count: number; amount: number; started: number; stopped: number };
type SipBook = {
  as_on: string; kind: string; month_start: string; maturing_days: number;
  counts: Record<State | "new_this_month" | "maturing" | "ceased_this_month", Tally>;
  rows: SipRow[]; book: { count: number; amount: number; investors: number; average: number | null };
  no_sip: NoSip[]; no_sip_count: number; missing: Missing[]; missing_count: number; trend: Point[];
  data_date: string | null; data_dates: Record<string, string>;
};

type View = "running" | "new" | "forthcoming" | "maturing" | "ceased" | "expired" | "paused" | "rejected" | "missing" | "no_sip";

const VIEWS: { value: View; label: string; hint: string }[] = [
  { value: "running", label: "Running", hint: "Started, not stopped and not past their last instalment." },
  { value: "new", label: "New this month", hint: "Registered (or started, when the registration date is not known) this month." },
  { value: "forthcoming", label: "Forthcoming", hint: "Registered, first instalment still to come." },
  { value: "maturing", label: "Maturing", hint: "Running SIPs whose last instalment falls within the window." },
  { value: "ceased", label: "Ceased early", hint: "Stopped before their end date: worth a call." },
  { value: "expired", label: "Expired", hint: "Ran to their end date. Ask about a renewal." },
  { value: "missing", label: "Missing instalments", hint: "Running SIPs with no SIP or purchase transaction near a recent due date (a week's grace)." },
  { value: "no_sip", label: "Clients with no SIP", hint: "Clients with no running SIP, largest holding first." },
  { value: "paused", label: "Paused", hint: "Paused at the registrar." },
  { value: "rejected", label: "Rejected", hint: "Registration rejected by the registrar." },
];

const STATE_LABEL: Record<State, string> = {
  running: "running", forthcoming: "forthcoming", paused: "paused", ceased: "ceased", expired: "expired", rejected: "rejected",
};

const base: Column<SipRow>[] = [
  clientCol<SipRow>(),
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  { key: "folio_no", label: "Folio", mobile: "detail" },
  moneyCol<SipRow>("amount", "Amount"),
  { key: "frequency", label: "Frequency", render: (r) => `${r.frequency}, day ${r.day}`, mobile: "detail" },
  dateCol<SipRow>("start_date", "Starts"),
];
const stateCol: Column<SipRow> = { key: "state", label: "State", render: (r) => <Badge>{STATE_LABEL[r.state]}</Badge>, mobile: "detail" };

function sipColumns(view: View): Column<SipRow>[] {
  switch (view) {
    case "new":
      return [...base, dateCol<SipRow>("registered_on", "Registered"), stateCol];
    case "maturing":
    case "expired":
      return [...base, dateCol<SipRow>("end_date", view === "maturing" ? "Last instalment" : "Ended")];
    case "ceased":
      return [...base, dateCol<SipRow>("ceased_on", "Ceased"), dateCol<SipRow>("last_paid", "Last paid"),
        dateCol<SipRow>("end_date", "Was to end"),
        { key: "ceased_reason", label: "Reason", mobile: "detail" }];
    default:
      return [...base, dateCol<SipRow>("end_date", "Ends")];
  }
}

const missingColumns: Column<Missing>[] = [
  clientCol<Missing>(),
  { key: "mobile", label: "Mobile", mobile: "detail" },
  { key: "scheme", label: "Scheme", className: "min-w-52" },
  moneyCol<Missing>("amount", "Amount"),
  { key: "missed", label: "Missed instalments", render: (r) => r.missed.map((d) => fmtDate(d)).join(", "), value: (r) => r.missed_count },
  dateCol<Missing>("last_paid", "Last paid"),
  { key: "bounce_reason", label: "Registrar says", render: (r) => r.bounce_reason ?? "–", mobile: "detail" },
];

const noSipColumns: Column<NoSip>[] = [
  clientCol<NoSip>(),
  { key: "mobile", label: "Mobile", mobile: "detail" },
  { key: "email", label: "Email", mobile: "detail" },
  { key: "had_sip", label: "Had a SIP", render: (r) => (r.had_sip ? "Yes" : "No"), mobile: "detail" },
  moneyCol<NoSip>("aum", "AUM"),
];

/** Which transaction data the Missing list was checked against, in plain words. */
function dataDateNote(data: SipBook): string {
  if (!data.data_date) return "No transactions are on file yet, so no instalment can be checked.";
  const rtas = Object.entries(data.data_dates);
  if (rtas.length > 1) {
    return `Checked against transactions up to ${rtas.map(([rta, d]) => `${fmtDate(d)} for ${rta}`).join(" and ")}. ` +
      "Due dates after that wait for the next registrar file.";
  }
  return `Checked against transactions up to ${fmtDate(data.data_date)}${rtas.length ? ` (the latest ${rtas[0][0]} file)` : ""}. ` +
    "Due dates after that wait for the next registrar file.";
}

export default function SipBookPage() {
  const { arnId } = useArn();
  const [view, setView] = useState<View>("running");
  const [days, setDays] = useState(90);
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "sip-book", arnId, days],
    queryFn: () => api.get<SipBook>("/business/sip-book", { arn_id: arnId, maturing_days: days }),
  });
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  const c = data.counts;
  const tiles: Record<View, Tally> = {
    running: c.running, new: c.new_this_month, forthcoming: c.forthcoming, maturing: c.maturing, ceased: c.ceased, expired: c.expired,
    paused: c.paused, rejected: c.rejected, missing: { count: data.missing_count, amount: data.missing.reduce((a, r) => a + r.amount, 0) },
    no_sip: { count: data.no_sip_count, amount: data.no_sip.reduce((a, r) => a + r.aum, 0) },
  };
  const pick = (r: SipRow) =>
    view === "new" ? r.new_this_month : view === "maturing" ? r.maturing : (r.state as string) === view;
  const rows = data.rows.filter(pick);
  const current = VIEWS.find((v) => v.value === view)!;
  const trend = data.trend.map((p) => ({ ...p, label: monthLabel(p.date) }));

  return (
    <>
      <PageHeader title="SIP book" hint={`Your own SIPs, as on ${fmtDate(data.as_on)}${arnId ? " · one ARN" : ""}`} />
      <StatGrid>
        <Stat label="Monthly SIP book" value={inrShort(data.book.amount)} sub={inr(data.book.amount)} />
        <Stat label="Running SIPs" value={data.book.count} sub={`${data.book.investors} investors`} />
        <Stat label="Average SIP" value={inr(data.book.average)} />
        <Stat label="Ceased this month" value={c.ceased_this_month.count} sub={inr(c.ceased_this_month.amount)} />
      </StatGrid>

      <div className="no-print mb-5 grid grid-cols-2 gap-3 md:grid-cols-5">
        {VIEWS.map((v) => (
          <button
            key={v.value}
            onClick={() => setView(v.value)}
            aria-pressed={v.value === view}
            className={clsx(
              "rounded-xl border bg-surface px-4 py-3 text-left transition hover:border-brand",
              v.value === view ? "border-brand ring-2 ring-brand/15" : "border-line",
            )}
          >
            <div className="num text-xl font-semibold">{tiles[v.value].count}</div>
            <div className="mt-0.5 text-xs text-muted">{v.label}</div>
            {v.value !== "no_sip" && tiles[v.value].amount > 0 && <div className="num text-xs text-muted">{inrShort(tiles[v.value].amount)} a month</div>}
          </button>
        ))}
      </div>

      <Card title={current.label} className="mb-5">
        <p className="mb-3 text-sm text-muted">{current.hint}</p>
        {view === "missing" && <p className="mb-3 text-sm text-muted">{dataDateNote(data)}</p>}
        {view === "ceased" && (
          <p className="mb-3 text-sm text-muted">
            When the registrar gives no cease date, the last instalment on file shows when the SIP stopped.
          </p>
        )}
        {view === "missing" ? (
          <DataTable rows={data.missing} columns={missingColumns} rowKey={(r) => r.sip_id} exportName="sip-missing" searchable
            empty="Every running SIP's recent instalments are on file." />
        ) : view === "no_sip" ? (
          <DataTable rows={data.no_sip} columns={noSipColumns} rowKey={(r) => r.client_id} exportName="clients-with-no-sip" searchable
            empty="Every client has a running SIP." />
        ) : (
          <DataTable
            key={view}
            rows={rows}
            columns={sipColumns(view)}
            rowKey={(r) => r.sip_id}
            exportName={`sips-${view}`}
            searchable
            empty="No SIP here."
            toolbar={view === "maturing" ? (
              <Select value={days} onChange={(e) => setDays(Number(e.target.value))} className="w-44" aria-label="Maturing window"
                options={[30, 60, 90, 180, 365].map((d) => ({ value: d, label: `Within ${d} days` }))} />
            ) : undefined}
          />
        )}
      </Card>

      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="SIP book, month end">
          <Trend data={trend} x="label" series={[{ key: "amount", label: "Monthly SIP book" }]} />
        </Card>
        <Card title="SIPs started and stopped">
          <Bars data={trend} x="label" money={false} series={[{ key: "started", label: "Started" }, { key: "stopped", label: "Stopped", color: "#dc2626" }]} />
        </Card>
      </div>
      <p className="text-xs text-muted">
        Only SIPs in funds bought through you count; SIPs in funds a client holds elsewhere or added from a CAS statement are left out. A SIP
        follows its folio&apos;s ARN. A SIP stopped on or after its end date counts as expired, not ceased.
      </p>
    </>
  );
}
