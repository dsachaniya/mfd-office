"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ArrowRight, Check, Circle } from "lucide-react";
import { motion } from "motion/react";
import Link from "next/link";
import { Button, Card, ErrorNote, Loading, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { motion as tokens } from "@/lib/tokens";

type Item = { key: string; label: string; description: string; href: string; done: boolean; skipped: boolean };
type Checklist = { firm: string; items: Item[]; complete: number; total: number; trial_ends_at: string | null; can_skip: boolean };

/** The new office's set-up checklist: each step ticks itself when the work is done. */
export default function OnboardingPage() {
  const client = useQueryClient();
  const { data, error, isLoading } = useQuery({ queryKey: ["onboarding"], queryFn: () => api.get<Checklist>("/onboarding") });
  const skip = useMutation({
    mutationFn: ({ key, on }: { key: string; on: boolean }) =>
      on ? api.put<Checklist>(`/onboarding/${key}/skip`) : api.del<Checklist>(`/onboarding/${key}/skip`),
    onSuccess: (next) => client.setQueryData(["onboarding"], next),
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  const share = data.total ? data.complete / data.total : 0;
  const next = data.items.find((i) => !i.done && !i.skipped);
  const hint = `These steps get ${data.firm} ready for your investors.`;
  return (
    <>
      <PageHeader title="Set up your office" hint={data.trial_ends_at ? `Your free trial runs until ${fmtDate(data.trial_ends_at)}. ${hint}` : hint} />
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
          <span className="font-medium">{data.complete === data.total ? "All done" : `${data.complete} of ${data.total} done`}</span>
          {next && (
            <Link href={next.href} className="inline-flex items-center gap-1 font-medium text-brand hover:underline">
              Next: {next.label} <ArrowRight size={14} />
            </Link>
          )}
        </div>
        <div className="mt-3 h-2 overflow-hidden rounded-full bg-surface-2">
          <motion.div className="h-full rounded-full bg-brand" initial={{ width: 0 }} animate={{ width: `${share * 100}%` }}
            transition={{ duration: 0.4, ease: tokens.easeOut }} />
        </div>
      </Card>
      <div className="mt-4">
        <ErrorNote error={skip.error} />
      </div>
      <ol className="space-y-2">
        {data.items.map((item) => (
          <li key={item.key} className="flex items-start gap-3 rounded-2xl border border-line bg-surface p-4 shadow-card">
            <span
              className={clsx(
                "mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full",
                item.done ? "bg-gain text-white" : item.skipped ? "bg-surface-2 text-muted" : "border border-line text-muted",
              )}
            >
              {item.done ? <Check size={14} /> : <Circle size={8} className={item.skipped ? "opacity-0" : "opacity-40"} />}
            </span>
            <div className="min-w-0 flex-1">
              <div className={clsx("font-medium", (item.done || item.skipped) && "text-muted", item.skipped && "line-through")}>{item.label}</div>
              <p className="mt-0.5 text-sm text-muted">{item.description}</p>
            </div>
            {!item.done && (
              <div className="flex shrink-0 flex-col items-end gap-1.5 sm:flex-row sm:items-center">
                <Link href={item.href} className="inline-flex h-9 items-center rounded-xl border border-line px-3 text-xs font-medium hover:border-brand/40 lg:h-8">
                  {item.skipped ? "Open" : "Start"}
                </Link>
                {data.can_skip && (
                  <Button small variant="ghost" disabled={skip.isPending} onClick={() => skip.mutate({ key: item.key, on: !item.skipped })}>
                    {item.skipped ? "Undo skip" : "Skip"}
                  </Button>
                )}
              </div>
            )}
          </li>
        ))}
      </ol>
    </>
  );
}
