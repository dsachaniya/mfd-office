"use client";

import { useQuery } from "@tanstack/react-query";
import { X } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useMemo } from "react";
import { Lines } from "@/components/charts";
import { Card, Empty, ErrorNote, Loading, Notice, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, num, pct } from "@/lib/format";
import {
  type CategoryView, FACT_ROWS, type FactKey, type FactSheet, type FactSource, PERIODS, Quartile, type Range52, Ret, type ReturnsRow, type Risk,
  SchemeFinder, pollWhilePending, sourceText,
} from "../shared";

type Compared = ReturnsRow & {
  fact_sheet: FactSheet; fact_sources: Partial<Record<FactKey, FactSource>>; range_52w: Range52; category_stats: CategoryView | null; risk: Risk;
};
type Comparison = { schemes: Compared[]; common_start: string | null; chart: Record<string, string | number>[]; notes: string[]; risk_free: number };

function Compare() {
  const router = useRouter();
  const params = useSearchParams();
  const ids = useMemo(
    () => [...new Set((params.get("ids") ?? "").split(",").map(Number).filter((n) => Number.isInteger(n) && n > 0))].slice(0, 4),
    [params],
  );
  const go = (next: number[]) => router.replace(next.length ? `/research/compare?ids=${next.join(",")}` : "/research/compare");

  const { data, error, isFetching } = useQuery({
    queryKey: ["research", "compare", ids.join(",")],
    queryFn: () => api.get<Comparison>("/research/compare", { ids: ids.join(",") }),
    enabled: ids.length >= 2,
    placeholderData: (prev) => prev,
    refetchInterval: (q) => pollWhilePending((q.state.data?.notes.length ?? 0) > 0),
  });
  // one scheme chosen: show its name while a second is picked
  const single = useQuery({
    queryKey: ["schemes", "one", ids[0]],
    queryFn: () => api.get<{ id: number; name: string }>(`/schemes/${ids[0]}`),
    enabled: ids.length === 1,
  });
  const schemes = ids.length >= 2 ? (data?.schemes ?? []).filter((s) => ids.includes(s.id)) : [];
  const chips = ids.length >= 2 ? schemes.map((s) => ({ id: s.id, name: s.name })) : single.data ? [single.data] : [];
  const chart = useMemo(() => (data?.chart ?? []).map((row) => ({ ...row, date: fmtDate(String(row.date)) })), [data]);

  const facts: [string, (s: Compared) => React.ReactNode][] = [
    ["AMC", (s) => s.amc],
    ["Category", (s) => `${s.category}${s.sub_category ? ` · ${s.sub_category}` : ""}`],
    ["Plan / option", (s) => `${s.plan} · ${s.option}`],
    ["Latest NAV", (s) => (s.nav != null ? `₹${num(s.nav, 4)}` : "–")],
    ["NAV date", (s) => fmtDate(s.nav_date)],
    ["52-week high", (s) => (s.range_52w.high != null ? `₹${num(s.range_52w.high, 4)}` : "–")],
    ["52-week low", (s) => (s.range_52w.low != null ? `₹${num(s.range_52w.low, 4)}` : "–")],
    ["History held from", (s) => fmtDate(s.first_date)],
  ];
  const sheet: [string, (s: Compared) => React.ReactNode][] = FACT_ROWS.filter((r) => r.key !== "launch_date").map((row) => [
    row.label,
    (s) => {
      const value = row.show(s.fact_sheet);
      if (!value) return null;
      return (
        <>
          {value}
          <div className="text-xs text-muted">{sourceText(s.fact_sources[row.key])}</div>
        </>
      );
    },
  ]);
  const riskRows: [string, (r: Risk) => string, string][] = [
    ["Standard deviation", (r) => pct(r.sd), "a year; lower swings less"],
    ["Sharpe ratio", (r) => num(r.sharpe), "higher is better"],
    ["Sortino ratio", (r) => num(r.sortino), "higher is better"],
    ["Beta", (r) => num(r.beta), "against its category average"],
    ["Alpha", (r) => pct(r.alpha), "a year"],
    ["Maximum drawdown", (r) => pct(r.max_drawdown), "over the same months"],
  ];
  const sheetRows = sheet.filter(([, get]) => schemes.some((s) => get(s) != null));
  const cell = "border-b border-line px-3 py-2 align-top";

  return (
    <>
      <PageHeader title="Compare schemes" hint="Two to four schemes side by side: returns against their category, risk, facts and growth from the same starting day." />
      <Card className="mb-5">
        <div className="mb-3 flex flex-wrap gap-1.5">
          {chips.map((s) => (
            <span key={s.id} className="inline-flex items-center gap-1 rounded-full bg-brand/10 py-1 pl-3 pr-1.5 text-xs font-medium text-brand">
              {s.name}
              <button aria-label={`Remove ${s.name}`} className="rounded-full p-0.5 hover:bg-brand/20" onClick={() => go(ids.filter((i) => i !== s.id))}>
                <X size={12} />
              </button>
            </span>
          ))}
          {!ids.length && <span className="text-sm text-muted">No scheme chosen yet.</span>}
        </div>
        {ids.length < 4 ? (
          <div className="max-w-xl">
            <SchemeFinder exclude={ids} onPick={(s) => go([...ids, s.id])} placeholder={ids.length ? "Add another scheme" : "Type a scheme name"} />
          </div>
        ) : (
          <p className="text-xs text-muted">Four schemes is the most that fits. Remove one to add another.</p>
        )}
      </Card>

      <ErrorNote error={error} />
      {ids.length < 2 ? (
        <Empty>Pick at least two schemes to compare.</Empty>
      ) : !data ? (
        <Loading />
      ) : (
        <div className={isFetching ? "opacity-60" : undefined}>
          {data.notes.map((n) => (
            <Notice key={n}>{n}</Notice>
          ))}
          <Card title="Growth of 100" className="mb-5">
            {chart.length ? (
              <>
                <Lines data={chart} x="date" series={schemes.map((s) => ({ key: String(s.id), label: s.name }))} height={320} />
                <p className="mt-2 text-xs text-muted">
                  Each NAV is rebased to 100 on {fmtDate(data.common_start)}, the first day all of these schemes have a NAV held here.
                </p>
              </>
            ) : (
              <Empty>These schemes have no NAV history in common yet, so there is nothing to draw.</Empty>
            )}
          </Card>

          <Card title="Trailing returns" className="mb-5">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-left text-xs text-muted">
                    <th className={`${cell} font-medium`}>Period</th>
                    {schemes.map((s) => (
                      <th key={s.id} className={`${cell} text-right font-medium`}>
                        <Link href={`/research/schemes/${s.id}`} className="hover:text-brand">{s.name}</Link>
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {PERIODS.map((p) => (
                    <tr key={p.key}>
                      <td className={cell}>
                        {p.label} <span className="text-xs text-muted">{p.note}</span>
                      </td>
                      {schemes.map((s) => {
                        const avg = s.category_stats?.returns[p.key];
                        const rank = s.category_stats?.ranks[p.key as "1y" | "3y" | "5y"];
                        return (
                          <td key={s.id} className={`${cell} num text-right font-medium`}>
                            <Ret value={s[p.key]} />
                            {(avg != null || rank) && (
                              <div className="mt-0.5 flex items-center justify-end gap-1.5 text-xs font-normal text-muted">
                                {avg != null && <span>category {pct(avg)}</span>}
                                {rank && <Quartile value={rank.quartile} />}
                              </div>
                            )}
                          </td>
                        );
                      })}
                    </tr>
                  ))}
                  <tr>
                    <td className={cell}>Since first NAV held</td>
                    {schemes.map((s) => (
                      <td key={s.id} className={`${cell} num text-right font-medium`}>
                        <Ret value={s.since} />
                        <div className="text-xs font-normal text-muted">from {fmtDate(s.since_date)}{s.since_annualised ? ", a year" : ""}</div>
                      </td>
                    ))}
                  </tr>
                </tbody>
              </table>
            </div>
            <p className="mt-2 text-xs text-muted">
              Under each return: the average of the scheme&apos;s category (growth options of the same sub-category and plan) and its quartile there, where Q1 is the best quarter. Worked out from NAVs held here. Past performance does not guarantee future returns.
            </p>
          </Card>

          <Card title="Risk" className="mb-5">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <tbody>
                  {riskRows.map(([label, get, note]) => (
                    <tr key={label}>
                      <td className={`${cell} whitespace-nowrap`}>
                        {label} <span className="text-xs text-muted">{note}</span>
                      </td>
                      {schemes.map((s) => (
                        <td key={s.id} className={`${cell} num text-right font-medium`}>{s.risk.sd == null ? "–" : get(s.risk)}</td>
                      ))}
                    </tr>
                  ))}
                  <tr>
                    <td className={`${cell} text-muted`}>Category standard deviation</td>
                    {schemes.map((s) => (
                      <td key={s.id} className={`${cell} num text-right text-muted`}>{pct(s.category_stats?.risk.sd)}</td>
                    ))}
                  </tr>
                </tbody>
              </table>
            </div>
            <p className="mt-2 text-xs text-muted">
              From up to 36 monthly returns, month end to month end, with a risk-free rate of {pct(data.risk_free, 1)} a year. A dash means fewer than twelve months are held.
            </p>
          </Card>

          <Card title="Facts">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <tbody>
                  {[...facts, ...sheetRows].map(([label, get]) => (
                    <tr key={label}>
                      <td className={`${cell} whitespace-nowrap text-muted`}>{label}</td>
                      {schemes.map((s) => (
                        <td key={s.id} className={`${cell} text-right`}>{get(s) ?? "–"}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {sheetRows.length < sheet.length && (
              <p className="mt-3 text-xs text-muted">Fact-sheet figures not loaded for any of these schemes are left out. TER and fund size load from AMFI&apos;s disclosure files; an office can type in any figure on the scheme&apos;s page.</p>
            )}
          </Card>
        </div>
      )}
    </>
  );
}

export default function ComparePage() {
  return (
    <Suspense fallback={<Loading />}>
      <Compare />
    </Suspense>
  );
}
