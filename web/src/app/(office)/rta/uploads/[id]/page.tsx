"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, RotateCcw, Trash2 } from "lucide-react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useState } from "react";
import { ConfirmModal } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Loading, Notice, PageHeader, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr2, num } from "@/lib/format";
import { Counts, feedName, isRunning, RTA_NAME, SOURCE_NAME, StatusBadge, statusOf, type UploadRow, waitedMinutes } from "../../shared";

type LogEntry = { row: number; level: string; message: string; table?: number };
type Table = {
  index: number; source: string; sheet: string | null; format: string; rows: number; kind: string; rta: string | null; category: string | null;
  verified: boolean; status: string; message: string | null; counts: Record<string, number>; log: LogEntry[];
  missing_columns?: string[]; closest?: string | null; date_order_basis?: string; layout?: string | null;
};
type Quarantined = { row: number; folio: string | null; broker: string | null; type: string | null; date: string | null; reason: string; table: number; source: string; feed: string };
type Unmatched = { rta: string; code: string | null; isin: string | null; amfi_code: string | null; name: string | null; reason: string; message: string; rows: number };
type Recon = {
  client: string | null; folio_no: string; scheme: string | null; as_on?: string | null; our_units: number; file_units: number | null;
  difference: number | null; status: "match" | "mismatch" | "no_balance" | "opened"; table: number;
};
type Detail = UploadRow & {
  log: LogEntry[]; tables: Table[]; skipped_files: { source: string; reason: string }[]; quarantined_rows: Quarantined[];
  unmatched_schemes: Unmatched[]; reconciliation: Recon[]; mismatches: number; date_order_basis: string | null; passwords_used: string[];
  needs_password: boolean; error: string | null; reprocess_of: number | null; nav_history_job: number | null; brokerage_job: number | null;
  file: { id: number; name: string; size: number; content_type: string; kept: boolean } | null;
};
type Written = {
  id: number; date: string; client_id: number; client: string; folio_no: string; scheme: string; type: string; type_label: string;
  raw_type: string | null; status: string | null; units: number; amount: number; nav: number; counts: boolean;
};
type Removed = { transactions_removed: number; broker_changes_removed: number; originals_restored: number; originals_left_reversed: number; file_deleted: boolean };
type View = "tables" | "set_aside" | "schemes" | "reconciliation" | "rows" | "log";

const levelTone: Record<string, "red" | "amber" | "blue" | "grey"> = { error: "red", warning: "amber", skipped: "amber", info: "blue" };
const RECON_WORD: Record<Recon["status"], string> = { match: "agrees", mismatch: "differs", no_balance: "no balance in file", opened: "opening balance added" };
const RECON_TONE: Record<Recon["status"], "green" | "red" | "grey" | "blue"> = { match: "green", mismatch: "red", no_balance: "grey", opened: "blue" };
const COUNT_WORD: Record<string, string> = {
  total: "rows", imported: "imported", duplicates: "duplicates", skipped: "left out", errors: "errors", quarantined: "set aside",
  reversals: "reversals", reversed: "undone", opening_lots: "opening balances", created: "added", updated: "updated", unchanged: "unchanged",
  new_clients: "new clients", new_folios: "new folios", broker_changes: "broker changes",
};

