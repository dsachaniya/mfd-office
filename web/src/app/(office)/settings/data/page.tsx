"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, FileArchive, Plus, ShieldAlert, Trash2, Undo2 } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

// ---------------------------------------------------------------- types

type Kind = "access" | "correction" | "erasure" | "grievance";
type Status = "open" | "in_progress" | "completed" | "rejected" | "withdrawn";
type DataRequest = {
  id: number; kind: Kind; kind_label: string; status: Status; status_label: string; details: string | null; response: string | null;
  channel: "investor" | "office"; client_id: number | null; client_name: string | null; requested_by_name: string | null;
  created_at: string; due_at: string; closed_at: string | null; overdue: boolean; days_left: number | null; due_soon: boolean;
  result: { mode: "anonymised" | "deleted"; hold: boolean; removed: Record<string, number> } | null;
};
type Export = {
  id: number; scope: "firm" | "client"; client_id: number | null; client_name: string | null; include_raw: boolean;
  status: "queued" | "running" | "ready" | "failed" | "expired"; counts: Record<string, number> | null; size: number | null;
  error: string | null; created_at: string; expires_at: string | null; can_download: boolean;
};
type Timeline = {
  request_due_days: number; export_link_hours: number; closure_grace_days: number; raw_file_days: number; ledger_hold_years: number;
  backup_retention_days: number; session_days: number; job_days: number; billing_retention_years: number;
};
type Overview = {
  firm: { id: number; name: string };
  closure: { closing: boolean; requested_at: string | null; delete_after: string | null; days_left: number | null; grace_days: number };
  requests: { open: number; overdue: number; due_soon: number };
  timeline: Timeline;
  is_partner: boolean;
  two_step_on: boolean;
};

const KINDS: { value: Kind; label: string }[] = [
  { value: "access", label: "A copy of their data" },
  { value: "correction", label: "Correct their data" },
  { value: "erasure", label: "Erase their data" },
  { value: "grievance", label: "A complaint about their data" },
];
const STATUS_TONE: Record<Status, "green" | "amber" | "red" | "grey" | "blue"> = {
  open: "blue", in_progress: "amber", completed: "green", rejected: "red", withdrawn: "grey",
};
const EXPORT_TONE: Record<Export["status"], "green" | "amber" | "red" | "grey"> = {
  queued: "amber", running: "amber", ready: "green", failed: "red", expired: "grey",
};
const keys = { overview: ["data", "overview"], exports: ["data", "exports"], requests: (s: string) => ["data", "requests", s] };

