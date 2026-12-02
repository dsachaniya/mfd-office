"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Play, RotateCcw, X } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Stat, StatGrid, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";

type Status = "queued" | "running" | "succeeded" | "failed" | "dead" | "cancelled";

type Job = {
  id: number; kind: string; status: Status; done: boolean; attempts: number; max_attempts: number;
  run_after: string; created_at: string; started_at: string | null; finished_at: string | null;
  result: Record<string, unknown> | null; error: string | null; firm_id: number | null; firm: string | null;
  payload: Record<string, unknown>; last_error: string | null; dedupe_key: string | null; locked_by: string | null;
  locked_until: string | null;
};

type Summary = {
  counts: Record<Status, number>; waiting: number; later: number; running: number; failed_24h: number;
  oldest_wait_seconds: number | null; workers: string[];
};

type JobList = { summary: Summary; kinds: string[]; jobs: Job[]; more: boolean };

type Schedule = {
  id: number; name: string; description: string | null; cron: string; when: string; kind: string; has_handler: boolean;
  payload: Record<string, unknown>; per_firm: boolean; enabled: boolean; last_run_at: string | null;
  next_run_at: string | null; last_enqueued: number | null;
};

const STATUS_TABS: { value: Status | "all"; label: string }[] = [
  { value: "all", label: "All" },
  { value: "queued", label: "Waiting" },
  { value: "running", label: "Running" },
  { value: "failed", label: "Retrying" },
  { value: "dead", label: "Gave up" },
  { value: "succeeded", label: "Done" },
  { value: "cancelled", label: "Cancelled" },
];

const STATUS_LABEL: Record<Status, string> = {
  queued: "waiting", running: "running", succeeded: "done", failed: "retrying", dead: "gave up", cancelled: "cancelled",
};
const STATUS_TONE: Record<Status, "green" | "red" | "amber" | "blue" | "grey"> = {
  queued: "grey", running: "blue", succeeded: "green", failed: "amber", dead: "red", cancelled: "grey",
};

/** 30 Nov, 23:30 on the Indian clock, which the schedules use too. */
function ist(d: string | null | undefined): string {
  if (!d) return "–";
  return new Date(d).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
}

function ago(seconds: number | null): string {
  if (seconds == null) return "nothing waiting";
  if (seconds < 90) return `oldest waited ${seconds}s`;
  if (seconds < 5400) return `oldest waited ${Math.round(seconds / 60)} min`;
  return `oldest waited ${Math.round(seconds / 3600)} h`;
}

const pretty = (v: unknown) => JSON.stringify(v ?? null, null, 2);

