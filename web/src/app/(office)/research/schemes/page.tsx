"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileSpreadsheet, GitCompareArrows, Layers } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, num } from "@/lib/format";
import type { SchemeRow } from "../shared";

type Page = { total: number; page: number; page_size: number; rows: SchemeRow[] };
type Filters = { categories: { name: string; sub_categories: { name: string; schemes: number }[] }[]; plans: string[]; options: string[] };
const SIZE = 50;

export default function SchemesPage() {
  const router = useRouter();
  const [text, setText] = useState("");
  const [q, setQ] = useState("");
  const [f, setF] = useState({ category: "", sub_category: "", amc_id: "", plan: "Regular", option: "", closed: false });
  const [page, setPage] = useState(1);
  const [picked, setPicked] = useState<SchemeRow[]>([]);
  const [files, setFiles] = useState(false);

  useEffect(() => {
    const t = setTimeout(() => {
      setQ(text.trim());
      setPage(1);
    }, 300);
    return () => clearTimeout(t);
  }, [text]);

  const filters = useQuery({ queryKey: ["research", "filters"], queryFn: () => api.get<Filters>("/research/filters"), staleTime: 3_600_000 });
  const amcs = useQuery({ queryKey: ["schemes", "amcs"], queryFn: () => api.get<{ id: number; name: string }[]>("/schemes/amcs"), staleTime: 3_600_000 });
  const { data, error, isLoading, isFetching } = useQuery({
    queryKey: ["research", "schemes", q, f, page],
    queryFn: () =>
      api.get<Page>("/research/schemes", {
        q, category: f.category, sub_category: f.sub_category, amc_id: f.amc_id, plan: f.plan, option: f.option,
        open_only: !f.closed, page, page_size: SIZE,
      }),
    placeholderData: (prev) => prev,
  });

  const set = (key: "category" | "sub_category" | "amc_id" | "plan" | "option") => (e: React.ChangeEvent<HTMLSelectElement>) => {
    setPage(1);
    setF((old) => ({ ...old, [key]: e.target.value, ...(key === "category" ? { sub_category: "" } : {}) }));
  };
  const toggle = (s: SchemeRow) => setPicked((old) => (old.some((x) => x.id === s.id) ? old.filter((x) => x.id !== s.id) : old.length < 10 ? [...old, s] : old));
  const subs = filters.data?.categories.find((c) => c.name === f.category)?.sub_categories ?? [];

  const columns: Column<SchemeRow>[] = [
    {
      key: "pick", label: "Pick", value: () => "",
      render: (s) => (
        <input
          type="checkbox"
          aria-label={`Compare ${s.name}`}
          checked={picked.some((x) => x.id === s.id)}
          disabled={picked.length >= 10 && !picked.some((x) => x.id === s.id)}
          onClick={(e) => e.stopPropagation()}
          onChange={() => toggle(s)}
        />
      ),
    },
    {
      key: "name", label: "Scheme",
      render: (s) => (
        <Link href={`/research/schemes/${s.id}`} className="font-medium hover:text-brand" onClick={(e) => e.stopPropagation()}>
          {s.name}
        </Link>
      ),
    },
    { key: "amc", label: "AMC" },
    { key: "category", label: "Category" },
    { key: "sub_category", label: "Sub-category" },
    { key: "plan", label: "Plan" },
    { key: "option", label: "Option" },
    { key: "nav", label: "NAV", align: "right", render: (s) => num(s.nav, 4) },
    { key: "nav_date", label: "NAV date", render: (s) => fmtDate(s.nav_date) },
    { key: "tracked", label: "History", value: (s) => (s.tracked ? "held" : ""), render: (s) => (s.tracked ? <Badge tone="green">Held</Badge> : <span className="text-muted">Not held yet</span>) },
  ];

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const pages = Math.max(1, Math.ceil(data.total / SIZE));

  return (
    <>
      <PageHeader title="Schemes" hint="Every scheme AMFI publishes a NAV for. Open one for its fact sheet, or tick schemes to compare (up to four) or to see their overlap (up to ten).">
        <Button onClick={() => setFiles(true)}>
          <FileSpreadsheet size={15} /> Fact-sheet files
        </Button>
        <Button disabled={picked.length < 2} onClick={() => router.push(`/research/overlap?ids=${picked.map((s) => s.id).join(",")}`)}>
          <Layers size={15} /> Overlap
        </Button>
        <Button variant="primary" disabled={picked.length < 2 || picked.length > 4} onClick={() => router.push(`/research/compare?ids=${picked.map((s) => s.id).join(",")}`)}>
          <GitCompareArrows size={15} /> Compare{picked.length ? ` (${picked.length})` : ""}
        </Button>
      </PageHeader>
      {files && <FactFiles onClose={() => setFiles(false)} />}
      <div className="mb-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-6">
        <Input aria-label="Search schemes" className="lg:col-span-2" placeholder="Search by name, e.g. flexi cap" value={text} onChange={(e) => setText(e.target.value)} />
        <Select aria-label="Category" value={f.category} onChange={set("category")} options={[{ value: "", label: "All categories" }, ...(filters.data?.categories ?? []).map((c) => c.name)]} />
        <Select aria-label="Sub-category" value={f.sub_category} onChange={set("sub_category")} disabled={!f.category} options={[{ value: "", label: f.category ? "All sub-categories" : "Pick a category first" }, ...subs.map((s) => ({ value: s.name, label: `${s.name} (${s.schemes})` }))]} />
        <Select aria-label="AMC" value={f.amc_id} onChange={set("amc_id")} options={[{ value: "", label: "All AMCs" }, ...(amcs.data ?? []).map((a) => ({ value: a.id, label: a.name }))]} />
        <div className="flex gap-2">
          <Select aria-label="Plan" value={f.plan} onChange={set("plan")} options={[{ value: "", label: "Any plan" }, "Regular", "Direct"]} />
          <Select aria-label="Option" value={f.option} onChange={set("option")} options={[{ value: "", label: "Any option" }, "Growth", "IDCW"]} />
        </div>
      </div>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2 text-sm">
        <label className="flex items-center gap-2 text-muted">
          <input
            type="checkbox"
            checked={f.closed}
            onChange={(e) => {
              setPage(1);
              setF((old) => ({ ...old, closed: e.target.checked }));
            }}
          />
          Include closed-ended and interval schemes
        </label>
        <span className="num text-muted">{isFetching ? "Searching…" : `${data.total.toLocaleString("en-IN")} schemes`}</span>
      </div>
      {picked.length > 0 && (
        <div className="mb-3 flex flex-wrap items-center gap-1.5 text-xs">
          <span className="text-muted">To compare:</span>
          {picked.map((s) => (
            <button key={s.id} onClick={() => toggle(s)} className="rounded-full bg-brand/10 px-2 py-0.5 text-brand" title="Remove">
              {s.name} ×
            </button>
          ))}
        </div>
      )}
      <DataTable rows={data.rows} columns={columns} rowKey={(s) => s.id} pageSize={SIZE} onRowClick={(s) => router.push(`/research/schemes/${s.id}`)} empty="No scheme matches these filters." />
      <div className="no-print mt-3 flex items-center justify-center gap-3 text-sm">
        <Button small disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>Previous</Button>
        <span className="num text-muted">Page {data.page} of {pages.toLocaleString("en-IN")}</span>
        <Button small disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>Next</Button>
      </div>
    </>
  );
}

