"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Download, Pencil, Plus, Trash2, Upload } from "lucide-react";
import Link from "next/link";
import { useRef, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { SchemePicker, type SchemeOption } from "@/components/pickers";
import { Badge, Button, Empty, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, pct } from "@/lib/format";

type AppliesTo = "scheme" | "amc_category" | "amc" | "category" | "all";
type Rate = {
  id: number; kind: "trail" | "upfront"; rate: number; amc_id: number | null; amc: string | null; scheme_id: number | null;
  scheme: string | null; category: string | null; arn_id: number | null; arn: string | null; effective_from: string;
  effective_to: string | null; source: "manual" | "csv"; note: string | null; applies_to: AppliesTo;
};
type Options = { amcs: { id: number; name: string; held: boolean }[]; categories: string[]; sub_categories: string[]; arns: { id: number; code: string }[] };
type ImportRow = {
  row: number; amc: string | null; scheme: string | null; category: string | null; kind: string; rate: number | string | null;
  effective_from: string | null; effective_to: string | null; arn: string | null; action: "add" | "update" | null; error: string | null;
};
type ImportResult = { rows: ImportRow[]; add: number; update: number; errors: number; applied: boolean };

const KEY = ["brokerage-recon", "rates"];
const today = () => new Date().toISOString().slice(0, 10);

function appliesText(r: Rate): string {
  switch (r.applies_to) {
    case "scheme": return r.scheme ?? "A scheme";
    case "amc_category": return `${r.amc} · ${r.category}`;
    case "amc": return `${r.amc} · every scheme`;
    case "category": return `${r.category} · every AMC`;
    default: return "Every scheme";
  }
}

// ---------------------------------------------------------------- add or edit

type Form = {
  kind: "trail" | "upfront"; scope: "scheme" | "amc" | "category"; amc_id: string; category: string; scheme: SchemeOption | null;
  arn_id: string; rate: string; effective_from: string; effective_to: string; note: string;
};

function formOf(r: Rate | null): Form {
  if (!r) return { kind: "trail", scope: "amc", amc_id: "", category: "", scheme: null, arn_id: "", rate: "", effective_from: `${today().slice(0, 4)}-04-01`, effective_to: "", note: "" };
  return {
    kind: r.kind, scope: r.scheme_id ? "scheme" : r.amc_id ? "amc" : "category", amc_id: r.amc_id ? String(r.amc_id) : "",
    category: r.category ?? "", scheme: r.scheme_id ? ({ id: r.scheme_id, name: r.scheme ?? "" } as SchemeOption) : null,
    arn_id: r.arn_id ? String(r.arn_id) : "", rate: String(r.rate), effective_from: r.effective_from, effective_to: r.effective_to ?? "", note: r.note ?? "",
  };
}

function RateForm({ editing, options, onClose }: { editing: Rate | null; options: Options; onClose: () => void }) {
  const queryClient = useQueryClient();
  const [f, setF] = useState<Form>(() => formOf(editing));
  const set = <K extends keyof Form>(k: K, v: Form[K]) => setF((x) => ({ ...x, [k]: v }));
  const save = useMutation({
    mutationFn: () => {
      const body = {
        kind: f.kind, rate: f.rate.trim(), effective_from: f.effective_from, effective_to: f.effective_to || null, note: f.note.trim() || null,
        arn_id: f.arn_id ? Number(f.arn_id) : null,
        scheme_id: f.scope === "scheme" ? (f.scheme?.id ?? null) : null,
        amc_id: f.scope === "amc" && f.amc_id ? Number(f.amc_id) : null,
        category: f.scope !== "scheme" ? f.category || null : null,
      };
      return editing ? api.patch<Rate>(`/brokerage-recon/rates/${editing.id}`, body) : api.post<Rate>("/brokerage-recon/rates", body);
    },
    meta: { toast: editing ? "Rate saved" : "Rate added" },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["brokerage-recon"] });
      onClose();
    },
  });
  const missing = !f.rate.trim() || !f.effective_from || (f.scope === "scheme" ? !f.scheme : f.scope === "amc" ? !f.amc_id : !f.category);
  const categoryOptions = [
    { value: "", label: f.scope === "amc" ? "Every scheme of the AMC" : "Choose a category" },
    ...options.categories.map((c) => ({ value: c, label: c })),
    ...options.sub_categories.map((c) => ({ value: c, label: c })),
  ];
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        if (!missing) save.mutate();
      }}
      className="space-y-3"
    >
      <div className="grid gap-3 lg:grid-cols-2">
        <Field label="Kind">
          <Select value={f.kind} onChange={(e) => set("kind", e.target.value as Form["kind"])} options={[{ value: "trail", label: "Trail (a year, on AUM)" }, { value: "upfront", label: "Upfront (on money put in)" }]} />
        </Field>
        <Field label="For">
          <Select
            value={f.scope}
            onChange={(e) => set("scope", e.target.value as Form["scope"])}
            options={[{ value: "amc", label: "An AMC's schemes" }, { value: "scheme", label: "One scheme" }, { value: "category", label: "A category, every AMC" }]}
          />
        </Field>
      </div>
      {f.scope === "scheme" && (
        <Field label="Scheme">
          <SchemePicker value={f.scheme} onChange={(s) => set("scheme", s)} plan={null} />
        </Field>
      )}
      {f.scope === "amc" && (
        <Field label="AMC">
          <Select value={f.amc_id} onChange={(e) => set("amc_id", e.target.value)} options={[{ value: "", label: "Choose an AMC" }, ...options.amcs.map((a) => ({ value: a.id, label: a.name }))]} />
        </Field>
      )}
      {f.scope !== "scheme" && (
        <Field label="Category" hint={f.scope === "amc" ? "Leave empty for all of the AMC's schemes." : undefined}>
          <Select value={f.category} onChange={(e) => set("category", e.target.value)} options={categoryOptions} />
        </Field>
      )}
      <div className="grid gap-3 lg:grid-cols-3">
        <Field label="Rate (% a year)" hint={f.kind === "upfront" ? "Per cent of the amount" : "0.85 means 0.85%"}>
          <Input inputMode="decimal" value={f.rate} onChange={(e) => set("rate", e.target.value)} placeholder="0.85" />
        </Field>
        <Field label="From">
          <Input type="date" value={f.effective_from} onChange={(e) => set("effective_from", e.target.value)} />
        </Field>
        <Field label="Until" hint="Empty: until a newer rate">
          <Input type="date" value={f.effective_to} min={f.effective_from} onChange={(e) => set("effective_to", e.target.value)} />
        </Field>
      </div>
      <div className="grid gap-3 lg:grid-cols-2">
        <Field label="ARN">
          <Select value={f.arn_id} onChange={(e) => set("arn_id", e.target.value)} options={[{ value: "", label: "Every ARN" }, ...options.arns.map((a) => ({ value: a.id, label: a.code }))]} />
        </Field>
        <Field label="Note">
          <Input value={f.note} maxLength={200} onChange={(e) => set("note", e.target.value)} placeholder="Rate letter reference" />
        </Field>
      </div>
      <ErrorNote error={save.error} />
      <div className="flex justify-end gap-2">
        <Button type="button" onClick={onClose}>Cancel</Button>
        <Button type="submit" variant="primary" disabled={missing || save.isPending}>{save.isPending ? "Saving…" : editing ? "Save" : "Add rate"}</Button>
      </div>
    </form>
  );
}