export default function JobsPage() {
  const client = useQueryClient();
  const [status, setStatus] = useState<Status | "all">("all");
  const [kind, setKind] = useState("");
  const [open, setOpen] = useState<Job | null>(null);
  const [editing, setEditing] = useState<Schedule | null>(null);
  const { confirm, dialog } = useConfirm();

  const jobs = useQuery({
    queryKey: ["admin", "jobs", status, kind],
    queryFn: () => api.get<JobList>("/admin/jobs", { status: status === "all" ? undefined : status, kind: kind || undefined }),
    refetchInterval: 5000,
  });
  const schedules = useQuery({ queryKey: ["admin", "schedules"], queryFn: () => api.get<Schedule[]>("/admin/schedules"), refetchInterval: 15000 });
  const refresh = () => client.invalidateQueries({ queryKey: ["admin"] });

  const retry = useMutation({
    mutationFn: (id: number) => api.post<Job>(`/admin/jobs/${id}/retry`),
    onSuccess: (job) => { refresh(); setOpen((o) => (o?.id === job.id ? job : o)); },
    meta: { toast: "Back in the queue" },
  });
  const cancel = useMutation({
    mutationFn: (id: number) => api.post<Job>(`/admin/jobs/${id}/cancel`),
    onSuccess: (job) => { refresh(); setOpen((o) => (o?.id === job.id ? job : o)); },
    meta: { toast: "Cancelled" },
  });
  const runNow = useMutation({
    mutationFn: (id: number) => api.post<{ jobs: number[] }>(`/admin/schedules/${id}/run`),
    onSuccess: refresh,
    meta: { toast: "Added to the queue" },
  });
  const toggle = useMutation({
    mutationFn: (s: Schedule) => api.patch<Schedule>(`/admin/schedules/${s.id}`, { enabled: !s.enabled }),
    onSuccess: refresh,
  });

  if (jobs.isLoading || schedules.isLoading) return <Loading />;
  if (jobs.error || !jobs.data) return <ErrorNote error={jobs.error ?? "No data"} />;
  const { summary, kinds, jobs: rows, more } = jobs.data;
  const stuck = summary.waiting > 0 && (summary.oldest_wait_seconds ?? 0) > 300 && summary.workers.length === 0;

  const jobColumns: Column<Job>[] = [
    {
      key: "kind", label: "Job", mobile: "title",
      render: (j) => (
        <div className="min-w-0">
          <div className="font-medium">{j.kind}</div>
          <div className="text-xs text-muted">#{j.id} · {j.firm ?? "Platform"}</div>
        </div>
      ),
      value: (j) => `${j.kind} ${j.firm ?? ""}`,
    },
    { key: "status", label: "Status", mobile: "value", value: (j) => STATUS_LABEL[j.status], render: (j) => <Badge tone={STATUS_TONE[j.status]}>{STATUS_LABEL[j.status]}</Badge> },
    { key: "attempts", label: "Tries", align: "right", render: (j) => `${j.attempts} of ${j.max_attempts}` },
    { key: "created_at", label: "Added", render: (j) => ist(j.created_at) },
    {
      key: "next", label: "Next try or finished",
      value: (j) => (j.done ? j.finished_at : j.run_after),
      render: (j) => (j.done ? ist(j.finished_at) : j.status === "running" ? "now" : ist(j.run_after)),
    },
    { key: "error", label: "Last error", className: "max-w-xs", render: (j) => (j.error ? <span className="line-clamp-2 text-xs text-loss">{j.error}</span> : "–") },
    {
      key: "action", label: "", mobile: "hide",
      render: (j) => (
        <div className="flex justify-end gap-1.5" onClick={(e) => e.stopPropagation()}>
          {["failed", "dead", "cancelled"].includes(j.status) && (
            <Button small onClick={() => retry.mutate(j.id)} disabled={retry.isPending}><RotateCcw size={13} /> Retry</Button>
          )}
          {["queued", "failed", "running"].includes(j.status) && (
            <Button small variant="ghost" onClick={async () => (await confirm({ title: `Cancel job #${j.id}?`, confirmLabel: "Cancel job", cancelLabel: "Keep it", danger: true })) && cancel.mutate(j.id)} disabled={cancel.isPending}>
              <X size={13} /> Cancel
            </Button>
          )}
        </div>
      ),
    },
  ];

  const scheduleColumns: Column<Schedule>[] = [
    {
      key: "name", label: "Schedule", mobile: "title",
      render: (s) => (
        <div className="min-w-0">
          <div className="font-medium">{s.name}</div>
          <div className="text-xs text-muted">{s.description ?? s.kind}</div>
        </div>
      ),
    },
    { key: "when", label: "When", render: (s) => (<><div>{s.when}</div><div className="font-mono text-xs text-muted">{s.cron}</div></>) },
    { key: "per_firm", label: "For", value: (s) => (s.per_firm ? "each firm" : "platform"), render: (s) => (s.per_firm ? "Each active firm" : "The platform") },
    { key: "last_run_at", label: "Last run", render: (s) => (s.last_run_at ? `${ist(s.last_run_at)}${s.last_enqueued != null ? ` · ${s.last_enqueued} job${s.last_enqueued === 1 ? "" : "s"}` : ""}` : "Never") },
    { key: "next_run_at", label: "Next run", mobile: "value", render: (s) => (s.enabled ? ist(s.next_run_at) : <Badge tone="grey">off</Badge>) },
    {
      key: "action", label: "", mobile: "detail",
      render: (s) => (
        <div className="flex justify-end gap-1.5">
          <Button small onClick={() => runNow.mutate(s.id)} disabled={runNow.isPending || !s.has_handler}><Play size={13} /> Run now</Button>
          <Button small variant="ghost" onClick={() => toggle.mutate(s)} disabled={toggle.isPending}>{s.enabled ? "Switch off" : "Switch on"}</Button>
          <Button small variant="ghost" onClick={() => setEditing(s)} aria-label={`Edit ${s.name}`}><Pencil size={13} /></Button>
        </div>
      ),
    },
  ];

  return (
    <>
      <PageHeader title="Background jobs" hint="Imports, mail, alerts, the NAV refresh and clean-ups run here, away from people's screens. Times are Indian (IST)." />
      {stuck && (
        <Notice>
          Jobs have waited more than five minutes and no worker is running any. Start one on the server with
          <code className="mx-1 rounded bg-surface-2 px-1.5 py-0.5 font-mono text-xs">python -m app.jobs.worker</code>.
        </Notice>
      )}
      <StatGrid>
        <Stat label="Waiting" value={summary.waiting} sub={summary.later ? `${ago(summary.oldest_wait_seconds)} · ${summary.later} later` : ago(summary.oldest_wait_seconds)} />
        <Stat label="Running" value={summary.running} sub={`${summary.workers.length} worker${summary.workers.length === 1 ? "" : "s"} busy`} />
        <Stat label="Failed in the last day" value={summary.failed_24h} tone={summary.failed_24h ? "text-loss" : undefined} sub={`${summary.counts.failed} waiting to retry`} />
        <Stat label="Gave up" value={summary.counts.dead} tone={summary.counts.dead ? "text-loss" : undefined} sub="used every try" />
      </StatGrid>

      <Card title="Schedules" className="mb-5 lg:mb-6">
        <ErrorNote error={schedules.error ?? runNow.error ?? toggle.error} />
        <DataTable rows={schedules.data ?? []} columns={scheduleColumns} rowKey={(s) => s.id} empty="No schedules yet" />
      </Card>

      <Tabs tabs={STATUS_TABS} value={status} onChange={setStatus} />
      <ErrorNote error={retry.error ?? cancel.error} />
      <DataTable
        rows={rows}
        columns={jobColumns}
        rowKey={(j) => j.id}
        onRowClick={setOpen}
        searchable
        exportName="jobs"
        empty="No jobs here"
        toolbar={
          <Select
            className="w-full lg:w-56"
            value={kind}
            onChange={(e) => setKind(e.target.value)}
            options={[{ value: "", label: "Every kind" }, ...kinds.map((k) => ({ value: k, label: k }))]}
            aria-label="Kind of job"
          />
        }
      />
      {more && <p className="mt-2 text-xs text-muted">Showing the newest {rows.length}. Filter by status or kind to see others.</p>}

      <Modal title={open ? `Job #${open.id} · ${open.kind}` : "Job"} open={!!open} onClose={() => setOpen(null)} wide>
        {open && <JobDetail job={open} onRetry={() => retry.mutate(open.id)} onCancel={() => cancel.mutate(open.id)} busy={retry.isPending || cancel.isPending} />}
      </Modal>
      {editing && <EditSchedule schedule={editing} onClose={() => setEditing(null)} onSaved={refresh} />}
      {dialog}
    </>
  );
}

