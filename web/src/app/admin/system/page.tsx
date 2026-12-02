"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bug, ExternalLink, Megaphone, RefreshCw } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid, Textarea } from "@/components/ui";
import { api } from "@/lib/api";

type Level = "ok" | "warn" | "fail";
type ReadyCheck = { name: string; ok: boolean; warn?: boolean; detail: string | null; ms: number };
type Check = { key: string; label: string; status: Level; summary: string; stale?: boolean; data: Record<string, unknown> };
type Deep = { status: Level; checked_at: string; ready: ReadyCheck[]; checks: Check[]; sentry: boolean };

type DeadJob = { id: number; kind: string; firm_id: number | null; firm: string | null; error: string | null; at: string | null };
type QuietFirm = { id: number; name: string; slug: string | null; created_at: string | null; last_ingest_at: string | null; days_since: number | null; last_failed_at?: string | null };
type OldestJob = { id: number; kind: string; firm_id: number | null; run_after: string } | null;

type Impact = "info" | "degraded" | "outage";
type Note = {
  id: number; title: string; body: string | null; impact: Impact; created_at: string; updated_at: string;
  resolved_at: string | null; resolved: boolean;
};

const LEVEL_LABEL: Record<Level, string> = { ok: "fine", warn: "look at this", fail: "broken" };
const LEVEL_TONE: Record<Level, "green" | "amber" | "red"> = { ok: "green", warn: "amber", fail: "red" };
const READY_LABEL: Record<string, string> = { database: "Database", migrations: "Database migrations", storage: "File storage" };
const IMPACT_OPTIONS = [
  { value: "info", label: "Notice: nothing is broken" },
  { value: "degraded", label: "Partly affected: slow or delayed" },
  { value: "outage", label: "Not working" },
];
const IMPACT_TONE: Record<Impact, "blue" | "amber" | "red"> = { info: "blue", degraded: "amber", outage: "red" };

/** 30 Nov, 23:30 on the Indian clock. */
function ist(d: string | null | undefined): string {
  if (!d) return "–";
  return new Date(d).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
}

