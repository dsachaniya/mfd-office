"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { Circle, ClipboardList, UserPlus } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import {
  DueBadge, type Lead, RequestBadge, type ServiceRequest, StageBadge, type Task, TaskForm, fmtWhen, useCrmRefresh,
} from "@/components/crm-kit";
import { Button, Card, ErrorNote, Loading, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inrShort } from "@/lib/format";

type Overview = {
  counts: {
    open_leads: number; pipeline_amount: number; follow_ups_due: number; open_tasks: number;
    my_due_today: number; my_overdue: number; open_requests: number;
  };
  pipeline: { stage: Lead["stage"]; label: string; count: number; expected_amount: number | null }[];
  my_tasks: Task[];
  follow_ups: Lead[];
  requests: ServiceRequest[];
  today: string;
};

export default function CrmTodayPage() {
  const router = useRouter();
  const [adding, setAdding] = useState(false);
  const refresh = useCrmRefresh();
  const { data, error, isLoading } = useQuery({ queryKey: ["crm", "overview"], queryFn: () => api.get<Overview>("/crm/overview") });
  const done = useMutation({
    meta: { toast: "Marked done" },
    mutationFn: (t: Task) => api.patch<Task>(`/crm/tasks/${t.id}`, { status: "done" }),
    onSuccess: refresh,
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const c = data.counts;
  const open = data.pipeline.filter((p) => p.stage !== "won" && p.stage !== "lost");
  const widest = Math.max(1, ...open.map((p) => p.count));

  return (
    <>
      <PageHeader title="CRM" hint={`What needs doing on ${fmtDate(data.today)}: your tasks, leads to call and what investors have asked for.`}>
        <Button onClick={() => router.push("/crm/leads?new=1")}>
          <UserPlus size={16} /> Add lead
        </Button>
        <Button variant="primary" onClick={() => setAdding(true)}>
          <ClipboardList size={16} /> Add task
        </Button>
      </PageHeader>
      <ErrorNote error={done.error} />
      <StatGrid>
        <Stat label="Your tasks due today" value={c.my_due_today} sub={c.my_overdue ? `${c.my_overdue} overdue` : "None overdue"} tone={c.my_overdue ? "text-loss" : undefined} />
        <Stat label="Lead follow-ups due" value={c.follow_ups_due} sub={`${c.open_leads} open leads`} />
        <Stat label="Open pipeline" value={inrShort(c.pipeline_amount)} sub="Expected from open leads" />
        <Stat label="Requests waiting" value={c.open_requests} sub="From investors and the office" />
      </StatGrid>

      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="Your tasks, today and overdue" action={<Link href="/crm/tasks" className="text-xs text-brand">All tasks</Link>}>
          {data.my_tasks.length ? (
            <ul className="divide-y divide-line text-sm">
              {data.my_tasks.map((t) => (
                <li key={t.id} className="flex items-start gap-2.5 py-2">
                  <button
                    type="button"
                    aria-label={`Mark ${t.title} done`}
                    className="mt-0.5 shrink-0 text-muted hover:text-brand"
                    disabled={done.isPending}
                    onClick={() => done.mutate(t)}
                  >
                    <Circle size={18} />
                  </button>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center justify-between gap-x-3">
                      <span className={clsx("font-medium", t.priority === "high" && "text-loss")}>{t.title}</span>
                      <DueBadge on={t.due_on} today={t.due_today} overdue={t.overdue} />
                    </div>
                    <div className="truncate text-xs text-muted">
                      {[t.client_name ?? t.lead_name, t.assigned_to_name ?? "Not assigned"].filter(Boolean).join(" · ")}
                    </div>
                  </div>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted">Nothing due. {c.open_tasks ? `${c.open_tasks} open tasks in the office.` : ""}</p>
          )}
        </Card>
        <Card title="Leads to follow up" action={<Link href="/crm/leads" className="text-xs text-brand">All leads</Link>}>
          {data.follow_ups.length ? (
            <ul className="divide-y divide-line text-sm">
              {data.follow_ups.map((l) => (
                <li key={l.id} className="py-2">
                  <div className="flex flex-wrap items-center justify-between gap-x-3">
                    <Link href={`/crm/leads?open=${l.id}`} className="font-medium hover:text-brand">{l.name}</Link>
                    <StageBadge lead={l} />
                  </div>
                  <div className="truncate text-xs text-muted">
                    {[l.mobile, l.expected_amount ? inrShort(l.expected_amount) : null, l.owner_name,
                      l.follow_up_overdue ? `was due ${fmtDate(l.next_follow_up)}` : "due today"].filter(Boolean).join(" · ")}
                  </div>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted">No follow-ups due.</p>
          )}
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Requests waiting" action={<Link href="/crm/requests" className="text-xs text-brand">Request queue</Link>}>
          {data.requests.length ? (
            <ul className="divide-y divide-line text-sm">
              {data.requests.map((r) => (
                <li key={r.id} className="py-2">
                  <div className="flex flex-wrap items-center justify-between gap-x-3">
                    <Link href={`/crm/requests?open=${r.id}`} className="font-medium hover:text-brand">
                      {r.client_name}: {r.kind_label.toLowerCase()}
                      {r.topic ? ` (${r.topic})` : ""}
                    </Link>
                    <RequestBadge r={r} />
                  </div>
                  <div className="truncate text-xs text-muted">
                    {[fmtWhen(r.created_at), r.assigned_to_name ?? "Not assigned"].join(" · ")}
                  </div>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted">No requests waiting.</p>
          )}
        </Card>
        <Card title="Pipeline" action={<Link href="/crm/leads" className="text-xs text-brand">Leads</Link>}>
          <ul className="space-y-2.5 text-sm">
            {open.map((p) => (
              <li key={p.stage}>
                <div className="flex justify-between gap-3">
                  <span>{p.label}</span>
                  <span className="num text-muted">
                    {p.count} · {inrShort(p.expected_amount ?? 0)}
                  </span>
                </div>
                <div className="mt-1 h-1.5 rounded-full bg-surface-2">
                  <div className="h-1.5 rounded-full bg-brand transition-[width]" style={{ width: `${(p.count / widest) * 100}%` }} />
                </div>
              </li>
            ))}
          </ul>
          <p className="mt-3 text-xs text-muted">
            {data.pipeline.find((p) => p.stage === "won")?.count ?? 0} leads became clients · {data.pipeline.find((p) => p.stage === "lost")?.count ?? 0} lost
          </p>
        </Card>
      </div>

      <TaskForm open={adding} onClose={() => setAdding(false)} />
    </>
  );
}
