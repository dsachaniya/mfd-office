"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, CalendarClock, KeyRound, Play, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { ConfirmModal } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { RTA_NAME, type Rta } from "../shared";

// ---------------------------------------------------------------- types

type Secret = "registered_email" | "mailback_password" | "dss_user_id" | "dss_password" | "zip_password";
type Credential = {
  rta: Rta; saved: boolean; registered_email: string | null; fields: Record<Secret, boolean>; needed: Secret[]; missing: Secret[];
  ready: boolean; consent_at: string | null; consent_by: string | null; updated_at: string | null; updated_by: string | null;
};
type ReportInfo = { code: string; name: string };
type Status = {
  mode: "mock" | "live" | "off"; live_enabled: boolean; live_permission_recorded: boolean; live_message: Record<Rta, string>;
  simulated: boolean; expected_hours: number; overdue_hours: number; consent_text: string; reports: Record<Rta, ReportInfo[]>;
  credentials: Credential[]; can_edit_credentials: boolean; two_step_on: boolean; counts: Record<string, number>;
};
type Schedule = {
  id: number; rta: Rta; reports: string[]; frequency: "daily" | "weekly"; weekday: number | null; time_of_day: string;
  window_days: number; enabled: boolean; description: string; next_run_at: string | null; last_run_at: string | null;
};
type RequestRow = {
  id: number; rta: Rta; report: string; report_name: string; period_from: string; period_to: string; mode: string; simulated: boolean;
  reference: string | null; status: "requested" | "arrived" | "overdue" | "failed" | "not_enabled"; message: string | null;
  requested_at: string; expected_by: string | null; arrived_at: string | null; arrived_late: boolean;
  upload: { id: number; filename: string; status: string; imported: number; source: string } | null;
};

const FIELDS: Record<Rta, { key: Secret; label: string; type: "email" | "text" | "password"; hint?: string }[]> = {
  CAMS: [
    { key: "registered_email", label: "Registered email", type: "email", hint: "The email address CAMS has on record for your ARN." },
    { key: "mailback_password", label: "CAMS mailback password", type: "password", hint: "Only if your CAMS mailback login has one." },
    { key: "zip_password", label: "Zip password", type: "password", hint: "CAMS locks the file with it. It is added to your zip passwords too." },
  ],
  KFINTECH: [
    { key: "registered_email", label: "Registered email", type: "email", hint: "The email address KFintech has on record for your ARN." },
    { key: "dss_user_id", label: "DSS user id", type: "text" },
    { key: "dss_password", label: "DSS password", type: "password" },
    { key: "zip_password", label: "Zip password", type: "password", hint: "KFintech locks the file with it. It is added to your zip passwords too." },
  ],
};
const FIELD_LABEL: Record<Secret, string> = {
  registered_email: "registered email", mailback_password: "mailback password", dss_user_id: "DSS user id", dss_password: "DSS password",
  zip_password: "zip password",
};
const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const STATUS: Record<RequestRow["status"], { word: string; tone: "green" | "amber" | "red" | "grey" | "blue" }> = {
  requested: { word: "waiting for file", tone: "blue" }, arrived: { word: "arrived", tone: "green" }, overdue: { word: "overdue", tone: "red" },
  failed: { word: "failed", tone: "red" }, not_enabled: { word: "not enabled", tone: "grey" },
};

