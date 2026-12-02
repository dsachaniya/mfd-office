"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useMemo } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Card, Empty, ErrorNote, Loading, Notice, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, pct } from "@/lib/format";
import { PickedChips, SchemeFinder, type SchemeRow } from "../shared";

type Source = { kind: "csv" | "amc_file"; file_name: string | null; sheet: string | null; as_of: string | null; uploaded_at: string };
type Shared = { key: string; name: string; sector: string | null; weights: Record<string, number>; schemes: number };
type Result = {
  pairs: { a: number; b: number; overlap_pct: number; common: number }[];
  common_to_all: number;
  shared: Shared[];
  schemes: { id: number; holdings: number; total_weight: number; unique_weight: number }[];
};
type Overlap = { schemes: (SchemeRow & { holdings: number; source: Source | null })[]; missing: number[]; result: Result | null };

const MAX = 10;

/** Short label for a scheme in a narrow column: the name without the plan and option words. */
const short = (name: string) => name.replace(/\s*-\s*(regular|direct)\b.*$/i, "").replace(/\b(fund|plan|growth|option)\b/gi, "").replace(/\s+/g, " ").trim();

/** Light to strong brand tint for an overlap percentage. */
const shade = (v: number) => (v >= 60 ? "bg-brand/30" : v >= 40 ? "bg-brand/20" : v >= 20 ? "bg-brand/12" : v > 0 ? "bg-brand/5" : "");