type Load = {
  id: number; kind: "ter" | "aum"; source: string; file_name: string | null; period: string | null; rows: number; matched: number;
  unmatched: string[]; error: string | null; shared: boolean; created_at: string;
};

/** TER and fund size from AMFI's disclosure files: upload one, and see what the last loads matched. */
function FactFiles({ onClose }: { onClose: () => void }) {
  const client = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [kind, setKind] = useState<"ter" | "aum">("ter");
  const [period, setPeriod] = useState("");
  const loads = useQuery({ queryKey: ["research", "fact-loads"], queryFn: () => api.get<{ source: string; rows: Load[] }>("/research/facts/loads") });
  const upload = useMutation({
    mutationFn: (f: File) => {
      const form = new FormData();
      form.append("file", f);
      return api.post<Load>("/research/facts/upload", form, { kind, period: kind === "aum" ? period : undefined });
    },
    onSettled: () => {
      if (input.current) input.current.value = "";
    },
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["research", "fact-loads"] });
      client.invalidateQueries({ queryKey: ["research", "scheme"] });
      client.invalidateQueries({ queryKey: ["research", "compare"] });
    },
  });
  const last = upload.data;

  return (
    <Modal title="Fact-sheet files" open onClose={onClose} wide>
      <p className="mb-3 text-sm text-muted">
        Load expense ratios (TER) and fund sizes (AUM) from AMFI&apos;s public disclosures: download the TER table or the scheme-wise average AUM file from the AMFI website and upload it here
        (CSV, XLS or XLSX). Figures you load apply to your office only; figures you type on a scheme&apos;s page win over them.
      </p>
      <ErrorNote error={upload.error ?? loads.error} />
      <div className="grid gap-3 sm:grid-cols-3">
        <Field label="File">
          <Select value={kind} onChange={(e) => setKind(e.target.value as "ter" | "aum")} options={[{ value: "ter", label: "TER table" }, { value: "aum", label: "Average AUM" }]} />
        </Field>
        {kind === "aum" && (
          <Field label="Quarter" hint="Read from the file when it says">
            <Input value={period} onChange={(e) => setPeriod(e.target.value)} maxLength={40} placeholder="Jul - Sep 2026" />
          </Field>
        )}
        <div className="flex items-end">
          <input ref={input} type="file" accept=".csv,.xls,.xlsx" className="hidden" aria-label="Fact-sheet file" onChange={(e) => e.target.files?.[0] && upload.mutate(e.target.files[0])} />
          <Button variant="primary" className="w-full" disabled={upload.isPending} onClick={() => input.current?.click()}>
            <FileSpreadsheet size={15} /> {upload.isPending ? "Reading…" : "Upload file"}
          </Button>
        </div>
      </div>
      {last && (
        <p className="mt-3 text-sm">
          Read {last.rows.toLocaleString("en-IN")} rows; {last.matched.toLocaleString("en-IN")} schemes updated.
          {last.unmatched.length > 0 && <span className="text-muted"> Not matched: {last.unmatched.slice(0, 8).join("; ")}{last.unmatched.length > 8 ? "…" : ""}</span>}
        </p>
      )}
      <h3 className="mb-2 mt-5 text-sm font-semibold">Recent loads</h3>
      {loads.data?.source === "sample" && <p className="mb-2 text-xs text-amber-700 dark:text-amber-300">This server loads sample figures for a demonstration; they are marked Sample wherever they show.</p>}
      {!loads.data ? (
        <Loading />
      ) : loads.data.rows.length === 0 ? (
        <Empty>No TER or AUM file has been loaded yet.</Empty>
      ) : (
        <ul className="divide-y divide-line rounded-xl border border-line text-sm">
          {loads.data.rows.map((l) => (
            <li key={l.id} className="flex flex-wrap items-baseline justify-between gap-2 px-3 py-2">
              <span>
                <span className="font-medium">{l.kind === "ter" ? "TER" : "AUM"}</span>
                {l.period && <span className="text-muted"> · {l.period}</span>}
                <span className="text-muted"> · {l.file_name ?? (l.source === "sample" ? "Sample figures" : l.source)}</span>
                {l.shared && <span className="text-muted"> · for every office</span>}
              </span>
              <span className={`text-xs ${l.error ? "text-loss" : "text-muted"}`}>
                {l.error ? `Failed: ${l.error}` : `${l.matched.toLocaleString("en-IN")} of ${l.rows.toLocaleString("en-IN")} matched`} · {fmtDate(l.created_at)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Modal>
  );
}