function size(bytes: number | null): string {
  if (bytes == null) return "–";
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function dateTime(d: string | null): string {
  if (!d) return "–";
  return new Date(d).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

/** A sensitive action that may ask for a code from the authenticator app first, then runs again with it. */
function useTwoStep() {
  const [needCode, setNeedCode] = useState(false);
  const [code, setCode] = useState("");
  const confirmFirst = async () => {
    if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
  };
  const onError = (err: unknown) => {
    if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
  };
  const reset = () => { setNeedCode(false); setCode(""); };
  const field = needCode ? (
    <Field label="Code from your authenticator app, to confirm it is you">
      <Input inputMode="numeric" autoComplete="one-time-code" maxLength={11} value={code} onChange={(e) => setCode(e.target.value)}
        className="text-center font-mono text-lg tracking-[0.3em] lg:text-base" autoFocus />
    </Field>
  ) : null;
  return { needCode, code, confirmFirst, onError, reset, field, blocked: needCode && !code };
}

async function openDownload(id: number) {
  const { url } = await api.get<{ url: string }>(`/data/exports/${id}/link`);
  window.location.href = url;
}

// ---------------------------------------------------------------- exports

function ExportCard({ overview }: { overview: Overview }) {
  const queryClient = useQueryClient();
  const [scope, setScope] = useState<"firm" | "client">(overview.is_partner ? "firm" : "client");
  const [clientId, setClientId] = useState<number | null>(null);
  const [raw, setRaw] = useState(false);
  const twoStep = useTwoStep();
  const { data: exports = [], error: listError } = useQuery({
    queryKey: keys.exports,
    queryFn: () => api.get<Export[]>("/data/exports"),
    refetchInterval: (q) => ((q.state.data ?? []).some((e) => e.status === "queued" || e.status === "running") ? 3000 : false),
  });
  const start = useMutation({
    meta: { toast: "Export started. We will email you the link." },
    mutationFn: async () => {
      await twoStep.confirmFirst();
      return api.post<Export>("/data/exports", { scope, client_id: scope === "client" ? clientId : null, include_raw: raw });
    },
    onSuccess: () => { twoStep.reset(); queryClient.invalidateQueries({ queryKey: keys.exports }); },
    onError: twoStep.onError,
  });
  const download = useMutation({ mutationFn: openDownload });

  const columns: Column<Export>[] = [
    { key: "created_at", label: "Made", render: (e) => dateTime(e.created_at), value: (e) => e.created_at, mobile: "title" },
    { key: "scope", label: "What", render: (e) => (e.scope === "firm" ? "Whole firm" : e.client_name ?? "One investor"), value: (e) => e.scope },
    { key: "status", label: "Status", render: (e) => <Badge tone={EXPORT_TONE[e.status]}>{e.status === "running" ? "being made" : e.status}</Badge> },
    { key: "size", label: "Size", align: "right", render: (e) => size(e.size), value: (e) => e.size ?? 0 },
    { key: "expires_at", label: "Link works until", render: (e) => (e.can_download ? dateTime(e.expires_at) : "–"), value: (e) => e.expires_at ?? "" },
    {
      key: "download", label: "", mobile: "value",
      render: (e) => e.can_download ? (
        <Button small onClick={(ev) => { ev.stopPropagation(); download.mutate(e.id); }} disabled={download.isPending} aria-label="Download export">
          <Download size={13} /> Download
        </Button>
      ) : e.status === "failed" ? <span className="text-xs text-loss">{e.error}</span> : null,
    },
  ];

  return (
    <Card title="Export your data">
      <p className="mb-4 text-sm text-muted">
        A ZIP with every client, family, folio, transaction, SIP, goal, other asset, brokerage row and upload record, in CSV and JSON.
        It is made in the background and the link is emailed to you; it works for {overview.timeline.export_link_hours} hours, only while you are signed in.
      </p>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); start.mutate(); }}>
        <div className="flex flex-col gap-3 lg:flex-row lg:items-end">
          <Field label="What to export" className="lg:w-56">
            <Select value={scope} onChange={(e) => setScope(e.target.value as "firm" | "client")}
              options={[...(overview.is_partner ? [{ value: "firm", label: "The whole firm" }] : []), { value: "client", label: "One investor" }]} />
          </Field>
          {scope === "client" && (
            <Field label="Investor">
              <ClientPicker value={clientId} onChange={setClientId} />
            </Field>
          )}
        </div>
        <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-1" checked={raw} onChange={(e) => setRaw(e.target.checked)} />
          <span>Include the raw files too (registrar files, CAS statements and documents). The ZIP gets much larger.</span>
        </label>
        {twoStep.field}
        <ErrorNote error={start.error ?? download.error ?? listError} />
        <Button variant="primary" type="submit" disabled={start.isPending || twoStep.blocked || (scope === "client" && !clientId)}>
          <FileArchive size={15} /> {start.isPending ? "Starting…" : "Start export"}
        </Button>
      </form>
      {exports.length > 0 && (
        <div className="mt-5">
          <DataTable rows={exports} columns={columns} rowKey={(e) => e.id} pageSize={10} />
        </div>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- requests

function NewRequestDialog({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const [clientId, setClientId] = useState<number | null>(null);
  const [kind, setKind] = useState<Kind>("access");
  const [details, setDetails] = useState("");
  const add = useMutation({
    meta: { toast: "Request logged" },
    mutationFn: () => api.post("/data/requests", { client_id: clientId, kind, details }),
    onSuccess: () => { queryClient.invalidateQueries({ queryKey: ["data"] }); onClose(); },
  });
  return (
    <Modal title="Log a data request" open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); add.mutate(); }}>
        <p className="text-sm text-muted">For a request that came by phone, letter or email. Investors can also make one themselves from My data.</p>
        <Field label="Investor"><ClientPicker value={clientId} onChange={setClientId} className="w-full" /></Field>
        <Field label="They asked for">
          <Select value={kind} onChange={(e) => setKind(e.target.value as Kind)} options={KINDS} />
        </Field>
        <Field label="What they said" hint="Optional. Write down what they asked for, in their words.">
          <Textarea value={details} maxLength={4000} onChange={(e) => setDetails(e.target.value)} />
        </Field>
        <ErrorNote error={add.error} />
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" type="submit" disabled={!clientId || add.isPending}>{add.isPending ? "Saving…" : "Log request"}</Button>
        </div>
      </form>
    </Modal>
  );
}

function RequestDialog({ row, overview, onClose }: { row: DataRequest; overview: Overview; onClose: () => void }) {
  const queryClient = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const open = row.status === "open" || row.status === "in_progress";
  const [status, setStatus] = useState<Status>(row.status);
  const [response, setResponse] = useState(row.response ?? "");
  const [hold, setHold] = useState<"auto" | "keep" | "delete">("auto");
  const twoStep = useTwoStep();
  const done = () => { queryClient.invalidateQueries({ queryKey: ["data"] }); onClose(); };
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => api.patch(`/data/requests/${row.id}`, { status, response }),
    onSuccess: done,
  });
  const erase = useMutation({
    meta: { toast: "The investor's data was erased" },
    mutationFn: async () => {
      await twoStep.confirmFirst();
      return api.post(`/data/requests/${row.id}/erase`, { hold: hold === "auto" ? null : hold === "keep", response: response || null });
    },
    onSuccess: done,
    onError: twoStep.onError,
  });
  const statuses = [
    { value: "open", label: "Open" },
    { value: "in_progress", label: "In progress" },
    ...(row.kind === "erasure" ? [] : [{ value: "completed", label: "Completed" }]),
    { value: "rejected", label: "Turned down" },
  ];
  const askErase = async () => {
    const yes = await confirm({
      title: `Erase ${row.client_name ?? "this investor"}'s data?`,
      message: (
        <>
          Their sign-in, files, bank accounts, nominees, goals and other assets are deleted and their name, PAN and contacts are wiped.
          {hold === "delete"
            ? " Their folios and transactions are deleted too."
            : hold === "keep"
              ? " Their folios and transactions are kept without anything that names them."
              : ` Their transactions are kept without anything that names them if any is younger than ${overview.timeline.ledger_hold_years} years; otherwise they are deleted too.`}{" "}
          Their name also goes from brokerage lines, leads and mail they sent, and registrar files will not add them back.
          This cannot be undone.
        </>
      ),
      confirmLabel: "Erase",
      danger: true,
    });
    if (yes) erase.mutate();
  };

  return (
    <Modal title={`${row.kind_label}: ${row.client_name ?? "investor"}`} open onClose={onClose}>
      <div className="space-y-4">
        <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm">
          <dt className="text-muted">Made</dt>
          <dd>{fmtDate(row.created_at)} {row.channel === "office" ? `(logged by ${row.requested_by_name ?? "the office"})` : "(by the investor)"}</dd>
          <dt className="text-muted">Due by</dt>
          <dd className={row.overdue ? "font-medium text-loss" : undefined}>{fmtDate(row.due_at)}{row.overdue ? " (overdue)" : ""}</dd>
          <dt className="text-muted">Status</dt>
          <dd><Badge tone={STATUS_TONE[row.status]}>{row.status_label}</Badge></dd>
        </dl>
        {row.details && <p className="whitespace-pre-wrap rounded-xl bg-surface-2 px-3 py-2.5 text-sm">{row.details}</p>}
        {row.result && (
          <p className="text-sm text-muted">
            {row.result.mode === "anonymised" ? "Erased; transactions kept without a name under the retention hold." : "Erased with everything about them."}
          </p>
        )}
        {open ? (
          <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
            <Field label="Status"><Select value={status} onChange={(e) => setStatus(e.target.value as Status)} options={statuses} /></Field>
            <Field label="Answer to the investor" hint="Emailed to them when you complete or turn down the request.">
              <Textarea value={response} maxLength={4000} onChange={(e) => setResponse(e.target.value)} />
            </Field>
            <ErrorNote error={save.error} />
            <div className="flex justify-end gap-2">
              <Button type="button" onClick={onClose}>Close</Button>
              <Button variant="primary" type="submit" disabled={save.isPending}>{save.isPending ? "Saving…" : "Save"}</Button>
            </div>
          </form>
        ) : (
          row.response && <p className="whitespace-pre-wrap text-sm"><span className="text-muted">Answer: </span>{row.response}</p>
        )}
        {open && row.kind === "erasure" && (
          <div className="space-y-3 rounded-xl border border-loss/25 p-3">
            <p className="text-sm font-medium">Carry out the erasure</p>
            {overview.is_partner ? (
              <>
                <Field label="Transactions" hint="The law may require you to keep transaction records for some years.">
                  <Select value={hold} onChange={(e) => setHold(e.target.value as typeof hold)} options={[
                    { value: "auto", label: `Keep them, without a name, if any is under ${overview.timeline.ledger_hold_years} years old` },
                    { value: "keep", label: "Keep them, without a name" },
                    { value: "delete", label: "Delete them too" },
                  ]} />
                </Field>
                {twoStep.field}
                <ErrorNote error={erase.error} />
                <Button variant="danger" onClick={askErase} disabled={erase.isPending || twoStep.blocked}>
                  <Trash2 size={14} /> {erase.isPending ? "Erasing…" : "Erase this investor's data"}
                </Button>
              </>
            ) : (
              <p className="text-sm text-muted">Only a partner can erase an investor&apos;s data.</p>
            )}
          </div>
        )}
      </div>
      {dialog}
    </Modal>
  );
}

