"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { CheckCircle2, Circle, NotebookPen, Phone, Plus, UserCheck, Users } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { useConfirm } from "@/components/confirm";
import {
  DueBadge, LEAD_SOURCES, LEAD_STAGES, type Lead, type LeadDetail, type Note, NoteForm, StageBadge, type Task, TaskForm,
  fmtWhen, teamOptions, useCrmRefresh, useTeam,
} from "@/components/crm-kit";
import { type Column, DataTable } from "@/components/data-table";
import { Button, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Skeleton, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort } from "@/lib/format";
import type { Arn } from "@/lib/session";

type StageFilter = "open" | "won" | "lost" | "all";

const columns: Column<Lead>[] = [
  {
    key: "name", label: "Lead", mobile: "title",
    render: (l) => (
      <span>
        <span className="font-medium">{l.name}</span>
        {l.city && <span className="ml-1.5 text-xs text-muted">{l.city}</span>}
      </span>
    ),
  },
  { key: "stage", label: "Stage", value: (l) => l.stage_label, render: (l) => <StageBadge lead={l} /> },
  { key: "source", label: "Source", value: (l) => l.source_label, render: (l) => (l.source_detail ? `${l.source_label}: ${l.source_detail}` : l.source_label) },
  { key: "mobile", label: "Mobile", render: (l) => l.mobile ?? "–" },
  {
    key: "expected_amount", label: "Expected", align: "right", mobile: "value",
    render: (l) => inr(l.expected_amount), total: true, format: inr,
  },
  {
    key: "next_follow_up", label: "Follow up",
    render: (l) => (l.open ? <DueBadge on={l.next_follow_up} today={l.follow_up_due && !l.follow_up_overdue} overdue={l.follow_up_overdue} /> : "–"),
  },
  { key: "owner_name", label: "Looked after by", render: (l) => l.owner_name ?? "–" },
];

function initialParam(name: string): string | null {
  return typeof window === "undefined" ? null : new URLSearchParams(window.location.search).get(name);
}

export default function LeadsPage() {
  const router = useRouter();
  const [stage, setStage] = useState<StageFilter>("open");
  const [owner, setOwner] = useState("");
  const [due, setDue] = useState(false);
  // "/crm/leads?new=1" opens the form, "?open=12" opens that lead
  const [adding, setAdding] = useState(() => initialParam("new") !== null);
  const [openId, setOpenId] = useState<number | null>(() => (initialParam("open") ? Number(initialParam("open")) : null));
  useEffect(() => {
    if (window.location.search) router.replace("/crm/leads");
  }, [router]);
  const { data: team = [] } = useTeam();
  const { data, error, isLoading } = useQuery({
    queryKey: ["crm", "leads", stage, owner, due],
    queryFn: () => api.get<Lead[]>("/crm/leads", { stage, owner_id: owner || null, due: due || null }),
  });

  return (
    <>
      <PageHeader title="Leads" hint="People who may become clients: where they came from, how far along they are and when to call next.">
        <Button variant="primary" onClick={() => setAdding(true)}>
          <Plus size={16} /> Add lead
        </Button>
      </PageHeader>
      <Tabs
        value={stage}
        onChange={setStage}
        tabs={[{ value: "open", label: "Open" }, { value: "won", label: "Became clients" }, { value: "lost", label: "Lost" }, { value: "all", label: "All" }]}
      />
      {isLoading ? (
        <Loading />
      ) : error || !data ? (
        <ErrorNote error={error ?? "No data"} />
      ) : (
        <DataTable
          rows={data}
          columns={columns}
          rowKey={(l) => l.id}
          searchable
          exportName="leads"
          onRowClick={(l) => setOpenId(l.id)}
          empty={stage === "open" ? "No open leads. Add one when someone shows interest." : "No leads here."}
          toolbar={
            <div className="flex flex-wrap gap-2">
              <Select aria-label="Looked after by" className="w-48" value={owner} onChange={(e) => setOwner(e.target.value)} options={teamOptions(team, "Everyone's leads")} />
              {stage === "open" && (
                <Button variant={due ? "primary" : "outline"} onClick={() => setDue((d) => !d)} aria-pressed={due}>
                  Follow-ups due
                </Button>
              )}
            </div>
          }
        />
      )}
      <LeadForm open={adding} onClose={() => setAdding(false)} onSaved={(l) => setOpenId(l.id)} />
      <LeadPanel id={openId} onClose={() => setOpenId(null)} />
    </>
  );
}

