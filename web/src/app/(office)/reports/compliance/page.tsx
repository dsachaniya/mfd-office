"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Download } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { ScopeBar, useReportScope } from "@/components/report-scope";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Notice, PageHeader } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { fmtDate, inr, num, tone } from "@/lib/format";

type Row = Record<string, string | number | null> & { client_id?: number; client?: string | null };
type Meta = {
  key: string; title: string; about: string; target: "client" | "arn"; default_days: number | null;
  columns: { key: string; label: string }[];
};
type Summary = { as_on: string; reports: (Meta & { count: number })[] };
type Report = Meta & { as_on: string; total: number; truncated: boolean; notes: string[]; rows: Row[] };

const DATES = new Set(["date", "dob", "turns_18", "as_on", "valid_till"]);
const UNITS = new Set(["file_units", "our_units", "difference"]);

const text = (v: unknown) => (v == null || v === "" ? "–" : String(v));

function columnsFor(report: Report, optOut: (row: Row) => void): Column<Row>[] {
  const cols: Column<Row>[] = report.columns.map(({ key, label }) => {
    if (key === "client")
      return {
        key, label, mobile: "title",
        render: (r) =>
          r.client_id ? (
            <Link href={`/clients/${r.client_id}`} className="text-brand hover:underline" onClick={(e) => e.stopPropagation()}>
              {r.client ?? `Client ${r.client_id}`}
            </Link>
          ) : text(r.client),
      };
    if (key === "arn" && report.target === "arn")
      return {
        key, label, mobile: "title",
        render: (r) => <Link href="/settings/arns" className="text-brand hover:underline">{text(r.arn)}</Link>,
      };
    if (DATES.has(key)) return { key, label, render: (r) => fmtDate(r[key] as string | null), className: "whitespace-nowrap" };
    if (key === "amount") return { key, label, align: "right", render: (r) => inr(r.amount as number | null), total: true, format: inr };
    if (UNITS.has(key))
      return {
        key, label, align: "right",
        render: (r) => <span className={key === "difference" ? tone(r[key] as number | null) : ""}>{num(r[key] as number | null, 4)}</span>,
        mobile: key === "difference" ? "value" : "detail",
      };
    if (key === "status" || key === "issue" || key === "match" || key === "kyc_status")
      return { key, label, render: (r) => (r[key] ? <Badge tone={key === "match" ? "blue" : "amber"}>{String(r[key])}</Badge> : "–") };
    return { key, label, render: (r) => text(r[key]) };
  });
  if (report.key === "nominee_missing")
    cols.push({
      key: "opt_out", label: "", mobile: "hide",
      render: (r) => (
        <Button small onClick={(e) => { e.stopPropagation(); optOut(r); }}>
          Record opt-out
        </Button>
      ),
    });
  if (report.key === "unit_mismatch")
    cols.push({
      key: "upload", label: "",
      render: (r) => (
        <Link href={`/rta/uploads/${r.upload_id}`} className="text-xs font-medium text-brand hover:underline" onClick={(e) => e.stopPropagation()}>
          Registrar file
        </Link>
      ),
    });
  return cols;
}

function ReportList({ reports, chosen, counts, onChoose }: { reports: Summary["reports"]; chosen: string; counts: Record<string, number>; onChoose: (key: string) => void }) {
  return (
    <div className="no-print mb-4 grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-5">
      {reports.map((r) => {
        const n = counts[r.key] ?? r.count;
        return (
          <button
            key={r.key}
            type="button"
            onClick={() => onChoose(r.key)}
            aria-pressed={chosen === r.key}
            className={clsx(
              "flex items-center justify-between gap-2 rounded-xl border px-3 py-2.5 text-left text-sm transition-colors",
              chosen === r.key ? "border-brand bg-brand/8 font-medium" : "border-line bg-surface hover:border-brand/40 hover:bg-surface-2",
            )}
          >
            <span className="min-w-0 leading-snug">{r.title}</span>
            <Badge tone={n === 0 ? "green" : "amber"}>{n.toLocaleString("en-IN")}</Badge>
          </button>
        );
      })}
    </div>
  );
}