// ---------------------------------------------------------------- CSV import

const importColumns: Column<ImportRow>[] = [
  { key: "row", label: "Row", align: "right", mobile: "detail" },
  { key: "for", label: "For", mobile: "title", value: (r) => r.scheme ?? [r.amc, r.category].filter(Boolean).join(" · "), render: (r) => r.scheme ?? ([r.amc, r.category].filter(Boolean).join(" · ") || "–") },
  { key: "kind", label: "Kind" },
  { key: "rate", label: "Rate", align: "right", render: (r) => (typeof r.rate === "number" ? pct(r.rate, 2) : (r.rate ?? "–")) },
  { key: "effective_from", label: "From", render: (r) => (r.effective_from && !r.error ? fmtDate(r.effective_from) : (r.effective_from ?? "–")) },
  { key: "effective_to", label: "Until", render: (r) => (r.effective_to && !r.error ? fmtDate(r.effective_to) : (r.effective_to ?? "–")), mobile: "hide" },
  {
    key: "action", label: "", mobile: "value",
    render: (r) => (r.error ? <span className="text-loss">{r.error}</span> : <Badge tone={r.action === "add" ? "green" : "blue"}>{r.action === "add" ? "new" : "replaces rate"}</Badge>),
    value: (r) => r.error ?? r.action,
  },
];