const quarantineCols: Column<Quarantined>[] = [
  { key: "folio", label: "Folio", mobile: "title", render: (q) => q.folio ?? "–" },
  { key: "broker", label: "Broker code", render: (q) => q.broker ?? "none" },
  { key: "type", label: "Type", render: (q) => q.type ?? "–" },
  { key: "date", label: "Date", render: (q) => q.date ?? "–" },
  { key: "row", label: "Row", align: "right", render: (q) => <span className="num">{q.row}</span> },
  { key: "reason", label: "Why", mobile: "detail" },
];
const unmatchedCols: Column<Unmatched>[] = [
  { key: "name", label: "Name in the file", mobile: "title", render: (u) => u.name ?? "No name" },
  { key: "code", label: "Code", render: (u) => [u.code, u.isin, u.amfi_code].filter(Boolean).join(" · ") || "–" },
  { key: "message", label: "Why", mobile: "detail" },
  { key: "rows", label: "Rows", align: "right", mobile: "value" },
];
const reconCols: Column<Recon>[] = [
  { key: "client", label: "Client", mobile: "title", render: (r) => r.client ?? "–" },
  { key: "folio_no", label: "Folio" },
  { key: "scheme", label: "Scheme", render: (r) => r.scheme ?? "–" },
  { key: "our_units", label: "Our units", align: "right", render: (r) => num(r.our_units, 4) },
  { key: "file_units", label: "File's balance", align: "right", render: (r) => (r.file_units == null ? "–" : num(r.file_units, 4)) },
  { key: "difference", label: "Difference", align: "right",
    render: (r) => (r.difference == null ? "–" : <span className={r.status === "mismatch" ? "text-loss" : ""}>{num(r.difference, 4)}</span>) },
  { key: "status", label: "Result", mobile: "value", render: (r) => <Badge tone={RECON_TONE[r.status]}>{RECON_WORD[r.status]}</Badge> },
];
const rowCols: Column<Written>[] = [
  { key: "date", label: "Date", render: (t) => <span className="whitespace-nowrap">{fmtDate(t.date)}</span> },
  { key: "client", label: "Client", mobile: "title",
    render: (t) => <Link href={`/clients/${t.client_id}`} className="hover:text-brand" onClick={(e) => e.stopPropagation()}>{t.client}</Link> },
  { key: "scheme", label: "Scheme", render: (t) => <><div>{t.scheme}</div><div className="text-xs text-muted">Folio {t.folio_no}</div></> },
  { key: "type_label", label: "Type",
    render: (t) => (
      <span className="inline-flex items-center gap-1.5">
        {t.counts ? t.type_label : <Badge tone={t.type === "reversal" ? "amber" : "grey"}>{t.type_label}</Badge>}
        {t.raw_type && t.raw_type !== "OPEN" && <span className="text-xs text-muted">{t.raw_type}</span>}
      </span>
    ) },
  { key: "units", label: "Units", align: "right", render: (t) => num(t.units, 4) },
  { key: "amount", label: "Amount", align: "right", mobile: "value", render: (t) => inr2(t.amount) },
];

function LogList({ entries, tables }: { entries: LogEntry[]; tables: number }) {
  if (!entries.length) return <Empty>Every row went in without a remark.</Empty>;
  return (
    <ul className="max-h-[28rem] overflow-y-auto rounded-xl border border-line text-sm">
      {entries.map((e, i) => (
        <li key={i} className="flex items-start gap-2 border-b border-line px-3 py-1.5 last:border-0">
          <Badge tone={levelTone[e.level] ?? "grey"}>{e.level}</Badge>
          <span className="min-w-0">
            {tables > 1 && e.table != null && <span className="text-muted">Table {e.table + 1} · </span>}
            {e.row > 0 && <span className="num text-muted">Row {e.row}: </span>}
            {e.message}
          </span>
        </li>
      ))}
    </ul>
  );
}

function TableCard({ t }: { t: Table }) {
  const counts = Object.entries(t.counts).filter(([k, v]) => COUNT_WORD[k] && (v || ["total", "imported", "created"].includes(k)));
  return (
    <div className="rounded-xl border border-line p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="font-medium">{feedName(t.kind)}</div>
          <div className="truncate text-xs text-muted">
            {t.source}{t.sheet ? ` · sheet ${t.sheet}` : ""} · {t.format.toUpperCase()} · {num(t.rows, 0)} rows
            {!t.verified && t.kind !== "unknown" && " · layout not yet checked against a real file"}
          </div>
        </div>
        <StatusBadge status={t.status} />
      </div>
      {t.message && <p className={`mt-2 text-sm ${t.status === "unknown" || t.status === "failed" ? "text-loss" : "text-muted"}`}>{t.message}</p>}
      {t.missing_columns && t.missing_columns.length > 0 && (
        <div className="mt-2 text-sm">
          <div className="text-xs font-medium text-muted">Missing columns{t.closest ? ` (closest layout: ${feedName(t.closest)})` : ""}</div>
          <ul className="mt-1 list-disc space-y-0.5 pl-5">
            {t.missing_columns.map((m) => <li key={m}>{m}</li>)}
          </ul>
        </div>
      )}
      {counts.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-sm">
          {counts.map(([k, v]) => (
            <span key={k}><span className="num font-semibold">{num(v, 0)}</span> <span className="text-muted">{COUNT_WORD[k]}</span></span>
          ))}
        </div>
      )}
      {t.date_order_basis === "guessed" && (
        <p className="mt-2 text-xs text-amber-700 dark:text-amber-300">
          Every date could be read day first or month first; they were read day first. Check a few against the registrar&apos;s statement.
        </p>
      )}
    </div>
  );
}

