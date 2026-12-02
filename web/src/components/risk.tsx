"use client";

import { motion } from "motion/react";
import { useState } from "react";
import { Badge, Button } from "@/components/ui";
import { inr, inrShort } from "@/lib/format";
import { motion as tokens } from "@/lib/tokens";

export type RiskStatus = "pending" | "link_sent" | "submitted" | "expired";
export type FitRow = {
  key: string; label: string; value: number; actual_pct: number; target_pct: number; diff_pct: number | null;
  target_value: number; change: number;
};
export type Fit = { total: number; rows: FitRow[]; drift: number | null; largest: number | null; profile: string; threshold: number; over: boolean };
export type Assessment = {
  id: number; status: string; profile: string | null; score: number | null; max_score: number | null;
  submitted_at: string | null; requested_at: string | null; filled_by: "investor" | "office" | null; valid_until: string | null;
  notes?: string | null; answers?: { question: string; answer: string; score: number }[];
};
export type AskQuestion = { key: string; text: string; options: string[] };
export type ClientRisk = {
  client_id: number; name: string; status: RiskStatus; profile: string | null; profile_text: string | null; profile_note: string | null;
  current: Assessment | null; request: Assessment | null; fit: Fit | null; basis: string;
};

export const STATUS_LABEL: Record<RiskStatus, string> = { pending: "Pending", link_sent: "Link sent", submitted: "Submitted", expired: "Expired" };
const STATUS_TONE = { pending: "amber", link_sent: "blue", submitted: "green", expired: "red" } as const;

export function RiskStatusBadge({ status }: { status: RiskStatus }) {
  return <Badge tone={STATUS_TONE[status]}>{STATUS_LABEL[status]}</Badge>;
}

const driftColor = (fit: Fit) => (fit.over ? "var(--color-loss)" : (fit.drift ?? 0) >= fit.threshold / 2 ? "#d97706" : "var(--color-gain)");

/** Actual mix against the model, bucket by bucket: a bar for what is held and a tick for the model. */
export function ModelFitView({ fit, basis }: { fit: Fit; basis?: string }) {
  if (fit.drift == null) {
    return <p className="text-sm text-muted">No funds held yet, so there is nothing to compare with the {fit.profile} model.</p>;
  }
  const scale = Math.max(100, ...fit.rows.map((r) => Math.max(r.actual_pct, r.target_pct)));
  return (
    <div>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="num text-3xl font-semibold tracking-tight" style={{ color: driftColor(fit) }}>{fit.drift.toFixed(0)}%</span>
        <span className="text-sm text-muted">
          of {inrShort(fit.total)} would have to move to match the {fit.profile} model
          {fit.over ? ` (more than the ${fit.threshold}% the firm allows)` : ` (within ${fit.threshold}%)`}
        </span>
      </div>
      <ul className="mt-4 space-y-3">
        {fit.rows.map((r) => (
          <li key={r.key}>
            <div className="flex items-baseline justify-between gap-3 text-sm">
              <span className="min-w-0 truncate">{r.label}</span>
              <span className="num shrink-0 text-xs text-muted">
                <span className="font-medium text-ink">{r.actual_pct.toFixed(0)}%</span> held · {r.target_pct.toFixed(0)}% in the model
              </span>
            </div>
            <div className="relative mt-1 h-2 w-full overflow-hidden rounded-full bg-line/70">
              <motion.div className="h-full rounded-full" style={{ background: Math.abs(r.diff_pct ?? 0) >= 5 ? "#d97706" : "var(--color-brand)" }}
                initial={{ width: 0 }} animate={{ width: `${(r.actual_pct / scale) * 100}%` }} transition={{ duration: 0.5, ease: tokens.easeOut }} />
              <span className="absolute top-[-2px] h-3 w-0.5 rounded bg-ink/70" style={{ left: `calc(${(r.target_pct / scale) * 100}% - 1px)` }} aria-hidden />
            </div>
            {Math.abs(r.change) >= 1 && (
              <div className="mt-0.5 text-xs text-muted">
                {r.change > 0 ? `Add about ${inr(r.change)}` : `About ${inr(-r.change)} more than the model`}
              </div>
            )}
          </li>
        ))}
      </ul>
      <p className="mt-3 text-xs text-muted">The dark tick marks the model&apos;s share. {basis}</p>
    </div>
  );
}

/** The questionnaire as a list of choices. Nothing is scored here: the server adds up the points. */
export function QuestionnaireForm({ questions, initial, busy, submitLabel = "Submit", onSubmit, footer }: {
  questions: AskQuestion[]; initial?: Record<string, number>; busy?: boolean; submitLabel?: string;
  onSubmit: (answers: Record<string, number>) => void; footer?: React.ReactNode;
}) {
  const [answers, setAnswers] = useState<Record<string, number>>(initial ?? {});
  const done = questions.filter((q) => answers[q.key] !== undefined).length;
  return (
    <form onSubmit={(e) => { e.preventDefault(); if (done === questions.length) onSubmit(answers); }} className="space-y-5">
      {questions.map((q, i) => (
        <fieldset key={q.key}>
          <legend className="mb-2 text-sm font-medium"><span className="num text-muted">{i + 1}.</span> {q.text}</legend>
          <div className="grid gap-1.5">
            {q.options.map((label, j) => {
              const on = answers[q.key] === j;
              return (
                <label key={j} className={`flex cursor-pointer items-start gap-2.5 rounded-xl border px-3 py-2.5 text-sm transition-colors ${on ? "border-brand bg-brand/8" : "border-line hover:border-brand/40"}`}>
                  <input type="radio" name={q.key} checked={on} onChange={() => setAnswers((a) => ({ ...a, [q.key]: j }))} className="mt-0.5 accent-brand" />
                  <span>{label}</span>
                </label>
              );
            })}
          </div>
        </fieldset>
      ))}
      {footer}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <span className="num text-xs text-muted">{done} of {questions.length} answered</span>
        <Button variant="primary" type="submit" disabled={busy || done < questions.length}>{busy ? "Saving…" : submitLabel}</Button>
      </div>
    </form>
  );
}
