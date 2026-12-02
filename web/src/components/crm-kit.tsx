"use client";

/**
 * Shared pieces of the CRM (package P29): the API's row shapes, labels, the team list and the
 * task and note forms used by the CRM pages and the client timeline. Office only.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ClientPicker } from "./pickers";
import { Badge, Button, ErrorNote, Field, Input, Modal, Select, Textarea } from "./ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

// ---------------------------------------------------------------- shapes

export type TeamMember = { id: number; name: string; role: "partner" | "staff" | "rm" | "subbroker"; me: boolean };

export type Note = {
  id: number; kind: "note" | "call" | "meeting"; kind_label: string; body: string; client_id: number | null; lead_id: number | null;
  happened_at: string; created_by: number | null; created_by_name: string | null; created_at: string; updated_at: string;
};

export type Task = {
  id: number; title: string; details: string | null; status: "open" | "done" | "cancelled"; status_label: string;
  priority: "normal" | "high"; due_on: string | null; due_today: boolean; overdue: boolean;
  assigned_to: number | null; assigned_to_name: string | null; client_id: number | null; client_name: string | null;
  lead_id: number | null; lead_name: string | null; service_request_id: number | null;
  created_by: number | null; created_by_name: string | null; created_at: string; completed_at: string | null;
};

export type LeadStage = "new" | "contacted" | "meeting" | "proposal" | "won" | "lost";
export type Lead = {
  id: number; name: string; email: string | null; mobile: string | null; city: string | null;
  source: string; source_label: string; source_detail: string | null; stage: LeadStage; stage_label: string; open: boolean;
  expected_amount: number | null; next_follow_up: string | null; follow_up_due: boolean; follow_up_overdue: boolean;
  owner_id: number | null; owner_name: string | null; notes: string | null; lost_reason: string | null;
  client_id: number | null; client_name: string | null; converted_at: string | null; created_at: string; updated_at: string;
};
export type LeadDetail = Lead & { activity: Note[]; tasks: Task[] };

export type RequestStatus = "open" | "in_progress" | "done" | "cancelled";
export type RequestKind = "call_back" | "update_details" | "statement";
export type ServiceRequest = {
  id: number; kind: RequestKind; kind_label: string; topic: string | null; details: string | null; preferred_time: string | null;
  status: RequestStatus; status_label: string; open: boolean; response: string | null; client_id: number; client_name: string | null;
  created_at: string; updated_at: string; closed_at: string | null;
  // office only
  channel?: "investor" | "office"; raised_by?: number | null; raised_by_name?: string | null;
  assigned_to?: number | null; assigned_to_name?: string | null;
};

// ---------------------------------------------------------------- labels

export const LEAD_SOURCES = [
  { value: "referral", label: "Referral" }, { value: "walk_in", label: "Walk-in" }, { value: "website", label: "Website" },
  { value: "event", label: "Event or seminar" }, { value: "social", label: "Social media" },
  { value: "existing_client", label: "Existing client" }, { value: "other", label: "Other" },
];
export const LEAD_STAGES: { value: LeadStage; label: string }[] = [
  { value: "new", label: "New" }, { value: "contacted", label: "Contacted" }, { value: "meeting", label: "Meeting set" },
  { value: "proposal", label: "Proposal sent" }, { value: "won", label: "Became a client" }, { value: "lost", label: "Lost" },
];
const STAGE_TONE: Record<LeadStage, "green" | "amber" | "red" | "grey" | "blue"> = {
  new: "grey", contacted: "blue", meeting: "blue", proposal: "amber", won: "green", lost: "red",
};
export function StageBadge({ lead }: { lead: Pick<Lead, "stage" | "stage_label"> }) {
  return <Badge tone={STAGE_TONE[lead.stage]}>{lead.stage_label}</Badge>;
}

export const REQUEST_KINDS: { value: RequestKind; label: string; hint: string }[] = [
  { value: "call_back", label: "Call me back", hint: "Someone from the office rings you." },
  { value: "update_details", label: "Update my details", hint: "Address, mobile, email, bank account or nominee." },
  { value: "statement", label: "Send me a statement", hint: "Valuation, capital gains or transactions, by email." },
];
export const REQUEST_TOPICS: Record<RequestKind, string[]> = {
  call_back: [],
  update_details: ["Address", "Mobile number", "Email", "Bank account", "Nominee", "Something else"],
  statement: ["Valuation", "Capital gains", "Transactions", "Account statement", "Something else"],
};
export const REQUEST_STATUSES: { value: RequestStatus; label: string }[] = [
  { value: "open", label: "Received" }, { value: "in_progress", label: "In progress" }, { value: "done", label: "Done" },
  { value: "cancelled", label: "Cancelled" },
];
const REQUEST_TONE: Record<RequestStatus, "green" | "amber" | "red" | "grey" | "blue"> = {
  open: "amber", in_progress: "blue", done: "green", cancelled: "grey",
};
export function RequestBadge({ r }: { r: Pick<ServiceRequest, "status" | "status_label"> }) {
  return <Badge tone={REQUEST_TONE[r.status]}>{r.status_label}</Badge>;
}

/** "Today", "Overdue · 28 Nov 2026" or the date, for a task's or follow-up's due day. */
export function DueBadge({ on, today, overdue }: { on: string | null; today: boolean; overdue: boolean }) {
  if (!on) return <span className="text-muted">No date</span>;
  if (overdue) return <span className="text-loss">{fmtDate(on)}</span>;
  if (today) return <Badge tone="amber">Today</Badge>;
  return <span>{fmtDate(on)}</span>;
}

