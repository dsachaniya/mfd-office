"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { useState } from "react";
import { type AskQuestion, type ClientRisk, ModelFitView, QuestionnaireForm, RiskStatusBadge } from "@/components/risk";
import { Button, Card, ErrorNote, Loading, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type Mine = ClientRisk & {
  questionnaire: { title: string; review_months: number; questions: AskQuestion[] };
  profiles: { name: string; note: string }[];
  today: string;
};

export default function MyRiskProfilePage() {
  const client = useQueryClient();
  const q = useQuery({ queryKey: ["risk", "me"], queryFn: () => api.get<Mine>("/risk/me") });
  const [answering, setAnswering] = useState(false);
  const save = useMutation({
    meta: { toast: "Thank you. Your risk profile is saved" },
    mutationFn: (answers: Record<string, number>) => api.post("/risk/me", { answers }),
    onSuccess: () => {
      setAnswering(false);
      client.invalidateQueries({ queryKey: ["risk"] });
      client.invalidateQueries({ queryKey: ["health"] });
    },
  });

  if (q.isLoading) return <Loading />;
  if (q.error || !q.data) return <ErrorNote error={q.error ?? "No data"} />;
  const d = q.data;
  const ask = answering || !d.current;
  const months = d.questionnaire.review_months;

  return (
    <>
      <PageHeader title="Risk profile" hint="How much risk suits you, and how your funds compare with the mix that fits it" />
      {ask ? (
        <Card title={d.questionnaire.title}>
          <p className="mb-5 text-sm text-muted">
            {d.status === "expired" ? "Your last answers are more than a review period old, so they may no longer fit. " : ""}
            There are no right or wrong answers. Pick what is true for you today. It takes about five minutes, and you will answer again in {months} month{months === 1 ? "" : "s"}.
          </p>
          <ErrorNote error={save.error} />
          <QuestionnaireForm questions={d.questionnaire.questions} busy={save.isPending} submitLabel="See my profile" onSubmit={(a) => save.mutate(a)} />
          {d.current && <div className="mt-3"><Button variant="ghost" onClick={() => setAnswering(false)}>Cancel</Button></div>}
        </Card>
      ) : (
        <div className="stagger space-y-4">
          <Card title="Your profile" action={<RiskStatusBadge status={d.status} />}>
            <div className="text-2xl font-semibold tracking-tight">{d.profile ?? d.current?.profile}</div>
            {d.profile_note && <p className="mt-1 text-sm text-muted">{d.profile_note}</p>}
            {d.current && (
              <p className="num mt-3 text-sm text-muted">
                Score {d.current.score} of {d.current.max_score} · answered {fmtDate(d.current.submitted_at)}
                {d.current.filled_by === "office" ? " with your adviser" : ""} · review by {fmtDate(d.current.valid_until)}
              </p>
            )}
            <div className="mt-4">
              <Button variant={d.status === "submitted" ? "outline" : "primary"} onClick={() => setAnswering(true)}>
                <RefreshCw size={16} /> {d.status === "submitted" ? "Answer again" : "Review my answers now"}
              </Button>
            </div>
          </Card>

          {d.fit && (
            <Card title={`Your funds against the ${d.fit.profile} mix`}>
              <ModelFitView fit={d.fit} basis={d.basis} />
              <p className="mt-3 text-xs text-muted">This is a comparison, not advice to buy or sell. Talk to your adviser before changing anything.</p>
            </Card>
          )}

          {d.current?.answers && (
            <Card title="Your answers">
              <ol className="space-y-2.5 text-sm">
                {d.current.answers.map((a, i) => (
                  <li key={i}><div className="text-muted">{i + 1}. {a.question}</div><div>{a.answer}</div></li>
                ))}
              </ol>
            </Card>
          )}

          <Card title="The five profiles">
            <ul className="space-y-2.5 text-sm">
              {d.profiles.map((p) => (
                <li key={p.name} className={p.name === d.profile ? "rounded-lg bg-brand/8 px-2 py-1.5" : "px-2"}>
                  <span className="font-medium">{p.name}</span> <span className="text-muted">{p.note}</span>
                </li>
              ))}
            </ul>
          </Card>
        </div>
      )}
    </>
  );
}
