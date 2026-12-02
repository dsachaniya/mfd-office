"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, GitCompareArrows, Layers, Pencil, Trash2, Upload } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useMemo, useRef, useState } from "react";
import { Lines } from "@/components/charts";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, Notice, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { fmtDate, inr, num, pct, tone } from "@/lib/format";
import { isOffice, useMe } from "@/lib/session";
import {
  type CategoryView, FACT_ROWS, type FactKey, type FactSheet, type FactSource, type HistoryRequest, PERIODS, Quartile, type Range52,
  Ret, type Returns, type Risk, type SchemeRow, VsCategory, pollWhilePending, sourceText,
} from "../../shared";

type Holding = { id: number; name: string; sector: string | null; weight: number; isin: string | null };
type HoldingSource = { kind: "csv" | "amc_file"; file_name: string | null; sheet: string | null; as_of: string | null; uploaded_at: string };
type Rolling = {
  years: number; count: number; min: number | null; max: number | null; mean: number | null; median: number | null;
  positive_pct: number | null; from: string | null; to: string | null; points: [string, number][];
};
type Sip = { months: number; amount: number; instalments: number; invested: number | null; value: number | null; xirr: number | null; absolute: number | null };
type Detail = SchemeRow & {
  fact_sheet: FactSheet; fact_sources: Partial<Record<FactKey, FactSource>>; own_facts: FactSheet | null; facts_sample: boolean;
  has_fact_sheet: boolean;
  history: { points: number; first_date: string | null; last_date: string | null; note: string | null; request: HistoryRequest | null };
  series: [string, number][]; returns: Returns; range_52w: Range52; category_stats: CategoryView | null; risk: Risk;
  rolling: Rolling[]; sip: Sip[]; holdings: Holding[]; holdings_source: HoldingSource | null;
};
type SheetPreview = { picked: string | null; sheets: { sheet: string; title: string; holdings: number; total_weight: number; as_of: string | null; score: number }[] };

type Span = "1m" | "3m" | "6m" | "1y" | "3y" | "5y" | "max";
const SPANS: { value: Span; label: string; months: number }[] = [
  { value: "1m", label: "1M", months: 1 }, { value: "3m", label: "3M", months: 3 }, { value: "6m", label: "6M", months: 6 },
  { value: "1y", label: "1Y", months: 12 }, { value: "3y", label: "3Y", months: 36 }, { value: "5y", label: "5Y", months: 60 },
  { value: "max", label: "All", months: 0 },
];
const ROLL_TABS: { value: "1" | "3" | "5"; label: string }[] = [
  { value: "1", label: "1 year" }, { value: "3", label: "3 years" }, { value: "5", label: "5 years" },
];
const RISKOMETER = ["Low", "Low to Moderate", "Moderate", "Moderately High", "High", "Very High"];
const holdingColumns: Column<Holding>[] = [
  { key: "name", label: "Holding", render: (h) => <span className="font-medium">{h.name}</span> },
  { key: "sector", label: "Sector or rating" },
  { key: "isin", label: "ISIN", mobile: "hide", render: (h) => <span className="text-muted">{h.isin ?? "–"}</span> },
  { key: "weight", label: "Weight", align: "right", render: (h) => pct(h.weight), total: true, format: (n) => pct(n) },
];
const isExcel = (f: File) => /\.(xlsx?|xlsm)$/i.test(f.name);

