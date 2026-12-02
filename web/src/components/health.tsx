"use client";

import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ChevronDown, ChevronRight, Info, Lock, TrendingDown, TrendingUp } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import Link from "next/link";
import { useState } from "react";
import { SplitBar } from "@/components/charts";
import { type Fit, ModelFitView, type RiskStatus, RiskStatusBadge } from "@/components/risk";
import { Card, Empty, ErrorNote, Loading, Modal } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, pct, tone } from "@/lib/format";
import { motion as tokens } from "@/lib/tokens";

type Fund = { folio_id: number; scheme_id: number; scheme: string; label: string; value: number; share: number; gain: number; abs_return: number | null; xirr: number | null; estimated: boolean };
type Flag = { level: "warn" | "info"; title: string; detail: string; funds: Fund[] };
type Part = { key: string; label: string; points: number; max: number; note: string };
export type Health =
  | { empty: true }
  | {
      empty: false; score: number; grade: string; parts: Part[]; value: number; funds: number;
      concentration: Record<"1" | "3" | "5" | "10", number>;
      market_cap: { name: string; value: number }[]; market_cap_note: string; small_mid_share: number;
      by_type: { name: string; value: number }[];
      allocation: { key: string; name: string; value: number; share: number }[];
      amcs: { name: string; value: number; share: number; funds: number }[];
      model: ModelFit | null;
      best: Fund[]; worst: Fund[]; flags: Flag[];
      xirr: { current: number | null; lifetime: number | null };
      sips_detected: { count: number; monthly: number };
      data: { nav_as_of: string | null; oldest_nav: string | null; elsewhere_last_entry: string | null; last_fetched: string | null; estimated_share: number };
    };
type ModelFit = { status: RiskStatus; profile: string | null; profile_note: string | null; valid_until: string | null; fit: Fit | null; basis: string };
type Flows = { as_on: string; value: number; invested: number; withdrawn: number; xirr: number | null; flows: { date: string; amount: number }[] };
type Who = { client_id?: number; family_id?: number; held?: string };

export function useHealth(who: Who) {
  return useQuery({ queryKey: ["health", who.client_id ?? null, who.family_id ?? null, who.held ?? null], queryFn: () => api.get<Health>("/portfolio/health", who) });
}

const gradeColor = (s: number) => (s >= 80 ? "var(--color-gain)" : s >= 65 ? "var(--color-brand)" : s >= 50 ? "#d97706" : "var(--color-loss)");

/** The score as a ring that fills in once. */
export function ScoreRing({ score, size = 132 }: { score: number; size?: number }) {
  const r = size / 2 - 9;
  const c = 2 * Math.PI * r;
  return (
    <div className="relative shrink-0" style={{ width: size, height: size }}>
      <svg width={size} height={size} className="-rotate-90">
        <circle cx={size / 2} cy={size / 2} r={r} fill="none" stroke="currentColor" strokeWidth={10} className="text-line" />
        <motion.circle
          cx={size / 2} cy={size / 2} r={r} fill="none" stroke={gradeColor(score)} strokeWidth={10} strokeLinecap="round"
          strokeDasharray={c} initial={{ strokeDashoffset: c }} animate={{ strokeDashoffset: c * (1 - score / 100) }}
          transition={{ duration: 0.9, ease: tokens.easeOut }}
        />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        <span className={`num font-semibold tracking-tight ${size < 100 ? "text-xl" : "text-3xl"}`}>{score}</span>
        {size >= 100 && <span className="text-[11px] text-muted">out of 100</span>}
      </div>
    </div>
  );
}

function Meter({ value, max = 100, color }: { value: number; max?: number; color?: string }) {
  return (
    <div className="h-1.5 w-full overflow-hidden rounded-full bg-line/70">
      <motion.div className="h-full rounded-full" style={{ background: color ?? "var(--color-brand)" }}
        initial={{ width: 0 }} animate={{ width: `${Math.min(100, (value / max) * 100)}%` }} transition={{ duration: 0.6, ease: tokens.easeOut }} />
    </div>
  );
}