/** 01 Dec 2026, 10:30 am */
export function fmtWhen(d: string | null | undefined): string {
  if (!d) return "–";
  return new Date(d).toLocaleString("en-IN", { day: "2-digit", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" });
}

// ---------------------------------------------------------------- data

export function useTeam() {
  return useQuery({ queryKey: ["crm", "team"], queryFn: () => api.get<TeamMember[]>("/crm/team"), staleTime: 5 * 60_000 });
}

/** Every CRM read starts with "crm"; refresh them all after a change. */
export function useCrmRefresh() {
  const client = useQueryClient();
  return () => client.invalidateQueries({ queryKey: ["crm"] });
}

export function teamOptions(team: TeamMember[], none?: string) {
  return [
    ...(none ? [{ value: "", label: none }] : []),
    ...team.map((m) => ({ value: m.id, label: m.me ? `${m.name} (you)` : m.name })),
  ];
}

// ---------------------------------------------------------------- task form

type TaskLinks = { client_id?: number | null; lead_id?: number | null; service_request_id?: number | null };

/**
 * Add a task (pass `links` to tie it to a client, lead or service request) or change one (`task`).
 * The client is picked here only when nothing else fixes it.
 */
export function TaskForm({ open, onClose, task, links, about }: {
  open: boolean; onClose: () => void; task?: Task | null; links?: TaskLinks; about?: string;
}) {
  return (
    <Modal title={task ? "Change task" : "Add a task"} open={open} onClose={onClose}>
      {open && <TaskFormBody key={task?.id ?? "new"} task={task ?? null} links={links} about={about} onDone={onClose} />}
    </Modal>
  );
}

function TaskFormBody({ task, links, about, onDone }: { task: Task | null; links?: TaskLinks; about?: string; onDone: () => void }) {
  const { data: team = [] } = useTeam();
  const refresh = useCrmRefresh();
  const fixed = !!(links?.client_id || links?.lead_id || links?.service_request_id);
  const [form, setForm] = useState({
    title: task?.title ?? "",
    details: task?.details ?? "",
    due_on: task?.due_on ?? "",
    priority: task?.priority ?? "normal",
    assigned_to: task ? (task.assigned_to ? String(task.assigned_to) : "") : "me",
    client_id: task?.client_id ?? null as number | null,
  });
  const set = (key: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) =>
    setForm((f) => ({ ...f, [key]: e.target.value }));
  const save = useMutation({
    meta: { toast: task ? "Task saved" : "Task added" },
    mutationFn: () => {
      // "Me" leaves the field out (the server gives the task to whoever adds it); "Nobody yet" sends null
      const body = {
        title: form.title.trim(), details: form.details.trim() || null, due_on: form.due_on || null, priority: form.priority,
        ...(form.assigned_to === "me" ? {} : { assigned_to: form.assigned_to ? Number(form.assigned_to) : null }),
      };
      if (task) return api.patch<Task>(`/crm/tasks/${task.id}`, { ...body, ...(task.lead_id ? {} : { client_id: form.client_id }) });
      return api.post<Task>("/crm/tasks", { ...body, ...(fixed ? links : { client_id: form.client_id }) });
    },
    onSuccess: () => {
      refresh();
      onDone();
    },
  });
  const showClient = !fixed && !task?.lead_id && !task?.service_request_id;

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
        {about && <p className="mb-1 text-sm text-muted">About {about}</p>}
      </div>
      <Field label="What needs doing" className="sm:col-span-2">
        <Input required minLength={2} maxLength={200} value={form.title} onChange={set("title")} placeholder="Send the rebalancing plan" />
      </Field>
      <Field label="Due">
        <Input type="date" value={form.due_on} onChange={set("due_on")} />
      </Field>
      <Field label="Who does it">
        <Select
          value={form.assigned_to}
          onChange={set("assigned_to")}
          options={[...(task ? [] : [{ value: "me", label: "Me" }]), { value: "", label: "Nobody yet (partners see it)" }, ...teamOptions(team)]}
        />
      </Field>
      <Field label="Priority">
        <Select value={form.priority} onChange={set("priority")} options={[{ value: "normal", label: "Normal" }, { value: "high", label: "High" }]} />
      </Field>
      {showClient && (
        <Field label="Client">
          <ClientPicker value={form.client_id} onChange={(id) => setForm((f) => ({ ...f, client_id: id }))} allLabel="No client" className="w-full" />
        </Field>
      )}
      <Field label="Details" className="sm:col-span-2">
        <Textarea maxLength={4000} value={form.details} onChange={set("details")} />
      </Field>
      <div className="flex justify-end gap-2 sm:col-span-2">
        <Button type="button" onClick={onDone}>Cancel</Button>
        <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Saving…" : task ? "Save" : "Add task"}</Button>
      </div>
    </form>
  );
}

// ---------------------------------------------------------------- note form

const KIND_WORD = { note: "note", call: "call", meeting: "meeting" } as const;

/** Write a note, or log a call or meeting, on a client's or a lead's timeline. Internal to the office. */
export function NoteForm({ open, onClose, kind = "note", clientId, leadId, note }: {
  open: boolean; onClose: () => void; kind?: Note["kind"]; clientId?: number | null; leadId?: number | null; note?: Note | null;
}) {
  const word = KIND_WORD[note?.kind ?? kind];
  return (
    <Modal title={note ? `Change ${word}` : kind === "note" ? "Add a note" : `Log a ${word}`} open={open} onClose={onClose}>
      {open && <NoteFormBody key={note?.id ?? kind} kind={note?.kind ?? kind} clientId={clientId} leadId={leadId} note={note ?? null} onDone={onClose} />}
    </Modal>
  );
}

function localNow() {
  const d = new Date();
  d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
  return d.toISOString().slice(0, 16);
}

function toLocalInput(iso: string) {
  const d = new Date(iso);
  d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
  return d.toISOString().slice(0, 16);
}

function NoteFormBody({ kind, clientId, leadId, note, onDone }: {
  kind: Note["kind"]; clientId?: number | null; leadId?: number | null; note: Note | null; onDone: () => void;
}) {
  const refresh = useCrmRefresh();
  const [form, setForm] = useState({ kind: kind as string, body: note?.body ?? "", at: note ? toLocalInput(note.happened_at) : localNow() });
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => {
      const body = { kind: form.kind, body: form.body.trim(), happened_at: form.at ? new Date(form.at).toISOString() : null };
      return note ? api.patch<Note>(`/crm/notes/${note.id}`, body) : api.post<Note>("/crm/notes", { ...body, client_id: clientId ?? null, lead_id: leadId ?? null });
    },
    onSuccess: () => {
      refresh();
      onDone();
    },
  });
  return (
    <form
      className="space-y-3"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate();
      }}
    >
      <ErrorNote error={save.error} />
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Kind">
          <Select value={form.kind} onChange={(e) => setForm((f) => ({ ...f, kind: e.target.value }))}
            options={[{ value: "note", label: "Note" }, { value: "call", label: "Call" }, { value: "meeting", label: "Meeting" }]} />
        </Field>
        <Field label={form.kind === "note" ? "When" : "When it happened"}>
          <Input type="datetime-local" value={form.at} onChange={(e) => setForm((f) => ({ ...f, at: e.target.value }))} />
        </Field>
      </div>
      <Field label={form.kind === "note" ? "Note" : "What was discussed"} hint="Only your office sees this. Investors never do.">
        <Textarea required maxLength={8000} rows={5} value={form.body} onChange={(e) => setForm((f) => ({ ...f, body: e.target.value }))} />
      </Field>
      <div className="flex justify-end gap-2">
        <Button type="button" onClick={onDone}>Cancel</Button>
        <Button variant="primary" disabled={save.isPending || !form.body.trim()}>{save.isPending ? "Saving…" : "Save"}</Button>
      </div>
    </form>
  );
}
