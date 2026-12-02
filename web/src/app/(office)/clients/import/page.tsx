"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ArrowLeft, Download, Upload, X } from "lucide-react";
import Link from "next/link";
import { useRef, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Notice, PageHeader, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, num } from "@/lib/format";
import { TagChips, downloadFile } from "../shared";

type Status = "new" | "duplicate" | "erased" | "error";
type Row = {
  row: number; status: Status; messages: string[]; name: string | null; pan: string | null; email: string | null; mobile: string | null;
  city: string | null; dob: string | null; family: string | null; family_head: boolean; family_exists: boolean; leads: boolean;
  replaces_head: { id: number; name: string } | null; tags: string[]; existing: { id: number; name: string } | null;
};
type Counts = Record<Status, number>;
type FamilyPlan = {
  name: string; id: number | null; exists: boolean; head: { id: number; name: string; has_login: boolean } | null; new_members: number;
  new_head: string | null; head_changes: boolean; head_change_skipped: boolean;
};
type Preview = {
  file_name: string; columns: Record<string, string>; ignored_columns: string[]; total: number; counts: Counts; rows: Row[];
  families: FamilyPlan[]; replace_heads: boolean; room: { used: number; limit: number | null; label: string } | null;
};
type Result = { created: number; families_created: number; heads_changed: number; skipped: Omit<Counts, "new">; counts: Counts; rows: Row[] };

const MAX_MB = 5;
const STATUS: Record<Status, [string, "green" | "amber" | "red" | "grey"]> = {
  new: ["will be added", "green"], duplicate: ["already a client", "amber"], erased: ["erased", "grey"], error: ["needs fixing", "red"],
};
const FIELD_LABEL: Record<string, string> = {
  name: "Name", pan: "PAN", email: "Email", mobile: "Mobile", dob: "Date of birth", anniversary: "Anniversary", address: "Address",
  city: "City", state: "State", pincode: "Pincode", occupation: "Occupation", tax_status: "Tax status", risk_profile: "Risk profile",
  kyc_status: "KYC", family: "Family", family_head: "Family head", arn: "ARN", tags: "Tags", notes: "Notes",
};

const columns: Column<Row>[] = [
  { key: "row", label: "Row", align: "right", mobile: "detail" },
  {
    key: "name", label: "Name", mobile: "title",
    render: (r) => (
      <>
        <span className="font-medium">{r.name ?? "–"}</span>
        {r.existing && (
          <div className="text-xs text-muted">
            Same as <Link href={`/clients/${r.existing.id}`} className="text-brand hover:underline" onClick={(e) => e.stopPropagation()}>{r.existing.name}</Link>
          </div>
        )}
      </>
    ),
    value: (r) => r.name ?? "",
  },
  { key: "status", label: "Result", render: (r) => <Badge tone={STATUS[r.status][1]}>{STATUS[r.status][0]}</Badge>, value: (r) => STATUS[r.status][0] },
  { key: "pan", label: "PAN" },
  { key: "email", label: "Email", mobile: "hide" },
  { key: "mobile", label: "Mobile" },
  { key: "dob", label: "Born", render: (r) => (r.dob ? fmtDate(r.dob) : "–"), mobile: "hide" },
  {
    key: "family", label: "Family", value: (r) => r.family ?? "",
    render: (r) => (r.family ? (
      <>
        {r.family}{r.leads ? " (head)" : ""}
        {r.status === "new" && <div className="text-xs text-muted">{r.family_exists ? "joins an existing family" : "new family"}</div>}
      </>
    ) : "–"),
  },
  { key: "tags", label: "Tags", render: (r) => (r.tags.length ? <TagChips tags={r.tags} /> : "–"), value: (r) => r.tags.join("; "), mobile: "hide" },
  {
    key: "messages", label: "Notes", value: (r) => r.messages.join("; "),
    render: (r) => (r.messages.length ? <ul className={clsx("text-xs", r.status === "error" ? "text-loss" : "text-muted")}>{r.messages.map((m) => <li key={m}>{m}</li>)}</ul> : "–"),
  },
];

