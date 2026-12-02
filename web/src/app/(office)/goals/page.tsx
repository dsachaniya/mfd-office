"use client";

import { useQuery } from "@tanstack/react-query";
import { Plus, Printer } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useMemo, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { FundedBar, type Goal, type GoalBrief, type GoalDashboard, GoalForm, KINDS, kindLabel, ProgressBadge } from "@/components/goal-views";
import { ClientPicker } from "@/components/pickers";
import { Button, Card, Empty, ErrorNote, Loading, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, pct } from "@/lib/format";
import { useArn } from "@/lib/session";

const columns: Column<Goal>[] = [
  { key: "client", label: "Client", render: (g) => <span className="font-medium">{g.client}</span> },
  { key: "name", label: "Goal" },
  { key: "kind", label: "Kind", value: (g) => kindLabel(g.kind) },
  { key: "priority", label: "Priority" },
  { key: "target_year", label: "Target year", align: "right", render: (g) => g.target_year },
  { key: "future_cost", label: "Future cost", align: "right", value: (g) => g.analysis.future_cost, render: (g) => inr(g.analysis.future_cost), total: true, format: inr },
  { key: "current_value", label: "Set aside today", align: "right", value: (g) => g.analysis.current_value, render: (g) => inr(g.analysis.current_value), total: true, format: inr },
  { key: "projected", label: "Projected", align: "right", value: (g) => g.analysis.projected, render: (g) => inr(g.analysis.projected), total: true, format: inr },
  {
    key: "funded_pct", label: "Funded %", align: "right", value: (g) => g.analysis.funded_pct,
    render: (g) => (
      <span className="inline-block w-20">
        {pct(g.analysis.funded_pct, 0)}
        <FundedBar pct={g.analysis.funded_pct} className="mt-1" />
      </span>
    ),
  },
  { key: "progress", label: "Status", render: (g) => <ProgressBadge progress={g.progress} /> },
  {
    key: "shortfall", label: "Shortfall", align: "right", value: (g) => g.analysis.shortfall,
    render: (g) => (g.analysis.shortfall ? <span className="text-loss">{inr(g.analysis.shortfall)}</span> : "–"), total: true, format: inr,
  },
  {
    key: "additional_sip", label: "Further SIP / mo", align: "right", value: (g) => g.analysis.additional_sip,
    render: (g) => (g.analysis.additional_sip ? inr(g.analysis.additional_sip) : "–"),
  },
  {
    key: "lumpsum_needed", label: "Or lump sum", align: "right", value: (g) => g.analysis.lumpsum_needed,
    render: (g) => (g.analysis.lumpsum_needed ? inr(g.analysis.lumpsum_needed) : "–"), total: true, format: inr,
  },
];

const STATUSES = [
  { value: "", label: "Every status" },
  { value: "behind", label: "Behind" },
  { value: "on_track", label: "On track" },
  { value: "achieved", label: "Achieved" },
  { value: "dropped", label: "Dropped" },
];

export default function GoalsPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Goals />
    </Suspense>
  );
}

