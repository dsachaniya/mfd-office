"use client";

import { useQuery } from "@tanstack/react-query";
import { ChevronRight, Download } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { Bars } from "@/components/charts";
import { type Column, DataTable } from "@/components/data-table";
import { moneyCol } from "@/components/report-scope";
import { Badge, Card, Empty, ErrorNote, Loading, Notice, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { fmtDate, inr, inrShort, monthLabel, pct, tone } from "@/lib/format";

/** The period and ARN every tab reads: `start` / `end` are first-of-month dates or empty for the default twelve months. */
export type ReconParams = { arn_id: number | null; start: string | null; end: string | null };

type Period = { start: string; end: string; days: number; months: string[] };
type Figures = {
  average_aum: number | null; expected_trail: number | null; expected_upfront: number | null; expected: number | null;
  received_trail: number | null; received_upfront: number | null; received: number | null; variance: number | null;
  incentive: number | null; clawback: number | null; unpaid: number | null; forfeited: number | null;
  coverage: number | null; yield: number | null; expected_yield: number | null; status: string;
};
type GroupRow = Figures & {
  id: number | null; name: string; amc_id: number | null; amc: string | null; category: string | null; holdings: number;
  short: number; no_rate: number; unrated_received: number;
};
type FolioRow = Figures & {
  key: string; folio_id: number | null; folio: string | null; client_id: number | null; client: string | null;
  scheme_id: number | null; scheme: string | null; amc_id: number | null; amc: string | null; category: string | null; in_book: boolean;
};
type MonthRow = Figures & { month: string; source: "lines" | "monthly" | "none" };
type Variance = {
  period: Period; level: "amc" | "scheme" | "folio"; totals: Figures & { holdings: number; short: number; no_rate: number;
    unrated_received: number; not_in_book: number; not_in_book_received: number };
  monthly: MonthRow[] | null; rows: (GroupRow | FolioRow)[]; rate_cards: number; sources: Record<string, number>;
};

const STATUS: Record<string, [string, "green" | "amber" | "red" | "grey" | "blue"]> = {
  short: ["short-paid", "red"], over: ["paid more", "blue"], matched: ["matches", "green"], no_rate: ["no rate", "grey"],
  not_in_book: ["not in the book", "amber"],
};

function StatusBadge({ status }: { status: string }) {
  const [label, t] = STATUS[status] ?? [status, "grey"];
  return <Badge tone={t}>{label}</Badge>;
}

function ExportLink({ what, params }: { what: string; params: ReconParams }) {
  return (
    <a
      href={`/api/brokerage-recon/export.csv${qs({ what, ...params })}`}
      download
      className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-line bg-surface px-3 text-xs font-medium hover:border-brand/40 hover:bg-surface-2"
    >
      <Download size={14} /> Export all as CSV
    </a>
  );
}

const yieldText = (r: Figures) => (r.yield == null ? "–" : r.expected_yield == null ? pct(r.yield, 3) : `${pct(r.yield, 3)} of ${pct(r.expected_yield, 3)}`);

function figureColumns<T extends Figures>(): Column<T>[] {
  return [
    moneyCol<T>("average_aum", "Average AUM"),
    moneyCol<T>("expected", "Expected"),
    moneyCol<T>("received", "Received"),
    { ...moneyCol<T>("variance", "Difference", { signed: true }), mobile: "value" },
    { key: "yield", label: "Yield a year (paid of due)", align: "right", render: yieldText, value: (r) => r.yield, mobile: "detail" },
    { key: "status", label: "Status", render: (r) => <StatusBadge status={r.status} />, value: (r) => STATUS[r.status]?.[0] ?? r.status },
  ];
}

// ---------------------------------------------------------------- expected against received

type Drill = { amc: { id: number; name: string } | null; scheme: { id: number; name: string } | null };

export function ReconciliationTab({ params }: { params: ReconParams }) {
  const [drill, setDrill] = useState<Drill>({ amc: null, scheme: null });
  const query = { ...params, amc_id: drill.amc?.id ?? null, scheme_id: drill.scheme?.id ?? null };
  const top = useQuery({
    queryKey: ["brokerage-recon", "variance", params],
    queryFn: () => api.get<Variance>("/brokerage-recon/variance", params),
    placeholderData: (prev) => prev,
  });
  const detail = useQuery({
    queryKey: ["brokerage-recon", "variance", query],
    queryFn: () => api.get<Variance>("/brokerage-recon/variance", query),
    enabled: !!(drill.amc || drill.scheme),
    placeholderData: (prev) => prev,
  });
  const data = top.data;
  const shown = drill.amc || drill.scheme ? detail.data : data;
  if (top.error) return <ErrorNote error={top.error} />;
  if (!data) return <Loading />;

  const t = data.totals;
  const monthly = (data.monthly ?? []).map((m) => ({ ...m, label: monthLabel(m.month), expected: m.expected ?? 0, received: m.received ?? 0 }));
  const fromMonthly = (data.sources.monthly ?? 0) > 0;

  const groupColumns = (level: "amc" | "scheme"): Column<GroupRow>[] => [
    {
      key: "name", label: level === "amc" ? "AMC" : "Scheme", mobile: "title",
      render: (r) => (
        <span className="inline-flex items-center gap-1 font-medium">
          {r.name}
          {(level === "amc" || r.id) && <ChevronRight size={14} className="text-muted" />}
        </span>
      ),
    },
    ...(level === "scheme" ? [{ key: "category", label: "Category", mobile: "detail" } as Column<GroupRow>] : []),
    { key: "holdings", label: "Folios", align: "right", total: true, mobile: "detail" },
    ...figureColumns<GroupRow>(),
  ];
  const folioColumns: Column<FolioRow>[] = [
    { key: "folio", label: "Folio", mobile: "title", render: (r) => r.folio ?? "–" },
    {
      key: "client", label: "Client",
      render: (r) => (r.client_id && r.in_book ? <Link href={`/clients/${r.client_id}`} className="text-brand hover:underline" onClick={(e) => e.stopPropagation()}>{r.client}</Link> : (r.client ?? "–")),
    },
    { key: "coverage", label: "AUM with a rate", align: "right", render: (r) => (r.coverage == null ? "–" : pct(r.coverage, 0)), mobile: "hide" },
    ...figureColumns<FolioRow>(),
    moneyCol<FolioRow>("clawback", "Clawback"),
    moneyCol<FolioRow>("unpaid", "Unpaid"),
  ];

  const open = (r: GroupRow) => {
    if (!shown || shown.level === "folio") return;
    if (shown.level === "amc") setDrill({ amc: { id: r.id ?? 0, name: r.name }, scheme: null });
    else if (r.id) setDrill({ amc: drill.amc, scheme: { id: r.id, name: r.name } });
  };

  return (
    <>
      {data.rate_cards === 0 && (
        <Notice>
          No rate cards yet, so nothing can be expected. Add the trail rates from your AMC rate letters on{" "}
          <Link href="/business/brokerage/rates" className="font-medium underline">Rate cards</Link>, by hand or from a CSV file.
        </Notice>
      )}
      {fromMonthly && (
        <Notice>
          {data.sources.monthly} of the {data.period.months.length} months have no brokerage files, so the monthly brokerage records are used for
          them and matched by client and scheme rather than by folio. <Link href="/business/brokerage/import" className="font-medium underline">Bring in the files</Link> for a folio-by-folio check.
        </Notice>
      )}
      <StatGrid>
        <Stat label="Expected" value={t.expected == null ? "–" : inrShort(t.expected)} sub={t.expected == null ? "Add rate cards" : `Trail ${inr(t.expected_trail)} · upfront ${inr(t.expected_upfront ?? 0)}`} />
        <Stat label="Received" value={inrShort(t.received)} sub={`${inr(t.received)} · ${fmtDate(data.period.start)} to ${fmtDate(data.period.end)}`} />
        <Stat
          label="Difference"
          value={t.variance == null ? "–" : inr(t.variance)}
          tone={tone(t.variance)}
          sub={t.variance == null ? "Nothing has a rate" : t.short ? `${t.short} folio${t.short === 1 ? "" : "s"} short-paid` : "Nothing short-paid"}
        />
        <Stat label="Yield a year" value={pct(t.yield, 3)} sub={t.expected_yield == null ? "Brokerage ÷ average AUM" : `Rate cards say ${pct(t.expected_yield, 3)}`} />
      </StatGrid>
      {monthly.length > 0 && (
        <Card title="Expected and received each month" className="mb-5">
          <Bars data={monthly} x="label" series={[{ key: "expected", label: "Expected" }, { key: "received", label: "Received" }]} />
        </Card>
      )}

      <nav aria-label="Drill down" className="mb-3 flex flex-wrap items-center gap-1 text-sm">
        <button className={drill.amc ? "text-brand hover:underline" : "font-medium"} onClick={() => setDrill({ amc: null, scheme: null })}>All AMCs</button>
        {drill.amc && (
          <>
            <ChevronRight size={14} className="text-muted" />
            <button className={drill.scheme ? "text-brand hover:underline" : "font-medium"} onClick={() => setDrill({ amc: drill.amc, scheme: null })}>{drill.amc.name}</button>
          </>
        )}
        {drill.scheme && (
          <>
            <ChevronRight size={14} className="text-muted" />
            <span className="font-medium">{drill.scheme.name}</span>
          </>
        )}
      </nav>
      <ErrorNote error={detail.error} />
      {!shown ? (
        <Loading />
      ) : !shown.rows.length ? (
        <Empty>No holdings or brokerage in these months.</Empty>
      ) : shown.level === "folio" ? (
        <DataTable
          key={`folio-${drill.scheme?.id}`}
          rows={shown.rows as FolioRow[]}
          columns={folioColumns}
          rowKey={(r) => r.key}
          exportName="brokerage-reconciliation-folios"
          searchable
        />
      ) : (
        <DataTable
          key={`${shown.level}-${drill.amc?.id}`}
          rows={shown.rows as GroupRow[]}
          columns={groupColumns(shown.level)}
          rowKey={(r, i) => r.id ?? `none-${i}`}
          onRowClick={open}
          exportName={`brokerage-reconciliation-by-${shown.level}`}
          searchable
          toolbar={<ExportLink what="variance" params={params} />}
        />
      )}
      <p className="mt-3 text-xs text-muted">
        Expected trail is each day&apos;s AUM (units held × that day&apos;s NAV) × the trail rate in force that day ÷ 365, for every folio and
        scheme bought through you; a holding moved to another distributor stops counting on the day it moved. Expected upfront is each purchase
        or SIP × the upfront rate, where a card gives one. Received is the paid trail and upfront lines from the brokerage files; clawbacks,
        incentives and unpaid lines are shown apart. Difference counts only folios with a rate. A difference within 2% is shown as matching.
        {t.unrated_received > 0 && ` ${inr(t.unrated_received)} was paid on folios with no rate card.`}
        {t.not_in_book > 0 && ` ${t.not_in_book} brokerage line group${t.not_in_book === 1 ? "" : "s"} (${inr(t.not_in_book_received)}) fit no folio in the book.`}
      </p>
    </>
  );
}

// ---------------------------------------------------------------- lost brokerage

type LostRow = {
  reason: "moved_away" | "redemption" | "arn_change"; reason_label: string; date: string | null; client_id: number | null;
  client: string | null; folio: string | null; scheme_id: number | null; scheme: string | null; amc: string | null; value: number | null;
  rate: number | null; trail_a_year: number | null; in_period: number | null; detail: string | null;
};
type Lost = {
  period: Period; rows: LostRow[];
  summary: Record<LostRow["reason"], { label: string; count: number; value: number; trail_a_year: number; in_period: number; without_rate: number }>;
  total: { value: number; trail_a_year: number; in_period: number };
};

const REASON: Record<LostRow["reason"], [string, "red" | "amber" | "grey"]> = {
  moved_away: ["moved away", "red"], redemption: ["redeemed", "amber"], arn_change: ["broker code", "grey"],
};
const lostColumns: Column<LostRow>[] = [
  { key: "reason_label", label: "Why", mobile: "detail", render: (r) => <Badge tone={REASON[r.reason][1]}>{REASON[r.reason][0]}</Badge> },
  { key: "date", label: "Date", render: (r) => (r.date ? fmtDate(r.date) : "Now"), className: "whitespace-nowrap", mobile: "detail" },
  {
    key: "client", label: "Client", mobile: "title",
    render: (r) => (r.client_id ? <Link href={`/clients/${r.client_id}`} className="text-brand hover:underline" onClick={(e) => e.stopPropagation()}>{r.client}</Link> : (r.client ?? "–")),
  },
  { key: "folio", label: "Folio", render: (r) => r.folio ?? "–" },
  { key: "scheme", label: "Scheme", render: (r) => r.scheme ?? "–", className: "min-w-64" },
  moneyCol<LostRow>("value", "Value"),
  { key: "rate", label: "Trail rate", align: "right", render: (r) => (r.rate == null ? "no rate" : pct(r.rate, 2)), mobile: "hide" },
  { ...moneyCol<LostRow>("trail_a_year", "Trail lost a year"), mobile: "value" },
  moneyCol<LostRow>("in_period", "Lost in these months"),
  { key: "detail", label: "Detail", render: (r) => r.detail ?? "–", mobile: "hide" },
];

export function LostTab({ params }: { params: ReconParams }) {
  const [reason, setReason] = useState("");
  const { data, error } = useQuery({
    queryKey: ["brokerage-recon", "lost", params],
    queryFn: () => api.get<Lost>("/brokerage-recon/lost", params),
    placeholderData: (prev) => prev,
  });
  if (error) return <ErrorNote error={error} />;
  if (!data) return <Loading />;
  const s = data.summary;
  const rows = reason ? data.rows.filter((r) => r.reason === reason) : data.rows;
  const missing = Object.values(s).reduce((a, x) => a + x.without_rate, 0);
  return (
    <>
      <StatGrid>
        <Stat label="Trail lost a year" value={inrShort(data.total.trail_a_year)} tone={data.total.trail_a_year ? "text-loss" : undefined} sub={`On ${inrShort(data.total.value)} that left`} />
        <Stat label="Moved to another distributor" value={inr(s.moved_away.trail_a_year)} sub={`${s.moved_away.count} holding${s.moved_away.count === 1 ? "" : "s"} · ${inrShort(s.moved_away.value)}`} />
        <Stat label="Redeemed or withdrawn" value={inr(s.redemption.trail_a_year)} sub={`${s.redemption.count} redemption${s.redemption.count === 1 ? "" : "s"} · ${inrShort(s.redemption.value)}`} />
        <Stat label="Under another broker code" value={inr(s.arn_change.trail_a_year)} sub={`${s.arn_change.count} holding${s.arn_change.count === 1 ? "" : "s"} · ${inrShort(s.arn_change.value)}`} />
      </StatGrid>
      {data.rows.length ? (
        <DataTable
          rows={rows}
          columns={lostColumns}
          rowKey={(r, i) => `${r.reason}-${r.folio}-${r.scheme_id}-${r.date}-${i}`}
          exportName="brokerage-lost"
          searchable
          initialSort={{ key: "trail_a_year", desc: true }}
          toolbar={
            <div className="flex flex-wrap items-center gap-2">
              <Select
                aria-label="Why"
                className="w-56"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                options={[{ value: "", label: "Every reason" }, ...Object.entries(s).map(([k, v]) => ({ value: k, label: `${v.label} (${v.count})` }))]}
              />
              <ExportLink what="lost" params={params} />
            </div>
          }
        />
      ) : (
        <Empty>No holding moved away, was redeemed or changed broker code in these months.</Empty>
      )}
      <p className="mt-3 text-xs text-muted">
        Trail lost a year is the value that left × the trail rate on that day; lost in these months is the part of it from that day to the end of
        the period. Holdings under another broker code are valued today.
        {missing > 0 && ` ${missing} row${missing === 1 ? " has" : "s have"} no rate card, so ${missing === 1 ? "its" : "their"} trail cannot be worked out.`}
      </p>
    </>
  );
}

// ---------------------------------------------------------------- clawbacks, unpaid, forfeited

type LineRow = {
  id: number; kind: "clawback" | "unpaid" | "forfeited"; month: string; type: string; status: string; folio: string | null;
  client_id: number | null; client: string | null; scheme: string | null; amc: string | null; txn_date: string | null;
  txn_amount: number | null; gross: number; rta: string; remark: string | null;
};
type Lines = { period: Period; rows: LineRow[]; summary: Record<LineRow["kind"], { count: number; amount: number }> };
type Kind = "all" | LineRow["kind"];

const KIND_TONE: Record<LineRow["kind"], "red" | "amber" | "grey"> = { clawback: "red", unpaid: "amber", forfeited: "grey" };
const lineColumns: Column<LineRow>[] = [
  { key: "month", label: "Month", render: (r) => monthLabel(r.month), className: "whitespace-nowrap", mobile: "detail" },
  { key: "kind", label: "Kind", render: (r) => <Badge tone={KIND_TONE[r.kind]}>{r.kind}</Badge> },
  {
    key: "client", label: "Client", mobile: "title",
    render: (r) => (r.client_id ? <Link href={`/clients/${r.client_id}`} className="text-brand hover:underline" onClick={(e) => e.stopPropagation()}>{r.client}</Link> : (r.client ?? "–")),
  },
  { key: "folio", label: "Folio", render: (r) => r.folio ?? "–" },
  { key: "scheme", label: "Scheme", render: (r) => r.scheme ?? "–" },
  { key: "amc", label: "AMC", render: (r) => r.amc ?? "–", mobile: "hide" },
  { key: "txn_date", label: "Transaction", render: (r) => (r.txn_date ? `${fmtDate(r.txn_date)} · ${inr(r.txn_amount)}` : "–"), mobile: "hide" },
  { ...moneyCol<LineRow>("gross", "Brokerage", { signed: true }), mobile: "value" },
];

export function LinesTab({ params }: { params: ReconParams }) {
  const [kind, setKind] = useState<Kind>("all");
  const { data, error } = useQuery({
    queryKey: ["brokerage-recon", "lines", params],
    queryFn: () => api.get<Lines>("/brokerage-recon/lines", params),
    placeholderData: (prev) => prev,
  });
  if (error) return <ErrorNote error={error} />;
  if (!data) return <Loading />;
  const s = data.summary;
  const rows = kind === "all" ? data.rows : data.rows.filter((r) => r.kind === kind);
  return (
    <>
      <StatGrid>
        <Stat label="Clawed back" value={inr(s.clawback.amount)} tone={s.clawback.amount < 0 ? "text-loss" : undefined} sub={`${s.clawback.count} line${s.clawback.count === 1 ? "" : "s"}`} />
        <Stat label="Not paid yet" value={inr(s.unpaid.amount)} sub={`${s.unpaid.count} line${s.unpaid.count === 1 ? "" : "s"}`} />
        <Stat label="Forfeited" value={inr(s.forfeited.amount)} tone={s.forfeited.amount ? "text-loss" : undefined} sub={`${s.forfeited.count} line${s.forfeited.count === 1 ? "" : "s"}`} />
        <Stat label="Months" value={String(data.period.months.length)} sub={`${fmtDate(data.period.start)} to ${fmtDate(data.period.end)}`} />
      </StatGrid>
      <Tabs
        value={kind}
        onChange={setKind}
        tabs={[
          { value: "all", label: "All" },
          { value: "clawback", label: `Clawbacks (${s.clawback.count})` },
          { value: "unpaid", label: `Unpaid (${s.unpaid.count})` },
          { value: "forfeited", label: `Forfeited (${s.forfeited.count})` },
        ]}
      />
      {data.rows.length ? (
        <DataTable
          key={kind}
          rows={rows}
          columns={lineColumns}
          rowKey={(r) => r.id}
          exportName={`brokerage-${kind === "all" ? "lines-to-check" : kind}`}
          searchable
          toolbar={<ExportLink what="lines" params={params} />}
        />
      ) : (
        <Empty>
          No clawbacks, unpaid or forfeited lines in these months. They come from the{" "}
          <Link href="/business/brokerage/import" className="text-brand hover:underline">brokerage files</Link>.
        </Empty>
      )}
    </>
  );
}