function ImportRates({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const send = (f: File, apply: boolean) => {
    const body = new FormData();
    body.append("file", f);
    return api.post<ImportResult>("/brokerage-recon/rates/import", body, { apply });
  };
  const check = useMutation({ mutationFn: (f: File) => send(f, false) });
  const apply = useMutation({
    mutationFn: () => send(file!, true),
    meta: { toast: "Rates saved" },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["brokerage-recon"] });
      onClose();
    },
  });
  const result = check.data;
  const good = result ? result.add + result.update : 0;
  return (
    <div className="space-y-3">
      <p className="text-sm text-muted">
        One rate a row. Columns: <b>amc</b>, <b>scheme</b> (AMFI code, ISIN or exact name), <b>category</b>, <b>kind</b> (trail or upfront),{" "}
        <b>rate</b> (per cent), <b>effective_from</b>, and if you have them <b>effective_to</b>, <b>arn</b> and <b>note</b>. A file with{" "}
        <b>trail</b> and <b>upfront</b> columns gives both rates from one row. The file is checked first; nothing is saved until you say so.
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <input
          ref={input}
          type="file"
          accept=".csv,text/csv"
          aria-label="Rate card file"
          className="hidden"
          onChange={(e) => {
            const f = e.target.files?.[0];
            if (f) {
              setFile(f);
              check.mutate(f);
            }
            e.target.value = "";
          }}
        />
        <Button onClick={() => input.current?.click()} disabled={check.isPending}><Upload size={15} /> {file ? "Choose another file" : "Choose a CSV file"}</Button>
        <a href="/api/brokerage-recon/rates/template.csv" download className="text-sm text-brand hover:underline">Example file</a>
        {file && <span className="text-sm text-muted">{file.name}</span>}
      </div>
      <ErrorNote error={check.error ?? apply.error} />
      {check.isPending && <Loading />}
      {result && (
        <>
          <p className="text-sm">
            {result.add} new, {result.update} replacing a saved rate{result.errors ? `, ${result.errors} with a problem (left out)` : ""}.
          </p>
          <DataTable rows={result.rows} columns={importColumns} rowKey={(r, i) => `${r.row}-${r.kind}-${i}`} pageSize={50} />
        </>
      )}
      <div className="flex justify-end gap-2">
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="primary" disabled={!result || !good || apply.isPending} onClick={() => apply.mutate()}>
          {apply.isPending ? "Saving…" : `Save ${good} rate${good === 1 ? "" : "s"}`}
        </Button>
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- the page

export default function RateCardsPage() {
  const queryClient = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [kind, setKind] = useState("");
  const [amc, setAmc] = useState("");
  const [on, setOn] = useState("");
  const [editing, setEditing] = useState<Rate | null>(null);
  const [adding, setAdding] = useState(false);
  const [importing, setImporting] = useState(false);
  const filters = { kind: kind || null, amc_id: amc || null, on: on || null };
  const { data, error, isLoading } = useQuery({
    queryKey: [...KEY, filters],
    queryFn: () => api.get<{ rates: Rate[]; count: number }>("/brokerage-recon/rates", filters),
    placeholderData: (prev) => prev,
  });
  const { data: options } = useQuery({ queryKey: [...KEY, "options"], queryFn: () => api.get<Options>("/brokerage-recon/rates/options"), staleTime: 300_000 });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/brokerage-recon/rates/${id}`),
    meta: { toast: "Rate removed" },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["brokerage-recon"] }),
  });

  const rates = data?.rates ?? [];
  const inForce = rates.filter((r) => r.effective_from <= today() && (!r.effective_to || r.effective_to >= today()));
  const columns: Column<Rate>[] = [
    { key: "for", label: "For", mobile: "title", value: appliesText, render: (r) => <span className="font-medium">{appliesText(r)}</span> },
    { key: "kind", label: "Kind", render: (r) => <Badge tone={r.kind === "trail" ? "blue" : "amber"}>{r.kind}</Badge>, mobile: "detail" },
    { key: "rate", label: "Rate", align: "right", render: (r) => `${pct(r.rate, 2)}${r.kind === "trail" ? " a year" : ""}`, mobile: "value" },
    { key: "effective_from", label: "From", render: (r) => fmtDate(r.effective_from), className: "whitespace-nowrap" },
    { key: "effective_to", label: "Until", render: (r) => (r.effective_to ? fmtDate(r.effective_to) : "a newer rate"), className: "whitespace-nowrap" },
    { key: "arn", label: "ARN", render: (r) => r.arn ?? "Every ARN", mobile: "hide" },
    { key: "note", label: "Note", render: (r) => r.note ?? (r.source === "csv" ? "From a file" : "–"), mobile: "hide" },
    {
      key: "actions", label: "", mobile: "hide",
      render: (r) => (
        <div className="flex justify-end gap-1" onClick={(e) => e.stopPropagation()}>
          <Button small variant="ghost" aria-label="Edit rate" onClick={() => setEditing(r)}><Pencil size={14} /></Button>
          <Button
            small
            variant="ghost"
            aria-label="Remove rate"
            onClick={async () => {
              const yes = await confirm({
                title: "Remove this rate?",
                message: `${appliesText(r)}: ${pct(r.rate, 2)} from ${fmtDate(r.effective_from)}. The reconciliation stops expecting brokerage at this rate.`,
                confirmLabel: "Remove",
                danger: true,
              });
              if (yes) remove.mutate(r.id);
            }}
          >
            <Trash2 size={14} />
          </Button>
        </div>
      ),
    },
  ];

  return (
    <>
      <Link href="/business/brokerage" className="no-print mb-2 inline-flex items-center gap-1.5 text-sm text-muted hover:text-brand">
        <ArrowLeft size={14} /> Brokerage
      </Link>
      <PageHeader title="Rate cards" hint="The brokerage each fund house has agreed to pay you. The reconciliation on the Brokerage page works out what you should have earned from these.">
        <Button onClick={() => setImporting(true)}><Upload size={15} /> Import CSV</Button>
        <Button variant="primary" onClick={() => setAdding(true)} disabled={!options}><Plus size={15} /> Add a rate</Button>
      </PageHeader>
      <StatGrid>
        <Stat label="Rates saved" value={String(data?.count ?? "–")} />
        <Stat label="In force today" value={data ? String(inForce.length) : "–"} sub={on ? "Of the rates shown" : undefined} />
        <Stat label="AMCs covered" value={data ? String(new Set(rates.map((r) => r.amc_id).filter(Boolean)).size) : "–"} />
        <Stat label="Your AMCs" value={options ? String(options.amcs.filter((a) => a.held).length) : "–"} sub="Fund houses your clients hold" />
      </StatGrid>
      <div className="no-print mb-4 flex flex-wrap items-end gap-3">
        <Field label="Kind">
          <Select className="w-36" value={kind} onChange={(e) => setKind(e.target.value)} options={[{ value: "", label: "Both" }, { value: "trail", label: "Trail" }, { value: "upfront", label: "Upfront" }]} />
        </Field>
        <Field label="AMC">
          <Select className="w-64" value={amc} onChange={(e) => setAmc(e.target.value)} options={[{ value: "", label: "Every AMC" }, ...(options?.amcs ?? []).map((a) => ({ value: a.id, label: a.name }))]} />
        </Field>
        <Field label="In force on">
          <Input type="date" className="w-44" value={on} onChange={(e) => setOn(e.target.value)} />
        </Field>
        {(kind || amc || on) && <Button onClick={() => { setKind(""); setAmc(""); setOn(""); }}>Clear</Button>}
      </div>
      <ErrorNote error={error ?? remove.error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : !data.count && !(kind || amc || on) ? (
        <Empty>
          No rates yet. Add the trail rates from each AMC&apos;s rate letter, one by one or from a CSV file
          {" "}(<a href="/api/brokerage-recon/rates/template.csv" download className="text-brand hover:underline">example file</a>).
        </Empty>
      ) : (
        <DataTable
          rows={rates}
          columns={columns}
          rowKey={(r) => r.id}
          onRowClick={(r) => setEditing(r)}
          searchable
          empty="No rate fits these filters."
          toolbar={
            <a href="/api/brokerage-recon/rates/export.csv" download className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-line bg-surface px-3 text-xs font-medium hover:border-brand/40 hover:bg-surface-2">
              <Download size={14} /> Download as CSV
            </a>
          }
        />
      )}
      <Notice>
        When more than one rate fits a scheme, the closest one counts: the scheme&apos;s own rate, then the AMC with its sub-category, the AMC with
        its category, the AMC, and last a category across AMCs; a rate for one ARN beats one for every ARN. Among equally close rates the one that
        took effect last counts, so a new rate letter replaces the old from its date without editing the old one.
      </Notice>

      <Modal title={editing ? "Edit rate" : "Add a rate"} open={adding || !!editing} onClose={() => { setAdding(false); setEditing(null); }} wide>
        {options && (adding || editing) && <RateForm key={editing?.id ?? "new"} editing={editing} options={options} onClose={() => { setAdding(false); setEditing(null); }} />}
      </Modal>
      <Modal title="Import rates from a CSV file" open={importing} onClose={() => setImporting(false)} wide>
        {importing && <ImportRates onClose={() => setImporting(false)} />}
      </Modal>
      {dialog}
    </>
  );
}