// ---------------------------------------------------------------- add or change a lead

function LeadForm({ open, onClose, lead, onSaved }: { open: boolean; onClose: () => void; lead?: Lead | null; onSaved?: (l: Lead) => void }) {
  return (
    <Modal title={lead ? `Change ${lead.name}` : "Add lead"} open={open} onClose={onClose}>
      {open && <LeadFormBody key={lead?.id ?? "new"} lead={lead ?? null} onDone={onClose} onSaved={onSaved} />}
    </Modal>
  );
}

function LeadFormBody({ lead, onDone, onSaved }: { lead: Lead | null; onDone: () => void; onSaved?: (l: Lead) => void }) {
  const { data: team = [] } = useTeam();
  const refresh = useCrmRefresh();
  const [form, setForm] = useState({
    name: lead?.name ?? "", email: lead?.email ?? "", mobile: lead?.mobile ?? "", city: lead?.city ?? "",
    source: lead?.source ?? "referral", source_detail: lead?.source_detail ?? "", stage: lead?.stage ?? "new",
    expected_amount: lead?.expected_amount != null ? String(lead.expected_amount) : "", next_follow_up: lead?.next_follow_up ?? "",
    owner_id: lead ? (lead.owner_id ? String(lead.owner_id) : "") : "me", notes: lead?.notes ?? "", lost_reason: lead?.lost_reason ?? "",
  });
  const set = (key: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) =>
    setForm((f) => ({ ...f, [key]: e.target.value }));
  const save = useMutation({
    meta: { toast: lead ? "Lead saved" : "Lead added" },
    mutationFn: () => {
      const body = {
        name: form.name.trim(), email: form.email.trim() || null, mobile: form.mobile.trim() || null, city: form.city.trim() || null,
        source: form.source, source_detail: form.source_detail.trim() || null, stage: form.stage,
        expected_amount: form.expected_amount ? Number(form.expected_amount) : null, next_follow_up: form.next_follow_up || null,
        // "Me" leaves owner_id out (the server makes the creator the owner); "Nobody yet" sends null
        ...(form.owner_id === "me" ? {} : { owner_id: form.owner_id ? Number(form.owner_id) : null }), notes: form.notes.trim() || null,
        lost_reason: form.stage === "lost" ? form.lost_reason.trim() || null : null,
      };
      return lead ? api.patch<Lead>(`/crm/leads/${lead.id}`, body) : api.post<Lead>("/crm/leads", body);
    },
    onSuccess: (l) => {
      refresh();
      onDone();
      onSaved?.(l);
    },
  });
  const stages = LEAD_STAGES.filter((s) => s.value !== "won" || lead?.stage === "won");

  return (
    <form
      className="grid gap-3 sm:grid-cols-2"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate();
      }}
    >
      <div className="sm:col-span-2">
        <ErrorNote error={save.error} />
      </div>
      <Field label="Name" className="sm:col-span-2">
        <Input required minLength={2} maxLength={160} value={form.name} onChange={set("name")} />
      </Field>
      <Field label="Mobile">
        <Input inputMode="tel" maxLength={20} value={form.mobile} onChange={set("mobile")} />
      </Field>
      <Field label="Email">
        <Input type="email" maxLength={200} value={form.email} onChange={set("email")} />
      </Field>
      <Field label="City">
        <Input maxLength={80} value={form.city} onChange={set("city")} />
      </Field>
      <Field label="Expected to invest" hint="In rupees, a rough figure">
        <Input type="number" min={0} step={1000} inputMode="numeric" value={form.expected_amount} onChange={set("expected_amount")} />
      </Field>
      <Field label="Where they came from">
        <Select value={form.source} onChange={set("source")} options={LEAD_SOURCES} />
      </Field>
      <Field label={form.source === "referral" || form.source === "existing_client" ? "Referred by" : "Source detail"}>
        <Input maxLength={160} value={form.source_detail} onChange={set("source_detail")} placeholder={form.source === "event" ? "Which event" : ""} />
      </Field>
      <Field label="Stage">
        <Select value={form.stage} onChange={set("stage")} options={stages} disabled={lead?.stage === "won"} />
      </Field>
      <Field label="Next follow-up">
        <Input type="date" value={form.next_follow_up} onChange={set("next_follow_up")} />
      </Field>
      <Field label="Looked after by">
        <Select value={form.owner_id} onChange={set("owner_id")} options={[...(lead ? [] : [{ value: "me", label: "Me" }]), ...teamOptions(team, "Nobody yet")]} />
      </Field>
      {form.stage === "lost" && (
        <Field label="Why it was lost">
          <Input maxLength={300} value={form.lost_reason} onChange={set("lost_reason")} placeholder="Went with a bank" />
        </Field>
      )}
      <Field label="Notes" hint="Only your office sees these." className="sm:col-span-2">
        <Textarea maxLength={4000} value={form.notes} onChange={set("notes")} />
      </Field>
      <div className="flex justify-end gap-2 sm:col-span-2">
        <Button type="button" onClick={onDone}>Cancel</Button>
        <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Saving…" : lead ? "Save" : "Add lead"}</Button>
      </div>
    </form>
  );
}