function OverlapView() {
  const router = useRouter();
  const params = useSearchParams();
  const ids = useMemo(
    () => [...new Set((params.get("ids") ?? "").split(",").map(Number).filter((n) => Number.isInteger(n) && n > 0))].slice(0, MAX),
    [params],
  );
  const go = (next: number[]) => router.replace(next.length ? `/research/overlap?ids=${next.join(",")}` : "/research/overlap");

  const { data, error, isFetching } = useQuery({
    queryKey: ["research", "overlap", ids.join(",")],
    queryFn: () => api.get<Overlap>("/research/overlap", { ids: ids.join(",") }),
    enabled: ids.length >= 2,
    placeholderData: (prev) => prev,
  });
  const single = useQuery({
    queryKey: ["schemes", "one", ids[0]],
    queryFn: () => api.get<{ id: number; name: string }>(`/schemes/${ids[0]}`),
    enabled: ids.length === 1,
  });
  const schemes = ids.length >= 2 ? (data?.schemes ?? []).filter((s) => ids.includes(s.id)) : [];
  const chips = ids.length >= 2 ? schemes : single.data ? [single.data] : [];
  const result = data?.result ?? null;
  const withHoldings = schemes.filter((s) => s.holdings > 0);
  const names = Object.fromEntries(schemes.map((s) => [s.id, s.name]));
  const pairOf = (a: number, b: number) => result?.pairs.find((p) => (p.a === a && p.b === b) || (p.a === b && p.b === a));

  const columns: Column<Shared>[] = [
    { key: "name", label: "Holding", render: (r) => <span className="font-medium">{r.name}</span> },
    { key: "sector", label: "Sector", mobile: "hide" },
    { key: "schemes", label: "Held by", align: "right", render: (r) => `${r.schemes} of ${withHoldings.length}` },
    ...withHoldings.map(
      (s): Column<Shared> => ({
        key: `w${s.id}`,
        label: short(s.name),
        align: "right",
        value: (r) => r.weights[String(s.id)] ?? null,
        render: (r) => (r.weights[String(s.id)] != null ? pct(r.weights[String(s.id)]) : <span className="text-muted">–</span>),
      }),
    ),
  ];

  return (
    <>
      <PageHeader title="Portfolio overlap" hint="How much of two to ten schemes is the same money in the same companies, from the holdings your office loaded." />
      <Card className="mb-5">
        <div className="mb-3">
          {chips.length ? <PickedChips items={chips} onRemove={(id) => go(ids.filter((i) => i !== id))} /> : <span className="text-sm text-muted">No scheme chosen yet.</span>}
        </div>
        {ids.length < MAX ? (
          <div className="max-w-xl">
            <SchemeFinder exclude={ids} onPick={(s) => go([...ids, s.id])} placeholder={ids.length ? "Add another scheme" : "Type a scheme name"} />
          </div>
        ) : (
          <p className="text-xs text-muted">Ten schemes is the most. Remove one to add another.</p>
        )}
      </Card>

      <ErrorNote error={error} />
      {ids.length < 2 ? (
        <Empty>Pick at least two schemes to see how much they overlap.</Empty>
      ) : !data ? (
        <Loading />
      ) : (
        <div className={isFetching ? "opacity-60" : undefined}>
          {data.missing.length > 0 && (
            <Notice>
              No holdings are loaded for{" "}
              {data.missing.map((id, i) => (
                <span key={id}>
                  {i > 0 && (i === data.missing.length - 1 ? " and " : ", ")}
                  <Link href={`/research/schemes/${id}`} className="font-medium underline">{names[id] ?? `scheme ${id}`}</Link>
                </span>
              ))}
              . Open the scheme and upload the fund house&apos;s monthly portfolio file (or a CSV) to include it.
            </Notice>
          )}

          {!result ? (
            <Empty>At least two of these schemes need holdings loaded to work out an overlap.</Empty>
          ) : (
            <>
              {withHoldings.length === 2 ? (
                <StatGrid>
                  <Stat label="Overlap" value={pct(result.pairs[0].overlap_pct)} sub="of either portfolio is the same holdings" />
                  <Stat label="Holdings in common" value={result.pairs[0].common} sub={`of ${withHoldings[0].holdings} and ${withHoldings[1].holdings}`} />
                  {result.schemes.map((s) => (
                    <Stat key={s.id} label={`Only in ${short(names[s.id] ?? "")}`} value={pct(s.unique_weight)} sub={`of ${pct(s.total_weight)} loaded`} />
                  ))}
                </StatGrid>
              ) : (
                <Card title="Overlap between each pair" className="mb-5">
                  <div className="overflow-x-auto">
                    <table className="text-sm">
                      <thead>
                        <tr>
                          <th />
                          {withHoldings.map((s) => (
                            <th key={s.id} className="max-w-28 px-2 pb-2 text-left align-bottom text-xs font-medium text-muted">{short(s.name)}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {withHoldings.map((row) => (
                          <tr key={row.id}>
                            <th className="max-w-56 py-1.5 pr-3 text-left text-xs font-medium">{short(row.name)}</th>
                            {withHoldings.map((col) => {
                              const p = row.id === col.id ? null : pairOf(row.id, col.id);
                              return (
                                <td key={col.id} className={`num px-2 py-1.5 text-center ${p ? shade(p.overlap_pct) : ""}`} title={p ? `${p.common} holdings in common` : undefined}>
                                  {row.id === col.id ? <span className="text-muted">–</span> : pct(p?.overlap_pct, 1)}
                                </td>
                              );
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  <p className="mt-2 text-xs text-muted">
                    {result.common_to_all} {result.common_to_all === 1 ? "holding is" : "holdings are"} in all {withHoldings.length} schemes.
                  </p>
                </Card>
              )}

              <Card title="Holdings in more than one scheme" className="mb-5">
                {result.shared.length ? (
                  <DataTable rows={result.shared} columns={columns} rowKey={(r) => r.key} exportName="portfolio-overlap" initialSort={{ key: "schemes", desc: true }} />
                ) : (
                  <Empty>These schemes have no holding in common.</Empty>
                )}
              </Card>

              <Card title="Where the holdings came from">
                <ul className="divide-y divide-line text-sm">
                  {schemes.map((s) => (
                    <li key={s.id} className="flex flex-wrap items-baseline justify-between gap-2 py-2">
                      <Link href={`/research/schemes/${s.id}`} className="font-medium hover:text-brand">{s.name}</Link>
                      <span className="text-xs text-muted">
                        {s.holdings
                          ? `${s.holdings} holdings, ${s.source?.kind === "amc_file" ? "fund house's portfolio file" : "your CSV"}${s.source?.as_of ? `, as on ${fmtDate(s.source.as_of)}` : s.source ? `, loaded ${fmtDate(s.source.uploaded_at)}` : ""}`
                          : "No holdings loaded"}
                      </span>
                    </li>
                  ))}
                </ul>
                <p className="mt-3 text-xs text-muted">
                  The overlap of two schemes adds up, for every holding both have, the smaller of its two weights: the share of either portfolio that is the same money in the same company.
                  Holdings are matched by ISIN, or by name when a file has no ISIN. Check portfolio dates before reading much into a small difference.
                </p>
              </Card>
            </>
          )}
        </div>
      )}
    </>
  );
}

export default function OverlapPage() {
  return (
    <Suspense fallback={<Loading />}>
      <OverlapView />
    </Suspense>
  );
}
