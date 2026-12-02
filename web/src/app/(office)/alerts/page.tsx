"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlarmClock, Check, RefreshCw, RotateCcw, Settings2, UserPlus } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { type AlertSeverity, SEVERITY_LABEL, SEVERITY_TONE } from "@/components/alerts-bell";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { Badge, Button, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useArn, useMe } from "@/lib/session";

type State = "open" | "snoozed" | "done" | "all";
type AlertRow = {
  id: number; kind: string; kind_label: string; group: string; severity: AlertSeverity; title: string; detail: string | null;
  client_id: number | null; client: string | null; arn_id: number | null; due_on: string | null;
  state: "open" | "snoozed" | "done"; snoozed_until: string | null; assignee_id: number | null; assignee: string | null;
  first_seen_at: string | null; done_at: string | null; done_by: string | null; resolution: "user" | "auto" | "off" | null;
  investor_mailed_at: string | null;
};
type Member = { id: number; name: string; role: string; digest: string };
type List = {
  items: AlertRow[]; total: number; today: string; last_run_at: string | null;
  counts: { open: number; snoozed: number; mine: number; by_severity: Partial<Record<AlertSeverity, number>>; by_kind: Record<string, number> };
  kinds: { kind: string; label: string; group: string }[];
  team: Member[];
};
type RunResult = { found: number; opened: number; resolved: number; failures: { provider: string; error: string }[] };

const TABS: { value: State; label: string }[] = [
  { value: "open", label: "Open" },
  { value: "snoozed", label: "Snoozed" },
  { value: "done", label: "Done" },
  { value: "all", label: "All" },
];
const SNOOZE_DAYS = [1, 3, 7, 14, 30];