// ---------------------------------------------------------------- one lead

function LeadPanel({ id, onClose }: { id: number | null; onClose: () => void }) {
  const { data, error } = useQuery({
    queryKey: ["crm", "lead", id],
    queryFn: () => api.get<LeadDetail>(`/crm/leads/${id}`),
    enabled: id !== null,
    placeholderData: undefined,
  });
  const lead = data && data.id === id ? data : null;
  return (
    <Modal title={lead?.name ?? "Lead"} open={id !== null} onClose={onClose} wide>
      <ErrorNote error={error} />
      {lead ? <LeadBody lead={lead} onGone={onClose} /> : !error && <Skeleton className="h-64 rounded-2xl" />}
    </Modal>
  );
}

function LeadBody({ lead, onGone }: { lead: LeadDetail; onGone: () => void }) {
  const router = useRouter();
  const refresh = useCrmRefresh();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState(false);
  const [converting, setConverting] = useState(false);
  const [noteKind, setNoteKind] = useState<Note["kind"] | null>(null);
  const [editNote, setEditNote] = useState<Note | null>(null);
  const [addingTask, setAddingTask] = useState(false);
  const [editTask, setEditTask] = useState<Task | null>(null);
  const change = useMutation({
    mutationFn: (body: Record<string, unknown>) => api.patch<Lead>(`/crm/leads/${lead.id}`, body),
    onSuccess: refresh,
  });
  const remove = useMutation({
    meta: { toast: "Lead deleted" },
    mutationFn: () => api.del(`/crm/leads/${lead.id}`),
    onSuccess: () => {
      refresh();
      onGone();
    },
  });
  const tick = useMutation({
    mutationFn: (t: Task) => api.patch<Task>(`/crm/tasks/${t.id}`, { status: t.status === "open" ? "done" : "open" }),
    onSuccess: refresh,
  });

  const facts: [string, React.ReactNode][] = [
    ["Stage", <StageBadge key="s" lead={lead} />],
    ["Source", lead.source_detail ? `${lead.source_label}: ${lead.source_detail}` : lead.source_label],
    ["Expected", lead.expected_amount != null ? inrShort(lead.expected_amount) : "–"],
    ["Next follow-up", lead.open ? <DueBadge key="d" on={lead.next_follow_up} today={lead.follow_up_due && !lead.follow_up_overdue} overdue={lead.follow_up_overdue} /> : "–"],
    ["Mobile", lead.mobile ? <a key="m" href={`tel:${lead.mobile}`} className="text-brand">{lead.mobile}</a> : "–"],
    ["Email", lead.email ? <a key="e" href={`mailto:${lead.email}`} className="break-all text-brand">{lead.email}</a> : "–"],
    ["City", lead.city ?? "–"],
    ["Looked after by", lead.owner_name ?? "Nobody yet"],
    ["Added", fmtDate(lead.created_at)],
  ];

  return (
    <div className="space-y-5">
      <ErrorNote error={change.error ?? remove.error ?? tick.error} />
      {lead.client_id && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-500/25 bg-emerald-500/10 px-3 py-2.5 text-sm text-emerald-800 dark:text-emerald-200">
          <span>Became a client on {fmtDate(lead.converted_at)}.</span>
          <Link href={`/clients/${lead.client_id}`} className="font-medium underline">Open {lead.client_name ?? "the client"}</Link>
        </div>
      )}
      <dl className="grid grid-cols-2 gap-x-4 gap-y-3 text-sm sm:grid-cols-3">
        {facts.map(([k, v]) => (
          <div key={k} className="min-w-0">
            <dt className="text-xs text-muted">{k}</dt>
            <dd className="mt-0.5">{v}</dd>
          </div>
        ))}
      </dl>
      {lead.stage === "lost" && lead.lost_reason && <p className="text-sm text-muted">Lost: {lead.lost_reason}</p>}
      {lead.notes && <p className="whitespace-pre-wrap rounded-xl bg-surface-2 px-3 py-2.5 text-sm">{lead.notes}</p>}

      <div className="flex flex-wrap gap-2">
        {lead.open && (
          <Button variant="primary" onClick={() => setConverting(true)}>
            <UserCheck size={16} /> Make a client
          </Button>
        )}
        {!lead.client_id && <Button onClick={() => setEditing(true)}>Change</Button>}
        {lead.open && (
          <Button
            onClick={async () =>
              (await confirm({ title: `Mark ${lead.name} as lost?`, message: "The lead leaves the open list and the daily digest. You can reopen it later.", confirmLabel: "Mark lost" })) &&
              change.mutate({ stage: "lost" })
            }
          >
            Mark lost
          </Button>
        )}
        {lead.stage === "lost" && <Button onClick={() => change.mutate({ stage: "contacted" })}>Reopen</Button>}
        {!lead.client_id && (
          <Button
            variant="danger"
            onClick={async () =>
              (await confirm({ title: `Delete ${lead.name}?`, message: "The lead, its notes and its tasks are removed for good.", confirmLabel: "Delete", danger: true })) &&
              remove.mutate()
            }
          >
            Delete
          </Button>
        )}
      </div>

      <section>
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">Activity</h3>
          <div className="flex flex-wrap gap-1.5">
            <Button small onClick={() => setNoteKind("note")}><NotebookPen size={14} /> Note</Button>
            <Button small onClick={() => setNoteKind("call")}><Phone size={14} /> Call</Button>
            <Button small onClick={() => setNoteKind("meeting")}><Users size={14} /> Meeting</Button>
          </div>
        </div>
        {lead.activity.length ? (
          <ul className="divide-y divide-line">
            {lead.activity.map((n) => (
              <li key={n.id}>
                <button type="button" className="block w-full py-2 text-left" onClick={() => setEditNote(n)}>
                  <div className="flex flex-wrap gap-x-2 text-xs text-muted">
                    <span className="font-medium text-ink">{n.kind_label}</span>
                    <span>{fmtWhen(n.happened_at)}</span>
                    {n.created_by_name && <span>by {n.created_by_name}</span>}
                  </div>
                  <p className="mt-0.5 whitespace-pre-wrap break-words text-sm">{n.body}</p>
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <Empty>No calls, meetings or notes yet.</Empty>
        )}
      </section>

      <section>
        <div className="mb-2 flex items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">Tasks</h3>
          <Button small onClick={() => setAddingTask(true)}><Plus size={14} /> Task</Button>
        </div>
        {lead.tasks.length ? (
          <ul className="divide-y divide-line text-sm">
            {lead.tasks.map((t) => (
              <li key={t.id} className="flex items-start gap-2.5 py-2">
                <button
                  type="button"
                  aria-label={t.status === "done" ? `Reopen ${t.title}` : `Mark ${t.title} done`}
                  className={clsx("mt-0.5 shrink-0", t.status === "done" ? "text-gain" : "text-muted hover:text-brand")}
                  disabled={tick.isPending || t.status === "cancelled"}
                  onClick={() => tick.mutate(t)}
                >
                  {t.status === "done" ? <CheckCircle2 size={18} /> : <Circle size={18} />}
                </button>
                <button type="button" className="min-w-0 flex-1 text-left" onClick={() => setEditTask(t)}>
                  <div className="flex flex-wrap items-center justify-between gap-x-3">
                    <span className={clsx(t.status !== "open" && "text-muted line-through")}>{t.title}</span>
                    {t.status === "open" && <DueBadge on={t.due_on} today={t.due_today} overdue={t.overdue} />}
                  </div>
                  <div className="text-xs text-muted">{t.assigned_to_name ?? "Not assigned"}</div>
                </button>
              </li>
            ))}
          </ul>
        ) : (
          <Empty>No tasks for this lead.</Empty>
        )}
      </section>

      {dialog}
      <LeadForm open={editing} lead={lead} onClose={() => setEditing(false)} />
      <ConvertForm open={converting} lead={lead} onClose={() => setConverting(false)} onDone={(clientId) => router.push(`/clients/${clientId}`)} />
      <NoteForm open={noteKind !== null} kind={noteKind ?? "note"} leadId={lead.id} clientId={lead.client_id} onClose={() => setNoteKind(null)} />
      <NoteForm open={!!editNote} note={editNote} onClose={() => setEditNote(null)} />
      <TaskForm open={addingTask} links={{ lead_id: lead.id }} about={lead.name} onClose={() => setAddingTask(false)} />
      <TaskForm open={!!editTask} task={editTask} onClose={() => setEditTask(null)} />
    </div>
  );
}

// ---------------------------------------------------------------- make a client

type Family = { id: number; name: string; members: number };

function ConvertForm({ open, lead, onClose, onDone }: { open: boolean; lead: Lead; onClose: () => void; onDone: (clientId: number) => void }) {
  const refresh = useCrmRefresh();
  const { data: families = [] } = useQuery({ queryKey: ["families"], queryFn: () => api.get<Family[]>("/families"), enabled: open });
  const { data: arns = [] } = useQuery({ queryKey: ["arns"], queryFn: () => api.get<Arn[]>("/arns"), enabled: open });
  const [form, setForm] = useState({ pan: "", family: "", arn_id: "" });
  const convert = useMutation({
    meta: { toast: `${lead.name} is now a client` },
    mutationFn: () =>
      api.post<{ client_id: number }>(`/crm/leads/${lead.id}/convert`, {
        pan: form.pan.trim().toUpperCase() || null,
        family_id: form.family && form.family !== "new" ? Number(form.family) : null,
        new_family: form.family === "new",
        arn_id: form.arn_id ? Number(form.arn_id) : null,
      }),
    onSuccess: (out) => {
      refresh();
      onClose();
      onDone(out.client_id);
    },
  });
  return (
    <Modal title={`Make ${lead.name} a client`} open={open} onClose={onClose}>
      <form
        className="grid gap-3 sm:grid-cols-2"
        onSubmit={(e) => {
          e.preventDefault();
          convert.mutate();
        }}
      >
        <div className="sm:col-span-2">
          <ErrorNote error={convert.error} />
          <p className="text-sm text-muted">
            A client is added with this lead&apos;s name, mobile, email and city. The lead&apos;s notes, calls and tasks move to the client&apos;s timeline.
          </p>
        </div>
        <Field label="PAN" hint="Optional now; registrar files fill it in later">
          <Input value={form.pan} onChange={(e) => setForm((f) => ({ ...f, pan: e.target.value }))} maxLength={10} pattern="[A-Za-z]{5}[0-9]{4}[A-Za-z]" />
        </Field>
        <Field label="ARN">
          <Select value={form.arn_id} onChange={(e) => setForm((f) => ({ ...f, arn_id: e.target.value }))}
            options={[{ value: "", label: "Primary ARN" }, ...arns.map((a) => ({ value: a.id, label: a.code }))]} />
        </Field>
        <Field label="Family" className="sm:col-span-2">
          <Select value={form.family} onChange={(e) => setForm((f) => ({ ...f, family: e.target.value }))}
            options={[{ value: "", label: "No family" }, { value: "new", label: "Start a new family, with them as head" }, ...families.map((f) => ({ value: f.id, label: f.name }))]} />
        </Field>
        <div className="flex justify-end gap-2 sm:col-span-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={convert.isPending}>{convert.isPending ? "Adding…" : "Make a client"}</Button>
        </div>
      </form>
    </Modal>
  );
}
