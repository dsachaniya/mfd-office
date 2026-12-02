"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ArrowLeft, Columns3, RotateCcw, Trash2, Upload, X } from "lucide-react";
import Link from "next/link";
import { useRef, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { moneyCol } from "@/components/report-scope";
import {
  Badge, Button, Card, Empty, ErrorNote, Field, Loading, Modal, Notice, PageHeader, Select, Stat, StatGrid,
} from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, monthLabel, num, titleCase } from "@/lib/format";
import { useArn } from "@/lib/session";

type JobBrief = { id: number; status: string; attempts: number; error: string | null } | null;
type Batch = {
  id: number; filename: string; source: "upload" | "rta"; rta: string | null; layout: string | null; layout_name: string | null;
  status: string; total_rows: number; imported: number; updated: number; duplicates: number; set_aside: number; unmatched: number;
  not_counted: number; errors: number; gross: number; tds: number; gst: number; net: number; period_from: string | null;
  period_to: string | null; months: string[]; pending: number; job: JobBrief; uploaded_by: string | null; created_at: string;
};
type MappingRequest = {
  table: number; source: string; sheet: string | null; header: string[]; sample: string[][]; rows: number; rta: string | null;
  layout: string | null; from_name: boolean; rta_sure: boolean; recognised: boolean; suggested: Record<string, string>;
};
type Catalogue = {
  fields: { key: string; label: string; hint: string | null }[];
  required: { label: string; fields: string[] }[];
  layouts: { code: string; rta: string | null; name: string }[];
  rtas: string[];
};
type TableResult = { index: number | null; source: string; status: string; message: string | null; layout_name?: string; counts: Record<string, number> };
type Detail = Batch & {
  tables: TableResult[]; log: { row: number; level: string; message: string }[]; error: string | null; needs_password: boolean;
  mapping_requests: MappingRequest[]; catalogue: Catalogue | null;
  unmatched_schemes: { code: string | null; isin: string | null; name: string | null; reason: string }[];
};
type MonthRow = {
  month: string; lines: number; upfront: number; trail: number; incentive: number; clawback: number; gross: number; tds: number;
  gst: number; net: number; unpaid: number; forfeited: number; not_counted: number; counted: number; in_brokerage: number;
};
type Months = { fy: string; years: string[]; months: MonthRow[]; total: Omit<MonthRow, "month"> };
type Line = {
  id: number; month: string; folio: string | null; client: string | null; client_id: number | null; scheme: string | null; amc: string | null;
  type: string; status: string; gross: number; tds: number; gst: number; net: number; aum: number | null; rate: number | null;
  arn: string | null; paid_on: string | null; counted: boolean;
};
type Sent = { files: { filename: string; batch_id?: number; error?: string; message?: string | null }[] };

const MAX_MB = 50;
const MAX_FILES = 10;
const RTA_NAME: Record<string, string> = { CAMS: "CAMS", KFINTECH: "KFintech", mixed: "Both" };
const STATUS: Record<string, [string, "green" | "amber" | "red" | "grey" | "blue"]> = {
  queued: ["waiting", "amber"], processing: ["reading", "blue"], needs_mapping: ["map columns", "amber"],
  processed: ["imported", "green"], partial: ["partly imported", "amber"], failed: ["failed", "red"],
};
const running = (b: Batch) => b.status === "queued" || b.status === "processing";

function StatusBadge({ status }: { status: string }) {
  const [word, tone] = STATUS[status] ?? [status, "grey"];
  return <Badge tone={tone}>{word}</Badge>;
}

function period(b: Batch) {
  if (!b.months.length) return "–";
  const first = monthLabel(b.months[0]);
  const last = monthLabel(b.months[b.months.length - 1]);
  return first === last ? first : `${first} – ${last}`;
}

const monthColumns: Column<MonthRow>[] = [
  { key: "month", label: "Month", render: (r) => monthLabel(r.month), className: "whitespace-nowrap", mobile: "title" },
  { key: "lines", label: "Lines", align: "right", total: true, format: (n) => num(n, 0) },
  moneyCol<MonthRow>("upfront", "Upfront"),
  moneyCol<MonthRow>("trail", "Trail"),
  moneyCol<MonthRow>("incentive", "Incentive"),
  moneyCol<MonthRow>("clawback", "Clawbacks", { signed: true }),
  moneyCol<MonthRow>("tds", "TDS"),
  moneyCol<MonthRow>("gst", "GST"),
  moneyCol<MonthRow>("net", "Net paid"),
  moneyCol<MonthRow>("unpaid", "Not paid yet"),
  moneyCol<MonthRow>("counted", "In Brokerage"),
];

