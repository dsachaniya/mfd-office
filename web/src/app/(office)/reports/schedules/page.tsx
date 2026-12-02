"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Send, Trash2 } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { DownloadStatement, type StatementKind, useStatements } from "@/components/download-statement";
import { ClientPicker } from "@/components/pickers";
import { ScopeBar, useFamilies, useReportScope } from "@/components/report-scope";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, today } from "@/lib/format";

type Schedule = {
  id: number; name: string; target: "client" | "family" | "segment"; client_id: number | null; family_id: number | null;
  segment_id: number | null; target_label: string; reports: string[]; report_labels: string[]; frequency: string;
  frequency_label: string; day: number; held: "all" | "agent"; protect: boolean; enabled: boolean; next_run_on: string | null;
  next_period: string | null; last_run_at: string | null; last_period: string | null;
  last_result: { recipients: number; sent: number; already: number; skipped: number; failed: number; error?: string } | null;
};
type SentRow = {
  id: number; schedule: string | null; client_id: number; client: string | null; period: string; status: string; reports: string[];
  report_keys: string[]; error: string | null; created_at: string;
};
type Segment = { id: number; name: string };

const FREQ_SHORT: Record<string, string> = { monthly: "Monthly", quarterly: "Quarterly", yearly: "Yearly", fy_end: "After FY end" };

function lastResult(s: Schedule): string {
  const r = s.last_result;
  if (!r) return "Not run yet";
  if (r.error) return `${s.last_period}: not sent. ${r.error}`;
  const parts = [`${r.sent} sent`];
  if (r.already) parts.push(`${r.already} had it`);
  if (r.skipped) parts.push(`${r.skipped} skipped`);
  if (r.failed) parts.push(`${r.failed} failed`);
  return `${s.last_period}: ${parts.join(", ")}`;
}

// ---------------------------------------------------------------- download one

function PeriodFields({ kind, years, value, onChange }: {
  kind: StatementKind | undefined; years: string[];
  value: { as_on: string; start: string; end: string; fy: string };
  onChange: (v: { as_on: string; start: string; end: string; fy: string }) => void;
}) {
  if (!kind || kind.period === "now") return null;
  if (kind.period === "as_on")
    return (
      <Field label="As on" hint="Blank means today">
        <Input type="date" aria-label="As on" max={today()} value={value.as_on} onChange={(e) => onChange({ ...value, as_on: e.target.value })} className="w-44" />
      </Field>
    );
  if (kind.period === "fy")
    return (
      <Field label="Financial year">
        <Select aria-label="Financial year" className="w-36" value={value.fy} onChange={(e) => onChange({ ...value, fy: e.target.value })}
          options={years.map((y) => ({ value: y, label: y }))} />
      </Field>
    );
  return (
    <>
      <Field label="From">
        <Input type="date" aria-label="From" max={today()} value={value.start} onChange={(e) => onChange({ ...value, start: e.target.value })} className="w-44" />
      </Field>
      <Field label="To">
        <Input type="date" aria-label="To" max={today()} value={value.end} onChange={(e) => onChange({ ...value, end: e.target.value })} className="w-44" />
      </Field>
    </>
  );
}

