"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowDown, ArrowUp, Plus, RotateCcw, Trash2 } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { Button, Card, ErrorNote, Field, Input } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

export type Option = { label: string; score: number };
export type Question = { key: string; text: string; options: Option[] };
export type Band = { profile: string; min: number };
export type Questionnaire = {
  title: string; questions: Question[]; bands: Band[]; review_months: number; version: number; is_default: boolean;
  updated_at: string | null; min_score: number; max_score: number; profiles: { name: string; note: string }[];
};

const range = (qs: Question[]) => {
  const ok = qs.filter((q) => q.options.length);
  return [ok.reduce((a, q) => a + Math.min(...q.options.map((o) => o.score || 0)), 0), ok.reduce((a, q) => a + Math.max(...q.options.map((o) => o.score || 0)), 0)];
};

/** Edit the firm's scored questionnaire: questions, answers with points, where each profile starts, and how often to review. */
export function QuestionnaireBuilder({ data }: { data: Questionnaire }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [title, setTitle] = useState(data.title);
  const [months, setMonths] = useState(String(data.review_months));
  const [questions, setQuestions] = useState<Question[]>(data.questions);
  const [bands, setBands] = useState<Band[]>(data.bands);
  const [lo, hi] = range(questions);

  const done = (q: Questionnaire) => {
    client.setQueryData(["risk", "questionnaire"], q);
    client.invalidateQueries({ queryKey: ["risk"] });
    setTitle(q.title); setMonths(String(q.review_months)); setQuestions(q.questions); setBands(q.bands);
  };
  const save = useMutation({
    meta: { toast: "Questionnaire saved" },
    mutationFn: () => api.put<Questionnaire>("/risk/questionnaire", { title, review_months: Number(months), questions, bands }),
    onSuccess: done,
  });
  const reset = useMutation({
    meta: { toast: "Back to the default questionnaire" },
    mutationFn: () => api.del<Questionnaire>("/risk/questionnaire"),
    onSuccess: done,
  });

  const setQ = (i: number, q: Partial<Question>) => setQuestions((all) => all.map((x, j) => (j === i ? { ...x, ...q } : x)));
  const setO = (i: number, k: number, o: Partial<Option>) => setQ(i, { options: questions[i].options.map((x, j) => (j === k ? { ...x, ...o } : x)) });
  const move = (i: number, by: number) => setQuestions((all) => {
    const next = [...all];
    const [item] = next.splice(i, 1);
    next.splice(i + by, 0, item);
    return next;
  });

  return (
    <div className="space-y-4">
      <Card title="About this questionnaire">
        <div className="grid gap-3 sm:grid-cols-[1fr_200px]">
          <Field label="Title"><Input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={160} /></Field>
          <Field label="Review every (months)" hint="A profile lapses after this and is due for review">
            <Input type="number" min={1} max={60} value={months} onChange={(e) => setMonths(e.target.value)} />
          </Field>
        </div>
        <p className="mt-3 text-xs text-muted">
          {data.is_default ? "This is the built-in questionnaire. Saving makes it your firm's own." : `Your firm's own, version ${data.version}${data.updated_at ? `, saved ${fmtDate(data.updated_at)}` : ""}.`}
          {" "}Answers already given keep the questions and points they were scored with.
        </p>
      </Card>

      {questions.map((q, i) => (
        <Card key={i} title={`Question ${i + 1}`} action={
          <div className="flex gap-1">
            <Button variant="ghost" small disabled={i === 0} onClick={() => move(i, -1)} aria-label="Move up"><ArrowUp size={14} /></Button>
            <Button variant="ghost" small disabled={i === questions.length - 1} onClick={() => move(i, 1)} aria-label="Move down"><ArrowDown size={14} /></Button>
            <Button variant="ghost" small disabled={questions.length <= 3} onClick={() => setQuestions((all) => all.filter((_, j) => j !== i))} aria-label="Remove question"><Trash2 size={14} /></Button>
          </div>
        }>
          <Input value={q.text} onChange={(e) => setQ(i, { text: e.target.value })} placeholder="The question" maxLength={300} />
          <div className="mt-3 space-y-2">
            {q.options.map((o, k) => (
              <div key={k} className="flex items-center gap-2">
                <Input value={o.label} onChange={(e) => setO(i, k, { label: e.target.value })} placeholder={`Answer ${k + 1}`} maxLength={160} className="min-w-0 flex-1" />
                <div className="w-20 shrink-0">
                  <Input type="number" min={0} max={20} value={String(o.score)} aria-label="Points"
                    onChange={(e) => setO(i, k, { score: Number(e.target.value) })} className="text-right" />
                </div>
                <Button variant="ghost" small disabled={q.options.length <= 2} aria-label="Remove answer"
                  onClick={() => setQ(i, { options: q.options.filter((_, j) => j !== k) })}><Trash2 size={14} /></Button>
              </div>
            ))}
          </div>
          <div className="mt-2 flex items-center justify-between">
            <Button small disabled={q.options.length >= 8} onClick={() => setQ(i, { options: [...q.options, { label: "", score: 0 }] })}><Plus size={14} /> Answer</Button>
            <span className="text-xs text-muted">Points per answer, 0 to 20</span>
          </div>
        </Card>
      ))}
      <Button disabled={questions.length >= 30} onClick={() => setQuestions((all) => [...all, { key: "", text: "", options: [{ label: "", score: 1 }, { label: "", score: 5 }] }])}>
        <Plus size={16} /> Add a question
      </Button>

      <Card title="Profiles by score">
        <p className="mb-3 text-sm text-muted">Scores run from <span className="num">{lo}</span> to <span className="num">{hi}</span>. Each profile starts at the score given and runs up to the next one.</p>
        <ul className="space-y-2">
          {bands.map((b, i) => {
            const next = bands[i + 1];
            return (
              <li key={b.profile} className="grid grid-cols-[1fr_96px] items-center gap-3 sm:grid-cols-[220px_96px_1fr]">
                <span className="text-sm font-medium">{b.profile}</span>
                <Input type="number" value={String(b.min)} aria-label={`${b.profile} starts at`}
                  onChange={(e) => setBands((all) => all.map((x, j) => (j === i ? { ...x, min: Number(e.target.value) } : x)))} className="text-right" />
                <span className="num col-span-2 text-xs text-muted sm:col-span-1">{b.min} to {next ? next.min - 1 : hi}</span>
              </li>
            );
          })}
        </ul>
      </Card>

      <ErrorNote error={save.error ?? reset.error} />
      <div className="flex flex-wrap justify-end gap-2">
        {!data.is_default && (
          <Button onClick={async () => (await confirm({ title: "Go back to the default questionnaire?", message: "Your own questions and bands are removed. Answers already given keep their scores.", confirmLabel: "Use the default", danger: true })) && reset.mutate()}>
            <RotateCcw size={16} /> Use the default
          </Button>
        )}
        <Button variant="primary" disabled={save.isPending} onClick={() => save.mutate()}>{save.isPending ? "Saving…" : "Save questionnaire"}</Button>
      </div>
      {dialog}
    </div>
  );
}