function JobDetail({ job, onRetry, onCancel, busy }: { job: Job; onRetry: () => void; onCancel: () => void; busy: boolean }) {
  const facts: [string, React.ReactNode][] = [
    ["Status", <Badge key="s" tone={STATUS_TONE[job.status]}>{STATUS_LABEL[job.status]}</Badge>],
    ["Firm", job.firm ?? "Platform"],
    ["Tries", `${job.attempts} of ${job.max_attempts}`],
    ["Added", ist(job.created_at)],
    ["Started", ist(job.started_at)],
    [job.done ? "Finished" : "Next try", job.done ? ist(job.finished_at) : ist(job.run_after)],
    ["Worker", job.locked_by ?? "–"],
    ["Same-work key", job.dedupe_key ?? "–"],
  ];
  return (
    <div className="space-y-4 text-sm">
      <dl className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-4">
        {facts.map(([label, value]) => (
          <div key={label} className="min-w-0">
            <dt className="text-xs text-muted">{label}</dt>
            <dd className="truncate">{value}</dd>
          </div>
        ))}
      </dl>
      <Block title="Input" value={pretty(job.payload)} />
      {job.result && <Block title="Result" value={pretty(job.result)} />}
      {job.last_error && <Block title="Last error" value={job.last_error} error />}
      <div className="flex justify-end gap-2">
        {["queued", "failed", "running"].includes(job.status) && <Button variant="danger" onClick={onCancel} disabled={busy}><X size={14} /> Cancel job</Button>}
        {["failed", "dead", "cancelled"].includes(job.status) && <Button variant="primary" onClick={onRetry} disabled={busy}><RotateCcw size={14} /> {job.status === "failed" ? "Try now" : "Retry"}</Button>}
      </div>
    </div>
  );
}

function Block({ title, value, error }: { title: string; value: string; error?: boolean }) {
  return (
    <div>
      <div className="mb-1 text-xs font-medium text-muted">{title}</div>
      <pre className={`max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-line bg-surface-2 p-3 font-mono text-xs ${error ? "text-loss" : ""}`}>{value}</pre>
    </div>
  );
}

function EditSchedule({ schedule, onClose, onSaved }: { schedule: Schedule; onClose: () => void; onSaved: () => void }) {
  const [cron, setCron] = useState(schedule.cron);
  const [enabled, setEnabled] = useState(schedule.enabled);
  const [payload, setPayload] = useState(pretty(schedule.payload));
  const [bad, setBad] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: (body: { cron: string; enabled: boolean; payload: Record<string, unknown> }) => api.patch<Schedule>(`/admin/schedules/${schedule.id}`, body),
    onSuccess: () => { onSaved(); onClose(); },
    meta: { toast: "Schedule saved" },
  });
  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    let parsed: unknown;
    try {
      parsed = JSON.parse(payload || "{}");
    } catch {
      parsed = null;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return setBad("Write the input as a JSON object, for example {}");
    setBad(null);
    save.mutate({ cron, enabled, payload: parsed as Record<string, unknown> });
  };
  return (
    <Modal title={`Edit ${schedule.name}`} open onClose={onClose}>
      <form className="space-y-3" onSubmit={submit}>
        <ErrorNote error={save.error} />
        <p className="text-sm text-muted">{schedule.description ?? schedule.kind}</p>
        <Field label="When (cron, Indian time)" hint="minute hour day month weekday. 30 23 * * * is every day at 23:30.">
          <Input required value={cron} onChange={(e) => setCron(e.target.value)} className="font-mono" />
        </Field>
        <Field label="Input (JSON)" error={bad ?? undefined}>
          <Textarea value={payload} onChange={(e) => setPayload(e.target.value)} className="font-mono text-xs" rows={5} />
        </Field>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} className="h-4 w-4 accent-brand" />
          Runs on its schedule
        </label>
        <div className="flex justify-end gap-2 pt-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Saving…" : "Save"}</Button>
        </div>
      </form>
    </Modal>
  );
}