function dateTime(d: string | null): string {
  if (!d) return "–";
  return new Date(d).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

// ---------------------------------------------------------------- credentials

function CredentialDialog({ cred, status, onClose }: { cred: Credential; status: Status; onClose: () => void }) {
  const queryClient = useQueryClient();
  const [values, setValues] = useState<Partial<Record<Secret, string>>>({});
  const [consent, setConsent] = useState(false);
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const save = useMutation({
    meta: { toast: "Credentials saved" },
    mutationFn: async () => {
      if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
      const credentials = Object.fromEntries(Object.entries(values).filter(([, v]) => v));
      return api.put<Credential>(`/mailback/credentials/${cred.rta}`, { consent, credentials });
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["mailback"] });
      queryClient.invalidateQueries({ queryKey: ["rta", "passwords"] });
      onClose();
    },
    onError: (err) => {
      if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
    },
  });
  const missingNow = cred.needed.filter((f) => !cred.fields[f] && !values[f]);
  return (
    <Modal title={`${RTA_NAME[cred.rta]} credentials`} open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <p className="text-sm text-muted">
          Kept encrypted and never shown again. Leave a field empty to keep what is saved.
        </p>
        {FIELDS[cred.rta].map((f) => (
          <Field key={f.key} label={`${f.label}${cred.fields[f.key] ? " (saved)" : ""}`} hint={f.hint}>
            <Input type={f.type} autoComplete="off" value={values[f.key] ?? ""} maxLength={f.key === "registered_email" ? 254 : 200}
              placeholder={cred.fields[f.key] ? "Saved; type to replace" : ""}
              onChange={(e) => setValues((v) => ({ ...v, [f.key]: e.target.value }))} />
          </Field>
        ))}
        <label className="flex items-start gap-2 rounded-xl border border-line px-3 py-2.5 text-sm">
          <input type="checkbox" className="mt-1" checked={consent} onChange={(e) => setConsent(e.target.checked)} />
          <span>{status.consent_text}</span>
        </label>
        {needCode && (
          <Field label="Code from your authenticator app, to confirm it is you">
            <Input inputMode="numeric" autoComplete="one-time-code" maxLength={11} value={code} onChange={(e) => setCode(e.target.value)}
              className="text-center font-mono text-lg tracking-[0.3em] lg:text-base" autoFocus required />
          </Field>
        )}
        <ErrorNote error={save.error} />
        {missingNow.length > 0 && (
          <p className="text-xs text-muted">Still needed before a request can be made: {missingNow.map((f) => FIELD_LABEL[f]).join(", ")}.</p>
        )}
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" type="submit" disabled={!consent || save.isPending || (needCode && !code)}>
            <KeyRound size={15} /> {save.isPending ? "Saving…" : "Save"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

function CredentialCard({ cred, status }: { cred: Credential; status: Status }) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const remove = useMutation({
    meta: { toast: "Credentials deleted" },
    mutationFn: async () => {
      if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
      return api.del(`/mailback/credentials/${cred.rta}`);
    },
    onSuccess: () => {
      setDeleting(false);
      queryClient.invalidateQueries({ queryKey: ["mailback"] });
    },
    onError: (err) => {
      if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
    },
  });
  const canEdit = status.can_edit_credentials && status.two_step_on;
  return (
    <Card
      title={RTA_NAME[cred.rta]}
      action={cred.ready ? <Badge tone="green">ready</Badge> : <Badge tone="grey">{cred.saved ? "incomplete" : "not saved"}</Badge>}
    >
      <dl className="space-y-1.5 text-sm">
        {FIELDS[cred.rta].map((f) => (
          <div key={f.key} className="flex justify-between gap-3">
            <dt className="text-muted">{f.label}</dt>
            <dd>{f.key === "registered_email" && cred.registered_email ? cred.registered_email : cred.fields[f.key] ? "saved" : "–"}</dd>
          </div>
        ))}
      </dl>
      {cred.consent_at && (
        <p className="mt-3 text-xs text-muted">
          Consent given {fmtDate(cred.consent_at)}{cred.consent_by ? ` by ${cred.consent_by}` : ""}.
        </p>
      )}
      <div className="mt-4 flex flex-wrap gap-2">
        <Button small onClick={() => setEditing(true)} disabled={!canEdit}>
          <ShieldCheck size={13} /> {cred.saved ? "Change" : "Add credentials"}
        </Button>
        {cred.saved && (
          <Button small variant="danger" onClick={() => setDeleting(true)} disabled={!canEdit} aria-label={`Delete ${RTA_NAME[cred.rta]} credentials`}>
            <Trash2 size={13} />
          </Button>
        )}
      </div>
      {editing && <CredentialDialog cred={cred} status={status} onClose={() => setEditing(false)} />}
      <ConfirmModal
        title={`Delete the ${RTA_NAME[cred.rta]} credentials?`}
        open={deleting}
        onClose={() => { setDeleting(false); setNeedCode(false); setCode(""); remove.reset(); }}
        onConfirm={() => remove.mutate()}
        busy={remove.isPending}
        confirmLabel="Delete"
        cancelLabel="Keep them"
        danger
        message={
          <div className="space-y-3">
            <p>Scheduled requests to {RTA_NAME[cred.rta]} will fail until they are saved again. The zip password stays in your zip passwords.</p>
            {needCode && (
              <Field label="Code from your authenticator app">
                <Input inputMode="numeric" autoComplete="one-time-code" maxLength={11} value={code} onChange={(e) => setCode(e.target.value)} autoFocus />
              </Field>
            )}
            <ErrorNote error={remove.error} />
          </div>
        }
      />
    </Card>
  );
}

// ---------------------------------------------------------------- schedules

function AddSchedule({ status }: { status: Status }) {
  const queryClient = useQueryClient();
  const [rta, setRta] = useState<Rta>("CAMS");
  const [reports, setReports] = useState<string[]>(["WBR2"]);
  const [frequency, setFrequency] = useState<"daily" | "weekly">("daily");
  const [weekday, setWeekday] = useState(0);
  const [time, setTime] = useState("21:00");
  const [windowDays, setWindowDays] = useState(3);
  const add = useMutation({
    meta: { toast: "Schedule added" },
    mutationFn: () => api.post<Schedule>("/mailback/schedules", {
      rta, reports, frequency, weekday: frequency === "weekly" ? weekday : null, time_of_day: time, window_days: windowDays,
    }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["mailback"] }),
  });
  const choices = status.reports[rta] ?? [];
  return (
    <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); add.mutate(); }}>
      <Field label="Registrar">
        <Select aria-label="Registrar" value={rta} onChange={(e) => {
          const next = e.target.value as Rta;
          setRta(next);
          setReports([status.reports[next]?.[0]?.code ?? ""]);
        }} options={[{ value: "CAMS", label: "CAMS" }, { value: "KFINTECH", label: "KFintech" }]} />
      </Field>
      <fieldset>
        <legend className="mb-1.5 text-xs font-medium text-muted">Reports</legend>
        <div className="space-y-1.5">
          {choices.map((r) => (
            <label key={r.code} className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={reports.includes(r.code)}
                onChange={(e) => setReports((list) => (e.target.checked ? [...list, r.code] : list.filter((c) => c !== r.code)))} />
              {r.name}
            </label>
          ))}
        </div>
      </fieldset>
      <div className="grid grid-cols-2 gap-3">
        <Field label="How often">
          <Select aria-label="How often" value={frequency} onChange={(e) => setFrequency(e.target.value as "daily" | "weekly")}
            options={[{ value: "daily", label: "Every weekday" }, { value: "weekly", label: "Once a week" }]} />
        </Field>
        {frequency === "weekly" ? (
          <Field label="Day">
            <Select aria-label="Day" value={weekday} onChange={(e) => setWeekday(Number(e.target.value))} options={DAYS.map((d, i) => ({ value: i, label: d }))} />
          </Field>
        ) : <div />}
        <Field label="Time (IST)">
          <Input type="time" value={time} onChange={(e) => setTime(e.target.value)} required />
        </Field>
        <Field label="Business days covered">
          <Input type="number" min={1} max={30} value={windowDays} onChange={(e) => setWindowDays(Number(e.target.value))} required />
        </Field>
      </div>
      <ErrorNote error={add.error} />
      <Button variant="primary" type="submit" disabled={!reports.length || add.isPending}>
        <CalendarClock size={15} /> {add.isPending ? "Adding…" : "Add schedule"}
      </Button>
    </form>
  );
}

