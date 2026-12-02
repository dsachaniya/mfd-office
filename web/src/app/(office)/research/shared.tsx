"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Badge } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, num, pct, tone } from "@/lib/format";

export type SchemeRow = {
  id: number; amfi_code: number; name: string; amc_id: number; amc: string; category: string; sub_category: string | null;
  plan: string; option: string; isin: string | null; nav: number | null; nav_date: string | null; is_elss: boolean;
  is_closed_ended: boolean; maturity_date: string | null; tracked?: boolean;
};
export type Returns = {
  "1m": number | null; "3m": number | null; "6m": number | null; "1y": number | null; "3y": number | null; "5y": number | null;
  since: number | null; since_date: string | null; since_annualised: boolean;
};
export type PeriodKey = "1m" | "3m" | "6m" | "1y" | "3y" | "5y";
export type ReturnsRow = SchemeRow & Returns & {
  points: number; first_date: string | null; last_date: string | null;
  quartile_1y?: number | null; quartile_3y?: number | null; quartile_5y?: number | null;
};
export type FactSheet = {
  benchmark: string | null; fund_manager: string | null; expense_ratio: number | null; aum_cr: number | null; riskometer: string | null;
  min_purchase: number | null; min_sip: number | null; exit_load: string | null; launch_date: string | null;
};
export type FactKey = keyof FactSheet;
export type FactSource = { source: "amfi" | "sample" | "upload" | "manual" | "master"; label: string; as_of: string | null };
export type Range52 = { high: number | null; high_date: string | null; low: number | null; low_date: string | null };
export type Risk = {
  months: number; from: string | null; to: string | null; risk_free: number; sd: number | null; mean: number | null;
  sharpe: number | null; sortino: number | null; beta: number | null; alpha: number | null; beta_months: number;
  max_drawdown: number | null; peak_date: string | null; trough_date: string | null; recovered_date: string | null;
};
export type Rank = { rank: number; of: number; quartile: number | null };
export type CategoryView = {
  group: string; members: number; as_of: string | null; computed_at: string;
  returns: Partial<Record<PeriodKey, number | null>>; returns_n: Partial<Record<PeriodKey, number>>;
  risk: { sd?: number | null; sharpe?: number | null; sortino?: number | null; max_drawdown?: number | null; mean?: number | null };
  ranks: Partial<Record<"1y" | "3y" | "5y", Rank>>; ranked: boolean;
};
export type HistoryRequest = { status: "pending" | "done" | "failed"; requested_at: string; tried_at: string | null; done_at: string | null; error: string | null };

export const PERIODS: { key: PeriodKey; label: string; note: string }[] = [
  { key: "1m", label: "1 month", note: "absolute" },
  { key: "3m", label: "3 months", note: "absolute" },
  { key: "6m", label: "6 months", note: "absolute" },
  { key: "1y", label: "1 year", note: "absolute" },
  { key: "3y", label: "3 years", note: "a year (CAGR)" },
  { key: "5y", label: "5 years", note: "a year (CAGR)" },
];

/** Fact-sheet rows in the order they are shown, with how each is written. */
export const FACT_ROWS: { key: FactKey; label: string; show: (f: FactSheet) => string | null }[] = [
  { key: "expense_ratio", label: "Expense ratio (TER)", show: (f) => (f.expense_ratio != null ? pct(f.expense_ratio) : null) },
  { key: "aum_cr", label: "Fund size (AUM)", show: (f) => (f.aum_cr != null ? `₹${num(f.aum_cr)} Cr` : null) },
  { key: "benchmark", label: "Benchmark", show: (f) => f.benchmark },
  { key: "fund_manager", label: "Fund manager", show: (f) => f.fund_manager },
  { key: "riskometer", label: "Riskometer", show: (f) => f.riskometer },
  { key: "min_purchase", label: "Minimum purchase", show: (f) => (f.min_purchase != null ? inr(f.min_purchase) : null) },
  { key: "min_sip", label: "Minimum SIP", show: (f) => (f.min_sip != null ? inr(f.min_sip) : null) },
  { key: "exit_load", label: "Exit load", show: (f) => f.exit_load },
  { key: "launch_date", label: "Launched", show: (f) => (f.launch_date ? fmtDate(f.launch_date) : null) },
];

export function Ret({ value }: { value: number | null | undefined }) {
  return <span className={tone(value)}>{pct(value)}</span>;
}

/** Where a fact-sheet figure came from, and how old it is. */
export function sourceText(s: FactSource | undefined): string | null {
  if (!s) return null;
  if (!s.as_of) return s.label;
  const when = /^\d{4}-\d{2}-\d{2}/.test(s.as_of) ? fmtDate(s.as_of) : s.as_of;
  return `${s.label}, ${when}`;
}

