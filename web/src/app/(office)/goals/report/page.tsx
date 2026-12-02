"use client";

import { useQuery } from "@tanstack/react-query";
import { ArrowLeft, Printer } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { ASSUMPTIONS, type Goal, GoalProjection, type GoalReport, kindLabel, ProgressBadge, timeToGo, verdict } from "@/components/goal-views";
import { ClientPicker } from "@/components/pickers";
import { Button, Empty, ErrorNote, Loading, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, pct } from "@/lib/format";
import { useMe } from "@/lib/session";

export default function GoalReportPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Report />
    </Suspense>
  );
}

function Report() {
  const router = useRouter();
  const params = useSearchParams();
  const { data: me } = useMe();
  const clientId = Number(params.get("client_id")) || null;
  const familyId = Number(params.get("family_id")) || null;
  const { data, error, isLoading } = useQuery({
    queryKey: ["goals", "report", clientId, familyId],
    queryFn: () => api.get<GoalReport>("/goals/report", familyId ? { family_id: familyId } : { client_id: clientId }),
    enabled: !!(clientId || familyId),
  });

  if (!clientId && !familyId)
    return (
      <>
        <PageHeader title="Goal analysis report" hint="Every goal of one client or family on a page you can print" />
        <ClientPicker value={null} onChange={(id) => id && router.replace(`/goals/report?client_id=${id}`)} />
      </>
    );
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const t = data.totals;

  return (
    <>
      <Link href="/goals" className="no-print mb-3 inline-flex items-center gap-1 text-sm text-muted hover:text-ink">
        <ArrowLeft size={14} /> All goals
      </Link>
      <PageHeader
        title={`Goal analysis: ${data.title}`}
        hint={`${data.scope === "family" ? `Whole family, ${data.members} member${data.members === 1 ? "" : "s"}` : (data.family ?? "Individual")} · as on ${fmtDate(data.as_on)}${me ? ` · prepared by ${me.firm.name}` : ""}`}
      >
        {data.scope === "client" && data.family_id && (
          <Button small onClick={() => router.replace(`/goals/report?family_id=${data.family_id}&from=${data.client_id}`)}>
            Whole family
          </Button>
        )}
        {data.scope === "family" && Number(params.get("from")) > 0 && (
          <Button small onClick={() => router.replace(`/goals/report?client_id=${params.get("from")}`)}>
            Only the client
          </Button>
        )}
        <Button small variant="primary" onClick={() => window.print()}>
          <Printer size={14} /> Print / PDF
        </Button>
      </PageHeader>

      {data.goals.length === 0 ? (
        <Empty>No goals have been set for {data.title} yet.</Empty>
      ) : (
        <>
          <StatGrid>
            <Stat label="Goals" value={t.goals} sub={`${inrShort(t.present_cost)} at today's prices`} />
            <Stat label="Total future cost" value={inrShort(t.future_cost)} />
            <Stat label="Set aside today" value={inrShort(t.funded_today)} sub={`Projected ${inrShort(t.projected)} · SIPs ${inr(t.sip_monthly)} / mo`} />
            <Stat
              label="Total shortfall"
              value={inrShort(t.shortfall)}
              tone={t.shortfall ? "text-loss" : "text-gain"}
              sub={
                t.shortfall
                  ? `${inr(t.additional_sip)} / mo more${t.lumpsum_needed ? `, or ${inrShort(t.lumpsum_needed)} today,` : ""} closes it`
                  : `Average funded ${pct(t.avg_funded_pct, 0)}`
              }
            />
          </StatGrid>

          <div className="mb-5 overflow-x-auto rounded-xl border border-line bg-surface">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-line bg-canvas text-left text-xs text-muted">
                  {["Goal", "For", "Due", "Cost today", "Future cost", "Set aside", "Projected", "Funded", "Shortfall", "Further SIP / mo", "Status"].map((h, i) => (
                    <th key={h} className={`whitespace-nowrap px-3 py-2 font-medium ${i >= 3 && i <= 9 ? "text-right" : ""}`}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.goals.map((g) => (
                  <tr key={g.id} className="border-b border-line last:border-0">
                    <td className="px-3 py-2 font-medium">{g.name}</td>
                    <td className="px-3 py-2">{g.client}</td>
                    <td className="whitespace-nowrap px-3 py-2">{fmtDate(g.target_date)}</td>
                    <td className="num px-3 py-2 text-right">{inr(g.present_cost)}</td>
                    <td className="num px-3 py-2 text-right">{inr(g.analysis.future_cost)}</td>
                    <td className="num px-3 py-2 text-right">{inr(g.analysis.current_value)}</td>
                    <td className="num px-3 py-2 text-right">{inr(g.analysis.projected)}</td>
                    <td className="num px-3 py-2 text-right">{pct(g.analysis.funded_pct, 0)}</td>
                    <td className="num px-3 py-2 text-right">{g.analysis.shortfall ? inr(g.analysis.shortfall) : "–"}</td>
                    <td className="num px-3 py-2 text-right">{g.analysis.additional_sip ? inr(g.analysis.additional_sip) : "–"}</td>
                    <td className="px-3 py-2"><ProgressBadge progress={g.progress} /></td>
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr className="border-t border-line bg-canvas font-semibold">
                  <td className="px-3 py-2" colSpan={3}>Total</td>
                  <td className="num px-3 py-2 text-right">{inr(t.present_cost)}</td>
                  <td className="num px-3 py-2 text-right">{inr(t.future_cost)}</td>
                  <td className="num px-3 py-2 text-right">{inr(t.funded_today)}</td>
                  <td className="num px-3 py-2 text-right">{inr(t.projected)}</td>
                  <td />
                  <td className="num px-3 py-2 text-right">{inr(t.shortfall)}</td>
                  <td className="num px-3 py-2 text-right">{inr(t.additional_sip)}</td>
                  <td />
                </tr>
              </tfoot>
            </table>
          </div>

          {data.goals.map((g) => (
            <GoalSection key={g.id} goal={g} />
          ))}
          <p className="mt-4 text-xs text-muted">{ASSUMPTIONS}</p>
        </>
      )}
    </>
  );
}

function GoalSection({ goal }: { goal: Goal }) {
  const a = goal.analysis;
  const facts: [string, string][] = [
    ["Cost today", inr(goal.present_cost)],
    ["Inflation assumed", pct(goal.inflation, 1)],
    ["Cost at the target date", inr(a.future_cost)],
    ["Time to go", timeToGo(a)],
    ["Return assumed", pct(goal.expected_return, 1)],
    ["Set aside today", inr(a.current_value)],
    ...(a.assets_value ? ([["of which other assets", inr(a.assets_value)]] as [string, string][]) : []),
    ["Holdings grow to", inr(a.corpus_projected)],
    ["SIP running", `${inr(a.sip_monthly)} / mo`],
    ["SIPs grow to", inr(a.sip_projected)],
    ["Projected at the target date", inr(a.projected)],
    [a.shortfall ? "Shortfall" : "Surplus", inr(a.shortfall || a.surplus)],
    ["Further SIP needed", a.additional_sip == null ? "–" : `${inr(a.additional_sip)} / mo`],
    ...(a.additional_stepup_sip
      ? ([[`Or a SIP rising ${a.stepup_pct ?? 10}% a year`, `${inr(a.additional_stepup_sip)} / mo to start`]] as [string, string][])
      : []),
    ["Or a lump sum today", inr(a.lumpsum_needed)],
  ];
  return (
    <section className="mb-4 break-inside-avoid rounded-xl border border-line bg-surface">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
        <div>
          <h2 className="text-sm font-semibold">{goal.name}</h2>
          <div className="text-xs text-muted">
            {goal.client} · {kindLabel(goal.kind)} · {goal.priority} priority · due {fmtDate(goal.target_date)}
          </div>
        </div>
        <ProgressBadge progress={goal.progress} />
      </header>
      <div className="grid gap-4 p-4 lg:grid-cols-2">
        <div>
          <p className="mb-3 text-sm">{verdict(goal)}</p>
          <dl className="text-sm">
            {facts.map(([label, value]) => (
              <div key={label} className="flex justify-between border-b border-line py-1 last:border-0">
                <dt className="text-muted">{label}</dt>
                <dd className="num">{value}</dd>
              </div>
            ))}
          </dl>
        </div>
        <div>
          <GoalProjection goal={goal} height={230} />
          <h3 className="mb-1 mt-3 text-xs font-medium text-muted">Holdings set aside</h3>
          {goal.mappings.length === 0 && !goal.asset_mappings?.length ? (
            <p className="text-sm text-muted">None yet.</p>
          ) : (
            <ul className="text-sm">
              {goal.mappings.map((m) => (
                <li key={m.id} className="flex justify-between gap-3 border-b border-line py-1 last:border-0">
                  <span className="min-w-0 truncate">
                    {m.scheme}{" "}
                    <span className="text-xs text-muted">
                      · {m.folio_no}
                      {m.held_via === "external" ? ` · held ${m.platform ? `at ${m.platform}` : "elsewhere"}` : ""} · {pct(m.allocation_pct, 0)}
                    </span>
                  </span>
                  <span className="num shrink-0">{inr(m.allocated_value)}</span>
                </li>
              ))}
              {goal.asset_mappings?.map((m) => (
                <li key={`a${m.id}`} className="flex justify-between gap-3 border-b border-line py-1 last:border-0">
                  <span className="min-w-0 truncate">
                    {m.name}{" "}
                    <span className="text-xs text-muted">
                      · {m.category} · {pct(m.allocation_pct, 0)} · grows at {pct(m.expected_return, 1)}
                    </span>
                  </span>
                  <span className="num shrink-0">{inr(m.allocated_value)}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </section>
  );
}