const lineColumns: Column<Line>[] = [
  { key: "month", label: "Month", render: (r) => monthLabel(r.month), className: "whitespace-nowrap", mobile: "detail" },
  { key: "client", label: "Investor", mobile: "title",
    render: (r) => (
      <>
        {r.client_id ? <Link href={`/clients/${r.client_id}`} className="font-medium text-brand hover:underline">{r.client}</Link>
          : <span className="font-medium">{r.client ?? "Not matched"}</span>}
        <div className="text-xs text-muted">Folio {r.folio ?? "–"}</div>
      </>
    ),
    value: (r) => r.client ?? "" },
  { key: "scheme", label: "Scheme", render: (r) => r.scheme ?? <span className="text-amber-700 dark:text-amber-300">Not matched</span>,
    value: (r) => r.scheme ?? "" },
  { key: "type", label: "Type", render: (r) => titleCase(r.type) },
  { key: "status", label: "Status", render: (r) => <Badge tone={r.status === "paid" ? "green" : r.status === "unpaid" ? "amber" : "grey"}>{r.status}</Badge> },
  moneyCol<Line>("gross", "Gross", { signed: true }),
  moneyCol<Line>("tds", "TDS"),
  moneyCol<Line>("net", "Net", { signed: true }),
  { key: "counted", label: "In Brokerage", render: (r) => (r.counted ? "Yes" : <span className="text-muted">No</span>), mobile: "hide" },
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
          Drop brokerage files here, or{" "}
          <button type="button" className="font-medium text-brand underline-offset-2 hover:underline" onClick={() => input.current?.click()}>
            choose files
          </button>
        </p>
        <p className="text-xs text-muted">CAMS WBR77, KFintech MFSD205 to 208. Zip, DBF, XLS, XLSX or CSV, up to {MAX_MB} MB each.</p>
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

/** Which column is which, for a layout this firm has not mapped before. */
function MappingForm({ batchId, request, catalogue, onDone }: { batchId: number; request: MappingRequest; catalogue: Catalogue; onDone: () => void }) {
  const queryClient = useQueryClient();
  const [rta, setRta] = useState(request.rta ?? "CAMS");
  const [layout, setLayout] = useState(request.layout ?? "OTHER");
  const [mapping, setMapping] = useState<Record<string, string>>(request.suggested);
  const save = useMutation({
    mutationFn: () => api.post<{ status: string; pending: number; also_queued: number[] }>(`/brokerage-files/batches/${batchId}/mapping`, { table: request.table, rta, layout, mapping }),
    meta: { toast: "Layout saved" },
    onSuccess: (r) => {
      queryClient.invalidateQueries({ queryKey: ["brokerage-files"] });
      if (!r.pending) onDone();
    },
  });
  const options = [{ value: "", label: "Not in this file" }, ...request.header.map((h) => ({ value: h, label: h }))];
  const chosen = new Set(Object.values(mapping).filter(Boolean));
  const missing = catalogue.required.filter((g) => !g.fields.some((f) => mapping[f])).map((g) => g.label);
  const layouts = catalogue.layouts.filter((l) => !l.rta || l.rta === rta);

  return (
    <div className="space-y-4">
      <p className="text-sm text-muted">
        {request.recognised ? "This looks like a brokerage report, but its exact columns are not public." : "We could not tell what this table is."}{" "}
        Check which column holds what. The choice is kept, and later files with the same columns are read without asking.
      </p>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Registrar" hint={request.rta_sure ? "Read from the file" : undefined}>
          <Select value={rta} disabled={request.rta_sure} onChange={(e) => {
            setRta(e.target.value);
            setLayout(catalogue.layouts.find((l) => l.rta === e.target.value)?.code ?? "OTHER");
          }} options={catalogue.rtas.map((r) => ({ value: r, label: RTA_NAME[r] ?? r }))} />
        </Field>
        <Field label="Report" hint={request.from_name ? "From the file's name" : undefined}>
          <Select value={layout} disabled={request.from_name} onChange={(e) => setLayout(e.target.value)} options={layouts.map((l) => ({ value: l.code, label: l.name }))} />
        </Field>
      </div>
      <div className="grid gap-x-3 gap-y-2.5 sm:grid-cols-2">
        {catalogue.fields.map((f) => {
          const value = mapping[f.key] ?? "";
          const clash = value && Object.entries(mapping).some(([k, v]) => k !== f.key && v === value);
          return (
            <Field key={f.key} label={f.label} hint={f.hint ?? undefined} error={clash ? "This column is chosen twice" : undefined}>
              <Select value={value} onChange={(e) => setMapping({ ...mapping, [f.key]: e.target.value })} options={options} />
            </Field>
          );
        })}
      </div>
      <div>
        <h3 className="mb-1.5 text-xs font-medium text-muted">
          First rows of {request.source} ({num(request.rows, 0)} rows)
        </h3>
        <div className="overflow-x-auto rounded-xl border border-line">
          <table className="w-full text-xs">
            <thead className="bg-surface-2">
              <tr>
                {request.header.map((h) => (
                  <th key={h} className={clsx("whitespace-nowrap px-2.5 py-1.5 text-left font-medium", !chosen.has(h) && "text-muted")}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {request.sample.map((row, i) => (
                <tr key={i} className="border-t border-line">
                  {row.map((cell, j) => <td key={j} className="whitespace-nowrap px-2.5 py-1.5">{cell}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="mt-1.5 text-xs text-muted">Columns in grey are not used; they are kept with each line as they are, except personal details.</p>
      </div>
      {missing.length > 0 && <p className="text-xs text-loss">Still needed: {missing.join(", ")}.</p>}
      <ErrorNote error={save.error} />
      <div className="flex justify-end">
        <Button variant="primary" disabled={missing.length > 0 || save.isPending} onClick={() => save.mutate()}>
          <Columns3 size={15} /> {save.isPending ? "Saving…" : "Save layout and import"}
        </Button>
      </div>
    </div>
  );
}

function BatchDialog({ batchId, onClose }: { batchId: number | null; onClose: () => void }) {
  const { arnId } = useArn();
  const { data, error } = useQuery({
    queryKey: ["brokerage-files", "batch", batchId],
    queryFn: () => api.get<Detail>(`/brokerage-files/batches/${batchId}`),
    enabled: batchId != null,
  });
  const { data: lines } = useQuery({
    queryKey: ["brokerage-files", "lines", batchId, arnId],
    queryFn: () => api.get<Line[]>("/brokerage-files/lines", { batch_id: batchId, arn_id: arnId, limit: 2000 }),
    enabled: batchId != null && !!data && !data.mapping_requests.length,
  });
  const request = data?.mapping_requests[0];
  return (
    <Modal title={request ? "Map the columns" : (data?.filename ?? "Brokerage file")} open={batchId != null} onClose={onClose} wide>
      <ErrorNote error={error} />
      {!data ? (
        !error && <Loading />
      ) : request && data.catalogue ? (
        <MappingForm key={`${data.id}-${request.table}`} batchId={data.id} request={request} catalogue={data.catalogue} onDone={onClose} />
      ) : (
        <div className="space-y-4">
          <div className="flex flex-wrap gap-x-6 gap-y-2 text-sm">
            {([["Rows", data.total_rows], ["Imported", data.imported], ["Now paid", data.updated], ["Duplicates", data.duplicates],
              ["Set aside", data.set_aside], ["Scheme not matched", data.unmatched], ["Errors", data.errors]] as [string, number][]).map(([label, v]) => (
              <div key={label}>
                <div className="text-xs text-muted">{label}</div>
                <div className="num text-lg font-semibold">{v}</div>
              </div>
            ))}
          </div>
          {data.error && <p className="text-sm text-loss">{data.error}</p>}
          {data.set_aside > 0 && <p className="text-xs text-muted">Set aside: lines under a broker code that is not one of your ARNs. They are not imported.</p>}
          {data.not_counted > 0 && (
            <p className="text-xs text-amber-700 dark:text-amber-300">
              {data.not_counted} paid lines have no known fund house, so they are not in the Brokerage figures. Map their schemes under RTA files, Scheme mapping.
            </p>
          )}
          {data.tables.filter((t) => t.message).map((t, i) => (
            <p key={i} className="text-xs text-muted">{t.source}: {t.message}</p>
          ))}
          {data.log.length > 0 && (
            <ul className="max-h-40 space-y-1 overflow-y-auto text-xs">
              {data.log.map((e, i) => (
                <li key={i} className={e.level === "error" ? "text-loss" : "text-muted"}>{e.row ? `Row ${e.row}: ` : ""}{e.message}</li>
              ))}
            </ul>
          )}
          {lines && <DataTable rows={lines} columns={lineColumns} rowKey={(r) => r.id} exportName={`brokerage-lines-${data.id}`} searchable empty="No lines from this file." />}
        </div>
      )}
    </Modal>
  );
}

export default function BrokerageImportPage() {
  const queryClient = useQueryClient();
  const { arnId } = useArn();
  const [files, setFiles] = useState<File[]>([]);
  const [fy, setFy] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const { confirm, dialog } = useConfirm();

  const { data: months, error: monthsError } = useQuery({
    queryKey: ["brokerage-files", "months", fy, arnId],
    queryFn: () => api.get<Months>("/brokerage-files/months", { fy: fy || null, arn_id: arnId }),
    placeholderData: (prev) => prev,
  });
  const year = fy || months?.fy || "";
  const { data: batches, error, isLoading } = useQuery({
    queryKey: ["brokerage-files", "batches", year],
    queryFn: () => api.get<Batch[]>("/brokerage-files/batches", { fy: year || null }),
    enabled: !!months,
    refetchInterval: (q) => (q.state.data?.some(running) ? 2500 : false),
  });
  const busy = batches?.filter(running).length ?? 0;
  const waiting = batches?.filter((b) => b.status === "needs_mapping") ?? [];

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["brokerage-files"] });
  const upload = useMutation({
    mutationFn: () => {
      const body = new FormData();
      for (const f of files) body.append("files", f);
      return api.post<Sent>("/brokerage-files/upload", body);
    },
    onSuccess: () => setFiles([]),
    onSettled: refresh,
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/brokerage-files/batches/${id}`),
    meta: { toast: "Removed" },
    onSettled: () => {
      refresh();
      queryClient.invalidateQueries({ queryKey: ["business"] });
    },
  });
  const again = useMutation({
    mutationFn: (id: number) => api.post(`/brokerage-files/batches/${id}/reprocess`),
    onSettled: refresh,
  });
  const tooBig = files.some((f) => f.size > MAX_MB * 1024 * 1024);
  const years = Array.from(new Set([...(months?.years ?? []), ...(months?.fy ? [months.fy] : [])]));
  const t = months?.total;

  const batchColumns: Column<Batch>[] = [
    { key: "created_at", label: "When", render: (b) => <span className="whitespace-nowrap">{fmtDate(b.created_at)}</span>, mobile: "detail" },
    { key: "filename", label: "File", mobile: "title", value: (b) => b.filename,
      render: (b) => (
        <button type="button" className="text-left" onClick={() => setOpen(b.id)}>
          <div className="font-medium hover:text-brand">{b.filename}</div>
          <div className="text-xs text-muted">
            {b.layout_name ?? (b.status === "queued" ? "Waiting to be read" : "Layout not known yet")}
            {b.source === "rta" ? " · sent by RTA files" : ""}
          </div>
        </button>
      ) },
    { key: "months", label: "Months", render: period, value: (b) => b.months[0] ?? "" },
    { key: "imported", label: "Imported", align: "right", total: true },
    { key: "duplicates", label: "Duplicates", align: "right", total: true },
    moneyCol<Batch>("gross", "Gross in file", { signed: true }),
    moneyCol<Batch>("net", "Net in file", { signed: true }),
    { key: "status", label: "Status", render: (b) => <StatusBadge status={b.status} />, mobile: "value" },
    { key: "actions", label: "", mobile: "hide",
      render: (b) => (
        <div className="flex justify-end gap-1" onClick={(e) => e.stopPropagation()}>
          {b.status === "needs_mapping" && <Button small variant="primary" onClick={() => setOpen(b.id)}>Map columns</Button>}
          {b.status === "failed" && (
            <Button small variant="ghost" aria-label={`Read ${b.filename} again`} disabled={again.isPending} onClick={() => again.mutate(b.id)}>
              <RotateCcw size={14} />
            </Button>
          )}
          {!running(b) && (
            <Button small variant="ghost" aria-label={`Remove ${b.filename}`} disabled={remove.isPending}
              onClick={async () => {
                const yes = await confirm({
                  title: `Remove ${b.filename}?`,
                  message: `Its ${b.imported} lines go with it. The months it covered are worked out again from the files that are left.`,
                  confirmLabel: "Remove",
                  danger: true,
                });
                if (yes) remove.mutate(b.id);
              }}>
              <Trash2 size={14} />
            </Button>
          )}
        </div>
      ) },
  ];

  return (
    <>
      <Link href="/business/brokerage" className="no-print mb-2 inline-flex items-center gap-1.5 text-sm text-muted hover:text-brand">
        <ArrowLeft size={14} /> Brokerage
      </Link>
      <PageHeader title="Brokerage files" hint="Bring in the brokerage statements CAMS and KFintech send. They replace the figures on the Brokerage page for the months they cover." />

      <div className="no-print mb-4 flex flex-wrap items-end gap-3">
        <Field label="Financial year">
          <Select className="w-36" value={year} onChange={(e) => setFy(e.target.value)} options={years.length ? years : [year || "–"]} />
        </Field>
      </div>
      <ErrorNote error={monthsError} />
      <StatGrid>
        <Stat label="In Brokerage" value={t ? inrShort(t.counted) : "–"} sub={t ? `${inr(t.counted)} · paid, clawbacks taken off` : undefined} />
        <Stat label="Trail" value={t ? inrShort(t.trail) : "–"} sub={t ? `Upfront ${inr(t.upfront)} · incentive ${inr(t.incentive)}` : undefined} />
        <Stat label="Clawbacks" value={t ? inr(t.clawback) : "–"} tone={t && t.clawback < 0 ? "text-loss" : undefined} />
        <Stat label="Net paid" value={t ? inrShort(t.net) : "–"} sub={t ? `TDS ${inr(t.tds)} · GST ${inr(t.gst)}` : undefined} />
      </StatGrid>

      <div className="mb-5 grid gap-4 lg:grid-cols-[3fr_2fr]">
        <Card title="Upload brokerage files">
          <Picker files={files} setFiles={(f) => {
            upload.reset();
            setFiles(f);
          }} />
          <div className="mt-4 flex flex-wrap items-center gap-3">
            <Button variant="primary" disabled={!files.length || tooBig || upload.isPending} onClick={() => upload.mutate()}>
              <Upload size={15} /> {upload.isPending ? "Uploading…" : files.length > 1 ? `Upload ${files.length} files` : "Upload"}
            </Button>
            <Link href="/rta/passwords" className="text-sm text-muted hover:text-brand">Zip passwords</Link>
          </div>
          <div className="mt-3">
            <ErrorNote error={upload.error} />
          </div>
          {upload.data && (
            <ul className="mt-1 space-y-1.5 text-sm">
              {upload.data.files.map((f, i) => (
                <li key={i} className="rounded-lg border border-line px-3 py-2">
                  <span className="font-medium">{f.filename}</span>
                  {f.error ? <span className="text-loss"> · {f.error}</span> : <span className="text-muted"> · queued for reading</span>}
                  {f.message && <div className="text-xs text-muted">{f.message}</div>}
                </li>
              ))}
            </ul>
          )}
          <p className="mt-4 text-xs text-muted">
            The registrars do not publish these reports&apos; columns, so the first file of each layout asks you which column is which. The
            same file can be uploaded twice safely: lines already held are left out. Brokerage files that come through RTA files arrive here too.
          </p>
        </Card>

        <div className="space-y-4">
          {waiting.length > 0 && (
            <Card title="Waiting for you">
              <ul className="space-y-2 text-sm">
                {waiting.map((b) => (
                  <li key={b.id} className="flex items-center gap-2">
                    <span className="min-w-0 flex-1 truncate">{b.filename}</span>
                    <Button small variant="primary" onClick={() => setOpen(b.id)}>Map columns</Button>
                  </li>
                ))}
              </ul>
            </Card>
          )}
          {busy > 0 && (
            <Notice>
              {busy === 1 ? "One file is" : `${busy} files are`} waiting for the background worker (<code>python -m app.jobs.worker</code>). They wait safely until it runs.
            </Notice>
          )}
          <Card title="What counts">
            <ul className="list-disc space-y-1.5 pl-4 text-sm text-muted">
              <li>The Brokerage page shows gross brokerage on paid lines. A clawback is taken off; lines not paid yet or forfeited are left out.</li>
              <li>Lines under a broker code that is not one of your ARNs are set aside.</li>
              <li>Removing a file works its months out again from the files that are left. Demo figures for those months do not come back.</li>
            </ul>
          </Card>
        </div>
      </div>

      <Card title={`Month by month${year ? `, ${year}` : ""}`} className="mb-5">
        {!months ? (
          !monthsError && <Loading />
        ) : months.months.length ? (
          <DataTable rows={months.months} columns={monthColumns} rowKey={(r) => r.month} exportName={`brokerage-files-${months.fy}`} />
        ) : (
          <Empty>No brokerage lines for {months.fy} yet.</Empty>
        )}
      </Card>

      <Card title="Files">
        <ErrorNote error={error} />
        {isLoading ? (
          <Loading />
        ) : (
          <DataTable rows={batches ?? []} columns={batchColumns} rowKey={(b) => b.id} onRowClick={(b) => setOpen(b.id)}
            empty="No brokerage files for this year yet." />
        )}
      </Card>

      <BatchDialog batchId={open} onClose={() => setOpen(null)} />
      {dialog}
    </>
  );
}