function RequestsCard({ overview }: { overview: Overview }) {
  const [tab, setTab] = useState<"open" | "closed" | "all">("open");
  const [adding, setAdding] = useState(false);
  const [selected, setSelected] = useState<DataRequest | null>(null);
  const { data = [], isLoading, error } = useQuery({
    queryKey: keys.requests(tab),
    queryFn: () => api.get<DataRequest[]>("/data/requests", { status: tab }),
  });
  const columns: Column<DataRequest>[] = [
    { key: "client_name", label: "Investor", render: (r) => r.client_name ?? "Investor no longer on file", mobile: "title" },
    { key: "kind_label", label: "Request" },
    { key: "created_at", label: "Made", render: (r) => fmtDate(r.created_at), value: (r) => r.created_at },
    {
      key: "due_at", label: "Due by", value: (r) => r.due_at,
      render: (r) => (
        <span className="inline-flex items-center gap-2">
          {fmtDate(r.due_at)}
          {r.overdue ? <Badge tone="red">overdue</Badge> : r.due_soon ? <Badge tone="amber">{`${r.days_left} days left`}</Badge> : null}
        </span>
      ),
    },
    { key: "status", label: "Status", mobile: "value", render: (r) => <Badge tone={STATUS_TONE[r.status]}>{r.status_label}</Badge> },
  ];
  return (
    <Card
      title="Data requests"
      action={<Button small onClick={() => setAdding(true)}><Plus size={13} /> Log a request</Button>}
    >
      <p className="mb-4 text-sm text-muted">
        Investors can ask for a copy of their data, a correction, erasure, or raise a complaint. Each must be answered within{" "}
        {overview.timeline.request_due_days} days; the partners get an email when one arrives and every day one is overdue.
      </p>
      {overview.requests.overdue > 0 && (
        <Notice>{overview.requests.overdue} request{overview.requests.overdue === 1 ? " is" : "s are"} overdue. Answer {overview.requests.overdue === 1 ? "it" : "them"} first.</Notice>
      )}
      <Tabs tabs={[{ value: "open", label: `Open (${overview.requests.open})` }, { value: "closed", label: "Closed" }, { value: "all", label: "All" }]}
        value={tab} onChange={setTab} />
      <ErrorNote error={error} />
      {isLoading ? <Loading /> : (
        <DataTable rows={data} columns={columns} rowKey={(r) => r.id} onRowClick={setSelected} pageSize={25}
          empty={tab === "open" ? "No open requests." : "No requests yet."} />
      )}
      {adding && <NewRequestDialog onClose={() => setAdding(false)} />}
      {selected && <RequestDialog row={selected} overview={overview} onClose={() => setSelected(null)} />}
    </Card>
  );
}

