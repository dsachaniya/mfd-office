"use client";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { useEffect, useMemo, useState } from "react";
import { Trend } from "@/components/charts";
import { Button, Card, ErrorNote, Field, Input, Notice, PageHeader, Select, Skeleton, Stat, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import * as calc from "@/lib/calc";
import { inr, inrShort, pct } from "@/lib/format";

/* ------------------------------------------------------------ small pieces */

export type FieldDef = { key: string; label: string; value: number; suffix?: string; step?: number; hint?: string };

/** Number inputs kept as text so a field can be cleared while typing; read them with `n`. */
export function useFields(defs: FieldDef[], initial?: Partial<Record<string, number>>) {
  const [text, setText] = useState<Record<string, string>>(() => Object.fromEntries(defs.map((d) => [d.key, String(initial?.[d.key] ?? d.value)])));
  const n = useMemo(() => Object.fromEntries(defs.map((d) => [d.key, calc.clean(text[d.key])])) as Record<string, number>, [defs, text]);
  const inputs = (
    <div className="grid grid-cols-2 gap-3">
      {defs.map((d) => (
        <Field key={d.key} label={d.suffix ? `${d.label} (${d.suffix})` : d.label} hint={d.hint}>
          <Input
            type="number"
            inputMode="decimal"
            min={0}
            step={d.step ?? "any"}
            value={text[d.key]}
            onChange={(e) => setText((t) => ({ ...t, [d.key]: e.target.value }))}
          />
        </Field>
      ))}
    </div>
  );
  return { n, inputs };
}

function Layout({ inputs, assumption, children }: { inputs: React.ReactNode; assumption: string; children: React.ReactNode }) {
  return (
    <div className="grid gap-4 lg:grid-cols-5">
      <Card title="Your numbers" className="lg:col-span-2">
        {inputs}
        <p className="mt-4 text-xs text-muted">{assumption}</p>
      </Card>
      <div className="lg:col-span-3">{children}</div>
    </div>
  );
}

function Results({ children }: { children: React.ReactNode }) {
  return <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-3">{children}</div>;
}

const NOT_A_PROMISE = "This is an illustration, not a promise: mutual fund returns are not guaranteed.";
const money = (x: number | null) => (x == null ? "–" : inr(Math.round(x)));
const yearsText = (months: number) => (months % 12 ? `${Math.floor(months / 12)} yr ${months % 12} mo` : `${months / 12} yr`);

/* ------------------------------------------------------------ calculators */

const SIP_FIELDS: FieldDef[] = [
  { key: "monthly", label: "Monthly SIP", value: 10000, suffix: "₹", step: 500 },
  { key: "years", label: "For how long", value: 15, suffix: "years" },
  { key: "ret", label: "Expected return", value: 12, suffix: "% a year", step: 0.5 },
  { key: "step", label: "Yearly step-up", value: 0, suffix: "%", step: 1, hint: "Raise the SIP by this much every year; 0 for none" },
];

function SipCalc() {
  const { n, inputs } = useFields(SIP_FIELDS);
  const r = useMemo(() => calc.sip(n.monthly, n.years, n.ret, n.step), [n]);
  return (
    <Layout
      inputs={inputs}
      assumption={`Instalments go in at the start of each month and grow monthly at one twelfth of the yearly return, assumed constant. ${NOT_A_PROMISE}`}
    >
      <Results>
        <Stat label="You invest" value={money(r.invested)} />
        <Stat label="Value at the end" value={money(r.value)} sub={inrShort(r.value)} />
        <Stat label="Gain" value={money(r.gain)} tone="text-gain" sub={r.invested ? `${(r.value / r.invested).toFixed(2)} times the money put in` : undefined} />
      </Results>
      <GrowthChart series={r.series} />
    </Layout>
  );
}

function GrowthChart({ series }: { series: { year: number; invested: number; value: number }[] }) {
  if (series.length < 2) return null;
  return (
    <Card title="Growth, year by year">
      <Trend
        data={series.map((p) => ({ ...p, label: `Yr ${p.year}` }))}
        x="label"
        series={[{ key: "value", label: "Value" }, { key: "invested", label: "Invested", color: "#64748b" }]}
      />
    </Card>
  );
}

const LUMPSUM_FIELDS: FieldDef[] = [
  { key: "amount", label: "Amount invested", value: 500000, suffix: "₹", step: 10000 },
  { key: "years", label: "For how long", value: 10, suffix: "years" },
  { key: "ret", label: "Expected return", value: 12, suffix: "% a year", step: 0.5 },
];

function LumpsumCalc() {
  const { n, inputs } = useFields(LUMPSUM_FIELDS);
  const r = useMemo(() => calc.lumpsum(n.amount, n.years, n.ret), [n]);
  return (
    <Layout inputs={inputs} assumption={`The money grows monthly at one twelfth of the yearly return, assumed constant. ${NOT_A_PROMISE}`}>
      <Results>
        <Stat label="You invest" value={money(r.invested)} />
        <Stat label="Value at the end" value={money(r.value)} sub={inrShort(r.value)} />
        <Stat label="Gain" value={money(r.gain)} tone="text-gain" sub={r.invested ? `${(r.value / r.invested).toFixed(2)} times the money put in` : undefined} />
      </Results>
      <GrowthChart series={r.series} />
    </Layout>
  );
}

const EMI_FIELDS: FieldDef[] = [
  { key: "loan", label: "Loan amount", value: 5000000, suffix: "₹", step: 50000 },
  { key: "rate", label: "Interest rate", value: 8.5, suffix: "% a year", step: 0.05 },
  { key: "years", label: "Tenure", value: 20, suffix: "years" },
];

function EmiCalc() {
  const { n, inputs } = useFields(EMI_FIELDS);
  const r = useMemo(() => calc.loan(n.loan, n.rate, n.years), [n]);
  return (
    <Layout
      inputs={inputs}
      assumption="Reducing balance, interest charged monthly, EMI paid at the end of each month, rate assumed fixed for the whole tenure. Fees and insurance are not included."
    >
      <Results>
        <Stat label="EMI" value={money(r.emi)} sub={`${r.months} instalments`} />
        <Stat label="Total interest" value={money(r.interest)} tone="text-loss" sub={n.loan ? `${((r.interest / n.loan) * 100).toFixed(0)}% of the loan` : undefined} />
        <Stat label="Total you pay" value={money(r.total)} />
      </Results>
      {r.years.length > 0 && (
        <Card title="Repayment, year by year">
          <div className="max-h-96 overflow-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-line text-left text-xs text-muted">
                  <th className="py-2 font-medium">Year</th>
                  <th className="py-2 text-right font-medium">Principal</th>
                  <th className="py-2 text-right font-medium">Interest</th>
                  <th className="py-2 text-right font-medium">Paid</th>
                  <th className="py-2 text-right font-medium">Balance left</th>
                </tr>
              </thead>
              <tbody>
                {r.years.map((y) => (
                  <tr key={y.year} className="border-b border-line last:border-0">
                    <td className="py-1.5">{y.year}</td>
                    <td className="num py-1.5 text-right">{money(y.principal)}</td>
                    <td className="num py-1.5 text-right">{money(y.interest)}</td>
                    <td className="num py-1.5 text-right">{money(y.paid)}</td>
                    <td className="num py-1.5 text-right">{money(y.balance)}</td>
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr className="border-t border-line font-semibold">
                  <td className="py-2">Total</td>
                  <td className="num py-2 text-right">{money(r.total - r.interest)}</td>
                  <td className="num py-2 text-right">{money(r.interest)}</td>
                  <td className="num py-2 text-right">{money(r.total)}</td>
                  <td />
                </tr>
              </tfoot>
            </table>
          </div>
        </Card>
      )}
    </Layout>
  );
}

const TARGET_FIELDS: FieldDef[] = [
  { key: "target", label: "Target corpus", value: 10000000, suffix: "₹", step: 100000 },
  { key: "years", label: "In how many years", value: 15, suffix: "years" },
  { key: "ret", label: "Expected return", value: 12, suffix: "% a year", step: 0.5 },
];

function TargetCalc() {
  const { n, inputs } = useFields(TARGET_FIELDS);
  const months = calc.toMonths(n.years);
  const sipNeeded = calc.requiredSip(n.target, n.ret, months);
  const lump = calc.requiredLumpsum(n.target, n.ret, months);
  return (
    <Layout
      inputs={inputs}
      assumption={`Either route alone reaches the target: a SIP paid at the start of each month, or one investment today; both grow monthly at a constant return. The target is in future rupees, not adjusted for inflation. ${NOT_A_PROMISE}`}
    >
      <Results>
        <Stat label="Monthly SIP needed" value={money(sipNeeded)} sub={sipNeeded == null ? "No time left for a SIP" : `You put in ${inrShort(sipNeeded * months)}`} />
        <Stat label="Or one lump sum today" value={money(lump)} />
        <Stat label="Target" value={inrShort(n.target)} sub={`in ${yearsText(months)}`} />
      </Results>
    </Layout>
  );
}

type PlannerPreset = { cost: number; years: number; inflation: number; ret: number; costLabel: string; note: string };

const PLANNERS: Record<string, PlannerPreset> = {
  education: { cost: 2500000, years: 12, inflation: 9, ret: 12, costLabel: "Cost of the course today", note: "Education costs have been rising faster than prices in general, so the default inflation is higher." },
  marriage: { cost: 2500000, years: 15, inflation: 7, ret: 12, costLabel: "Cost of the wedding today", note: "" },
  house: { cost: 2000000, years: 7, inflation: 6, ret: 10, costLabel: "Down payment at today's prices", note: "Put in the down payment you want to save for; use the EMI calculator for the loan." },
  car: { cost: 1200000, years: 4, inflation: 5, ret: 8, costLabel: "Price of the vehicle today", note: "A short horizon, so the default return is that of a lower-risk fund." },
  travel: { cost: 500000, years: 2, inflation: 6, ret: 7, costLabel: "Cost of the trip today", note: "A short horizon, so the default return is that of a lower-risk fund." },
};

function PlannerCalc({ kind }: { kind: keyof typeof PLANNERS }) {
  const p = PLANNERS[kind];
  const defs = useMemo<FieldDef[]>(
    () => [
      { key: "cost", label: p.costLabel, value: p.cost, suffix: "₹", step: 50000 },
      { key: "years", label: "Years away", value: p.years, suffix: "years" },
      { key: "inflation", label: "Inflation", value: p.inflation, suffix: "% a year", step: 0.5 },
      { key: "ret", label: "Expected return", value: p.ret, suffix: "% a year", step: 0.5 },
      { key: "savings", label: "Already saved for this", value: 0, suffix: "₹", step: 10000 },
    ],
    [p],
  );
  const { n, inputs } = useFields(defs);
  const r = useMemo(() => calc.plan(n.cost, n.years, n.inflation, n.ret, n.savings), [n]);
  return (
    <Layout
      inputs={inputs}
      assumption={`The cost rises with inflation once a year; savings and SIPs grow monthly at a constant return, SIP paid at the start of each month. ${p.note} ${NOT_A_PROMISE}`}
    >
      <Results>
        <Stat label="Cost when you need it" value={money(r.futureCost)} sub={`in ${yearsText(r.months)}; ${inrShort(n.cost)} today`} />
        <Stat label="Your savings grow to" value={money(r.savingsFuture)} sub={r.gap > 0 ? `${inrShort(r.gap)} still to find` : "Enough already"} />
        <Stat label="Monthly SIP needed" value={money(r.sip)} tone="text-brand" sub={r.sip == null ? "No time left for a SIP" : undefined} />
        <Stat label="Or one lump sum today" value={money(r.lumpsum)} />
      </Results>
    </Layout>
  );
}

/* ------------------------------------------------------------ calculators worked out by the API */

/** One calculator's answer from /planning/calc/<name>, asked for a moment after the typing stops. */
export function useCalc<T>(name: string, params: Record<string, number | string>) {
  const key = JSON.stringify(params);
  const [settled, setSettled] = useState(key);
  useEffect(() => {
    const t = setTimeout(() => setSettled(key), 250);
    return () => clearTimeout(t);
  }, [key]);
  return useQuery({
    queryKey: ["calc", name, settled],
    queryFn: () => api.get<T>(`/planning/calc/${name}`, JSON.parse(settled) as Record<string, number | string>),
    staleTime: Infinity,
  });
}

/** Loading, error, or the answer; the last answer stays on screen while a new one is worked out. */
function Answer<T>({ q, children }: { q: { data?: T; error: unknown; isLoading: boolean }; children: (data: T) => React.ReactNode }) {
  if (q.error) return <ErrorNote error={q.error} />;
  if (q.isLoading || !q.data) return <Skeleton className="h-40 rounded-2xl" />;
  return <>{children(q.data)}</>;
}

type Point = { year: number; invested: number; value: number };
type StepUp = { months: number; invested: number; value: number; gain: number; flat_invested: number; flat_value: number; extra_from_stepup: number; last_instalment: number; series: (Point & { instalment: number })[] };

const STEPUP_FIELDS: FieldDef[] = [
  { key: "monthly", label: "Starting SIP", value: 10000, suffix: "₹ a month", step: 500 },
  { key: "years", label: "For how long", value: 15, suffix: "years" },
  { key: "rate", label: "Expected return", value: 12, suffix: "% a year", step: 0.5 },
  { key: "step_pct", label: "Raise it every year by", value: 10, suffix: "%", step: 1 },
  { key: "step_amount", label: "And by a fixed", value: 0, suffix: "₹", step: 500, hint: "Added to the instalment each year; 0 for none" },
];

function StepUpCalc() {
  const { n, inputs } = useFields(STEPUP_FIELDS);
  const q = useCalc<StepUp>("sip-stepup", n);
  return (
    <Layout inputs={inputs} assumption={`The instalment rises once every 12 instalments; instalments go in at the start of each month and grow monthly at a constant return. ${NOT_A_PROMISE}`}>
      <Answer q={q}>
        {(r) => (
          <>
            <Results>
              <Stat label="You invest" value={money(r.invested)} sub={`Last instalment ${inr(r.last_instalment)} a month`} />
              <Stat label="Value at the end" value={money(r.value)} sub={inrShort(r.value)} />
              <Stat label="Gain" value={money(r.gain)} tone="text-gain" />
              <Stat label="Without the step-up" value={money(r.flat_value)} sub={`${inrShort(r.flat_invested)} put in`} />
              <Stat label="The step-up adds" value={money(r.extra_from_stepup)} tone="text-brand" />
            </Results>
            <GrowthChart series={r.series} />
          </>
        )}
      </Answer>
    </Layout>
  );
}

type Delay = {
  months: number; value_now: number; invested_now: number; value_delayed: number; invested_delayed: number; cost_of_delay: number;
  cost_pct: number; catch_up_sip: number | null; table: { delay_months: number; value: number; cost: number; catch_up_sip: number | null }[];
};

const DELAY_FIELDS: FieldDef[] = [
  { key: "monthly", label: "Monthly SIP", value: 10000, suffix: "₹", step: 500 },
  { key: "years", label: "Invest until (years from now)", value: 20, suffix: "years" },
  { key: "rate", label: "Expected return", value: 12, suffix: "% a year", step: 0.5 },
  { key: "delay_months", label: "Start later by", value: 12, suffix: "months", step: 1 },
];

const delayText = (m: number) => (m === 0 ? "Start now" : m % 12 ? `${m} months later` : `${m / 12} year${m === 12 ? "" : "s"} later`);

function DelayCalc() {
  const { n, inputs } = useFields(DELAY_FIELDS);
  const q = useCalc<Delay>("sip-delay", { ...n, delay_months: Math.round(n.delay_months) });
  return (
    <Layout inputs={inputs} assumption={`Both SIPs stop on the same date; the later one simply has fewer instalments. Same return, start-of-month instalments. ${NOT_A_PROMISE}`}>
      <Answer q={q}>
        {(r) => (
          <>
            <Results>
              <Stat label="Start now" value={money(r.value_now)} sub={`${inrShort(r.invested_now)} put in`} />
              <Stat label={delayText(Math.round(n.delay_months))} value={money(r.value_delayed)} sub={`${inrShort(r.invested_delayed)} put in`} />
              <Stat label="What the wait costs" value={money(r.cost_of_delay)} tone="text-loss" sub={`${pct(r.cost_pct, 1)} of the value`} />
              <Stat label="SIP needed to catch up" value={r.catch_up_sip == null ? "–" : `${inr(r.catch_up_sip)} / mo`} sub={r.catch_up_sip == null ? "No time left to catch up" : "Started late, to reach the same value"} />
            </Results>
            <Card title="The longer the wait">
              <SimpleTable
                head={["Start", "Value at the end", "Cost of waiting", "SIP to catch up"]}
                rows={r.table.map((x) => [delayText(x.delay_months), money(x.value), x.cost ? money(x.cost) : "–", x.catch_up_sip == null ? "–" : money(x.catch_up_sip)])}
              />
            </Card>
          </>
        )}
      </Answer>
    </Layout>
  );
}

type LumpSip = { months: number; invested: number; value: number; gain: number; lumpsum_value: number; sip_value: number; sip_invested: number; series: Point[] };

const LUMPSIP_FIELDS: FieldDef[] = [
  { key: "lumpsum", label: "Invest today", value: 200000, suffix: "₹", step: 10000 },
  { key: "monthly", label: "Plus a monthly SIP", value: 10000, suffix: "₹", step: 500 },
  { key: "years", label: "For how long", value: 10, suffix: "years" },
  { key: "rate", label: "Expected return", value: 12, suffix: "% a year", step: 0.5 },
  { key: "step_pct", label: "Raise the SIP every year by", value: 0, suffix: "%", step: 1 },
];

function LumpSipCalc() {
  const { n, inputs } = useFields(LUMPSIP_FIELDS);
  const q = useCalc<LumpSip>("lumpsum-sip", n);
  return (
    <Layout inputs={inputs} assumption={`The lump sum and the SIP grow monthly at the same constant return; SIP instalments go in at the start of each month. ${NOT_A_PROMISE}`}>
      <Answer q={q}>
        {(r) => (
          <>
            <Results>
              <Stat label="You invest" value={money(r.invested)} />
              <Stat label="Value at the end" value={money(r.value)} sub={inrShort(r.value)} />
              <Stat label="Gain" value={money(r.gain)} tone="text-gain" />
              <Stat label="From the lump sum" value={money(r.lumpsum_value)} />
              <Stat label="From the SIP" value={money(r.sip_value)} sub={`${inrShort(r.sip_invested)} put in`} />
            </Results>
            <GrowthChart series={r.series} />
          </>
        )}
      </Answer>
    </Layout>
  );
}

type Stp = {
  months: number; transfers: number; transferred: number; source_left: number; target_value: number; total: number; gain: number;
  all_in_target: number; all_in_source: number; series: { year: number; source: number; target: number; total: number; transferred: number }[];
};

const STP_FIELDS: FieldDef[] = [
  { key: "lumpsum", label: "Amount parked", value: 1200000, suffix: "₹", step: 50000, hint: "Usually in a liquid or debt fund" },
  { key: "transfer", label: "Moved every month", value: 100000, suffix: "₹", step: 5000 },
  { key: "source_rate", label: "Parked fund's return", value: 6.5, suffix: "% a year", step: 0.5 },
  { key: "target_rate", label: "Receiving fund's return", value: 12, suffix: "% a year", step: 0.5, hint: "Usually an equity fund" },
  { key: "years", label: "Look at it after", value: 5, suffix: "years" },
];

function StpCalc() {
  const { n, inputs } = useFields(STP_FIELDS);
  const q = useCalc<Stp>("stp", n);
  return (
    <Layout
      inputs={inputs}
      assumption={`At the start of each month the transfer moves out of the parked fund until it is empty; both funds grow monthly at constant returns. Exit loads and tax on each transfer are not counted. ${NOT_A_PROMISE}`}
    >
      <Answer q={q}>
        {(r) => (
          <>
            <Results>
              <Stat label="Transfers" value={r.transfers} sub={`${inrShort(r.transferred)} moved`} />
              <Stat label="Receiving fund" value={money(r.target_value)} />
              <Stat label="Left in the parked fund" value={money(r.source_left)} />
              <Stat label="Total at the end" value={money(r.total)} tone="text-gain" sub={`${inrShort(r.gain)} gain`} />
              <Stat label="All in the receiving fund on day one" value={money(r.all_in_target)} sub="For comparison" />
              <Stat label="All left parked" value={money(r.all_in_source)} sub="For comparison" />
            </Results>
            {r.series.length > 1 && (
              <Card title="Both funds, year by year">
                <Trend
                  data={r.series.map((p) => ({ ...p, label: `Yr ${p.year}` }))}
                  x="label"
                  series={[{ key: "target", label: "Receiving fund" }, { key: "source", label: "Parked fund", color: "#64748b" }]}
                />
              </Card>
            )}
          </>
        )}
      </Answer>
    </Layout>
  );
}

type Swp = {
  months: number; total_withdrawn: number; end_balance: number; depleted_month: number | null; lasts_months: number;
  sustainable_withdrawal: number; capital_safe_withdrawal: number; series: { year: number; balance: number; withdrawn: number; withdrawal: number }[];
};

const SWP_FIELDS: FieldDef[] = [
  { key: "corpus", label: "Amount invested", value: 5000000, suffix: "₹", step: 100000 },
  { key: "withdrawal", label: "Withdraw every month", value: 30000, suffix: "₹", step: 1000 },
  { key: "rate", label: "Expected return", value: 8, suffix: "% a year", step: 0.5 },
  { key: "years", label: "For how long", value: 20, suffix: "years" },
  { key: "increase_pct", label: "Raise the withdrawal every year by", value: 0, suffix: "%", step: 1, hint: "To keep up with prices; 0 for none" },
];

function SwpCalc() {
  const { n, inputs } = useFields(SWP_FIELDS);
  const q = useCalc<Swp>("swp", n);
  return (
    <Layout
      inputs={inputs}
      assumption={`Withdrawals come out at the start of each month and the rest grows monthly at a constant return. Tax on each withdrawal and exit loads are not counted. ${NOT_A_PROMISE}`}
    >
      <Answer q={q}>
        {(r) => (
          <>
            <Results>
              <Stat
                label={r.depleted_month ? "The money runs out" : "The money lasts"}
                value={r.depleted_month ? `in ${yearsText(r.lasts_months)}` : `${yearsText(r.months)}+`}
                tone={r.depleted_month ? "text-loss" : "text-gain"}
                sub={r.depleted_month ? `The last withdrawal, in month ${r.depleted_month}, is only part of the amount` : "And something is left"}
              />
              <Stat label="Withdrawn in all" value={money(r.total_withdrawn)} />
              <Stat label="Left at the end" value={money(r.end_balance)} />
              <Stat label="Most you can take" value={`${inr(r.sustainable_withdrawal)} / mo`} sub={`To use it all up in ${yearsText(r.months)}${n.increase_pct ? ", rising as above" : ""}`} />
              <Stat label="Without touching the capital" value={`${inr(r.capital_safe_withdrawal)} / mo`} sub="Level, for ever, at this return" />
            </Results>
            {r.series.length > 1 && (
              <Card title="What is left, year by year">
                <Trend
                  data={r.series.map((p) => ({ ...p, label: `Yr ${p.year}` }))}
                  x="label"
                  series={[{ key: "balance", label: "Left invested" }, { key: "withdrawn", label: "Withdrawn so far", color: "#64748b" }]}
                />
              </Card>
            )}
          </>
        )}
      </Answer>
    </Layout>
  );
}

/* ------------------------------------------------------------ retirement (also used by saved plans) */

export type RetirementInputs = {
  age: number; retire_age: number; life_expectancy: number; monthly_expense: number; inflation: number; pre_return: number;
  post_return: number; existing_corpus: number; monthly_sip: number; sip_step_pct: number; other_income: number;
};

export type CashFlowRow = { age: number; phase: "saving" | "retired"; invested: number; withdrawn: number; monthly_need: number | null; balance: number };

export type RetirementResult = {
  months_to_retire: number; months_retired: number; monthly_need_today: number; monthly_need_at_retirement: number;
  corpus_needed: number; projected_corpus: number; gap: number; surplus: number; funded_pct: number;
  additional_sip: number | null; additional_stepup_sip: number | null; lumpsum_needed: number; runs_out_at_age: number | null;
  cash_flow: CashFlowRow[];
};

export const RETIREMENT_FIELDS: FieldDef[] = [
  { key: "age", label: "Age today", value: 35, suffix: "years", step: 1 },
  { key: "retire_age", label: "Retire at", value: 60, suffix: "years", step: 1 },
  { key: "life_expectancy", label: "Plan until age", value: 85, suffix: "years", step: 1 },
  { key: "monthly_expense", label: "Monthly expenses today", value: 60000, suffix: "₹", step: 5000 },
  { key: "other_income", label: "Pension or rent in retirement", value: 0, suffix: "₹ a month, today's money", step: 1000 },
  { key: "inflation", label: "Inflation", value: 6, suffix: "% a year", step: 0.5 },
  { key: "pre_return", label: "Return before retirement", value: 12, suffix: "% a year", step: 0.5 },
  { key: "post_return", label: "Return after retirement", value: 7, suffix: "% a year", step: 0.5 },
  { key: "existing_corpus", label: "Saved for retirement so far", value: 0, suffix: "₹", step: 50000 },
  { key: "monthly_sip", label: "SIP running for it", value: 0, suffix: "₹ a month", step: 1000 },
  { key: "sip_step_pct", label: "SIP raised every year by", value: 0, suffix: "%", step: 1 },
];

export const RETIREMENT_ASSUMPTIONS =
  "Expenses rise with inflation once a year until retirement, then every month at the same yearly rate; they are drawn at the start of each month " +
  "while the rest of the corpus earns the after-retirement return. Pension or rent comes off the expenses and rises with them. Savings and SIPs grow " +
  `monthly at the before-retirement return; the SIP rises once a year. Taxes are not counted. ${NOT_A_PROMISE}`;

export function RetirementFigures({ r }: { r: RetirementResult }) {
  return (
    <Results>
      <Stat label="Monthly need at retirement" value={money(r.monthly_need_at_retirement)} sub={`in ${yearsText(r.months_to_retire)}; ${inr(r.monthly_need_today)} today`} />
      <Stat label="Corpus needed" value={money(r.corpus_needed)} sub={`${inrShort(r.corpus_needed)} for ${yearsText(r.months_retired)}`} />
      <Stat label="Savings and SIPs grow to" value={money(r.projected_corpus)} sub={`${pct(r.funded_pct, 0)} of what is needed`} />
      {r.gap > 0 ? (
        <>
          <Stat label="Further SIP needed" value={r.additional_sip == null ? "–" : `${inr(r.additional_sip)} / mo`} tone="text-loss" sub={r.additional_sip == null ? "No time left for a SIP" : r.additional_stepup_sip ? `or ${inr(r.additional_stepup_sip)} / mo rising 10% a year` : undefined} />
          <Stat label="Or one lump sum today" value={money(r.lumpsum_needed)} sub={`To close a gap of ${inrShort(r.gap)}`} />
          <Stat label="As things stand the money lasts until" value={r.runs_out_at_age == null ? "–" : `age ${Math.floor(r.runs_out_at_age)}`} tone="text-loss" />
        </>
      ) : (
        <Stat label="Surplus" value={money(r.surplus)} tone="text-gain" sub="The money lasts the whole plan" />
      )}
    </Results>
  );
}

export function CashFlowChart({ r, height }: { r: RetirementResult; height?: number }) {
  if (r.cash_flow.length < 2) return null;
  return (
    <Trend
      height={height}
      data={r.cash_flow.map((x) => ({ ...x, label: `Age ${Math.round(x.age)}` }))}
      x="label"
      series={[{ key: "balance", label: "Corpus" }, { key: "withdrawn", label: "Drawn in the year", color: "#d97706" }]}
    />
  );
}

export function CashFlowTable({ r }: { r: RetirementResult }) {
  return (
    <SimpleTable
      head={["Age", "Stage", "Invested in the year", "Monthly need", "Drawn in the year", "Corpus at the year's end"]}
      rows={r.cash_flow.map((x) => [
        Math.round(x.age * 10) / 10,
        x.phase === "saving" ? "Saving" : "Retired",
        x.invested ? money(x.invested) : "–",
        x.monthly_need == null ? "–" : money(x.monthly_need),
        x.withdrawn ? money(x.withdrawn) : "–",
        money(x.balance),
      ])}
    />
  );
}

function RetirementCalc() {
  const { n, inputs } = useFields(RETIREMENT_FIELDS);
  const q = useCalc<RetirementResult>("retirement", n);
  const [table, setTable] = useState(false);
  return (
    <Layout inputs={inputs} assumption={RETIREMENT_ASSUMPTIONS}>
      <Answer q={q}>
        {(r) => (
          <>
            <RetirementFigures r={r} />
            <Card title="Cash flow, year by year" action={<Button small onClick={() => setTable((t) => !t)}>{table ? "Chart" : "Table"}</Button>}>
              {table ? <CashFlowTable r={r} /> : <CashFlowChart r={r} />}
            </Card>
          </>
        )}
      </Answer>
    </Layout>
  );
}

/* ------------------------------------------------------------ life cover */

type Insurance = {
  method: "expense" | "hlv"; expenses_value?: number; human_life_value?: number; years: number; net_income?: number;
  liabilities: number; goals: number; total_need: number; existing: number; additional_cover: number;
};

const EXPENSE_FIELDS: FieldDef[] = [
  { key: "annual_expenses", label: "Family's yearly expenses", value: 600000, suffix: "₹", step: 10000, hint: "Without the insured person's own" },
  { key: "years_of_support", label: "For how many years", value: 20, suffix: "years", step: 1 },
  { key: "inflation", label: "Inflation", value: 6, suffix: "% a year", step: 0.5 },
  { key: "return_rate", label: "Return on the payout", value: 7, suffix: "% a year", step: 0.5 },
  { key: "goals", label: "Goals still to fund", value: 0, suffix: "₹ today", step: 50000, hint: "Education, marriage …" },
  { key: "liabilities", label: "Loans outstanding", value: 0, suffix: "₹", step: 50000 },
  { key: "existing_cover", label: "Life cover already held", value: 0, suffix: "₹", step: 100000 },
  { key: "existing_investments", label: "Investments the family can use", value: 0, suffix: "₹", step: 100000 },
];

const HLV_FIELDS: FieldDef[] = [
  { key: "annual_income", label: "Yearly income", value: 1500000, suffix: "₹", step: 50000 },
  { key: "personal_expenses", label: "Own yearly spending and tax", value: 400000, suffix: "₹", step: 10000, hint: "What would stop if the person were gone" },
  { key: "age", label: "Age today", value: 35, suffix: "years", step: 1 },
  { key: "retire_age", label: "Retire at", value: 60, suffix: "years", step: 1 },
  { key: "income_growth", label: "Income growth", value: 6, suffix: "% a year", step: 0.5 },
  { key: "return_rate", label: "Discount rate", value: 7, suffix: "% a year", step: 0.5 },
  { key: "liabilities", label: "Loans outstanding", value: 0, suffix: "₹", step: 50000 },
  { key: "existing_cover", label: "Life cover already held", value: 0, suffix: "₹", step: 100000 },
  { key: "existing_investments", label: "Investments the family can use", value: 0, suffix: "₹", step: 100000 },
];

function InsuranceCalc() {
  const [method, setMethod] = useState<"expense" | "hlv">("expense");
  const expense = useFields(EXPENSE_FIELDS);
  const hlv = useFields(HLV_FIELDS);
  const current = method === "expense" ? expense : hlv;
  const q = useCalc<Insurance>("insurance", { method, ...current.n });
  return (
    <>
      <Tabs tabs={[{ value: "expense", label: "Expense method" }, { value: "hlv", label: "Human life value" }]} value={method} onChange={setMethod} />
      <Layout
        inputs={current.inputs}
        assumption={
          method === "expense"
            ? "The cover should pay the family's expenses for the years chosen: each year's spending, rising with inflation, is needed at the start of the year while the rest of the payout earns the return given. Loans and goals are added; cover and investments already there are taken off. A rough guide, not advice on a policy."
            : "Human life value: today's value of the income the family would lose until retirement, after the person's own spending and tax, rising every year and discounted at the rate given. Loans are added; cover and investments already there are taken off. A rough guide, not advice on a policy."
        }
      >
        <Answer q={q}>
          {(r) => (
            <Results>
              <Stat
                label="Further cover needed"
                value={money(r.additional_cover)}
                tone={r.additional_cover ? "text-loss" : "text-gain"}
                sub={r.additional_cover ? inrShort(r.additional_cover) : "The cover and investments in place are enough"}
              />
              <Stat label="Total need" value={money(r.total_need)} sub={`Less ${inrShort(r.existing)} already in place`} />
              {r.method === "expense" ? (
                <Stat label="Expenses, today's value" value={money(r.expenses_value ?? 0)} sub={`${r.years} years of support`} />
              ) : (
                <Stat label="Human life value" value={money(r.human_life_value ?? 0)} sub={`${r.years} working years of ${inrShort(r.net_income ?? 0)} a year`} />
              )}
              {r.liabilities > 0 && <Stat label="Loans" value={money(r.liabilities)} />}
              {r.goals > 0 && <Stat label="Goals" value={money(r.goals)} />}
            </Results>
          )}
        </Answer>
      </Layout>
    </>
  );
}

/* ------------------------------------------------------------ income tax */

type RegimeTax = {
  regime: "new" | "old"; gross_income: number; standard_deduction: number; deductions: Record<string, number>; total_deductions: number;
  taxable_income: number; slab_tax: number; rebate: number; surcharge: number; cess: number; total_tax: number; effective_rate: number;
};
type Tax = { year: string; new: RegimeTax; old: RegimeTax; better: "new" | "old" | "same"; saving: number; old_needs_more_deductions: number | null };

const TAX_FIELDS: FieldDef[] = [
  { key: "salary", label: "Gross salary", value: 1500000, suffix: "₹ a year", step: 10000 },
  { key: "other_income", label: "Other income", value: 0, suffix: "₹", step: 5000, hint: "Interest, rent after its 30% cut, taxed at slab rates" },
  { key: "age", label: "Age", value: 35, suffix: "years", step: 1 },
  { key: "employer_nps", label: "Employer's NPS", value: 0, suffix: "₹", step: 5000, hint: "80CCD(2); allowed in both" },
  { key: "hra_exemption", label: "HRA exemption", value: 0, suffix: "₹", step: 5000, hint: "Old regime only, as worked out by your employer" },
  { key: "sec_80c", label: "80C investments", value: 150000, suffix: "₹", step: 5000, hint: "ELSS, PPF, EPF, life cover …; up to 1.5 lakh counts" },
  { key: "sec_80d", label: "Health insurance (80D)", value: 25000, suffix: "₹", step: 1000 },
  { key: "nps_80ccd1b", label: "Own NPS, 80CCD(1B)", value: 0, suffix: "₹", step: 5000, hint: "Up to 50,000" },
  { key: "home_loan_interest", label: "Home loan interest", value: 0, suffix: "₹", step: 10000, hint: "Self-occupied house; up to 2 lakh" },
  { key: "professional_tax", label: "Professional tax", value: 2400, suffix: "₹", step: 100 },
  { key: "other_deductions", label: "Other deductions", value: 0, suffix: "₹", step: 5000, hint: "80E, 80G, 80TTA …" },
];

const DEDUCTION_LABELS: Record<string, string> = {
  hra_exemption: "HRA exemption", professional_tax: "Professional tax", sec_80c: "80C", sec_80d: "80D", nps_80ccd1b: "NPS 80CCD(1B)",
  home_loan_interest: "Home loan interest", other_deductions: "Other deductions", employer_nps: "Employer's NPS",
};

function TaxCalc() {
  const { n, inputs } = useFields(TAX_FIELDS);
  const [year, setYear] = useState("2025-26");
  const q = useCalc<Tax>("income-tax", { ...n, year });
  const yearPicker = (
    <Field label="Financial year" className="mb-3">
      <Select value={year} onChange={(e) => setYear(e.target.value)} options={[{ value: "2025-26", label: "2025-26" }, { value: "2026-27", label: "2026-27" }]} />
    </Field>
  );
  return (
    <Layout
      inputs={<>{yearPicker}{inputs}</>}
      assumption="An estimate for a resident individual with salary and other income taxed at slab rates. Capital gains, which have their own rates, and the finer limits of each section are left out, and the rules may have changed since this was written. Check with a tax adviser before choosing a regime."
    >
      <Notice>This is an estimate, not tax advice.</Notice>
      <Answer q={q}>
        {(r) => (
          <>
            <Results>
              <Stat label="New regime" value={money(r.new.total_tax)} sub={`${pct(r.new.effective_rate, 1)} of income`} tone={r.better === "new" ? "text-gain" : undefined} />
              <Stat label="Old regime" value={money(r.old.total_tax)} sub={`${pct(r.old.effective_rate, 1)} of income`} tone={r.better === "old" ? "text-gain" : undefined} />
              <Stat
                label={r.better === "same" ? "Both cost the same" : `The ${r.better} regime saves`}
                value={r.better === "same" ? "–" : money(r.saving)}
                tone="text-brand"
                sub={r.old_needs_more_deductions ? `The old one would need ${inr(r.old_needs_more_deductions)} more in deductions to match` : undefined}
              />
            </Results>
            <Card title="How each is worked out">
              <SimpleTable
                head={["", "New regime", "Old regime"]}
                rows={[
                  ["Gross income", money(r.new.gross_income), money(r.old.gross_income)],
                  ["Standard deduction", money(r.new.standard_deduction), money(r.old.standard_deduction)],
                  ...Object.keys({ ...r.old.deductions, ...r.new.deductions }).map((k) => [
                    DEDUCTION_LABELS[k] ?? k,
                    r.new.deductions[k] ? money(r.new.deductions[k]) : "–",
                    r.old.deductions[k] ? money(r.old.deductions[k]) : "–",
                  ]),
                  ["Taxable income", money(r.new.taxable_income), money(r.old.taxable_income)],
                  ["Tax at slab rates", money(r.new.slab_tax), money(r.old.slab_tax)],
                  ["Rebate (87A)", r.new.rebate ? money(-r.new.rebate) : "–", r.old.rebate ? money(-r.old.rebate) : "–"],
                  ["Surcharge", r.new.surcharge ? money(r.new.surcharge) : "–", r.old.surcharge ? money(r.old.surcharge) : "–"],
                  ["Health and education cess (4%)", money(r.new.cess), money(r.old.cess)],
                  ["Tax to pay", money(r.new.total_tax), money(r.old.total_tax)],
                ]}
              />
            </Card>
          </>
        )}
      </Answer>
    </Layout>
  );
}

/** A plain table: the first column left, the others right. */
function SimpleTable({ head, rows }: { head: string[]; rows: React.ReactNode[][] }) {
  return (
    <div className="max-h-[28rem] overflow-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-line text-left text-xs text-muted">
            {head.map((h, i) => (
              <th key={i} className={clsx("py-2 font-medium", i > 0 && "text-right")}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i} className="border-b border-line last:border-0">
              {row.map((cell, j) => (
                <td key={j} className={clsx("py-1.5", j > 0 && "num text-right")}>{cell}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* ------------------------------------------------------------ the page */

const GROUPS = ["Basics", "Income", "Planners", "Cover and tax"] as const;

const CALCULATORS: { key: string; label: string; group: (typeof GROUPS)[number]; render: () => React.ReactNode }[] = [
  { key: "sip", label: "SIP", group: "Basics", render: () => <SipCalc /> },
  { key: "stepup", label: "Step-up SIP", group: "Basics", render: () => <StepUpCalc /> },
  { key: "lumpsum", label: "Lumpsum", group: "Basics", render: () => <LumpsumCalc /> },
  { key: "lumpsum-sip", label: "Lumpsum + SIP", group: "Basics", render: () => <LumpSipCalc /> },
  { key: "delay", label: "Cost of delay", group: "Basics", render: () => <DelayCalc /> },
  { key: "target", label: "Target corpus", group: "Basics", render: () => <TargetCalc /> },
  { key: "emi", label: "EMI", group: "Basics", render: () => <EmiCalc /> },
  { key: "stp", label: "STP", group: "Income", render: () => <StpCalc /> },
  { key: "swp", label: "SWP", group: "Income", render: () => <SwpCalc /> },
  { key: "retirement", label: "Retirement", group: "Planners", render: () => <RetirementCalc /> },
  { key: "education", label: "Child education", group: "Planners", render: () => <PlannerCalc kind="education" /> },
  { key: "marriage", label: "Child marriage", group: "Planners", render: () => <PlannerCalc kind="marriage" /> },
  { key: "house", label: "House", group: "Planners", render: () => <PlannerCalc kind="house" /> },
  { key: "car", label: "Vehicle", group: "Planners", render: () => <PlannerCalc kind="car" /> },
  { key: "travel", label: "Vacation", group: "Planners", render: () => <PlannerCalc kind="travel" /> },
  { key: "insurance", label: "Life cover needed", group: "Cover and tax", render: () => <InsuranceCalc /> },
  { key: "tax", label: "Income tax: old or new", group: "Cover and tax", render: () => <TaxCalc /> },
];

/** All the calculators; the office and the investor portal show the same thing. */
export function Calculators() {
  const [active, setActive] = useState("sip");
  const current = CALCULATORS.find((c) => c.key === active) ?? CALCULATORS[0];
  return (
    <>
      <PageHeader title="Calculators" hint="Change any number and the answer follows. Nothing here is saved." />
      <div className="no-print mb-5 space-y-2">
        {GROUPS.map((group) => (
          <div key={group} className="flex flex-wrap items-center gap-1.5">
            <span className="w-24 text-xs text-muted">{group}</span>
            {CALCULATORS.filter((c) => c.group === group).map((c) => (
              <button
                key={c.key}
                onClick={() => setActive(c.key)}
                aria-pressed={c.key === active}
                className={clsx(
                  "rounded-lg border px-3 py-1.5 text-sm",
                  c.key === active ? "border-brand bg-brand text-white" : "border-line bg-surface text-muted hover:text-ink",
                )}
              >
                {c.label}
              </button>
            ))}
          </div>
        ))}
      </div>
      {/* keyed, so each calculator starts from its own defaults */}
      <div key={current.key}>{current.render()}</div>
    </>
  );
}