export default function ImportClientsPage() {
  const queryClient = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [over, setOver] = useState(false);
  const [show, setShow] = useState<"all" | Status>("all");
  const { confirm, dialog } = useConfirm();
  const [reportError, setReportError] = useState<unknown>(null);
  const [replaceHeads, setReplaceHeads] = useState(false);

  const form = () => {
    const body = new FormData();
    body.set("file", file!);
    return body;
  };
  const preview = useMutation({
    mutationFn: (replace: boolean) => api.post<Preview>("/clients/import/preview", form(), { replace_heads: replace || undefined }),
  });
  const run = useMutation({
    meta: { toast: "Clients imported" },
    mutationFn: () => api.post<Result>("/clients/import", form(), { replace_heads: replaceHeads || undefined }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["clients"] });
      queryClient.invalidateQueries({ queryKey: ["families"] });
    },
  });

  const choose = (list: FileList | null) => {
    const f = list?.[0];
    if (!f) return;
    setFile(f);
    preview.reset();
    run.reset();
    setShow("all");
    setReplaceHeads(false);
  };
  const big = !!file && file.size > MAX_MB * 1024 * 1024;
  const p = preview.data;
  const rows = p ? (show === "all" ? p.rows : p.rows.filter((r) => r.status === show)) : [];
  const overLimit = p?.room?.limit != null && p.room.used + p.counts.new > p.room.limit;
  const problems = p ? p.total - p.counts.new : 0;
  const joined = p?.families.filter((f) => f.exists) ?? [];
  const seenBy = joined.filter((f) => f.head?.has_login && !f.head_changes);
  const changing = joined.filter((f) => f.head_changes);
  const headChoice = joined.some((f) => f.head_changes || f.head_change_skipped);
  const toggleHeads = (on: boolean) => {
    setReplaceHeads(on);
    preview.mutate(on);
  };

  const report = async () => {
    setReportError(null);
    try {
      await downloadFile(`/clients/import/preview?format=csv${replaceHeads ? "&replace_heads=true" : ""}`, "import-problems.csv", form());
    } catch (e) {
      setReportError(e);
    }
  };

  return (
    <>
      <PageHeader title="Import clients" hint="Add many clients at once from a CSV or Excel sheet. You see every row before anything is saved.">
        <Link href="/clients"><Button><ArrowLeft size={16} /> Clients</Button></Link>
        <a href="/api/clients/import/template" download><Button><Download size={16} /> Sample sheet</Button></a>
      </PageHeader>

      {run.data ? (
        <Card title="Import finished">
          <StatGrid>
            <Stat label="Clients added" value={run.data.created} />
            <Stat label="Families started" value={run.data.families_created} sub={run.data.heads_changed ? `${run.data.heads_changed} ${run.data.heads_changed === 1 ? "family head" : "family heads"} changed` : undefined} />
            <Stat label="Already clients" value={run.data.skipped.duplicate} />
            <Stat label="Not imported" value={run.data.skipped.error + run.data.skipped.erased} />
          </StatGrid>
          {run.data.rows.length > 0 && (
            <div className="mt-4">
              <p className="mb-2 text-sm text-muted">These rows were left out:</p>
              <DataTable rows={run.data.rows} columns={columns} rowKey={(r) => r.row} exportName="import-left-out" />
            </div>
          )}
          <div className="mt-4 flex flex-wrap gap-2">
            <Link href="/clients"><Button variant="primary">See clients</Button></Link>
            <Button onClick={() => { setFile(null); preview.reset(); run.reset(); }}>Import another file</Button>
          </div>
        </Card>
      ) : (
        <>
          <Card title="1. Choose the sheet">
            <div
              onDragOver={(e) => { e.preventDefault(); setOver(true); }}
              onDragLeave={() => setOver(false)}
              onDrop={(e) => { e.preventDefault(); setOver(false); choose(e.dataTransfer.files); }}
              className={clsx(
                "flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed px-4 py-7 text-center text-sm transition-colors",
                over ? "border-brand bg-brand/8" : "border-line bg-canvas",
              )}
            >
              <Upload size={20} className="text-muted" />
              <p>
                Drop a sheet here, or{" "}
                <button type="button" className="font-medium text-brand underline-offset-2 hover:underline" onClick={() => input.current?.click()}>choose a file</button>
              </p>
              <p className="text-xs text-muted">CSV, XLSX or XLS, up to {MAX_MB} MB and 5,000 clients. The first row names the columns: Name is needed; PAN, Email, Mobile, Date of birth, City, Family, Family head and Tags are read when present.</p>
              <input ref={input} type="file" accept=".csv,.xlsx,.xls,text/csv" aria-label="Sheet" className="hidden" onChange={(e) => { choose(e.target.files); e.target.value = ""; }} />
            </div>
            {file && (
              <div className="mt-3 flex items-center gap-2 rounded-lg border border-line px-3 py-1.5 text-sm">
                <span className="min-w-0 flex-1 truncate">{file.name}</span>
                <span className={clsx("num shrink-0 text-xs", big ? "text-loss" : "text-muted")}>{big ? `over ${MAX_MB} MB` : `${num(file.size / 1024, 0)} KB`}</span>
                <button type="button" aria-label="Remove the file" className="shrink-0 rounded p-1 text-muted hover:bg-surface-2" onClick={() => { setFile(null); preview.reset(); }}>
                  <X size={14} />
                </button>
              </div>
            )}
            <div className="mt-3">
              <ErrorNote error={preview.error} />
              <Button variant="primary" disabled={!file || big || preview.isPending} onClick={() => preview.mutate(replaceHeads)}>
                {preview.isPending ? "Reading…" : "Preview"}
              </Button>
            </div>
          </Card>

          {p && (
            <Card title="2. Check the preview" className="mt-4">
              <p className="mb-3 text-sm text-muted">
                {p.file_name}: {p.total} {p.total === 1 ? "row" : "rows"}. Columns read: {Object.keys(p.columns).map((k) => FIELD_LABEL[k] ?? k).join(", ")}.
                {p.ignored_columns.length > 0 && ` Left out: ${p.ignored_columns.join(", ")}.`} Nothing is saved yet.
              </p>
              <StatGrid>
                <Stat label="Will be added" value={p.counts.new} />
                <Stat label="Already clients" value={p.counts.duplicate} sub="Same PAN, or same name and contact" />
                <Stat label="Need fixing" value={p.counts.error} />
                <Stat label="Erased at their request" value={p.counts.erased} />
              </StatGrid>
              {overLimit && p.room && (
                <Notice>
                  Your plan allows {p.room.limit} clients and you have {p.room.used}. Adding {p.counts.new} would go over. <Link href="/settings/billing" className="font-medium underline">Change plan</Link> or import fewer rows.
                </Notice>
              )}
              {joined.length > 0 && (
                <div className="mb-4 rounded-xl border border-line px-3 py-2.5 text-sm">
                  <p className="mb-1.5 font-medium">Existing families this sheet adds to</p>
                  <ul className="space-y-1">
                    {joined.map((f) => (
                      <li key={f.name}>
                        <span className="font-medium">{f.name}</span>: {f.new_members} new {f.new_members === 1 ? "member" : "members"}.{" "}
                        {f.head_changes && f.head ? (
                          <span className="text-loss">{f.new_head} becomes head in place of {f.head.name}{f.head.has_login ? `, whose investor login will no longer show the family` : ""}.</span>
                        ) : f.head ? (
                          <span className="text-muted">{f.head.name} stays head{f.head.has_login ? " and their investor login will show the new members" : ""}.</span>
                        ) : f.new_head ? (
                          <span className="text-muted">No head yet: {f.new_head} becomes head.</span>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                  {headChoice && (
                    <label className="mt-2.5 flex items-start gap-2 text-sm">
                      <input type="checkbox" className="mt-0.5 size-4 accent-brand" checked={replaceHeads} disabled={preview.isPending} onChange={(e) => toggleHeads(e.target.checked)} />
                      <span>Let the sheet change family heads. Rows marked as family head take the lead from the current head. Left off, the current heads stay and those rows join as members.</span>
                    </label>
                  )}
                </div>
              )}
              <Tabs
                value={show}
                onChange={setShow}
                tabs={[
                  { value: "all", label: `All ${p.total}` },
                  { value: "new", label: `New ${p.counts.new}` },
                  { value: "duplicate", label: `Duplicates ${p.counts.duplicate}` },
                  { value: "error", label: `Errors ${p.counts.error}` },
                  ...(p.counts.erased ? [{ value: "erased" as const, label: `Erased ${p.counts.erased}` }] : []),
                ]}
              />
              <DataTable rows={rows} columns={columns} rowKey={(r) => r.row} searchable empty="No rows here." />
              <ErrorNote error={run.error ?? reportError} />
              <div className="mt-4 flex flex-wrap items-center gap-2">
                <Button
                  variant="primary"
                  disabled={!p.counts.new || run.isPending || overLimit}
                  onClick={async () =>
                    (await confirm({
                      title: `Add ${p.counts.new} ${p.counts.new === 1 ? "client" : "clients"}?`,
                      message: (
                        <div className="space-y-2">
                          <p>
                            {problems
                              ? `${problems} ${problems === 1 ? "row is" : "rows are"} left out: duplicates, rows to fix and erased investors are never added. Download the problem rows to fix them and import them later.`
                              : "Every row in the sheet will be added."}
                          </p>
                          {joined.length > 0 && <p>New members join {joined.length === 1 ? "an existing family" : `${joined.length} existing families`}: {joined.map((f) => f.name).join(", ")}.</p>}
                          {seenBy.length > 0 && (
                            <p>These investor logins will see the new members&apos; holdings: {seenBy.map((f) => `${f.head!.name} (${f.name})`).join(", ")}.</p>
                          )}
                          {changing.length > 0 && (
                            <p className="text-loss">
                              Family heads change: {changing.map((f) => `${f.name}, ${f.head!.name} to ${f.new_head}${f.head!.has_login ? ` (${f.head!.name}'s login stops showing the family)` : ""}`).join("; ")}.
                            </p>
                          )}
                        </div>
                      ),
                      confirmLabel: "Import",
                    })) && run.mutate()
                  }
                >
                  {run.isPending ? "Importing…" : `Import ${p.counts.new} ${p.counts.new === 1 ? "client" : "clients"}`}
                </Button>
                {problems > 0 && <Button onClick={report}><Download size={16} /> Problem rows (CSV)</Button>}
              </div>
            </Card>
          )}
        </>
      )}
      {dialog}
    </>
  );
}