// ---------------------------------------------------------------- timeline

function TimelineCard({ t }: { t: Timeline }) {
  const items: [string, string][] = [
    ["Data requests", `answered within ${t.request_due_days} days`],
    ["Export links", `work for ${t.export_link_hours} hours, then the file is deleted`],
    ["Registrar files and CAS statements", `deleted ${t.raw_file_days} days after upload (what was read from them stays)`],
    ["An erased investor's transactions", t.ledger_hold_years > 0 ? `kept without a name while any is under ${t.ledger_hold_years} years old` : "deleted with them"],
    ["Ended sign-ins", `cleared after ${t.session_days} days`],
    ["Closing the firm", `read-only for ${t.closure_grace_days} days, then everything is deleted`],
    ["Backups", `kept ${t.backup_retention_days} days, so deleted data leaves them by then`],
    ["Our invoices to you, after you close", `kept ${t.billing_retention_years} years, as GST law requires`],
  ];
  return (
    <Card title="How long we keep things">
      <dl className="space-y-2.5 text-sm">
        {items.map(([k, v]) => (
          <div key={k} className="flex flex-col gap-0.5 sm:flex-row sm:justify-between sm:gap-4">
            <dt className="text-muted">{k}</dt>
            <dd className="sm:text-right">{v}</dd>
          </div>
        ))}
      </dl>
    </Card>
  );
}

