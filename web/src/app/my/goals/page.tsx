"use client";

import { useQuery } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { ASSUMPTIONS, type Goal, GoalCard, type GoalDashboard, GoalForm } from "@/components/goal-views";
import { Button, Empty, ErrorNote, Loading, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort, pct } from "@/lib/format";
import { useFamily } from "../portfolio/members";

export default function MyGoalsPage() {
  const router = useRouter();
  const { members } = useFamily();
  const [adding, setAdding] = useState(false);
  const list = useQuery({ queryKey: ["goals", "mine"], queryFn: () => api.get<Goal[]>("/goals") });
  const dash = useQuery({ queryKey: ["goals", "dashboard", "mine"], queryFn: () => api.get<GoalDashboard>("/goals/dashboard") });

  if (list.isLoading || dash.isLoading) return <Loading />;
  if (list.error || dash.error || !dash.data) return <ErrorNote error={list.error ?? dash.error ?? "No data"} />;
  const d = dash.data;
  const goals = list.data ?? [];
  const live = goals.filter((g) => g.status !== "dropped");
  const dropped = goals.filter((g) => g.status === "dropped");

  return (
    <>
      <PageHeader title="Goals" hint="What you are saving for, and whether your investments will get you there">
        <Button variant="primary" onClick={() => setAdding(true)} disabled={!members.length}>
          <Plus size={16} /> Add a goal
        </Button>
      </PageHeader>
      {live.length === 0 ? (
        <Empty>No goals yet. Add one, then set holdings aside for it to see how far along you are.</Empty>
      ) : (
        <>
          <StatGrid>
            <Stat label="Goals" value={d.goals} sub={`${d.by_status.behind} behind · ${d.by_status.on_track} on track · ${d.by_status.achieved} achieved`} />
            <Stat label="They will cost" value={inrShort(d.future_cost)} sub={`${inrShort(d.present_cost)} at today's prices`} />
            <Stat label="Set aside today" value={inrShort(d.funded_today)} sub={`Projected to grow to ${inrShort(d.projected)}`} />
            <Stat
              label="Average funded"
              value={pct(d.avg_funded_pct, 0)}
              sub={d.shortfall ? `${inr(d.additional_sip)} / mo more closes the gaps` : "No shortfall"}
              tone={d.shortfall ? undefined : "text-gain"}
            />
          </StatGrid>
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {live.map((g) => (
              <GoalCard key={g.id} goal={g} href={`/my/goals/${g.id}`} />
            ))}
          </div>
        </>
      )}
      {dropped.length > 0 && (
        <>
          <h2 className="mb-2 mt-6 text-sm font-semibold text-muted">Dropped</h2>
          <div className="grid gap-3 opacity-70 md:grid-cols-2 xl:grid-cols-3">
            {dropped.map((g) => (
              <GoalCard key={g.id} goal={g} href={`/my/goals/${g.id}`} />
            ))}
          </div>
        </>
      )}
      <p className="mt-5 text-xs text-muted">{ASSUMPTIONS}</p>
      <GoalForm open={adding} members={members} onClose={() => setAdding(false)} onSaved={(g) => router.push(`/my/goals/${g.id}`)} />
    </>
  );
}