export default function UploadPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const queryClient = useQueryClient();
  const [view, setView] = useState<View>("tables");
  const [confirm, setConfirm] = useState(false);

  const { data: d, error, isLoading } = useQuery({
    queryKey: ["rta", "uploads", Number(id)],
    queryFn: () => api.get<Detail>(`/rta/uploads/${id}`),
    refetchInterval: (q) => (q.state.data && isRunning(q.state.data) ? 2000 : false),
  });
  const done = !!d && !isRunning(d);
  // a file still waiting for its job may be deleted too: deleting it stops the job
  const canDelete = done || (d?.status === "queued" && ["queued", "failed"].includes(d.job?.status ?? ""));
  const { data: rows } = useQuery({
    queryKey: ["rta", "uploads", Number(id), "rows", d?.status],
    queryFn: () => api.get<Written[]>(`/rta/uploads/${id}/rows`),
    enabled: done && view === "rows",
  });

  const refresh = () => {
    for (const key of ["rta", "portfolio", "clients", "dashboard"]) queryClient.invalidateQueries({ queryKey: [key] });
  };
  const reprocess = useMutation({
    mutationFn: () => api.post<{ upload_id: number; job_id: number }>(`/rta/uploads/${id}/reprocess`),
    onSuccess: (r) => {
      refresh();
      router.push(`/rta/uploads/${r.upload_id}`);
    },
    meta: { toast: "Queued to be read again" },
  });
  const remove = useMutation({
    mutationFn: () => api.del<Removed>(`/rta/uploads/${id}`),
    onSuccess: () => {
      refresh();
      router.push("/rta");
    },
    meta: { toast: "Upload deleted" },
  });

  if (isLoading) return <Loading />;
  if (error || !d) return <ErrorNote error={error ?? "Upload not found"} />;

  const views: { value: View; label: string }[] = [
    { value: "tables", label: `What was in it (${d.tables.length})` },
    { value: "set_aside", label: `Set aside (${d.quarantined})` },
    { value: "schemes", label: `Unmatched schemes (${d.unmatched_schemes.length})` },
    { value: "reconciliation", label: `Reconciliation (${d.reconciliation.length})` },
    { value: "rows", label: "Rows written" },
    { value: "log", label: "Log" },
  ];

  return (
    <>
      <Link href="/rta" className="mb-2 inline-flex items-center gap-1 text-sm text-muted hover:text-brand">
        <ArrowLeft size={14} /> RTA files
      </Link>
      <PageHeader title={d.filename} hint={`${RTA_NAME[d.rta] ?? d.rta} · ${feedName(d.feed_kind)} · ${SOURCE_NAME[d.source] ?? d.source} ${fmtDate(d.uploaded_at)}${d.uploaded_by ? ` by ${d.uploaded_by}` : ""}`}>
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => reprocess.mutate()} disabled={!done || !d.file?.kept || reprocess.isPending}
            title={d.file?.kept ? "Read the kept file again as a new upload" : "The file is no longer kept"}>
            <RotateCcw size={15} /> Reprocess
          </Button>
          <Button variant="danger" onClick={() => setConfirm(true)} disabled={!canDelete}>
            <Trash2 size={15} /> Delete
          </Button>
        </div>
      </PageHeader>
      <ErrorNote error={reprocess.error} />

      <Card className="mb-4">
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <StatusBadge status={statusOf(d)} />
          {d.job && <span className="text-xs text-muted">Job #{d.job.id}: {d.job.status}{d.job.attempts > 1 ? `, try ${d.job.attempts}` : ""}</span>}
          {d.reprocess_of && <Link href={`/rta/uploads/${d.reprocess_of}`} className="text-xs text-muted hover:text-brand">read again from upload #{d.reprocess_of}</Link>}
          {d.passwords_used.length > 0 && <span className="text-xs text-muted">opened with {d.passwords_used.join(", ")}</span>}
        </div>
        {isRunning(d) ? (
          <div className="text-sm text-muted">
            {d.status === "queued" ? "Waiting for the background job to read the file…" : "Reading the file…"}
            {d.status === "queued" && waitedMinutes(d) > 2 && (
              <p className="mt-1 text-xs">No background worker has picked it up yet (<code>python -m app.jobs.worker</code>). It waits safely until one runs.</p>
            )}
          </div>
        ) : d.stuck ? (
          <p className="text-sm text-muted">
            Nothing is reading this file any more: its background job {d.job ? `stopped (${d.job.status})` : "is gone"}, and nothing from the
            file was saved. Reprocess it to read it again, or delete it.
          </p>
        ) : (
          <Counts u={d} />
        )}
        {d.error && (
          <div className="mt-3">
            <ErrorNote error={d.error} />
            {d.needs_password && (
              <Link href="/rta/passwords" className="text-sm font-medium text-brand hover:underline">Add the zip password, then reprocess</Link>
            )}
          </div>
        )}
        {d.date_order_basis === "guessed" && (
          <p className="mt-3 text-xs text-amber-700 dark:text-amber-300">Dates were guessed to be day first: check a few against the registrar&apos;s statement.</p>
        )}
        {d.nav_history_job && <p className="mt-2 text-xs text-muted">NAV history is being fetched for schemes new to us (job #{d.nav_history_job}).</p>}
      </Card>

      {done && !d.error && !d.stuck && (
        <>
          <div className="mb-3 overflow-x-auto">
            <Tabs tabs={views} value={view} onChange={setView} />
          </div>

          {view === "tables" && (
            <div className="space-y-3">
              {d.tables.map((t) => <TableCard key={t.index} t={t} />)}
              {d.skipped_files.length > 0 && (
                <Card title="Left out of the archive">
                  <ul className="space-y-1 text-sm">
                    {d.skipped_files.map((s, i) => <li key={i}><span className="font-medium">{s.source}</span> <span className="text-muted">· {s.reason}</span></li>)}
                  </ul>
                </Card>
              )}
            </div>
          )}

          {view === "set_aside" && (
            <>
              <p className="mb-2 text-sm text-muted">
                Rows under a broker code that is not one of this firm&apos;s ARNs. They are listed here and never imported.
                {d.quarantined > d.quarantined_rows.length && ` The first ${d.quarantined_rows.length} of ${d.quarantined} are shown.`}
              </p>
              <DataTable rows={d.quarantined_rows} columns={quarantineCols} rowKey={(_, i) => i} exportName="set-aside-rows" empty="Nothing was set aside." />
            </>
          )}

          {view === "schemes" && (
            <>
              <p className="mb-2 text-sm text-muted">
                Schemes in the file we could not match to an AMFI scheme; their rows were not imported. Map them on{" "}
                <Link href="/rta/scheme-mapping" className="font-medium text-brand hover:underline">Scheme mapping</Link>, then reprocess this upload.
              </p>
              <DataTable rows={d.unmatched_schemes} columns={unmatchedCols} rowKey={(_, i) => i} empty="Every scheme was matched." />
            </>
          )}

          {view === "reconciliation" && (
            <>
              <p className="mb-2 text-sm text-muted">
                For each folio and scheme in the file: units by our transactions, against the file&apos;s balance when it has one.
                {d.reconciliation.length > 0 && ` ${d.mismatches} of ${d.reconciliation.length} differ.`}
              </p>
              <DataTable rows={d.reconciliation} columns={reconCols} rowKey={(_, i) => i} exportName="reconciliation" pageSize={50}
                empty="There is nothing to compare for this file." />
            </>
          )}

          {view === "rows" && (
            rows ? (
              <DataTable rows={rows} columns={rowCols} rowKey={(t) => t.id} exportName="rows-written" searchable
                empty="This upload wrote no transactions." />
            ) : <Loading />
          )}

          {view === "log" && <LogList entries={d.log} tables={d.tables.length} />}
        </>
      )}

      <ConfirmModal
        title="Delete this upload?"
        open={confirm}
        onClose={() => setConfirm(false)}
        onConfirm={() => remove.mutate()}
        busy={remove.isPending}
        confirmLabel="Delete upload"
        cancelLabel="Keep it"
        danger
        message={
          <div className="space-y-3">
            <p>
              The {num(d.imported, 0)} rows this upload imported are removed from every portfolio. Rows of other uploads that it changed go back
              to what they were: originals it reversed count again, and opening balances it shrank or replaced are restored.
            </p>
            <Notice>Investor details and SIPs it updated stay as they are. The kept file is deleted too unless another upload reads it.</Notice>
            <ErrorNote error={remove.error} />
          </div>
        }
      />
    </>
  );
}