const plusDays = (iso: string, days: number) => {
  const d = new Date(`${iso}T00:00:00`);
  d.setDate(d.getDate() + days);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

export default function AlertsPage() {
  const client = useQueryClient();
  const { data: me } = useMe();
  const { arnId } = useArn();
  const [state, setState] = useState<State>("open");
  const [kind, setKind] = useState("");
  const [severity, setSeverity] = useState("");
  const [assignee, setAssignee] = useState("");
  const [clientId, setClientId] = useState<number | null>(null);
  const [snoozing, setSnoozing] = useState<AlertRow | null>(null);
  const [snoozeUntil, setSnoozeUntil] = useState("");
  const [assigning, setAssigning] = useState<AlertRow | null>(null);
  const [assignTo, setAssignTo] = useState("");
  const [ran, setRan] = useState<RunResult | null>(null);

  const params = { state, kind, severity, assignee, client_id: clientId, arn_id: arnId, limit: 500 };
  const { data, error, isLoading } = useQuery({
    queryKey: ["alerts", "list", params],
    queryFn: () => api.get<List>("/alerts", params),
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["alerts"] });

  const run = useMutation({
    meta: { toast: "Alerts checked" },
    mutationFn: () => api.post<RunResult>("/alerts/run"),
    onSuccess: (r) => {
      setRan(r);
      refresh();
    },
  });
  const act = useMutation({
    mutationFn: ({ id, action, body }: { id: number; action: "done" | "reopen" | "snooze" | "assign"; body?: unknown }) =>
      api.post(`/alerts/${id}/${action}`, body),
    onSuccess: () => {
      setSnoozing(null);
      setAssigning(null);
      refresh();
    },
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  const byGroup = data.kinds.reduce<Record<string, { value: string; label: string }[]>>((acc, k) => {
    (acc[k.group] ??= []).push({ value: k.kind, label: `${k.group}: ${k.label}` });
    return acc;
  }, {});
  const kindOptions = [{ value: "", label: "Every kind" }, ...Object.values(byGroup).flat()];
  const teamOptions = [
    { value: "", label: "Anyone" },
    { value: "me", label: "Assigned to me" },
    { value: "none", label: "Not assigned" },
    ...data.team.filter((m) => m.id !== me?.id).map((m) => ({ value: String(m.id), label: m.name })),
  ];

  function openSnooze(a: AlertRow) {
    act.reset();
    setSnoozeUntil(plusDays(data!.today, 3));
    setSnoozing(a);
  }
  function openAssign(a: AlertRow) {
    act.reset();
    setAssignTo(a.assignee_id ? String(a.assignee_id) : "");
    setAssigning(a);
  }

  const columns: Column<AlertRow>[] = [
    {
      key: "title", label: "Alert", mobile: "title",
      value: (a) => a.title,
      render: (a) => (
        <div className="min-w-0 max-w-xl">
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge tone={SEVERITY_TONE[a.severity]}>{SEVERITY_LABEL[a.severity]}</Badge>
            <span className="font-medium">{a.title}</span>
          </div>
          {a.detail && <p className="mt-1 whitespace-normal text-xs text-muted">{a.detail}</p>}
          <p className="mt-1 text-[11px] text-muted">
            {a.kind_label}
            {a.state === "snoozed" && a.snoozed_until ? ` · snoozed until ${fmtDate(a.snoozed_until)}` : ""}
            {a.state === "done" ? (a.resolution === "auto" ? ` · closed by itself ${fmtDate(a.done_at)}` : a.resolution === "off" ? ` · closed when its rule was switched off ${fmtDate(a.done_at)}` : ` · done ${fmtDate(a.done_at)}${a.done_by ? ` by ${a.done_by}` : ""}`) : ""}
            {a.investor_mailed_at ? " · investor emailed" : ""}
          </p>
        </div>
      ),
    },
    {
      key: "client", label: "Client",
      render: (a) => (a.client_id ? <Link href={`/clients/${a.client_id}`} className="hover:underline">{a.client}</Link> : <span className="text-muted">The firm</span>),
    },
    { key: "due_on", label: "Date", value: (a) => a.due_on ?? "", render: (a) => fmtDate(a.due_on) },
    { key: "assignee", label: "Assigned to", render: (a) => a.assignee ?? <span className="text-muted">Nobody</span> },
    {
      key: "actions", label: "", value: () => "", mobile: "detail",
      render: (a) => (
        <span className="flex justify-end gap-1.5">
          {a.state === "done" ? (
            <Button small onClick={() => act.mutate({ id: a.id, action: "reopen" })} disabled={act.isPending}>
              <RotateCcw size={13} /> Open again
            </Button>
          ) : (
            <>
              <Button small onClick={() => act.mutate({ id: a.id, action: "done" })} disabled={act.isPending} aria-label={`Mark "${a.title}" done`}>
                <Check size={13} /> Done
              </Button>
              <Button small onClick={() => openSnooze(a)} aria-label={`Snooze "${a.title}"`} title="Snooze">
                <AlarmClock size={13} />
              </Button>
              <Button small onClick={() => openAssign(a)} aria-label={`Assign "${a.title}"`} title="Assign">
                <UserPlus size={13} />
              </Button>
            </>
          )}
        </span>
      ),
    },
  ];

  const urgent = data.counts.by_severity.critical ?? 0;
  return (
    <>
      <PageHeader title="Alerts" hint="What needs action: SIP bounces, stops and misses, maturities, renewals and stale data. Checked every morning; Check now runs the rules again.">
        <Link href="/settings/alerts">
          <Button>
            <Settings2 size={15} /> Rules
          </Button>
        </Link>
        <Button variant="primary" onClick={() => run.mutate()} disabled={run.isPending}>
          <RefreshCw size={15} className={run.isPending ? "animate-spin" : undefined} /> Check now
        </Button>
      </PageHeader>
      <ErrorNote error={run.error ?? act.error} />
      {ran && ran.failures.length > 0 && (
        <div role="alert" className="mb-4 rounded-lg border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200">
          Some checks could not run ({ran.failures.map((f) => f.provider).join(", ")}). Their alerts were left as they were.
        </div>
      )}
      <StatGrid>
        <Stat label="Open" value={data.counts.open} sub={data.last_run_at ? `Last checked ${fmtDate(data.last_run_at)}` : "Not checked yet"} />
        <Stat label="Urgent" value={urgent} tone={urgent ? "text-loss" : undefined} sub={`${data.counts.by_severity.warning ?? 0} need action · ${data.counts.by_severity.info ?? 0} for information`} />
        <Stat label="Assigned to me" value={data.counts.mine} />
        <Stat label="Snoozed" value={data.counts.snoozed} sub="Back on their date" />
      </StatGrid>
      <Tabs tabs={TABS} value={state} onChange={setState} />
      <DataTable
        rows={data.items}
        columns={columns}
        rowKey={(a) => a.id}
        exportName="alerts"
        searchable
        empty={state === "open" ? "Nothing needs action. New alerts appear here after the morning check." : "No alerts here."}
        toolbar={
          <div className="flex w-full flex-col gap-2 lg:w-auto lg:flex-row lg:flex-wrap">
            <Select aria-label="Kind" className="w-64" value={kind} onChange={(e) => setKind(e.target.value)} options={kindOptions} />
            <Select
              aria-label="Severity"
              className="w-40"
              value={severity}
              onChange={(e) => setSeverity(e.target.value)}
              options={[{ value: "", label: "Any severity" }, { value: "critical", label: "Urgent" }, { value: "warning", label: "Needs action" }, { value: "info", label: "For information" }]}
            />
            <Select aria-label="Assigned to" className="w-52" value={assignee} onChange={(e) => setAssignee(e.target.value)} options={teamOptions} />
            <ClientPicker value={clientId} onChange={setClientId} allLabel="Every client" className="w-56" />
          </div>
        }
      />
      {data.total > data.items.length && <p className="mt-2 text-xs text-muted">Showing the first {data.items.length} of {data.total}. Narrow the filters to see the rest.</p>}
      <p className="mt-3 text-xs text-muted">
        Alerts about missed SIPs, late files and NAVs, renewals and KYC close by themselves once the cause is gone. Snoozed alerts come back on their date.
        Investors see their own SIP, maturity and lock-in alerts on their Alerts page.
      </p>

      <Modal title="Snooze alert" open={snoozing !== null} onClose={() => setSnoozing(null)}>
        {snoozing && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              act.mutate({ id: snoozing.id, action: "snooze", body: { until: snoozeUntil } });
            }}
          >
            <p className="mb-3 text-sm">{snoozing.title}</p>
            <div className="mb-3 flex flex-wrap gap-1.5">
              {SNOOZE_DAYS.map((d) => (
                <Button key={d} small type="button" variant={snoozeUntil === plusDays(data.today, d) ? "primary" : "outline"} onClick={() => setSnoozeUntil(plusDays(data.today, d))}>
                  {d === 1 ? "Tomorrow" : `${d} days`}
                </Button>
              ))}
            </div>
            <Field label="Until" hint="It comes back as open on this day.">
              <Input type="date" required min={plusDays(data.today, 1)} max={plusDays(data.today, 365)} value={snoozeUntil} onChange={(e) => setSnoozeUntil(e.target.value)} />
            </Field>
            <ErrorNote error={act.error} />
            <div className="mt-4 flex justify-end gap-2">
              <Button type="button" onClick={() => setSnoozing(null)}>Cancel</Button>
              <Button variant="primary" type="submit" disabled={act.isPending || !snoozeUntil}>Snooze</Button>
            </div>
          </form>
        )}
      </Modal>

      <Modal title="Assign alert" open={assigning !== null} onClose={() => setAssigning(null)}>
        {assigning && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              act.mutate({ id: assigning.id, action: "assign", body: { user_id: assignTo ? Number(assignTo) : null } });
            }}
          >
            <p className="mb-3 text-sm">{assigning.title}</p>
            <Field label="Assign to" hint="They see it under Assigned to me, and in their morning email if they chose only theirs.">
              <Select value={assignTo} onChange={(e) => setAssignTo(e.target.value)} options={[{ value: "", label: "Nobody" }, ...data.team.map((m) => ({ value: String(m.id), label: m.id === me?.id ? `${m.name} (me)` : m.name }))]} />
            </Field>
            <ErrorNote error={act.error} />
            <div className="mt-4 flex justify-end gap-2">
              <Button type="button" onClick={() => setAssigning(null)}>Cancel</Button>
              <Button variant="primary" type="submit" disabled={act.isPending}>Save</Button>
            </div>
          </form>
        )}
      </Modal>
    </>
  );
}