function Schedules({ status }: { status: Status }) {
  const queryClient = useQueryClient();
  const [deleting, setDeleting] = useState<Schedule | null>(null);
  const { data, error, isLoading } = useQuery({ queryKey: ["mailback", "schedules"], queryFn: () => api.get<Schedule[]>("/mailback/schedules") });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["mailback"] });
  const toggle = useMutation({
    mutationFn: (s: Schedule) => api.patch<Schedule>(`/mailback/schedules/${s.id}`, { enabled: !s.enabled }),
    onSuccess: refresh,
  });
  const run = useMutation({
    meta: { toast: "Requested" },
    mutationFn: (s: Schedule) => api.post<RequestRow[]>(`/mailback/schedules/${s.id}/run`),
    onSuccess: refresh,
  });
  const remove = useMutation({
    meta: { toast: "Schedule deleted" },
    mutationFn: (id: number) => api.del(`/mailback/schedules/${id}`),
    onSuccess: () => { setDeleting(null); refresh(); },
  });
  const names = Object.fromEntries([...status.reports.CAMS, ...status.reports.KFINTECH].map((r) => [r.code, r.code]));
  const columns: Column<Schedule>[] = [
    { key: "rta", label: "Registrar", mobile: "title", render: (s) => <span className="font-medium">{RTA_NAME[s.rta]}</span> },
    { key: "reports", label: "Reports", value: (s) => s.reports.join(", "), render: (s) => s.reports.map((c) => names[c] ?? c).join(", ") },
    { key: "description", label: "When", mobile: "detail" },
    { key: "next_run_at", label: "Next", render: (s) => (s.enabled ? dateTime(s.next_run_at) : <Badge tone="grey">paused</Badge>) },
    { key: "actions", label: "", mobile: "value", value: () => "",
      render: (s) => (
        <span className="flex justify-end gap-1">
          <Button small onClick={() => run.mutate(s)} disabled={run.isPending}><Play size={13} /> Run now</Button>
          <Button small onClick={() => toggle.mutate(s)} disabled={toggle.isPending}>{s.enabled ? "Pause" : "Resume"}</Button>
          <Button small variant="danger" aria-label="Delete schedule" onClick={() => setDeleting(s)}><Trash2 size={13} /></Button>
        </span>
      ) },
  ];
  return (
    <>
      <ErrorNote error={error ?? run.error ?? toggle.error} />
      {isLoading || !data ? !error && <Loading /> : (
        <DataTable rows={data} columns={columns} rowKey={(s) => s.id} empty="No schedule yet." />
      )}
      <ConfirmModal
        title="Delete this schedule?"
        open={!!deleting}
        onClose={() => setDeleting(null)}
        onConfirm={() => deleting && remove.mutate(deleting.id)}
        busy={remove.isPending}
        confirmLabel="Delete schedule"
        cancelLabel="Keep it"
        danger
        message={<div className="space-y-3"><p>No more requests will be made for it. Requests already in the log stay there.</p><ErrorNote error={remove.error} /></div>}
      />
    </>
  );
}

