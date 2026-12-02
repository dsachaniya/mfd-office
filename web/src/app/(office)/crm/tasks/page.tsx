"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { CheckCircle2, Circle, Plus } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { DueBadge, type Task, TaskForm, fmtWhen, teamOptions, useCrmRefresh, useTeam } from "@/components/crm-kit";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Loading, PageHeader, Select, Tabs } from "@/components/ui";
import { api } from "@/lib/api";

type Status = "open" | "done" | "all";
type Due = "any" | "today" | "overdue" | "week";

export default function TasksPage() {
  const [status, setStatus] = useState<Status>("open");
  const [who, setWho] = useState("mine");
  const [due, setDue] = useState<Due>("any");
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<Task | null>(null);
  const refresh = useCrmRefresh();
  const { confirm, dialog } = useConfirm();
  const { data: team = [] } = useTeam();
  const params = {
    status, due: status === "open" ? due : "any",
    mine: who === "mine" || null, assigned_to: who !== "mine" && who !== "" ? Number(who) : null,
  };
  const { data, error, isLoading } = useQuery({ queryKey: ["crm", "tasks", params], queryFn: () => api.get<Task[]>("/crm/tasks", params) });
  const tick = useMutation({
    mutationFn: (t: Task) => api.patch<Task>(`/crm/tasks/${t.id}`, { status: t.status === "open" ? "done" : "open" }),
    onSuccess: refresh,
  });
  const remove = useMutation({
    meta: { toast: "Task deleted" },
    mutationFn: (t: Task) => api.del(`/crm/tasks/${t.id}`),
    onSuccess: refresh,
  });

  const columns: Column<Task>[] = [
    {
      key: "done", label: "", value: (t) => t.status, mobile: "hide",
      render: (t) => (
        <button
          type="button"
          aria-label={t.status === "done" ? `Reopen ${t.title}` : `Mark ${t.title} done`}
          className={clsx("align-middle", t.status === "done" ? "text-gain" : "text-muted hover:text-brand")}
          disabled={tick.isPending || t.status === "cancelled"}
          onClick={(e) => {
            e.stopPropagation();
            tick.mutate(t);
          }}
        >
          {t.status === "done" ? <CheckCircle2 size={18} /> : <Circle size={18} />}
        </button>
      ),
    },
    {
      key: "title", label: "Task", mobile: "title",
      render: (t) => (
        <span>
          <span className={clsx("font-medium", t.status !== "open" && "text-muted line-through")}>{t.title}</span>
          {t.priority === "high" && t.status === "open" && <span className="ml-1.5"><Badge tone="red">High</Badge></span>}
          {t.details && <span className="block max-w-md truncate text-xs text-muted">{t.details}</span>}
        </span>
      ),
    },
    {
      key: "due_on", label: "Due",
      render: (t) => (t.status === "open" ? <DueBadge on={t.due_on} today={t.due_today} overdue={t.overdue} /> : `${t.status_label} ${fmtWhen(t.completed_at)}`),
    },
    {
      key: "about", label: "About", value: (t) => t.client_name ?? t.lead_name ?? "",
      render: (t) =>
        t.client_id ? (
          <Link href={`/clients/${t.client_id}`} className="hover:text-brand" onClick={(e) => e.stopPropagation()}>{t.client_name}</Link>
        ) : t.lead_id ? (
          <Link href={`/crm/leads?open=${t.lead_id}`} className="hover:text-brand" onClick={(e) => e.stopPropagation()}>{t.lead_name} (lead)</Link>
        ) : (
          "–"
        ),
    },
    { key: "assigned_to_name", label: "Who", render: (t) => t.assigned_to_name ?? <span className="text-muted">Not assigned</span> },
    {
      key: "actions", label: "", value: () => "", mobile: "hide",
      render: (t) => (
        <span className="flex justify-end">
          <Button
            small
            variant="ghost"
            onClick={async (e) => {
              e.stopPropagation();
              if (await confirm({ title: `Delete "${t.title}"?`, message: "The task is removed for good.", confirmLabel: "Delete", danger: true })) remove.mutate(t);
            }}
          >
            Delete
          </Button>
        </span>
      ),
    },
  ];

  return (
    <>
      <PageHeader title="Tasks" hint="To-dos for the team, each with a due day and, if it is about someone, the client or lead. Each morning everyone gets an email of what is due.">
        <Button variant="primary" onClick={() => setAdding(true)}>
          <Plus size={16} /> Add task
        </Button>
      </PageHeader>
      <Tabs value={status} onChange={setStatus} tabs={[{ value: "open", label: "Open" }, { value: "done", label: "Done" }, { value: "all", label: "All" }]} />
      <ErrorNote error={tick.error ?? remove.error} />
      {isLoading ? (
        <Loading />
      ) : error || !data ? (
        <ErrorNote error={error ?? "No data"} />
      ) : (
        <DataTable
          rows={data}
          columns={columns}
          rowKey={(t) => t.id}
          searchable
          exportName="tasks"
          onRowClick={(t) => setEditing(t)}
          empty={status === "open" ? "Nothing to do here." : "No tasks here."}
          toolbar={
            <div className="flex flex-wrap gap-2">
              <Select aria-label="Whose tasks" className="w-48" value={who} onChange={(e) => setWho(e.target.value)}
                options={[{ value: "mine", label: "My tasks" }, { value: "", label: "Everyone's tasks" }, ...teamOptions(team).filter((o) => !team.find((m) => m.id === o.value)?.me)]} />
              {status === "open" && (
                <Select aria-label="Due" className="w-40" value={due} onChange={(e) => setDue(e.target.value as Due)}
                  options={[{ value: "any", label: "Any day" }, { value: "today", label: "Due today" }, { value: "overdue", label: "Overdue" }, { value: "week", label: "Due within a week" }]} />
              )}
            </div>
          }
        />
      )}
      {dialog}
      <TaskForm open={adding} onClose={() => setAdding(false)} />
      <TaskForm open={!!editing} task={editing} onClose={() => setEditing(null)} />
    </>
  );
}
