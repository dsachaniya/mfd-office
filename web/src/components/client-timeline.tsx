"use client";

/**
 * A client's relationship history for the office: notes, calls, meetings, tasks and service
 * requests, newest first, with buttons to add to it. Internal: investors never see any of it.
 *
 *   <ClientTimeline clientId={client.id} />
 *
 * Meant for the client page (a "Timeline" tab or a card); it brings its own Card.
 */

import { useMutation, useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { CheckCircle2, Circle, ClipboardList, MessageSquare, NotebookPen, Phone, Plus, Users } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import {
  type Lead, type Note, NoteForm, RequestBadge, type ServiceRequest, type Task, TaskForm, fmtWhen, useCrmRefresh,
} from "./crm-kit";
import { Badge, Button, Card, Empty, ErrorNote, Skeleton } from "./ui";
import { api } from "@/lib/api";
import { fmtDate, inrShort } from "@/lib/format";

type Event =
  | { type: "note" | "call" | "meeting"; id: string; at: string; note: Note }
  | { type: "task"; id: string; at: string; task: Task }
  | { type: "request"; id: string; at: string; request: ServiceRequest };

type Timeline = { client: { id: number; name: string }; from_lead: Lead | null; open_tasks: number; events: Event[] };

const ICON = { note: NotebookPen, call: Phone, meeting: Users, task: ClipboardList, request: MessageSquare } as const;

export function ClientTimeline({ clientId, className }: { clientId: number; className?: string }) {
  const [adding, setAdding] = useState<null | Note["kind"] | "task">(null);
  const [editing, setEditing] = useState<Note | null>(null);
  const [editTask, setEditTask] = useState<Task | null>(null);
  const refresh = useCrmRefresh();
  const { data, error, isLoading } = useQuery({
    queryKey: ["crm", "timeline", clientId],
    queryFn: () => api.get<Timeline>(`/crm/clients/${clientId}/timeline`),
  });
  const tick = useMutation({
    mutationFn: (t: Task) => api.patch<Task>(`/crm/tasks/${t.id}`, { status: t.status === "open" ? "done" : "open" }),
    onSuccess: refresh,
  });

  return (
    <Card
      title="Timeline"
      className={className}
      action={
        <span className="text-xs text-muted">Only your office sees this</span>
      }
    >
      <div className="mb-4 flex flex-wrap gap-2">
        <Button small onClick={() => setAdding("note")}><NotebookPen size={14} /> Note</Button>
        <Button small onClick={() => setAdding("call")}><Phone size={14} /> Call</Button>
        <Button small onClick={() => setAdding("meeting")}><Users size={14} /> Meeting</Button>
        <Button small onClick={() => setAdding("task")}><Plus size={14} /> Task</Button>
      </div>
      <ErrorNote error={error ?? tick.error} />
      {isLoading ? (
        <div className="space-y-2">
          {[0, 1, 2].map((i) => <Skeleton key={i} className="h-14 rounded-xl" />)}
        </div>
      ) : data && data.events.length === 0 ? (
        <Empty>Nothing yet. Notes, calls, meetings, tasks and requests from this client show here.</Empty>
      ) : data ? (
        <>
          {data.from_lead && (
            <p className="mb-3 text-xs text-muted">
              Came in as a lead from {data.from_lead.source_label.toLowerCase()}
              {data.from_lead.source_detail ? ` (${data.from_lead.source_detail})` : ""}
              {data.from_lead.expected_amount ? `, expected ${inrShort(data.from_lead.expected_amount)}` : ""}
              {data.from_lead.converted_at ? `; became a client on ${fmtDate(data.from_lead.converted_at)}` : ""}.
            </p>
          )}
          <ol className="relative space-y-1 before:absolute before:bottom-3 before:left-[15px] before:top-3 before:w-px before:bg-line">
            {data.events.map((e) => {
              const Icon = ICON[e.type];
              return (
                <li key={e.id} className="relative flex gap-3 py-2">
                  <span className="relative z-[1] mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-full border border-line bg-surface text-muted">
                    <Icon size={15} />
                  </span>
                  <div className="min-w-0 flex-1">
                    {e.type === "task" ? (
                      <TaskLine t={e.task} onTick={() => tick.mutate(e.task)} onOpen={() => setEditTask(e.task)} busy={tick.isPending} />
                    ) : e.type === "request" ? (
                      <RequestLine r={e.request} />
                    ) : (
                      <button type="button" className="block w-full text-left" onClick={() => setEditing(e.note)}>
                        <div className="flex flex-wrap items-baseline gap-x-2 text-xs text-muted">
                          <span className="font-medium text-ink">{e.note.kind_label}</span>
                          <span>{fmtWhen(e.note.happened_at)}</span>
                          {e.note.created_by_name && <span>by {e.note.created_by_name}</span>}
                        </div>
                        <p className="mt-0.5 whitespace-pre-wrap break-words text-sm">{e.note.body}</p>
                      </button>
                    )}
                  </div>
                </li>
              );
            })}
          </ol>
        </>
      ) : null}

      <NoteForm open={adding !== null && adding !== "task"} kind={adding && adding !== "task" ? adding : "note"} clientId={clientId} onClose={() => setAdding(null)} />
      <NoteForm open={!!editing} note={editing} onClose={() => setEditing(null)} />
      <TaskForm open={adding === "task"} links={{ client_id: clientId }} about={data?.client.name} onClose={() => setAdding(null)} />
      <TaskForm open={!!editTask} task={editTask} onClose={() => setEditTask(null)} />
    </Card>
  );
}

function TaskLine({ t, onTick, onOpen, busy }: { t: Task; onTick: () => void; onOpen: () => void; busy: boolean }) {
  const done = t.status === "done";
  return (
    <div className="flex items-start gap-2">
      <button
        type="button"
        aria-label={done ? `Reopen ${t.title}` : `Mark ${t.title} done`}
        disabled={busy || t.status === "cancelled"}
        onClick={onTick}
        className={clsx("mt-0.5 shrink-0", done ? "text-gain" : "text-muted hover:text-brand")}
      >
        {done ? <CheckCircle2 size={18} /> : <Circle size={18} />}
      </button>
      <button type="button" className="min-w-0 flex-1 text-left" onClick={onOpen}>
        <div className="flex flex-wrap items-baseline gap-x-2 text-xs text-muted">
          <span className="font-medium text-ink">Task</span>
          {t.status === "open" ? (
            t.due_on ? <span className={clsx(t.overdue && "text-loss")}>due {fmtDate(t.due_on)}</span> : <span>no due date</span>
          ) : (
            <span>{t.status_label.toLowerCase()} {fmtWhen(t.completed_at)}</span>
          )}
          {t.assigned_to_name && <span>· {t.assigned_to_name}</span>}
          {t.priority === "high" && t.status === "open" && <Badge tone="red">High</Badge>}
        </div>
        <p className={clsx("mt-0.5 text-sm", done && "text-muted line-through")}>{t.title}</p>
        {t.details && <p className="mt-0.5 whitespace-pre-wrap text-xs text-muted">{t.details}</p>}
      </button>
    </div>
  );
}

function RequestLine({ r }: { r: ServiceRequest }) {
  return (
    <Link href="/crm/requests" className="block hover:opacity-80">
      <div className="flex flex-wrap items-baseline gap-x-2 text-xs text-muted">
        <span className="font-medium text-ink">Request</span>
        <span>{fmtWhen(r.created_at)}</span>
        <span>{r.channel === "office" ? "logged by the office" : "from the investor"}</span>
        <RequestBadge r={r} />
      </div>
      <p className="mt-0.5 text-sm">
        {r.kind_label}
        {r.topic ? `: ${r.topic}` : ""}
      </p>
      {r.details && <p className="mt-0.5 whitespace-pre-wrap text-xs text-muted">{r.details}</p>}
      {r.response && <p className="mt-0.5 whitespace-pre-wrap text-xs">Answer: {r.response}</p>}
    </Link>
  );
}