function DownloadCard({ kinds, years }: { kinds: StatementKind[]; years: string[] }) {
  const scope = useReportScope();
  const [kindKey, setKindKey] = useState("valuation");
  const [period, setPeriod] = useState({ as_on: "", start: "", end: "", fy: years[0] ?? "" });
  const [protect, setProtect] = useState(false);
  const kind = kinds.find((k) => k.key === kindKey);
  const needsOne = kind?.one_client && !scope.clientId;
  const needsSubject = kind?.needs_subject && scope.all;
  const params = {
    ...scope.params,
    as_on: kind?.period === "as_on" ? period.as_on || null : null,
    start: kind?.period === "range" ? period.start || null : null,
    end: kind?.period === "range" ? period.end || null : null,
    fy: kind?.period === "fy" ? period.fy : null,
  };
  return (
    <Card title="Download a statement">
      <ScopeBar>
        <Field label="Statement">
          <Select aria-label="Statement" className="w-56" value={kindKey} onChange={(e) => setKindKey(e.target.value)}
            options={kinds.map((k) => ({ value: k.key, label: k.label }))} />
        </Field>
        <PeriodFields kind={kind} years={years} value={period} onChange={setPeriod} />
      </ScopeBar>
      {kind && <p className="mb-3 text-sm text-muted">{kind.description}</p>}
      <div className="flex flex-wrap items-start gap-4">
        <label className="flex h-9 items-center gap-2 text-sm">
          <input type="checkbox" checked={protect} disabled={scope.all} onChange={(e) => setProtect(e.target.checked)} className="size-4 accent-brand" />
          Lock with the PAN{scope.familyId ? " (the family head's)" : ""}
        </label>
        {needsOne ? (
          <p className="text-sm text-muted">Choose one client: the tax package is one investor&rsquo;s return.</p>
        ) : needsSubject ? (
          <p className="text-sm text-muted">Choose a client or a family.</p>
        ) : (
          <DownloadStatement kind={kindKey} params={params} protect={protect && !scope.all} label="Download PDF" variant="primary" />
        )}
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------- schedule form

type Draft = {
  name: string; target: "client" | "family" | "segment"; client_id: number | null; family_id: number | null; segment_id: number | null;
  reports: string[]; frequency: string; day: number; held: "all" | "agent"; protect: boolean; enabled: boolean;
};
const BLANK: Draft = {
  name: "", target: "client", client_id: null, family_id: null, segment_id: null, reports: ["valuation"], frequency: "monthly", day: 5,
  held: "all", protect: true, enabled: true,
};

function ScheduleForm({ open, editing, onClose, kinds, frequencies }: {
  open: boolean; editing: Schedule | null; onClose: () => void; kinds: StatementKind[]; frequencies: { value: string; label: string }[];
}) {
  const qc = useQueryClient();
  const [draft, setDraft] = useState<Draft>(() => (editing ? { ...editing } : BLANK));
  const { data: families = [] } = useFamilies();
  const segments = useQuery({ queryKey: ["segments", "saved"], queryFn: () => api.get<Segment[]>("/segments"), enabled: open && draft.target === "segment" });
  const save = useMutation({
    mutationFn: () =>
      editing
        ? api.patch<Schedule>(`/reports/statements/schedules/${editing.id}`, {
            name: draft.name, reports: draft.reports, frequency: draft.frequency, day: draft.day, held: draft.held, protect: draft.protect,
            enabled: draft.enabled,
          })
        : api.post<Schedule>("/reports/statements/schedules", draft),
    meta: { toast: editing ? "Schedule saved" : "Schedule added" },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["statements", "schedules"] });
      onClose();
    },
  });
  const set = (patch: Partial<Draft>) => setDraft((d) => ({ ...d, ...patch }));
  const toggle = (key: string) =>
    set({ reports: draft.reports.includes(key) ? draft.reports.filter((k) => k !== key) : [...draft.reports, key] });
  const ready =
    draft.name.trim() && draft.reports.length > 0 &&
    (editing || (draft.target === "client" ? draft.client_id : draft.target === "family" ? draft.family_id : draft.segment_id));

  return (
    <Modal title={editing ? "Edit schedule" : "New schedule"} open={open} onClose={onClose} wide>
      <ErrorNote error={save.error} />
      <div className="grid gap-4 lg:grid-cols-2">
        <Field label="Name">
          <Input value={draft.name} maxLength={120} placeholder="Monthly statements" onChange={(e) => set({ name: e.target.value })} />
        </Field>
        {!editing ? (
          <Field label="Send to" hint={draft.target === "segment" ? "Everyone the segment picks on the day it runs" : draft.target === "family" ? "Each member gets their own email" : undefined}>
            <Select aria-label="Send to" value={draft.target} onChange={(e) => set({ target: e.target.value as Draft["target"] })}
              options={[{ value: "client", label: "One client" }, { value: "family", label: "A family" }, { value: "segment", label: "A saved segment" }]} />
          </Field>
        ) : (
          <Field label="Send to">
            <p className="flex h-9 items-center text-sm">{editing.target_label}</p>
          </Field>
        )}
        {!editing && draft.target === "client" && (
          <Field label="Client">
            <ClientPicker value={draft.client_id} onChange={(id) => set({ client_id: id })} className="w-full" />
          </Field>
        )}
        {!editing && draft.target === "family" && (
          <Field label="Family">
            <Select aria-label="Family" value={draft.family_id ?? ""} onChange={(e) => set({ family_id: e.target.value ? Number(e.target.value) : null })}
              options={[{ value: "", label: "Choose a family" }, ...families.map((f) => ({ value: f.id, label: `${f.name} (${f.members})` }))]} />
          </Field>
        )}
        {!editing && draft.target === "segment" && (
          <Field label="Segment" hint={segments.data && !segments.data.length ? "Save a segment under Clients first" : undefined}>
            <Select aria-label="Segment" value={draft.segment_id ?? ""} onChange={(e) => set({ segment_id: e.target.value ? Number(e.target.value) : null })}
              options={[{ value: "", label: "Choose a segment" }, ...(segments.data ?? []).map((s) => ({ value: s.id, label: s.name }))]} />
          </Field>
        )}
        <Field label="How often">
          <Select aria-label="How often" value={draft.frequency} onChange={(e) => set({ frequency: e.target.value })} options={frequencies} />
        </Field>
        <Field label="Day of the month" hint="1 to 28. A few days in lets the month's registrar files arrive.">
          <Input type="number" min={1} max={28} value={draft.day} onChange={(e) => set({ day: Math.min(28, Math.max(1, Number(e.target.value) || 1)) })} className="w-28" />
        </Field>
        <Field label="Funds to include">
          <Select aria-label="Funds to include" value={draft.held} onChange={(e) => set({ held: e.target.value as Draft["held"] })}
            options={[{ value: "all", label: "Everything the investor holds" }, { value: "agent", label: "Only funds held through us" }]} />
        </Field>
      </div>
      <fieldset className="mt-4">
        <legend className="mb-2 text-xs font-medium text-muted">Statements to attach</legend>
        <div className="grid gap-2 lg:grid-cols-2">
          {kinds.map((k) => (
            <label key={k.key} className="flex items-start gap-2 rounded-xl border border-line px-3 py-2 text-sm">
              <input type="checkbox" checked={draft.reports.includes(k.key)} onChange={() => toggle(k.key)} className="mt-0.5 size-4 accent-brand" />
              <span>
                <span className="font-medium">{k.label}</span>
                <span className="block text-xs text-muted">{k.description}</span>
              </span>
            </label>
          ))}
        </div>
      </fieldset>
      <div className="mt-4 flex flex-col gap-2 text-sm">
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={draft.protect} onChange={(e) => set({ protect: e.target.checked })} className="size-4 accent-brand" />
          Lock each PDF with the investor&rsquo;s PAN (investors without a PAN on file are skipped)
        </label>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={draft.enabled} onChange={(e) => set({ enabled: e.target.checked })} className="size-4 accent-brand" />
          Switched on
        </label>
      </div>
      <div className="mt-5 flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="primary" disabled={!ready || save.isPending} onClick={() => save.mutate()}>
          {save.isPending ? "Saving…" : editing ? "Save" : "Add schedule"}
        </Button>
      </div>
    </Modal>
  );
}