const QUARTILE_TONE = { 1: "green", 2: "blue", 3: "amber", 4: "red" } as const;

/** Category quartile: 1 is the best quarter of the peer group. */
export function Quartile({ value }: { value: number | null | undefined }) {
  if (!value) return <span className="text-muted">–</span>;
  return <Badge tone={QUARTILE_TONE[value as 1 | 2 | 3 | 4]}>{`Q${value}`}</Badge>;
}

/** A number against its category average, with the gap. Higher is better unless `lowerBetter`. */
export function VsCategory({ value, avg, unit = "%", lowerBetter = false }: { value: number | null | undefined; avg: number | null | undefined; unit?: string; lowerBetter?: boolean }) {
  if (value == null || avg == null) return null;
  const gap = value - avg;
  const good = lowerBetter ? gap < 0 : gap > 0;
  return (
    <span className={`text-xs ${gap === 0 ? "text-muted" : good ? "text-gain" : "text-loss"}`}>
      {gap >= 0 ? "+" : ""}
      {num(gap)}
      {unit === "%" ? " pts" : ""} vs category
    </span>
  );
}

/** While a scheme's NAV history is queued, look again every few seconds; stop once it is held or failed. */
export const pollWhilePending = (pending: boolean) => (pending ? 5000 : false);

/** Scheme type-ahead over every plan and option (the shared picker keeps to Regular plans). */
export function SchemeFinder({ onPick, placeholder, exclude = [] }: { onPick: (s: SchemeRow) => void; placeholder?: string; exclude?: number[] }) {
  const [text, setText] = useState("");
  const [debounced, setDebounced] = useState("");
  const [plan, setPlan] = useState("");
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const t = setTimeout(() => setDebounced(text.trim()), 250);
    return () => clearTimeout(t);
  }, [text]);
  useEffect(() => {
    const close = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, []);
  const { data, isFetching } = useQuery({
    queryKey: ["research", "finder", debounced, plan],
    queryFn: () => api.get<{ rows: SchemeRow[] }>("/research/schemes", { q: debounced, plan, page_size: 30 }),
    enabled: open && debounced.length >= 2,
  });
  const rows = (data?.rows ?? []).filter((s) => !exclude.includes(s.id));
  return (
    <div ref={box} className="relative flex gap-2">
      <input
        aria-label="Find a scheme"
        value={text}
        placeholder={placeholder ?? "Type a scheme name"}
        onFocus={() => setOpen(true)}
        onChange={(e) => {
          setText(e.target.value);
          setOpen(true);
        }}
        className="h-11 w-full rounded-xl border border-line bg-surface px-3 text-sm outline-none focus:border-brand focus:ring-2 focus:ring-brand/15 lg:h-9"
      />
      <select aria-label="Plan" value={plan} onChange={(e) => setPlan(e.target.value)} className="h-11 rounded-xl border border-line bg-surface px-2 text-sm lg:h-9">
        <option value="">Any plan</option>
        <option value="Regular">Regular</option>
        <option value="Direct">Direct</option>
      </select>
      {open && debounced.length >= 2 && (
        <ul className="absolute left-0 top-12 z-30 max-h-72 w-full overflow-y-auto rounded-xl border border-line bg-surface shadow-lg lg:top-10">
          {rows.map((s) => (
            <li key={s.id}>
              <button
                type="button"
                className="block w-full px-3 py-2 text-left text-sm hover:bg-surface-2"
                onClick={() => {
                  onPick(s);
                  setText("");
                  setOpen(false);
                }}
              >
                {s.name}
                <span className="block text-xs text-muted">
                  {s.category} · {s.sub_category} · {s.plan} · {s.option} · NAV {s.nav ?? "–"}
                </span>
              </button>
            </li>
          ))}
          {!rows.length && <li className="px-3 py-2 text-sm text-muted">{isFetching ? "Searching…" : "No scheme matches"}</li>}
        </ul>
      )}
    </div>
  );
}

/** Chips for picked schemes, with a remove button each. */
export function PickedChips({ items, onRemove }: { items: { id: number; name: string }[]; onRemove: (id: number) => void }) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {items.map((s) => (
        <span key={s.id} className="inline-flex items-center gap-1 rounded-full bg-brand/10 py-1 pl-3 pr-1.5 text-xs font-medium text-brand">
          {s.name}
          <button type="button" aria-label={`Remove ${s.name}`} className="rounded-full px-1 hover:bg-brand/20" onClick={() => onRemove(s.id)}>
            ×
          </button>
        </span>
      ))}
    </div>
  );
}