function Goals() {
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const { arnId } = useArn();
  // /goals?client_id=X shows only X's goals; the picker keeps it in the address so it can be shared and reloaded
  const clientId = Number(params.get("client_id")) || null;
  const pickClient = (id: number | null) => router.replace(id ? `${pathname}?client_id=${id}` : pathname);
  const [status, setStatus] = useState("");
  const [kind, setKind] = useState("");
  const [adding, setAdding] = useState<{ clientId: number | null } | null>(null);
  const filter = { arn_id: arnId, client_id: clientId };
  const dash = useQuery({ queryKey: ["goals", "dashboard", arnId, clientId], queryFn: () => api.get<GoalDashboard>("/goals/dashboard", filter) });
  const list = useQuery({ queryKey: ["goals", "list", arnId, clientId], queryFn: () => api.get<Goal[]>("/goals", filter) });
  const rows = useMemo(
    () => (list.data ?? []).filter((g) => (status ? g.progress === status : g.status !== "dropped") && (!kind || g.kind === kind)),
    [list.data, status, kind],
  );

  if (dash.isLoading || list.isLoading) return <Loading />;
  if (dash.error || list.error || !dash.data) return <ErrorNote error={dash.error ?? list.error ?? "No data"} />;
  const d = dash.data;

  return (
    <>
      <PageHeader title="Goals" hint={`What clients are saving for, and whether the money in place will get there${arnId ? " · one ARN" : ""}`}>
        {clientId && (
          <Link href={`/goals/report?client_id=${clientId}`}>
            <Button>
              <Printer size={16} /> Analysis report
            </Button>
          </Link>
        )}
        <Button variant="primary" onClick={() => setAdding({ clientId })}>
          <Plus size={16} /> New goal
        </Button>
      </PageHeader>

      <StatGrid>
        <Stat label="Goals being tracked" value={d.goals} sub={`${d.by_status.behind} behind · ${d.by_status.on_track} on track · ${d.by_status.achieved} achieved`} />
        <Stat label="Total future cost" value={inrShort(d.future_cost)} sub={`${inrShort(d.present_cost)} at today's prices`} />
        <Stat label="Set aside today" value={inrShort(d.funded_today)} sub={`Projected to grow to ${inrShort(d.projected)}`} />
        <Stat
          label="Average funded"
          value={pct(d.avg_funded_pct, 1)}
          sub={
            d.shortfall
              ? `Shortfall ${inrShort(d.shortfall)} · ${inrShort(d.additional_sip)} / mo more${d.lumpsum_needed ? ` or ${inrShort(d.lumpsum_needed)} today` : ""} closes it`
              : "No shortfall"
          }
        />
      </StatGrid>

      <div className="mb-5">
        <DataTable
          rows={rows}
          columns={columns}
          rowKey={(g) => g.id}
          exportName="goals"
          searchable
          initialSort={{ key: "shortfall", desc: true }}
          onRowClick={(g) => router.push(`/goals/${g.id}`)}
          empty={list.data?.length ? "No goal matches these filters." : clientId ? "This client has no goal yet." : "No goals yet. Add the first one with New goal."}
          toolbar={
            <>
              <ClientPicker value={clientId} onChange={pickClient} allLabel="Every client" className="w-56" />
              <Select aria-label="Status" className="w-36" value={status} onChange={(e) => setStatus(e.target.value)} options={STATUSES} />
              <Select
                aria-label="Kind"
                className="w-36"
                value={kind}
                onChange={(e) => setKind(e.target.value)}
                options={[{ value: "", label: "Every kind" }, ...KINDS.map((k) => ({ value: k.value, label: k.label }))]}
              />
            </>
          }
        />
      </div>

      <div className="no-print mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="Furthest behind">
          <BriefList
            rows={d.behind.slice(0, 8)}
            empty="No goal is behind."
            right={(g) => (
              <span className="text-loss">
                {inrShort(g.shortfall)} short{g.additional_sip ? ` · ${inr(g.additional_sip)} / mo` : g.lumpsum_needed ? ` · ${inrShort(g.lumpsum_needed)} today` : ""}
              </span>
            )}
          />
        </Card>
        <Card title="Falling due within 3 years">
          <BriefList rows={d.due_soon.slice(0, 8)} empty="Nothing falls due in the next three years." right={(g) => `${fmtDate(g.target_date)} · ${pct(g.funded_pct, 0)} funded`} />
        </Card>
      </div>

      <Card title={`Clients invested but without a goal (${d.clients_without_goal.length})`} className="no-print">
        {d.clients_without_goal.length === 0 ? (
          <Empty>Every invested client has a goal.</Empty>
        ) : (
          <ul className="grid gap-x-6 sm:grid-cols-2">
            {d.clients_without_goal.slice(0, 20).map((c) => (
              <li key={c.client_id} className="flex items-center justify-between gap-3 border-b border-line py-2 text-sm">
                <span className="min-w-0">
                  <Link href={`/clients/${c.client_id}`} className="font-medium hover:text-brand">{c.client}</Link>
                  <span className="block truncate text-xs text-muted">
                    {inrShort(c.value)} invested{c.family_goals ? ` · the family has ${c.family_goals} goal${c.family_goals === 1 ? "" : "s"}` : ""}
                  </span>
                </span>
                <Button small onClick={() => setAdding({ clientId: c.client_id })}>
                  <Plus size={14} /> Goal
                </Button>
              </li>
            ))}
          </ul>
        )}
        {d.clients_without_goal.length > 20 && <p className="mt-2 text-xs text-muted">and {d.clients_without_goal.length - 20} more</p>}
      </Card>

      <GoalForm open={!!adding} clientId={adding?.clientId} onClose={() => setAdding(null)} onSaved={(g) => router.push(`/goals/${g.id}`)} />
    </>
  );
}

function BriefList({ rows, empty, right }: { rows: GoalBrief[]; empty: string; right: (g: GoalBrief) => React.ReactNode }) {
  if (!rows.length) return <Empty>{empty}</Empty>;
  return (
    <ul>
      {rows.map((g) => (
        <li key={g.id} className="flex items-center justify-between gap-3 border-b border-line py-2 text-sm last:border-0">
          <Link href={`/goals/${g.id}`} className="min-w-0 hover:text-brand">
            <span className="font-medium">{g.name}</span>
            <span className="block truncate text-xs text-muted">
              {g.client} · {kindLabel(g.kind)}
            </span>
          </Link>
          <span className="flex shrink-0 items-center gap-2">
            <span className="num text-xs text-muted">{right(g)}</span>
            <Link href={`/goals/report?client_id=${g.client_id}`} aria-label={`Goal analysis report for ${g.client}`} title="Goal analysis report" className="text-muted hover:text-brand">
              <Printer size={14} />
            </Link>
          </span>
        </li>
      ))}
    </ul>
  );
}