// ---------------------------------------------------------------- closing

function ClosureCard({ overview }: { overview: Overview }) {
  const queryClient = useQueryClient();
  const [asking, setAsking] = useState(false);
  const [name, setName] = useState("");
  const twoStep = useTwoStep();
  const { closure, firm } = overview;
  const refresh = () => { twoStep.reset(); setAsking(false); setName(""); queryClient.invalidateQueries({ queryKey: ["data"] }); };
  const close = useMutation({
    meta: { toast: "Closure requested" },
    mutationFn: async () => { await twoStep.confirmFirst(); return api.post("/data/closure", { firm_name: name }); },
    onSuccess: refresh,
    onError: twoStep.onError,
  });
  const cancel = useMutation({
    meta: { toast: "Closure cancelled" },
    mutationFn: async () => { await twoStep.confirmFirst(); return api.del("/data/closure"); },
    onSuccess: refresh,
    onError: twoStep.onError,
  });

  if (closure.closing) {
    return (
      <Card title="Closing the firm">
        <p className="text-sm">
          Closure was asked for on {fmtDate(closure.requested_at)}. Everything is deleted on <strong>{fmtDate(closure.delete_after)}</strong>
          {closure.days_left != null ? ` (${closure.days_left} days from now)` : ""}. Until then the firm is read-only: export what you need now.
        </p>
        <div className="mt-4 space-y-3">
          {twoStep.field}
          <ErrorNote error={cancel.error} />
          <Button onClick={() => cancel.mutate()} disabled={cancel.isPending || twoStep.blocked}>
            <Undo2 size={14} /> {cancel.isPending ? "Cancelling…" : "Cancel the closure"}
          </Button>
        </div>
      </Card>
    );
  }
  return (
    <Card title="Close the firm">
      <p className="text-sm text-muted">
        Ends your use of MFD Office. The firm turns read-only for {closure.grace_days} days so you can export everything and change your mind.
        Your subscription is cancelled at the end of the period you have paid for. Then every client, transaction, file and
        sign-in is deleted for good; only a record that the firm was deleted and our GST invoices to you are kept.
      </p>
      <Button variant="danger" className="mt-4" onClick={() => setAsking(true)}><ShieldAlert size={14} /> Close the firm</Button>
      <Modal title={`Close ${firm.name}?`} open={asking} onClose={() => { setAsking(false); twoStep.reset(); close.reset(); }}>
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); close.mutate(); }}>
          <p className="text-sm text-muted">
            Nobody can add or change anything from now on. Everything is deleted {closure.grace_days} days from today unless you cancel before then.
            The partners get an email about it.
          </p>
          <Field label={`Type ${firm.name} to confirm`}>
            <Input value={name} onChange={(e) => setName(e.target.value)} autoComplete="off" autoFocus />
          </Field>
          {twoStep.field}
          <ErrorNote error={close.error} />
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setAsking(false)}>Keep the firm</Button>
            <Button variant="danger" type="submit"
              disabled={close.isPending || twoStep.blocked || name.trim().toLowerCase() !== firm.name.trim().toLowerCase()}>
              {close.isPending ? "Closing…" : "Close the firm"}
            </Button>
          </div>
        </form>
      </Modal>
    </Card>
  );
}

// ---------------------------------------------------------------- page

/** Taking data out, answering investors' data requests, and closing the firm. */
export default function DataSettingsPage() {
  const { data, isLoading, error } = useQuery({ queryKey: keys.overview, queryFn: () => api.get<Overview>("/data/overview") });
  if (isLoading) return <Loading />;
  if (!data) return <ErrorNote error={error} />;
  return (
    <>
      <PageHeader title="Data and closure" hint="Take your data out, answer investors' requests about their data, and close the firm." />
      {data.closure.closing && (
        <Notice>
          This firm is closing. It is read-only until {fmtDate(data.closure.delete_after)}, when all of its data is deleted. You can still export it,
          or cancel the closure below.
        </Notice>
      )}
      <div className="space-y-4">
        <RequestsCard overview={data} />
        <div className="grid gap-4 lg:grid-cols-[3fr_2fr]">
          <ExportCard overview={data} />
          <TimelineCard t={data.timeline} />
        </div>
        {data.is_partner && <ClosureCard overview={data} />}
      </div>
    </>
  );
}