function FlagCard({ flag }: { flag: Flag }) {
  const [open, setOpen] = useState(false);
  const Icon = flag.title.includes("locked") ? Lock : flag.level === "warn" ? AlertTriangle : Info;
  const color = flag.level === "warn" ? "text-amber-600 dark:text-amber-400 bg-amber-500/10" : "text-brand bg-brand/10";
  return (
    <li className="rounded-xl border border-line">
      <button type="button" onClick={() => flag.funds.length && setOpen((o) => !o)} className="flex w-full items-start gap-3 p-3 text-left" aria-expanded={open}>
        <span className={`mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg ${color}`}><Icon size={16} /></span>
        <span className="min-w-0 flex-1">
          <span className="block font-medium">{flag.title}</span>
          <span className="mt-0.5 block text-sm text-muted">{flag.detail}</span>
        </span>
        {flag.funds.length > 0 && <ChevronDown size={18} className={`mt-1.5 shrink-0 text-muted transition ${open ? "rotate-180" : ""}`} />}
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.ul initial={{ height: 0, opacity: 0 }} animate={{ height: "auto", opacity: 1 }} exit={{ height: 0, opacity: 0 }} transition={{ duration: 0.2 }}
            className="overflow-hidden border-t border-line px-3 text-sm">
            {flag.funds.map((f) => (
              <li key={`${f.folio_id}-${f.scheme_id}`} className="flex items-center justify-between gap-3 py-2">
                <span className="min-w-0 flex-1 truncate">{f.scheme}</span>
                <span className="num shrink-0 text-right">{inr(f.value)} <span className="text-xs text-muted">· {f.share}%</span></span>
              </li>
            ))}
          </motion.ul>
        )}
      </AnimatePresence>
    </li>
  );
}