export default function SchemePage() {
  const { id } = useParams<{ id: string }>();
  const client = useQueryClient();
  const { data: me } = useMe();
  const { confirm, dialog } = useConfirm();
  const [span, setSpan] = useState<Span>("1y");
  const [roll, setRoll] = useState<"1" | "3" | "5">("3");
  const [editing, setEditing] = useState(false);
  const [preview, setPreview] = useState<{ file: File; data: SheetPreview; sheet: string } | null>(null);
  const file = useRef<HTMLInputElement>(null);
  const key = ["research", "scheme", id];
  const { data, error, isLoading } = useQuery({
    queryKey: key,
    queryFn: () => api.get<Detail>(`/research/schemes/${id}`),
    refetchInterval: (q) => pollWhilePending(!q.state.data?.series.length && q.state.data?.history.request?.status === "pending"),
  });
  const refresh = () => client.invalidateQueries({ queryKey: key });

  const put = useMutation({
    mutationFn: ({ f, sheet }: { f: File; sheet?: string }) => {
      const form = new FormData();
      form.append("file", f);
      return api.put(`/research/schemes/${id}/holdings${qs({ sheet })}`, form);
    },
    onSettled: () => {
      if (file.current) file.current.value = "";
    },
    onSuccess: () => {
      setPreview(null);
      refresh();
    },
    meta: { toast: "Holdings loaded" },
  });
  const look = useMutation({
    mutationFn: (f: File) => {
      const form = new FormData();
      form.append("file", f);
      return api.post<SheetPreview>(`/research/schemes/${id}/holdings/preview`, form);
    },
    onSettled: () => {
      if (file.current) file.current.value = "";
    },
    onSuccess: (res, f) => {
      if (!res.sheets.length) return;
      setPreview({ file: f, data: res, sheet: res.picked ?? res.sheets[0].sheet });
    },
  });
  const clear = useMutation({
    mutationFn: () => api.del(`/research/schemes/${id}/holdings`),
    onSuccess: refresh,
    meta: { toast: "Holdings removed" },
  });

  const chart = useMemo(() => {
    const series = data?.series ?? [];
    if (!series.length) return [];
    const months = SPANS.find((s) => s.value === span)?.months ?? 0;
    let from = "";
    if (months) {
      const d = new Date(series[series.length - 1][0]);
      d.setMonth(d.getMonth() - months);
      from = d.toISOString().slice(0, 10);
    }
    const cut = series.filter(([d]) => d >= from);
    const step = Math.max(1, Math.ceil(cut.length / 300));
    return cut.filter((_, i) => i % step === 0 || i === cut.length - 1).map(([d, nav]) => ({ date: fmtDate(d), nav }));
  }, [data, span]);

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const office = isOffice(me);
  const r = data.returns;
  const cat = data.category_stats;
  const facts = data.fact_sheet;
  const present = FACT_ROWS.filter((row) => row.show(facts));
  const missing = FACT_ROWS.filter((row) => !row.show(facts));
  const change = chart.length > 1 ? (chart[chart.length - 1].nav / chart[0].nav - 1) * 100 : null;
  const rolling = data.rolling.find((x) => String(x.years) === roll);
  const rollChart = (rolling?.points ?? []).map(([d, v]) => ({ date: fmtDate(d), value: v }));
  const risk = data.risk;
  const pickFile = (f: File) => (isExcel(f) ? look.mutate(f) : put.mutate({ f }));
  const notFound = look.data && !look.data.sheets.length ? "No sheet in this file has a holdings table (a name column and a % of net assets column)." : null;

  return (
    <>
      <Link href="/research/schemes" className="no-print mb-3 inline-flex items-center gap-1 text-sm text-muted hover:text-ink">
        <ArrowLeft size={14} /> All schemes
      </Link>
      <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-xl font-semibold tracking-tight">{data.name}</h1>
          <p className="mt-0.5 text-sm text-muted">{data.amc}</p>
          <div className="mt-2 flex flex-wrap gap-1.5">
            <Badge tone="blue">{data.category}</Badge>
            {data.sub_category && <Badge tone="grey">{data.sub_category}</Badge>}
            <Badge tone="grey">{`${data.plan} plan`}</Badge>
            <Badge tone="grey">{data.option}</Badge>
            {data.is_elss && <Badge tone="amber">ELSS · 3 year lock-in</Badge>}
            {data.is_closed_ended && <Badge tone="amber">Closed-ended</Badge>}
          </div>
        </div>
        {office && (
          <div className="no-print flex flex-wrap gap-2">
            <Link href={`/research/compare?ids=${data.id}`} className="inline-flex h-11 items-center gap-1.5 rounded-xl border border-line bg-surface px-3.5 text-sm font-medium hover:bg-surface-2 lg:h-9">
              <GitCompareArrows size={15} /> Compare with…
            </Link>
            <Link href={`/research/overlap?ids=${data.id}`} className="inline-flex h-11 items-center gap-1.5 rounded-xl border border-line bg-surface px-3.5 text-sm font-medium hover:bg-surface-2 lg:h-9">
              <Layers size={15} /> Overlap with…
            </Link>
          </div>
        )}
      </div>

      {data.history.note && <Notice>{data.history.note}</Notice>}
      {data.facts_sample && <Notice>Some fact-sheet figures here are sample figures for a demonstration, not real disclosures.</Notice>}

      <StatGrid>
        <Stat label="Latest NAV" value={data.nav != null ? `₹${num(data.nav, 4)}` : "–"} sub={data.nav_date ? `as on ${fmtDate(data.nav_date)}` : undefined} />
        <Stat
          label="1 year return"
          value={pct(r["1y"])}
          tone={tone(r["1y"])}
          sub={cat?.ranks["1y"] ? `Rank ${cat.ranks["1y"].rank} of ${cat.ranks["1y"].of} in category` : "absolute"}
        />
        <Stat label="Expense ratio" value={facts.expense_ratio != null ? pct(facts.expense_ratio) : "–"} sub={sourceText(data.fact_sources.expense_ratio) ?? "not loaded yet"} />
        <Stat label="Fund size" value={facts.aum_cr != null ? `₹${num(facts.aum_cr, 0)} Cr` : "–"} sub={sourceText(data.fact_sources.aum_cr) ?? "not loaded yet"} />
      </StatGrid>

      <Card title="NAV" className="mb-5" action={change != null ? <span className={`num text-sm font-medium ${tone(change)}`}>{pct(change)} over the period shown</span> : undefined}>
        {data.series.length ? (
          <>
            <Tabs tabs={SPANS} value={span} onChange={setSpan} />
            <Lines data={chart} x="date" series={[{ key: "nav", label: "NAV (₹)" }]} />
            <p className="mt-2 text-xs text-muted">
              NAV history held from {fmtDate(data.history.first_date)} to {fmtDate(data.history.last_date)} ({data.history.points.toLocaleString("en-IN")} days), from AMFI data.
              52-week range ₹{num(data.range_52w.low, 4)} to ₹{num(data.range_52w.high, 4)}.
            </p>
          </>
        ) : (
          <Empty>{data.history.note ?? "No NAV history is held for this scheme."}</Empty>
        )}
      </Card>

      <div className="mb-5 grid gap-5 lg:grid-cols-2">
        <Card title="Trailing returns">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-muted">
                  <th className="pb-2 font-medium">Period</th>
                  <th className="pb-2 text-right font-medium">This scheme</th>
                  {cat && <th className="pb-2 text-right font-medium">Category average</th>}
                  {cat && <th className="pb-2 text-right font-medium">Quartile</th>}
                </tr>
              </thead>
              <tbody>
                {PERIODS.map((p) => {
                  const rank = cat?.ranks[p.key as "1y" | "3y" | "5y"];
                  return (
                    <tr key={p.key} className="border-t border-line">
                      <td className="py-2">
                        {p.label} <span className="text-xs text-muted">{p.note}</span>
                      </td>
                      <td className="num py-2 text-right font-medium"><Ret value={r[p.key]} /></td>
                      {cat && <td className="num py-2 text-right text-muted">{pct(cat.returns[p.key])}</td>}
                      {cat && (
                        <td className="py-2 text-right">
                          {rank ? <span title={`Rank ${rank.rank} of ${rank.of}`}><Quartile value={rank.quartile} /></span> : <span className="text-muted">{["1y", "3y", "5y"].includes(p.key) ? "–" : ""}</span>}
                        </td>
                      )}
                    </tr>
                  );
                })}
                <tr className="border-t border-line">
                  <td className="py-2">
                    Since {r.since_date ? fmtDate(r.since_date) : "first NAV held"} <span className="text-xs text-muted">{r.since_annualised ? "a year (CAGR)" : "absolute"}</span>
                  </td>
                  <td className="num py-2 text-right font-medium"><Ret value={r.since} /></td>
                  {cat && <td />}
                  {cat && <td />}
                </tr>
              </tbody>
            </table>
          </div>
          <p className="mt-2 text-xs text-muted">
            {cat
              ? `Category: ${cat.group}, ${cat.members} growth options with NAV history held here${cat.as_of ? `, NAVs up to ${fmtDate(cat.as_of)}` : ""}. Quartile 1 is the best quarter; it needs four peers or more. `
              : ""}
            Worked out from NAVs. A dash means the history does not go back that far. For IDCW options the NAV falls when a payout is made, so these understate what an investor earned. Past performance does not guarantee future returns.
          </p>
        </Card>

        <Card
          title="Fact sheet"
          action={office ? (
            <Button small className="no-print" onClick={() => setEditing(true)}>
              <Pencil size={13} /> Edit figures
            </Button>
          ) : undefined}
        >
          <dl className="text-sm">
            {[["AMC", data.amc, null], ["AMFI code", String(data.amfi_code), null], ["ISIN", data.isin, null]].map(([label, value]) => (
              <div key={label} className="flex justify-between gap-4 border-b border-line py-2">
                <dt className="text-muted">{label}</dt>
                <dd className="text-right font-medium">{value ?? "–"}</dd>
              </div>
            ))}
            {present.map((row) => (
              <div key={row.key} className="flex justify-between gap-4 border-b border-line py-2 last:border-0">
                <dt className="text-muted">{row.label}</dt>
                <dd className="text-right">
                  <span className="font-medium">{row.show(facts)}</span>
                  {data.fact_sources[row.key] && (
                    <span className={`block text-xs ${data.fact_sources[row.key]?.source === "sample" ? "text-amber-700 dark:text-amber-300" : "text-muted"}`}>
                      {sourceText(data.fact_sources[row.key])}
                    </span>
                  )}
                </dd>
              </div>
            ))}
          </dl>
          {missing.length > 0 && (
            <p className="mt-3 text-xs text-muted">
              Not loaded yet: {missing.map((m) => m.label.toLowerCase()).join(", ")}.{" "}
              {office ? "TER and fund size load from AMFI's disclosure files (Schemes page, Fact-sheet files); you can also type any figure in." : "Your adviser can add them."}
            </p>
          )}
        </Card>
      </div>

      <div className="mb-5 grid gap-5 lg:grid-cols-2">
        <Card title="Risk">
          {risk.sd == null ? (
            <Empty>Risk needs at least twelve complete months of NAV history{risk.months ? `; ${risk.months} are held` : ""}.</Empty>
          ) : (
            <>
              <dl className="grid grid-cols-2 gap-3 text-sm">
                {[
                  ["Standard deviation", pct(risk.sd), <VsCategory key="sd" value={risk.sd} avg={cat?.risk.sd} lowerBetter />, "How much monthly returns swing, a year"],
                  ["Sharpe ratio", num(risk.sharpe), <VsCategory key="sh" value={risk.sharpe} avg={cat?.risk.sharpe} unit="" />, "Return above the risk-free rate per unit of swing"],
                  ["Sortino ratio", num(risk.sortino), <VsCategory key="so" value={risk.sortino} avg={cat?.risk.sortino} unit="" />, "Like Sharpe, counting only the falls"],
                  ["Beta", num(risk.beta), null, risk.beta != null ? `Against the category average, ${risk.beta_months} months` : "Needs twelve months shared with the category"],
                  ["Alpha", risk.alpha != null ? pct(risk.alpha) : "–", null, "Return beyond what beta explains, a year"],
                  ["Maximum drawdown", pct(risk.max_drawdown), <VsCategory key="dd" value={risk.max_drawdown} avg={cat?.risk.max_drawdown} />,
                    risk.peak_date ? `${fmtDate(risk.peak_date)} to ${fmtDate(risk.trough_date)}${risk.recovered_date ? `, back by ${fmtDate(risk.recovered_date)}` : ", not yet recovered"}` : "No fall in the window"],
                ].map(([label, value, vs, hint]) => (
                  <div key={label as string} className="rounded-xl border border-line px-3 py-2.5">
                    <dt className="text-xs text-muted">{label}</dt>
                    <dd className="num mt-0.5 text-lg font-semibold">{value}</dd>
                    {vs}
                    <p className="mt-0.5 text-xs text-muted">{hint}</p>
                  </div>
                ))}
              </dl>
              <p className="mt-3 text-xs text-muted">
                From {risk.months} monthly returns ({risk.from} to {risk.to}), month end to month end, risk-free rate {pct(risk.risk_free, 1)} a year.
                {cat ? " The category figures are the average of its members." : ""}
              </p>
            </>
          )}
        </Card>

        <Card title="SIP returns">
          {data.sip.every((s) => s.xirr == null) ? (
            <Empty>A SIP return needs at least a year of NAV history.</Empty>
          ) : (
            <>
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead>
                    <tr className="text-left text-xs text-muted">
                      <th className="pb-2 font-medium">Monthly SIP of {inr(data.sip[0].amount)}</th>
                      <th className="pb-2 text-right font-medium">Invested</th>
                      <th className="pb-2 text-right font-medium">Worth now</th>
                      <th className="pb-2 text-right font-medium">XIRR</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.sip.map((s) => (
                      <tr key={s.months} className="border-t border-line">
                        <td className="py-2">{s.months / 12} {s.months === 12 ? "year" : "years"}</td>
                        <td className="num py-2 text-right">{inr(s.invested)}</td>
                        <td className="num py-2 text-right">{inr(s.value)}</td>
                        <td className="num py-2 text-right font-medium"><Ret value={s.xirr} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="mt-2 text-xs text-muted">One instalment a month, valued at the latest NAV held. XIRR is the yearly return on money that went in at different times.</p>
            </>
          )}
        </Card>
      </div>

      <Card title="Rolling returns" className="mb-5">
        <Tabs tabs={ROLL_TABS} value={roll} onChange={setRoll} />
        {!rolling || rolling.count === 0 ? (
          <Empty>The history held is shorter than {roll} {roll === "1" ? "year" : "years"}, so there is no rolling return to show.</Empty>
        ) : (
          <>
            <div className="mb-3 grid grid-cols-2 gap-2 text-sm sm:grid-cols-5">
              {[["Lowest", rolling.min], ["Median", rolling.median], ["Average", rolling.mean], ["Highest", rolling.max]].map(([label, v]) => (
                <div key={label as string} className="rounded-xl border border-line px-3 py-2">
                  <div className="text-xs text-muted">{label}</div>
                  <div className="num font-semibold"><Ret value={v as number | null} /></div>
                </div>
              ))}
              <div className="rounded-xl border border-line px-3 py-2">
                <div className="text-xs text-muted">Periods above zero</div>
                <div className="num font-semibold">{pct(rolling.positive_pct, 1)}</div>
              </div>
            </div>
            <Lines data={rollChart} x="date" series={[{ key: "value", label: `${roll}-year return %` }]} height={220} />
            <p className="mt-2 text-xs text-muted">
              Every {roll}-year holding period ending on a NAV day from {fmtDate(rolling.from)} to {fmtDate(rolling.to)} ({rolling.count.toLocaleString("en-IN")} periods)
              {roll === "1" ? ", as plain change" : ", as a yearly return (CAGR)"}. The chart is the return of the period ending on each date.
            </p>
          </>
        )}
      </Card>

      <Card
        title="Holdings"
        action={
          office ? (
            <span className="no-print flex gap-2">
              <input
                ref={file}
                type="file"
                accept=".csv,text/csv,.xls,.xlsx,application/vnd.ms-excel,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                className="hidden"
                aria-label="Holdings file"
                onChange={(e) => e.target.files?.[0] && pickFile(e.target.files[0])}
              />
              <Button small onClick={() => file.current?.click()} disabled={put.isPending || look.isPending}>
                <Upload size={13} /> {put.isPending || look.isPending ? "Reading…" : "Upload file"}
              </Button>
              {data.holdings.length > 0 && (
                <Button
                  small
                  variant="danger"
                  aria-label="Remove holdings"
                  disabled={clear.isPending}
                  onClick={async () =>
                    (await confirm({ title: "Remove these holdings?", message: "Overlap and this page will have no holdings for this scheme until a new file is loaded.", confirmLabel: "Remove", danger: true })) && clear.mutate()
                  }
                >
                  <Trash2 size={13} />
                </Button>
              )}
            </span>
          ) : undefined
        }
      >
        <ErrorNote error={put.error ?? look.error ?? clear.error ?? notFound} />
        {data.holdings.length ? (
          <>
            <p className="mb-3 text-xs text-muted">
              {data.holdings_source
                ? `From ${data.holdings_source.kind === "amc_file" ? "the fund house's monthly portfolio file" : "your office's CSV"}${data.holdings_source.file_name ? ` (${data.holdings_source.file_name}${data.holdings_source.sheet ? `, sheet ${data.holdings_source.sheet}` : ""})` : ""}${data.holdings_source.as_of ? `, portfolio as on ${fmtDate(data.holdings_source.as_of)}` : ""}; loaded ${fmtDate(data.holdings_source.uploaded_at)}.`
                : "Loaded by your office."}{" "}
              Check them against the fund house’s latest disclosure.
            </p>
            <DataTable rows={data.holdings} columns={holdingColumns} rowKey={(h) => h.id} initialSort={{ key: "weight", desc: true }} />
          </>
        ) : (
          <Empty>
            No holdings are loaded for this scheme.
            {office && " Upload the fund house's monthly portfolio file (XLS or XLSX), or a CSV with name, sector, weight % and, if you have it, ISIN. A new file replaces the old holdings."}
          </Empty>
        )}
      </Card>

      {editing && <FactsForm detail={data} onClose={() => setEditing(false)} onSaved={refresh} />}

      <Modal title="Pick the scheme's sheet" open={!!preview} onClose={() => setPreview(null)} wide>
        {preview && (
          <>
            <ErrorNote error={put.error} />
            <p className="mb-3 text-sm text-muted">
              {preview.data.picked ? "This sheet looks like this scheme. Check it, or pick another." : "This file has a sheet for each of several schemes. Pick the one for this scheme."}
            </p>
            <ul className="max-h-80 divide-y divide-line overflow-y-auto rounded-xl border border-line">
              {preview.data.sheets.map((s) => (
                <li key={s.sheet}>
                  <label className="flex cursor-pointer items-start gap-3 px-3 py-2.5 text-sm hover:bg-surface-2">
                    <input type="radio" name="sheet" className="mt-1" checked={preview.sheet === s.sheet} onChange={() => setPreview({ ...preview, sheet: s.sheet })} />
                    <span className="min-w-0">
                      <span className="font-medium">{s.sheet}</span>
                      {s.title && <span className="block truncate text-xs text-muted">{s.title}</span>}
                      <span className="block text-xs text-muted">
                        {s.holdings} holdings, {pct(s.total_weight)} of net assets{s.as_of ? `, as on ${fmtDate(s.as_of)}` : ""}
                      </span>
                    </span>
                  </label>
                </li>
              ))}
            </ul>
            <div className="mt-4 flex justify-end gap-2">
              <Button onClick={() => setPreview(null)}>Cancel</Button>
              <Button variant="primary" disabled={put.isPending} onClick={() => put.mutate({ f: preview.file, sheet: preview.sheet })}>
                {put.isPending ? "Loading…" : "Load holdings"}
              </Button>
            </div>
          </>
        )}
      </Modal>
      {dialog}
    </>
  );
}

const FORM_FIELDS: { key: FactKey; label: string; hint?: string; type?: string }[] = [
  { key: "expense_ratio", label: "Expense ratio (%)", type: "number" },
  { key: "aum_cr", label: "Fund size (₹ crore)", type: "number" },
  { key: "benchmark", label: "Benchmark" },
  { key: "fund_manager", label: "Fund manager" },
  { key: "riskometer", label: "Riskometer" },
  { key: "min_purchase", label: "Minimum purchase (₹)", type: "number" },
  { key: "min_sip", label: "Minimum SIP (₹)", type: "number" },
  { key: "exit_load", label: "Exit load", hint: "For example: 1% if redeemed within 1 year" },
  { key: "launch_date", label: "Launch date", type: "date" },
];

/** The office's own figures: they win over loaded ones for this office only; an emptied field shows the loaded figure again. */
function FactsForm({ detail, onClose, onSaved }: { detail: Detail; onClose: () => void; onSaved: () => void }) {
  const { confirm, dialog } = useConfirm();
  const own = detail.own_facts;
  const start = useMemo(
    () => Object.fromEntries(FORM_FIELDS.map((f) => [f.key, own?.[f.key] != null ? String(own[f.key]) : ""])) as Record<FactKey, string>,
    [own],
  );
  const [form, setForm] = useState(start);
  const changed = FORM_FIELDS.filter((f) => form[f.key].trim() !== start[f.key]);
  const save = useMutation({
    mutationFn: () => api.patch(`/research/schemes/${detail.id}/facts`, Object.fromEntries(changed.map((f) => [f.key, form[f.key].trim() || null]))),
    onSuccess: () => {
      onSaved();
      onClose();
    },
    meta: { toast: "Figures saved" },
  });
  const reset = useMutation({
    mutationFn: () => api.del(`/research/schemes/${detail.id}/facts`),
    onSuccess: () => {
      onSaved();
      onClose();
    },
    meta: { toast: "Your figures removed" },
  });
  const loaded = (key: FactKey) => {
    const src = detail.fact_sources[key];
    if (!src || src.source === "manual") return undefined;
    const row = FACT_ROWS.find((r) => r.key === key);
    return row?.show(detail.fact_sheet) ? `${row.show(detail.fact_sheet)} (${src.label})` : undefined;
  };

  return (
    <Modal title="Fact-sheet figures" open onClose={onClose} wide>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          save.mutate();
        }}
      >
        <ErrorNote error={save.error ?? reset.error} />
        <p className="mb-3 text-sm text-muted">
          What you type here is shown to your office and your clients in place of the loaded figure. Leave a field empty to show the loaded figure.
        </p>
        <div className="grid gap-3 sm:grid-cols-2">
          {FORM_FIELDS.map((f) =>
            f.key === "riskometer" ? (
              <Field key={f.key} label={f.label} hint={loaded(f.key) ? `Loaded: ${loaded(f.key)}` : undefined}>
                <Select value={form.riskometer} onChange={(e) => setForm({ ...form, riskometer: e.target.value })} options={[{ value: "", label: "Not set" }, ...RISKOMETER]} />
              </Field>
            ) : (
              <Field key={f.key} label={f.label} hint={loaded(f.key) ? `Loaded: ${loaded(f.key)}` : f.hint}>
                <Input type={f.type ?? "text"} step={f.type === "number" ? "0.01" : undefined} min={f.type === "number" ? 0 : undefined} value={form[f.key]} onChange={(e) => setForm({ ...form, [f.key]: e.target.value })} />
              </Field>
            ),
          )}
        </div>
        <div className="mt-4 flex flex-col-reverse gap-2 lg:flex-row lg:justify-between">
          {own ? (
            <Button
              type="button"
              variant="danger"
              disabled={reset.isPending}
              onClick={async () =>
                (await confirm({ title: "Remove all your figures for this scheme?", message: "The loaded figures show again, where there are any.", confirmLabel: "Remove", danger: true })) && reset.mutate()
              }
            >
              Remove my figures
            </Button>
          ) : (
            <span />
          )}
          <div className="flex flex-col-reverse gap-2 lg:flex-row">
            <Button type="button" onClick={onClose}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending || !changed.length}>{save.isPending ? "Saving…" : "Save"}</Button>
          </div>
        </div>
      </form>
      {dialog}
    </Modal>
  );
}
