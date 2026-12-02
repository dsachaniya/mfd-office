"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Download, KeyRound, Upload, X } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Button, Card, ErrorNote, Loading, Notice, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, num } from "@/lib/format";
import { feedName, isRunning, RTA_NAME, type Rta, SOURCE_NAME, StatusBadge, statusOf, type UploadRow, waitedMinutes } from "./shared";

type PerRta = {
  last_file_at: string | null; last_file: UploadRow | null; last_imported_at: string | null; files: number; transactions: number;
  last_transaction_date: string | null;
};
type Summary = {
  files: number; rows_imported: number; duplicates: number; errors: number; quarantined: number; by_status: Record<string, number>;
  waiting: number; last_import_at: string | null; rtas: Record<Rta, PerRta>; transactions_by_source: Record<string, number>;
};
type Sent = {
  files: { filename: string; upload_id?: number; job_id?: number; duplicate?: boolean; message?: string | null; error?: string }[];
  job_ids: number[]; upload_ids: number[];
};

const MAX_MB = 50;
const MAX_FILES = 10;
const ORIGIN_NAME: Record<string, string> = { rta: "Registrar files", online: "Online orders", manual: "Entered by hand", cas: "CAS statements" };

const historyColumns: Column<UploadRow>[] = [
  { key: "uploaded_at", label: "When", render: (u) => <span className="whitespace-nowrap">{fmtDate(u.uploaded_at)}</span>, mobile: "detail" },
  { key: "filename", label: "File", mobile: "title",
    render: (u) => (
      <>
        <div className="font-medium">{u.filename}</div>
        <div className="text-xs text-muted">{u.status === "queued" ? "Waiting to be read" : feedName(u.feed_kind)}</div>
      </>
    ),
    value: (u) => u.filename },
  { key: "rta", label: "RTA", render: (u) => RTA_NAME[u.rta] ?? u.rta },
  { key: "source", label: "Came by", render: (u) => SOURCE_NAME[u.source] ?? u.source },
  { key: "total_rows", label: "Rows", align: "right" },
  { key: "imported", label: "Imported", align: "right", total: true },
  { key: "duplicates", label: "Duplicates", align: "right", total: true },
  { key: "quarantined", label: "Set aside", align: "right", total: true,
    render: (u) => <span className={u.quarantined ? "text-amber-700 dark:text-amber-300" : ""}>{u.quarantined}</span> },
  { key: "errors", label: "Errors", align: "right", total: true, render: (u) => <span className={u.errors ? "text-loss" : ""}>{u.errors}</span> },
  { key: "status", label: "Status", render: (u) => <StatusBadge status={statusOf(u)} />, mobile: "value" },
];