// ---------------------------------------------------------------- disclaimer

function Branding({ data }: { data: NonNullable<ReturnType<typeof useStatements>["data"]> }) {
  const qc = useQueryClient();
  const [text, setText] = useState(data.custom_disclaimer ? data.disclaimer : "");
  const save = useMutation({
    mutationFn: () => api.put("/reports/statements/settings", { disclaimer: text }),
    meta: { toast: "Disclaimer saved" },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["statements"] }),
  });
  return (
    <Card title="On every statement">
      <ErrorNote error={save.error} />
      <div className="mb-4 flex flex-wrap items-center gap-3 text-sm">
        <span className="size-4 rounded-full border border-line" style={{ background: data.branding.brand_color }} aria-hidden />
        <span className="font-medium">{data.branding.name}</span>
        <span className="text-muted">{data.branding.arn ?? "No ARN yet"}</span>
        <Badge tone={data.branding.has_logo ? "green" : "grey"}>{data.branding.has_logo ? "Logo on" : "No logo"}</Badge>
        <Link href="/settings" className="text-brand hover:underline">Change logo and colour</Link>
      </div>
      <Field label="Disclaimer" hint={data.can_edit ? "Leave it empty for the standard wording shown as the placeholder." : "Only a partner can change it."}>
        <Textarea value={text} maxLength={2000} disabled={!data.can_edit} placeholder={data.default_disclaimer} onChange={(e) => setText(e.target.value)} rows={4} />
      </Field>
      {data.can_edit && (
        <div className="mt-3 flex justify-end">
          <Button variant="primary" small disabled={save.isPending} onClick={() => save.mutate()}>
            {save.isPending ? "Saving…" : "Save disclaimer"}
          </Button>
        </div>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- page

export default function StatementSchedulesPage() {
  const qc = useQueryClient();
  const overview = useStatements();
  const scope = useReportScope();
  const { confirm, dialog } = useConfirm();
  const [form, setForm] = useState<{ open: boolean; editing: Schedule | null; key: number }>({ open: false, editing: null, key: 0 });
  const list = useQuery({ queryKey: ["statements", "schedules"], queryFn: () => api.get<Schedule[]>("/reports/statements/schedules") });
  const sent = useQuery({
    queryKey: ["statements", "sent", ...scope.key],
    queryFn: () => api.get<SentRow[]>("/reports/statements/sent", { client_id: scope.clientId, family_id: scope.familyId }),
  });
  const sendNow = useMutation({
    mutationFn: (id: number) => api.post<{ job_id: number; period: string }>(`/reports/statements/schedules/${id}/send`),
    meta: { toast: "Sending: anyone who has not had the latest period gets it in a few minutes" },
    onSuccess: () => setTimeout(() => qc.invalidateQueries({ queryKey: ["statements"] }), 4000),
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/reports/statements/schedules/${id}`),
    meta: { toast: "Schedule deleted" },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["statements", "schedules"] }),
  });
  const toggle = useMutation({
    mutationFn: (s: Schedule) => api.patch(`/reports/statements/schedules/${s.id}`, { enabled: !s.enabled }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["statements", "schedules"] }),
  });
  const data = overview.data;
  const open = (editing: Schedule | null) => setForm((f) => ({ open: true, editing, key: f.key + 1 }));

  const columns: Column<Schedule>[] = [
    {
      key: "name", label: "Schedule", className: "min-w-48", mobile: "title",
      render: (s) => (
        <span>
          <span className="font-medium">{s.name}</span>
          <span className="block text-xs text-muted">{s.target_label}</span>
        </span>
      ),
    },
    { key: "reports", label: "Statements", value: (s) => s.report_labels.join(", "), render: (s) => <span className="text-xs">{s.report_labels.join(", ")}</span> },
    { key: "frequency", label: "How often", value: (s) => FREQ_SHORT[s.frequency], render: (s) => `${FREQ_SHORT[s.frequency] ?? s.frequency}, day ${s.day}` },
    {
      key: "next_run_on", label: "Next email", className: "whitespace-nowrap",
      render: (s) => (s.enabled && s.next_run_on ? <span>{fmtDate(s.next_run_on)}<span className="block text-xs text-muted">{s.next_period}</span></span> : "–"),
    },
    { key: "last_result", label: "Last run", value: (s) => lastResult(s), render: (s) => <span className="text-xs">{lastResult(s)}</span>, mobile: "detail" },
    {
      key: "enabled", label: "State", value: (s) => (s.enabled ? "On" : "Off"),
      render: (s) => (
        <button type="button" onClick={(e) => { e.stopPropagation(); toggle.mutate(s); }} aria-label={s.enabled ? "Switch off" : "Switch on"}>
          <Badge tone={s.enabled ? "green" : "grey"}>{s.enabled ? "On" : "Off"}</Badge>
        </button>
      ),
    },
    {
      key: "actions", label: "", mobile: "detail",
      render: (s) => (
        <span className="flex gap-1.5" onClick={(e) => e.stopPropagation()}>
          <Button small disabled={!s.enabled || sendNow.isPending} onClick={async () =>
            (await confirm({ title: `Send ${s.name} now?`, message: "Everyone on this schedule who has not had the latest period's statements gets them now. Nobody gets the same period twice.", confirmLabel: "Send now" })) && sendNow.mutate(s.id)}>
            <Send size={14} /> Send now
          </Button>
          <Button small variant="ghost" aria-label="Edit" onClick={() => open(s)}>
            <Pencil size={14} />
          </Button>
          <Button small variant="ghost" aria-label="Delete" onClick={async () =>
            (await confirm({ title: `Delete ${s.name}?`, message: "No more emails go out from it. Statements already sent stay in the record.", confirmLabel: "Delete", danger: true })) && remove.mutate(s.id)}>
            <Trash2 size={14} />
          </Button>
        </span>
      ),
    },
  ];

  const sentColumns: Column<SentRow>[] = [
    { key: "created_at", label: "When", render: (r) => fmtDate(r.created_at), className: "whitespace-nowrap" },
    {
      key: "client", label: "Client", mobile: "title",
      render: (r) => <Link href={`/clients/${r.client_id}`} className="text-brand hover:underline" onClick={(e) => e.stopPropagation()}>{r.client ?? `Client ${r.client_id}`}</Link>,
    },
    { key: "period", label: "Period" },
    { key: "schedule", label: "Schedule" },
    { key: "reports", label: "Statements", value: (r) => r.reports.join(", "), render: (r) => <span className="text-xs">{r.reports.join(", ") || "–"}</span> },
    {
      key: "status", label: "Status",
      render: (r) => (
        <span>
          <Badge>{r.status}</Badge>
          {r.error && <span className="block max-w-64 text-xs text-muted">{r.error}</span>}
        </span>
      ),
    },
  ];

  return (
    <>
      <PageHeader title="Statements" hint="Branded PDFs with your logo, colour and ARN: download one now, or email them on a schedule.">
        <Button variant="primary" onClick={() => open(null)} disabled={!data}>
          <Plus size={16} /> New schedule
        </Button>
      </PageHeader>
      {dialog}
      <ErrorNote error={overview.error ?? list.error ?? sendNow.error ?? remove.error ?? toggle.error} />
      {!data ? (
        <Loading />
      ) : (
        <>
          {data.mail_simulated && (
            <Notice>Email is in test mode here: scheduled statements are made and recorded, but nothing leaves this server.</Notice>
          )}
          <div className="mb-5">
            <DownloadCard kinds={data.kinds} years={data.years} />
          </div>
          <div className="mb-5">
            <Card title="Schedules">
              {list.isLoading ? (
                <Loading />
              ) : list.data && list.data.length ? (
                <DataTable rows={list.data} columns={columns} rowKey={(s) => s.id} noExport empty="No schedules yet." />
              ) : (
                <Empty>No schedules yet. Add one to email statements every month, quarter or year, after the period ends.</Empty>
              )}
            </Card>
          </div>
          <div className="mb-5">
            <Card title="Emailed statements">
              {sent.isLoading ? (
                <Loading />
              ) : (
                <DataTable rows={sent.data ?? []} columns={sentColumns} rowKey={(r) => r.id} exportName="statements-emailed" empty="Nothing emailed yet for this selection." />
              )}
            </Card>
          </div>
          <Branding key={String(data.custom_disclaimer) + data.disclaimer.length} data={data} />
          {form.open && (
            <ScheduleForm key={form.key} open={form.open} editing={form.editing} onClose={() => setForm((f) => ({ ...f, open: false }))}
              kinds={data.kinds} frequencies={data.frequencies} />
          )}
        </>
      )}
    </>
  );
}