export default function ComplianceReportsPage() {
  const scope = useReportScope();
  const qc = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [chosen, setChosen] = useState("pan_missing");
  const [days, setDays] = useState<Record<string, string>>({});
  const [since, setSince] = useState("");
  const [unchecked, setUnchecked] = useState(false);

  const summary = useQuery({
    queryKey: ["compliance", "summary", ...scope.key],
    queryFn: () => api.get<Summary>("/compliance", scope.params),
  });
  const meta = summary.data?.reports.find((r) => r.key === chosen);
  const params = {
    ...scope.params,
    days: meta?.default_days != null ? days[chosen] || null : null,
    since: chosen === "txn_without_euin" ? since || null : null,
    include_unchecked: chosen === "nominee_missing" && unchecked ? "true" : null,
  };
  const report = useQuery({
    queryKey: ["compliance", chosen, params.days, params.since, params.include_unchecked, ...scope.key],
    queryFn: () => api.get<Report>(`/compliance/${chosen}`, params),
  });

  const optOut = useMutation({
    mutationFn: (row: Row) => api.put(`/compliance/folios/${row.folio_id}/nomination`, { status: "opted_out" }),
    meta: { toast: "Opt-out recorded" },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["compliance"] }),
  });
  const askOptOut = async (row: Row) => {
    const ok = await confirm({
      title: `Record an opt-out for folio ${row.folio_no}?`,
      message: (
        <>
          Do this only when {row.client ?? "the investor"} has signed the declaration not to nominate and it is on file.
          The folio then leaves this list. A nominee the registrar reports later replaces it.
        </>
      ),
      confirmLabel: "Record opt-out",
    });
    if (ok) optOut.mutate(row);
  };

  const data = report.data;
  const counts = data ? { [data.key]: data.total } : {};

  return (
    <>
      <PageHeader title="Compliance reports" hint="Lists that keep the book clean and ready for an inspection" />
      <ScopeBar>
        {meta?.default_days != null && (
          <Field label={chosen === "arn_expired" ? "Warn this many days ahead" : "Turning 18 within (days)"}>
            <Input
              type="number"
              min={0}
              max={3650}
              className="w-40"
              placeholder={String(meta.default_days)}
              value={days[chosen] ?? ""}
              onChange={(e) => setDays((d) => ({ ...d, [chosen]: e.target.value }))}
            />
          </Field>
        )}
        {chosen === "txn_without_euin" && (
          <Field label="Transactions from">
            <Input type="date" className="w-44" value={since} onChange={(e) => setSince(e.target.value)} />
          </Field>
        )}
        {chosen === "nominee_missing" && (
          <label className="flex h-9 items-center gap-2 self-end text-sm">
            <input type="checkbox" checked={unchecked} onChange={(e) => setUnchecked(e.target.checked)} />
            Include folios not checked
          </label>
        )}
      </ScopeBar>
      <ErrorNote error={summary.error} />
      {summary.isLoading ? (
        <Loading />
      ) : summary.data ? (
        <>
          <ReportList reports={summary.data.reports} chosen={chosen} counts={counts} onChoose={setChosen} />
          <Card
            title={meta?.title ?? "Report"}
            action={
              <a
                href={`/api/compliance/${chosen}/export.csv${qs(params)}`}
                download
                className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-line bg-surface px-3 text-xs font-medium hover:border-brand/40 hover:bg-surface-2"
              >
                <Download size={14} /> Export CSV
              </a>
            }
          >
            {meta && <p className="mb-4 text-sm text-muted">{meta.about}</p>}
            {data?.key === chosen && data.notes.map((note) => <Notice key={note}>{note}</Notice>)}
            <ErrorNote error={report.error ?? optOut.error} />
            {report.isLoading || !data ? (
              <Loading />
            ) : (
              <>
                <DataTable
                  key={chosen}
                  rows={data.rows}
                  columns={columnsFor(data, askOptOut)}
                  rowKey={(r, i) => `${r.client_id ?? r.arn_id ?? ""}-${r.folio_id ?? ""}-${r.transaction_id ?? ""}-${r.scheme_id ?? ""}-${r.field ?? r.what ?? ""}-${i}`}
                  searchable
                  empty="Nothing to fix here."
                />
                {data.truncated && (
                  <p className="mt-3 text-xs text-muted">
                    Showing the first {data.rows.length.toLocaleString("en-IN")} of {data.total.toLocaleString("en-IN")} rows. The CSV export has them all.
                  </p>
                )}
              </>
            )}
          </Card>
        </>
      ) : null}
      {dialog}
    </>
  );
}