function Picker({ files, setFiles }: { files: File[]; setFiles: (f: File[]) => void }) {
  const input = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const add = (list: FileList | null) => {
    if (!list) return;
    const next = [...files];
    for (const f of Array.from(list)) if (!next.some((n) => n.name === f.name && n.size === f.size)) next.push(f);
    setFiles(next.slice(0, MAX_FILES));
  };
  return (
    <div>
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setOver(false);
          add(e.dataTransfer.files);
        }}
        className={clsx(
          "flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed px-4 py-7 text-center text-sm transition-colors",
          over ? "border-brand bg-brand/8" : "border-line bg-canvas",
        )}
      >
        <Upload size={20} className="text-muted" />
        <p>
          Drop mailback attachments here, or{" "}
          <button type="button" className="font-medium text-brand underline-offset-2 hover:underline" onClick={() => input.current?.click()}>
            choose files
          </button>
        </p>
        <p className="text-xs text-muted">Zip (with or without a password), DBF, XLS, XLSX, CSV or text. Up to {MAX_MB} MB each, {MAX_FILES} at a time.</p>
        <input ref={input} type="file" multiple aria-label="Files" className="hidden" onChange={(e) => {
          add(e.target.files);
          e.target.value = "";
        }} />
      </div>
      {files.length > 0 && (
        <ul className="mt-3 space-y-1.5">
          {files.map((f) => {
            const big = f.size > MAX_MB * 1024 * 1024;
            return (
              <li key={`${f.name}-${f.size}`} className="flex items-center gap-2 rounded-lg border border-line px-3 py-1.5 text-sm">
                <span className="min-w-0 flex-1 truncate">{f.name}</span>
                <span className={clsx("num shrink-0 text-xs", big ? "text-loss" : "text-muted")}>
                  {big ? `over ${MAX_MB} MB` : `${num(f.size / 1024 / 1024, 1)} MB`}
                </span>
                <button type="button" aria-label={`Remove ${f.name}`} className="shrink-0 rounded p-1 text-muted hover:bg-surface-2"
                  onClick={() => setFiles(files.filter((x) => x !== f))}>
                  <X size={14} />
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

function Freshness({ rta, s }: { rta: Rta; s: PerRta | undefined }) {
  return (
    <Stat
      label={`${RTA_NAME[rta]}: last file`}
      value={s?.last_file_at ? fmtDate(s.last_file_at) : "–"}
      sub={s ? (s.last_transaction_date ? `transactions up to ${fmtDate(s.last_transaction_date)} · ${num(s.transactions, 0)} rows` : "no transactions yet") : undefined}
    />
  );
}

export default function RtaPage() {
  const queryClient = useQueryClient();
  const router = useRouter();
  const [files, setFiles] = useState<File[]>([]);

  const { data: history, error, isLoading } = useQuery({
    queryKey: ["rta", "uploads"],
    queryFn: () => api.get<UploadRow[]>("/rta/uploads"),
    // keep asking while a file waits for, or is in, the background job
    refetchInterval: (q) => (q.state.data?.some(isRunning) ? 2500 : false),
  });
  const running = history?.filter(isRunning) ?? [];
  const { data: summary } = useQuery({
    queryKey: ["rta", "summary", running.length],
    queryFn: () => api.get<Summary>("/rta/summary"),
  });

  const upload = useMutation({
    mutationFn: () => {
      const body = new FormData();
      for (const f of files) body.append("files", f);
      return api.post<Sent>("/rta/upload", body);
    },
    onSuccess: () => setFiles([]),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["rta"] });
    },
  });
  const tooBig = files.some((f) => f.size > MAX_MB * 1024 * 1024);
  const stuck = running.filter((u) => u.status === "queued" && waitedMinutes(u) > 2);

  return (
    <>
      <PageHeader title="RTA files" hint="Bring in CAMS and KFintech mailback files. Each file is read in the background; the same file can be uploaded twice safely." />
      <StatGrid>
        <Freshness rta="CAMS" s={summary?.rtas.CAMS} />
        <Freshness rta="KFINTECH" s={summary?.rtas.KFINTECH} />
        <Stat label="Rows imported" value={summary ? num(summary.rows_imported, 0) : "–"}
          sub={summary ? `${num(summary.duplicates, 0)} duplicates left out` : undefined} />
        <Stat label="Set aside" value={summary ? num(summary.quarantined, 0) : "–"} sub="rows under another broker code" />
      </StatGrid>

      <div className="mb-5 grid gap-4 lg:grid-cols-[3fr_2fr]">
        <Card title="Upload files">
          <Picker files={files} setFiles={(f) => {
            upload.reset();
            setFiles(f);
          }} />
          <div className="mt-4 flex flex-wrap items-center gap-3">
            <Button variant="primary" disabled={!files.length || tooBig || upload.isPending} onClick={() => upload.mutate()}>
              <Upload size={15} /> {upload.isPending ? "Uploading…" : files.length > 1 ? `Upload ${files.length} files` : "Upload"}
            </Button>
            <Link href="/rta/passwords" className="inline-flex items-center gap-1.5 text-sm text-muted hover:text-brand">
              <KeyRound size={14} /> Zip passwords
            </Link>
          </div>
          {tooBig && <p className="mt-2 text-xs text-loss">Remove the files over {MAX_MB} MB, or split them by date range.</p>}
          <div className="mt-3">
            <ErrorNote error={upload.error} />
          </div>
          {upload.data && (
            <ul className="mt-1 space-y-1.5 text-sm">
              {upload.data.files.map((f, i) => (
                <li key={i} className="rounded-lg border border-line px-3 py-2">
                  <span className="font-medium">{f.filename}</span>
                  {f.error ? (
                    <span className="text-loss"> · {f.error}</span>
                  ) : (
                    <>
                      <span className="text-muted"> · queued for reading</span>
                      {f.message && <div className="text-xs text-muted">{f.message}</div>}
                      <div>
                        <Button small variant="ghost" className="-ml-3" onClick={() => router.push(`/rta/uploads/${f.upload_id}`)}>
                          Follow this file
                        </Button>
                      </div>
                    </>
                  )}
                </li>
              ))}
            </ul>
          )}
          <p className="mt-4 text-xs text-muted">
            Which registrar and which report a file is comes from its columns. Transaction feeds, investor master, SIP registers and unit balances
            are imported here; brokerage files go to the brokerage import. Rows under a broker code that is not one of your ARNs are set aside, never
            imported. The column lists were written from code checked against real files for the transaction feeds only, so a file that comes back
            &ldquo;not recognised&rdquo; shows which columns were missing.
          </p>
        </Card>

        <div className="space-y-4">
          {running.length > 0 && (
            <Card title="Being read">
              <ul className="space-y-1.5 text-sm">
                {running.map((u) => (
                  <li key={u.id} className="flex items-center gap-2">
                    <StatusBadge status={u.status} />
                    <Link href={`/rta/uploads/${u.id}`} className="min-w-0 flex-1 truncate hover:text-brand">{u.filename}</Link>
                  </li>
                ))}
              </ul>
              {stuck.length > 0 && (
                <p className="mt-3 text-xs text-muted">
                  No background worker has picked {stuck.length === 1 ? "this file" : "these files"} up yet. Files are read by the job worker
                  (<code>python -m app.jobs.worker</code>); they wait safely until it runs.
                </p>
              )}
            </Card>
          )}
          <Card title="Sample files">
            <Notice>Synthetic: invented transactions on this firm&apos;s own folios. Uploading one adds them to the demo portfolios.</Notice>
            <p className="mb-3 text-sm text-muted">Small files in the CAMS WBR2 and KFintech MFSD201 column layouts, with fresh transaction numbers.</p>
            <div className="flex flex-wrap gap-2">
              {(["cams", "kfintech"] as const).map((key) => (
                <a key={key} href={`/api/rta/sample/${key}`} download
                  className="inline-flex h-11 items-center gap-1.5 rounded-xl border border-line bg-surface px-4 text-sm font-medium hover:bg-surface-2 lg:h-9 lg:px-3.5">
                  <Download size={15} /> {key === "cams" ? "CAMS sample" : "KFintech sample"}
                </a>
              ))}
            </div>
          </Card>
          {summary && Object.keys(summary.transactions_by_source).length > 0 && (
            <Card title="Where transactions came from">
              <div className="flex flex-wrap gap-x-8 gap-y-2">
                {Object.entries(summary.transactions_by_source).map(([source, count]) => (
                  <div key={source}>
                    <div className="text-xs text-muted">{ORIGIN_NAME[source] ?? source}</div>
                    <div className="num text-lg font-semibold">{num(count, 0)}</div>
                  </div>
                ))}
              </div>
            </Card>
          )}
        </div>
      </div>

      <h2 className="mb-2 text-sm font-semibold">Uploads</h2>
      <ErrorNote error={error} />
      {isLoading || !history ? (
        !error && <Loading />
      ) : (
        <DataTable rows={history} columns={historyColumns} rowKey={(u) => u.id} onRowClick={(u) => router.push(`/rta/uploads/${u.id}`)}
          searchable exportName="rta-uploads" empty="No file has been uploaded yet." />
      )}
    </>
  );
}