function waited(seconds: number | null | undefined): string {
  if (seconds == null) return "–";
  if (seconds < 90) return `${seconds}s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  return `${Math.round(seconds / 3600)} h`;
}

const blank = { title: "", body: "", impact: "info" as Impact };

export default function SystemPage() {
  const client = useQueryClient();
  const [editing, setEditing] = useState<Note | "new" | null>(null);
  const [form, setForm] = useState(blank);
  const { confirm, dialog } = useConfirm();

  const deep = useQuery({ queryKey: ["admin", "health", "deep"], queryFn: () => api.get<Deep>("/health/deep"), refetchInterval: 30_000 });
  const notes = useQuery({ queryKey: ["admin", "status-notes"], queryFn: () => api.get<Note[]>("/admin/status-notes") });
  const refreshNotes = () => client.invalidateQueries({ queryKey: ["admin", "status-notes"] });

  const save = useMutation({
    mutationFn: () => {
      const body = { title: form.title.trim(), body: form.body.trim(), impact: form.impact };
      return editing && editing !== "new" ? api.patch<Note>(`/admin/status-notes/${editing.id}`, body) : api.post<Note>("/admin/status-notes", body);
    },
    onSuccess: () => { refreshNotes(); setEditing(null); },
    meta: { toast: "Posted on the status page" },
  });
  const resolve = useMutation({
    mutationFn: (n: Note) => api.patch<Note>(`/admin/status-notes/${n.id}`, { resolved: !n.resolved }),
    onSuccess: refreshNotes,
  });
  const remove = useMutation({
    mutationFn: (n: Note) => api.del(`/admin/status-notes/${n.id}`),
    onSuccess: refreshNotes,
    meta: { toast: "Note removed" },
  });
  const sentryTest = useMutation({
    mutationFn: () => api.post<{ sent: boolean; event_id: string | null }>("/health/sentry-test"),
    meta: { toast: "Test error sent to Sentry" },
  });

  const openEditor = (n: Note | "new") => {
    setForm(n === "new" ? blank : { title: n.title, body: n.body ?? "", impact: n.impact });
    save.reset();
    setEditing(n);
  };

  if (deep.isLoading) return <Loading />;
  if (deep.error || !deep.data) return <ErrorNote error={deep.error ?? "No data"} />;
  const { ready, checks, status, checked_at, sentry } = deep.data;
  const byKey = Object.fromEntries(checks.map((c) => [c.key, c])) as Record<string, Check | undefined>;
  const queue = byKey.queue?.data as { waiting?: number; running?: number; workers?: string[]; oldest_wait_seconds?: number | null; oldest_job?: OldestJob } | undefined;
  const dead = byKey.dead_jobs?.data as { count?: number; latest?: DeadJob[] } | undefined;
  const mail = byKey.mail?.data as { attempted?: number; failed?: number; rate?: number } | undefined;
  const nav = byKey.nav?.data as { latest_nav_date?: string | null; business_days_behind?: number } | undefined;
  const quiet = (byKey.rta?.data as { firms?: QuietFirm[] } | undefined)?.firms ?? [];

  const deadColumns: Column<DeadJob>[] = [
    { key: "kind", label: "Job", mobile: "title", render: (j) => (<><div className="font-medium">{j.kind}</div><div className="text-xs text-muted">#{j.id} · {j.firm ?? "Platform"}</div></>), value: (j) => `${j.kind} ${j.firm ?? ""}` },
    { key: "at", label: "Gave up", mobile: "value", render: (j) => ist(j.at) },
    { key: "error", label: "Last error", className: "max-w-md", render: (j) => (j.error ? <span className="line-clamp-2 text-xs text-loss">{j.error}</span> : "–") },
  ];
  const quietColumns: Column<QuietFirm>[] = [
    { key: "name", label: "Firm", mobile: "title", render: (f) => (<><div className="font-medium">{f.name}</div><div className="text-xs text-muted">{f.slug ? `/p/${f.slug}` : "No sign-in link"}</div></>), value: (f) => f.name },
    { key: "last_ingest_at", label: "Last file that loaded", mobile: "value", value: (f) => f.last_ingest_at ?? "", render: (f) => (f.last_ingest_at ? `${ist(f.last_ingest_at)} · ${f.days_since} days ago` : "Never") },
    { key: "last_failed_at", label: "Last file that failed", value: (f) => f.last_failed_at ?? "", render: (f) => (f.last_failed_at ? <span className="text-loss">{ist(f.last_failed_at)}</span> : "–") },
    { key: "created_at", label: "On the platform since", render: (f) => ist(f.created_at) },
  ];

  return (
    <>
      <PageHeader title="System health" hint={`Whether the platform and each firm's data are working. Checked ${ist(checked_at)} IST; refreshes every 30 seconds.`}>
        <Button onClick={() => deep.refetch()} disabled={deep.isFetching}><RefreshCw size={14} className={deep.isFetching ? "animate-spin" : undefined} /> Check now</Button>
        <Link href="/status" target="_blank" className="inline-flex h-11 items-center gap-1.5 rounded-xl px-3 text-sm font-medium hover:bg-surface-2 lg:h-9">
          Public status page <ExternalLink size={13} />
        </Link>
      </PageHeader>

      <StatGrid>
        <Stat label="Overall" value={<Badge tone={LEVEL_TONE[status]}>{LEVEL_LABEL[status]}</Badge>} sub={`${checks.filter((c) => c.status !== "ok").length + ready.filter((r) => !r.ok || r.warn).length} to look at`} />
        <Stat label="Latest NAV" value={nav?.latest_nav_date ? new Date(nav.latest_nav_date).toLocaleDateString("en-IN", { day: "2-digit", month: "short" }) : "–"} tone={byKey.nav?.stale ? "text-loss" : undefined} sub={nav?.business_days_behind != null ? `${nav.business_days_behind} business day${nav.business_days_behind === 1 ? "" : "s"} behind` : undefined} />
        <Stat label="Jobs waiting" value={queue?.waiting ?? "–"} sub={`${queue?.oldest_wait_seconds != null ? `oldest waited ${waited(queue.oldest_wait_seconds)}` : "nothing waiting"} · ${queue?.workers?.length ?? 0} worker${queue?.workers?.length === 1 ? "" : "s"} busy`} />
        <Stat label="Mail failed, last day" value={mail?.attempted ? `${((mail.rate ?? 0) * 100).toFixed(1)}%` : "–"} tone={byKey.mail?.status === "ok" ? undefined : "text-loss"} sub={`${mail?.failed ?? 0} of ${mail?.attempted ?? 0} emails`} />
      </StatGrid>

      <div className="mb-5 grid gap-5 lg:mb-6 lg:grid-cols-2 lg:gap-6">
        <Card title="Can it serve requests?">
          <ul className="-my-2 divide-y divide-line">
            {ready.map((r) => (
              <li key={r.name} className="flex items-center gap-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <div className="text-sm font-medium">{READY_LABEL[r.name] ?? r.name}</div>
                  <div className="truncate text-xs text-muted">{r.detail ?? (r.ok ? "Answering" : "Not reachable")} · {r.ms} ms</div>
                </div>
                <Badge tone={!r.ok ? "red" : r.warn ? "amber" : "green"}>{!r.ok ? "broken" : r.warn ? "look at this" : "fine"}</Badge>
              </li>
            ))}
          </ul>
          <p className="mt-3 text-xs text-muted">The load balancer asks the same at <code className="font-mono">/api/health/ready</code>; it takes the server out of service while anything here is broken.</p>
        </Card>

        <Card title="Data and background work">
          {checks.length === 0 ? (
            <Empty>These checks need the database.</Empty>
          ) : (
            <ul className="-my-2 divide-y divide-line">
              {checks.map((c) => (
                <li key={c.key} className="flex items-start gap-3 py-2.5">
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-medium">{c.label}</div>
                    <div className="text-xs text-muted">{c.summary}</div>
                  </div>
                  <Badge tone={LEVEL_TONE[c.status]}>{LEVEL_LABEL[c.status]}</Badge>
                </li>
              ))}
            </ul>
          )}
          {queue?.oldest_job && (
            <p className="mt-3 text-xs text-muted">
              Oldest waiting job: #{queue.oldest_job.id} {queue.oldest_job.kind}, due {ist(queue.oldest_job.run_after)}. <Link href="/admin/jobs" className="font-medium text-brand hover:underline">Open the queue</Link>
            </p>
          )}
        </Card>
      </div>

      {(dead?.count ?? 0) > 0 && (
        <Card title="Jobs that gave up in the last 24 hours" className="mb-5 lg:mb-6" action={<Link href="/admin/jobs" className="font-medium text-brand hover:underline">Retry in Jobs</Link>}>
          <DataTable rows={dead?.latest ?? []} columns={deadColumns} rowKey={(j) => j.id} empty="None" />
        </Card>
      )}

      {quiet.length > 0 && (
        <Card title="Firms with no registrar file in a week" className="mb-5 lg:mb-6">
          <p className="mb-3 text-sm text-muted">Their clients&apos; portfolios stop moving with new purchases and redemptions until a CAMS or KFintech file is loaded. Their mailback may have stopped, or they may not have set it up.</p>
          <DataTable rows={quiet} columns={quietColumns} rowKey={(f) => f.id} empty="None" />
        </Card>
      )}

      <Card
        title="Notes on the status page"
        className="mb-5 lg:mb-6"
        action={<Button small variant="primary" onClick={() => openEditor("new")}><Megaphone size={13} /> Post a note</Button>}
      >
        <ErrorNote error={notes.error ?? resolve.error ?? remove.error} />
        {notes.data && notes.data.length === 0 && <Empty>No notes. Post one when something is wrong, so agents and investors know you are on it.</Empty>}
        <ul className="-my-2 divide-y divide-line">
          {(notes.data ?? []).map((n) => (
            <li key={n.id} className="flex flex-wrap items-start gap-3 py-3">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-medium">{n.title}</span>
                  <Badge tone={n.resolved ? "grey" : IMPACT_TONE[n.impact]}>{n.resolved ? "resolved" : n.impact === "info" ? "notice" : n.impact}</Badge>
                </div>
                {n.body && <p className="mt-1 line-clamp-3 whitespace-pre-line text-sm text-muted">{n.body}</p>}
                <div className="mt-1 text-xs text-muted">Posted {ist(n.created_at)}{n.resolved_at ? ` · resolved ${ist(n.resolved_at)}` : ""}</div>
              </div>
              <div className="flex gap-1.5">
                <Button small onClick={() => resolve.mutate(n)} disabled={resolve.isPending}>{n.resolved ? "Reopen" : "Resolve"}</Button>
                <Button small variant="ghost" onClick={() => openEditor(n)}>Edit</Button>
                <Button small variant="ghost" onClick={async () => (await confirm({ title: `Remove “${n.title}” from the status page for good?`, confirmLabel: "Remove", danger: true })) && remove.mutate(n)} disabled={remove.isPending}>Remove</Button>
              </div>
            </li>
          ))}
        </ul>
      </Card>

      <Card title="Error reporting">
        <p className="text-sm text-muted">
          {sentry
            ? "Sentry is on for the API. Personal data (PANs, account numbers, email addresses, cookies) is removed before an error is sent."
            : "Sentry is off for the API. Set SENTRY_DSN on the API server (and NEXT_PUBLIC_SENTRY_DSN for the web) to turn it on."}
        </p>
        <ErrorNote error={sentryTest.error} />
        {sentryTest.data && <p className="mt-2 text-sm">Sent. Look for a SentryTestError{sentryTest.data.event_id ? ` with id ${sentryTest.data.event_id}` : ""} in Sentry; its PAN and email should read [PAN] and [email].</p>}
        <Button className="mt-3" onClick={() => sentryTest.mutate()} disabled={!sentry || sentryTest.isPending}><Bug size={14} /> Send a test error</Button>
      </Card>

      <Modal title={editing === "new" ? "Post a note on the status page" : "Edit the note"} open={editing !== null} onClose={() => setEditing(null)}>
        <form
          className="space-y-3"
          onSubmit={(e) => { e.preventDefault(); save.mutate(); }}
        >
          <Field label="Headline" hint="Anyone can read this, signed in or not. Name no firm or person.">
            <Input value={form.title} onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))} maxLength={160} required minLength={3} placeholder="Registrar files are taking longer to load today" />
          </Field>
          <Field label="How much is affected">
            <Select value={form.impact} onChange={(e) => setForm((f) => ({ ...f, impact: e.target.value as Impact }))} options={IMPACT_OPTIONS} />
          </Field>
          <Field label="More detail (optional)">
            <Textarea value={form.body} onChange={(e) => setForm((f) => ({ ...f, body: e.target.value }))} rows={4} maxLength={4000} placeholder="What people will notice, and when you expect it fixed." />
          </Field>
          <ErrorNote error={save.error} />
          <div className="flex justify-end gap-2">
            <Button type="button" variant="ghost" onClick={() => setEditing(null)}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={save.isPending || form.title.trim().length < 3}>{editing === "new" ? "Post" : "Save"}</Button>
          </div>
        </form>
      </Modal>
      {dialog}
    </>
  );
}