// ---------------------------------------------------------------- request log

function RequestLog({ status }: { status: Status }) {
  const queryClient = useQueryClient();
  const { data, error, isLoading } = useQuery({
    queryKey: ["mailback", "requests"],
    queryFn: () => api.get<RequestRow[]>("/mailback/requests", { limit: 200 }),
    refetchInterval: (q) => ((q.state.data ?? []).some((r) => r.status === "requested") ? 15000 : false),
  });
  const check = useMutation({
    mutationFn: () => api.post<{ matched: number; overdue: number }>("/mailback/requests/check"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["mailback"] }),
  });
  const columns: Column<RequestRow>[] = [
    { key: "report", label: "Report", mobile: "title",
      render: (r) => (
        <span className="flex flex-wrap items-center gap-1.5">
          <span className="font-medium">{RTA_NAME[r.rta]} {r.report}</span>
          {r.simulated && <Badge tone="amber">SIMULATED</Badge>}
        </span>
      ) },
    { key: "period", label: "Period", value: (r) => r.period_from, render: (r) => `${fmtDate(r.period_from)} to ${fmtDate(r.period_to)}` },
    { key: "requested_at", label: "Asked", render: (r) => dateTime(r.requested_at), mobile: "detail" },
    { key: "reference", label: "Reference", render: (r) => <span className="num text-xs">{r.reference ?? "–"}</span>, mobile: "detail" },
    { key: "expected_by", label: "Expected", render: (r) => (r.status === "requested" || r.status === "overdue" ? dateTime(r.expected_by) : "–") },
    { key: "status", label: "Status", mobile: "value",
      render: (r) => (
        <span className="flex flex-col items-start gap-1">
          <Badge tone={STATUS[r.status].tone}>{r.arrived_late ? "arrived late" : STATUS[r.status].word}</Badge>
          {r.message && r.status !== "arrived" && <span className="max-w-72 text-xs text-muted">{r.message}</span>}
        </span>
      ) },
    { key: "upload", label: "File", value: (r) => r.upload?.filename ?? "",
      render: (r) => (r.upload ? (
        <Link href={`/rta/uploads/${r.upload.id}`} className="text-brand hover:underline">
          {r.upload.imported} imported ({r.upload.status})
        </Link>
      ) : "–") },
  ];
  return (
    <Card
      title="Request log"
      action={<Button small onClick={() => check.mutate()} disabled={check.isPending}><RefreshCw size={13} /> Check arrivals</Button>}
    >
      <p className="mb-3 text-xs text-muted">
        A file that arrives by your inbound mailbox or an upload is matched to its request by report and period. No file {status.overdue_hours} hours
        after the request marks it overdue.
        {check.data && ` Just now: ${check.data.matched} matched, ${check.data.overdue} marked overdue.`}
      </p>
      <ErrorNote error={error ?? check.error} />
      {isLoading || !data ? !error && <Loading /> : (
        <DataTable rows={data} columns={columns} rowKey={(r) => r.id} empty="No request has been made yet." />
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- page

export default function MailbackAutomationPage() {
  const { data: status, error, isLoading } = useQuery({ queryKey: ["mailback", "status"], queryFn: () => api.get<Status>("/mailback/status") });
  return (
    <>
      <Link href="/rta" className="mb-2 inline-flex items-center gap-1 text-sm text-muted hover:text-brand">
        <ArrowLeft size={14} /> RTA files
      </Link>
      <PageHeader title="Mailback automation" hint="Ask CAMS and KFintech for your reports on a schedule, and see whether each file arrived." />
      <ErrorNote error={error} />
      {isLoading || !status ? !error && <Loading /> : (
        <>
          <Notice>
            <p className="font-medium">Live requests to CAMS and KFintech are not enabled.</p>
            <p className="mt-1">
              Neither registrar offers an official way to request reports automatically, and their portals&apos; captchas are never bypassed.
              The supported route: set up a scheduled mailback on the registrar&apos;s own site (CAMS &ldquo;Schedule this job&rdquo; for WBR2 with
              Exclude TICOB, WBR9, WBR49 and WBR77; KFintech DSS &ldquo;Subscription Services&rdquo; for MFSD201/307, 211/311, 243/313 and 205),
              delivered to your <Link href="/rta/inbox" className="underline">inbound mailbox</Link>. Files then import on their own.
            </p>
            {status.mode === "mock" && (
              <p className="mt-1">
                Until then, requests here go to a practice registrar: every request, file and upload it makes is labelled SIMULATED and its
                transactions are invented.
              </p>
            )}
            {status.mode === "live" && <p className="mt-1">Live mode is set, but no live adapter exists, so every request is logged as not enabled.</p>}
            {status.mode === "off" && <p className="mt-1">Mailback requests are switched off on this server.</p>}
          </Notice>

          <div className="mb-5 grid gap-4 lg:grid-cols-2">
            {status.credentials.map((c) => <CredentialCard key={c.rta} cred={c} status={status} />)}
          </div>
          {!status.can_edit_credentials ? (
            <p className="-mt-3 mb-5 text-xs text-muted">Only a partner can add or change registrar credentials.</p>
          ) : !status.two_step_on ? (
            <p className="-mt-3 mb-5 text-xs text-muted">
              Turn on two-step verification in your account to add or change registrar credentials. You will be asked for a code each time.
            </p>
          ) : null}

          <div className="mb-5 grid gap-4 lg:grid-cols-[2fr_3fr]">
            <Card title="Add a schedule"><AddSchedule status={status} /></Card>
            <Card title="Schedules"><Schedules status={status} /></Card>
          </div>

          <RequestLog status={status} />
        </>
      )}
    </>
  );
}