function Performers({ title, funds, up }: { title: string; funds: Fund[]; up: boolean }) {
  const Icon = up ? TrendingUp : TrendingDown;
  return (
    <div>
      <div className="mb-2 flex items-center gap-1.5 text-xs font-medium text-muted"><Icon size={14} /> {title}</div>
      <ul className="space-y-2">
        {funds.map((f) => (
          <li key={`${f.folio_id}-${f.scheme_id}`} className="flex items-center justify-between gap-3 text-sm">
            <span className="min-w-0 flex-1 truncate">{f.scheme}</span>
            <span className={`num shrink-0 font-medium ${tone(f.abs_return)}`}>{pct(f.abs_return)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Score and the first thing worth a look, for the investor's home page. */
export function HealthTeaser() {
  const { data: h } = useHealth({});
  if (!h || h.empty) return null;
  const first = h.flags[0];
  return (
    <Link href="/my/analysis" className="mb-5 flex items-center gap-4 rounded-2xl border border-line bg-surface p-4 shadow-card transition hover:border-brand/40 lg:mb-6">
      <ScoreRing score={h.score} size={76} />
      <span className="min-w-0 flex-1">
        <span className="block text-xs text-muted">Portfolio health</span>
        <span className="block font-semibold" style={{ color: gradeColor(h.score) }}>{h.grade}</span>
        <span className="mt-0.5 block truncate text-sm text-muted">{first ? first.title : "No red flags"}</span>
      </span>
      <ChevronRight size={18} className="shrink-0 text-muted" />
    </Link>
  );
}

/** Every rupee in and out behind an XIRR, so anyone can check it. */
export function XirrExplainer({ who, open, onClose }: { who: Who; open: boolean; onClose: () => void }) {
  const q = useQuery({ queryKey: ["cashflows", who], queryFn: () => api.get<Flows>("/portfolio/cashflows", who), enabled: open });
  const d = q.data;
  return (
    <Modal title="How the XIRR is worked out" open={open} onClose={onClose}>
      <p className="text-sm text-muted">
        XIRR is the yearly return that makes every amount you put in grow to what you have now, with each amount counted from its own date.
        These are the amounts it uses.
      </p>
      <ErrorNote error={q.error} />
      {!d ? <Loading /> : (
        <>
          <div className="my-4 grid grid-cols-3 gap-2 text-center text-sm">
            <div className="rounded-xl bg-canvas p-2"><div className="text-xs text-muted">Put in</div><div className="num font-semibold">{inrShort(d.invested)}</div></div>
            <div className="rounded-xl bg-canvas p-2"><div className="text-xs text-muted">Taken out</div><div className="num font-semibold">{inrShort(d.withdrawn)}</div></div>
            <div className="rounded-xl bg-canvas p-2"><div className="text-xs text-muted">Worth now</div><div className="num font-semibold">{inrShort(d.value)}</div></div>
          </div>
          <div className="max-h-[45dvh] overflow-y-auto rounded-xl border border-line">
            <table className="w-full text-sm">
              <thead className="sticky top-0 bg-surface text-xs text-muted"><tr><th className="px-3 py-2 text-left font-medium">Date</th><th className="px-3 py-2 text-right font-medium">In / out</th></tr></thead>
              <tbody>
                {d.flows.map((f, i) => (
                  <tr key={i} className="odd:bg-canvas/60">
                    <td className="px-3 py-1.5">{fmtDate(f.date)}</td>
                    <td className={`num px-3 py-1.5 text-right ${f.amount < 0 ? "" : "text-gain"}`}>{f.amount < 0 ? `− ${inr(-f.amount)}` : `+ ${inr(f.amount)}`}</td>
                  </tr>
                ))}
                <tr className="border-t border-line font-medium">
                  <td className="px-3 py-2">{fmtDate(d.as_on)} (value today)</td>
                  <td className="num px-3 py-2 text-right text-gain">+ {inr(d.value)}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p className="mt-3 text-sm">Result: <span className={`num font-semibold ${tone(d.xirr)}`}>{pct(d.xirr)} a year</span></p>
        </>
      )}
    </Modal>
  );
}

/** The client's risk profile and how far their funds sit from its model portfolio. */
function ModelCard({ model }: { model: ModelFit }) {
  const title = model.profile ? `Against the ${model.profile} model` : "Risk profile";
  return (
    <Card title={title} action={<RiskStatusBadge status={model.status} />}>
      {!model.profile ? (
        <p className="text-sm text-muted">No risk profile yet. Once the questionnaire is answered, the funds are compared with the model portfolio for the profile.</p>
      ) : (
        <>
          {model.profile_note && <p className="mb-4 text-sm text-muted">{model.profile_note}{model.valid_until ? ` Review by ${fmtDate(model.valid_until)}.` : ""}</p>}
          {model.fit && <ModelFitView fit={model.fit} basis={model.basis} />}
        </>
      )}
    </Card>
  );
}

/** Tickertape-style analysis: score with workings, red flags, market cap, concentration, best and worst. */
export function HealthView({ who }: { who: Who }) {
  const { data: h, error } = useHealth(who);
  const [explain, setExplain] = useState(false);
  if (error) return <ErrorNote error={error} />;
  if (!h) return <Loading />;
  if (h.empty) return <Card><Empty>No funds to analyse yet.</Empty></Card>;

  const warns = h.flags.filter((f) => f.level === "warn").length;
  return (
    <div className="stagger space-y-4">
      <div className="grid gap-4 lg:grid-cols-[1.1fr_1fr]">
        <Card title="Portfolio health">
          <div className="flex flex-col items-center gap-5 sm:flex-row sm:items-start">
            <ScoreRing score={h.score} />
            <div className="w-full min-w-0 flex-1">
              <div className="text-lg font-semibold" style={{ color: gradeColor(h.score) }}>{h.grade}</div>
              <p className="text-sm text-muted">{h.funds} funds · {inrShort(h.value)} · {warns ? `${warns} thing${warns > 1 ? "s" : ""} to look at` : "nothing urgent"}</p>
              <ul className="mt-3 space-y-2.5">
                {h.parts.map((p) => (
                  <li key={p.key}>
                    <div className="flex items-baseline justify-between gap-2 text-sm">
                      <span>{p.label}</span>
                      <span className="num shrink-0 text-xs text-muted">{Math.round(p.points)}/{p.max}</span>
                    </div>
                    <Meter value={p.points} max={p.max} color={p.points >= p.max * 0.8 ? "var(--color-gain)" : p.points >= p.max * 0.4 ? "#d97706" : "var(--color-loss)"} />
                    <div className="mt-0.5 text-xs text-muted">{p.note}</div>
                  </li>
                ))}
              </ul>
            </div>
          </div>
        </Card>

        <Card title={h.flags.length ? "Worth a look" : "Red flags"}>
          {h.flags.length ? <ul className="space-y-2">{h.flags.map((f) => <FlagCard key={f.title} flag={f} />)}</ul> : <Empty>No red flags.</Empty>}
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Card title="Market cap (estimated)">
          <SplitBar data={h.market_cap} />
          <p className="mt-3 text-xs text-muted">{h.market_cap_note}.</p>
        </Card>
        <Card title="Concentration">
          <ul className="space-y-3">
            {(["1", "3", "5", "10"] as const).map((n) => (
              <li key={n}>
                <div className="mb-1 flex justify-between text-sm"><span>{n === "1" ? "Largest fund" : `Top ${n} funds`}</span><span className="num font-medium">{h.concentration[n]}%</span></div>
                <Meter value={h.concentration[n]} />
              </li>
            ))}
          </ul>
        </Card>
        <Card title="Returns" action={<button onClick={() => setExplain(true)} className="text-xs font-medium text-brand">How is this worked out?</button>}>
          <div className="grid grid-cols-2 gap-3">
            <div><div className="text-xs text-muted">XIRR, funds held now</div><div className={`num text-2xl font-semibold ${tone(h.xirr.current)}`}>{pct(h.xirr.current)}</div></div>
            <div><div className="text-xs text-muted">XIRR, all time</div><div className={`num text-2xl font-semibold ${tone(h.xirr.lifetime)}`}>{pct(h.xirr.lifetime)}</div></div>
          </div>
          <p className="mt-2 text-xs text-muted">All time also counts funds already sold.</p>
          {h.sips_detected.count > 0 && (
            <p className="mt-3 rounded-lg bg-canvas px-3 py-2 text-sm">{h.sips_detected.count} SIPs running, about <span className="num font-medium">{inr(h.sips_detected.monthly)}</span> a month</p>
          )}
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Mix by fund type">
          <SplitBar data={h.allocation} />
          <p className="mt-3 text-xs text-muted">Each fund counted by its SEBI category, in the groups model portfolios use.</p>
        </Card>
        <Card title="Fund houses">
          <ul className="space-y-3">
            {h.amcs.slice(0, 5).map((a) => (
              <li key={a.name}>
                <div className="mb-1 flex justify-between gap-3 text-sm">
                  <span className="min-w-0 truncate">{a.name} <span className="text-xs text-muted">· {a.funds} fund{a.funds > 1 ? "s" : ""}</span></span>
                  <span className="num shrink-0 font-medium">{a.share}%</span>
                </div>
                <Meter value={a.share} color={a.share > 50 ? "#d97706" : undefined} />
              </li>
            ))}
          </ul>
          {h.amcs.length > 5 && <p className="mt-3 text-xs text-muted">and {h.amcs.length - 5} more</p>}
        </Card>
      </div>

      {h.model && <ModelCard model={h.model} />}

      {(h.best.length > 0 || h.worst.length > 0) && (
        <Card title="Best and worst funds">
          <div className="grid gap-5 sm:grid-cols-2">
            {h.best.length > 0 && <Performers title="Best, by gain" funds={h.best} up />}
            {h.worst.length > 0 && <Performers title="Weakest, by gain" funds={h.worst} up={false} />}
          </div>
        </Card>
      )}

      <p className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
        {h.data.nav_as_of && <span>NAV as of {fmtDate(h.data.nav_as_of)}{h.data.oldest_nav && h.data.oldest_nav !== h.data.nav_as_of ? ` (oldest ${fmtDate(h.data.oldest_nav)})` : ""}</span>}
        {h.data.last_fetched && <span>Last fetched {fmtDate(h.data.last_fetched)}</span>}
        {h.data.elsewhere_last_entry && <span>Latest entry held elsewhere {fmtDate(h.data.elsewhere_last_entry)}</span>}
        {h.data.estimated_share > 0 && <span>{h.data.estimated_share}% of the value has estimated costs</span>}
      </p>
      <XirrExplainer who={who} open={explain} onClose={() => setExplain(false)} />
    </div>
  );
}
