"use client";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { AlertTriangle, CheckCircle2, Megaphone, XCircle } from "lucide-react";
import { Badge, Card, ErrorNote, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";

type State = "up" | "degraded" | "down";
type Component = { key: string; name: string; state: State; note: string };
type Note = {
  id: number; title: string; body: string | null; impact: "info" | "degraded" | "outage";
  created_at: string; updated_at: string; resolved_at: string | null; resolved: boolean;
};
type Status = { state: State; headline: string; checked_at: string; components: Component[]; notes: Note[] };

const STATE_LABEL: Record<State, string> = { up: "Working", degraded: "Slow or delayed", down: "Not working" };
const STATE_TONE: Record<State, "green" | "amber" | "red"> = { up: "green", degraded: "amber", down: "red" };
const IMPACT_LABEL: Record<Note["impact"], string> = { info: "Notice", degraded: "Partly affected", outage: "Not working" };
const IMPACT_TONE: Record<Note["impact"], "blue" | "amber" | "red"> = { info: "blue", degraded: "amber", outage: "red" };

function StateIcon({ state, size = 18 }: { state: State; size?: number }) {
  if (state === "up") return <CheckCircle2 size={size} className="shrink-0 text-gain" aria-hidden />;
  if (state === "degraded") return <AlertTriangle size={size} className="shrink-0 text-amber-600 dark:text-amber-300" aria-hidden />;
  return <XCircle size={size} className="shrink-0 text-loss" aria-hidden />;
}

/** 30 Nov, 21:05 on the Indian clock. */
function ist(d: string): string {
  return new Date(d).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
}

/** The public status page: no sign-in, reads /api/status every minute. */
export default function StatusPage() {
  const { data, error, isLoading, isFetching } = useQuery({
    queryKey: ["public", "status"],
    queryFn: () => api.get<Status>("/status"),
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
    retry: 2,
  });
  const open = data?.notes.filter((n) => !n.resolved) ?? [];
  const recent = data?.notes.filter((n) => n.resolved) ?? [];

  return (
    <main className="mx-auto w-full max-w-2xl px-4 py-8 sm:py-12">
      <header className="mb-6">
        <div className="text-sm font-medium text-muted">MFD Office</div>
        <h1 className="text-[22px] font-semibold tracking-tight lg:text-2xl">Service status</h1>
      </header>

      {isLoading && (
        <div aria-busy="true" aria-label="Loading" className="space-y-3">
          <Skeleton className="h-20 rounded-2xl" />
          <Skeleton className="h-72 rounded-2xl" />
        </div>
      )}
      {error && !data && <ErrorNote error="The status could not be loaded. The service may be down; try again in a minute." />}

      {data && (
        <>
          <div
            role="status"
            className={clsx(
              "mb-5 flex items-center gap-3 rounded-2xl border px-4 py-4 sm:px-5",
              data.state === "up" && "border-gain/25 bg-gain/10",
              data.state === "degraded" && "border-amber-500/25 bg-amber-500/10 text-amber-900 dark:text-amber-100",
              data.state === "down" && "border-loss/25 bg-loss/10",
            )}
          >
            <StateIcon state={data.state} size={24} />
            <div className="min-w-0">
              <div className="text-base font-semibold">{data.headline}</div>
              <div className="text-xs text-muted">
                Checked {ist(data.checked_at)} IST{isFetching ? " · checking again…" : ""}
              </div>
            </div>
          </div>

          {open.length > 0 && (
            <div className="mb-5 space-y-3">
              {open.map((n) => (
                <NoteCard key={n.id} note={n} />
              ))}
            </div>
          )}

          <Card title="Parts of the service" className="mb-5">
            <ul className="-my-2 divide-y divide-line">
              {data.components.map((c) => (
                <li key={c.key} className="flex items-center gap-3 py-3">
                  <StateIcon state={c.state} />
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-medium">{c.name}</div>
                    <div className="text-xs text-muted">{c.note}</div>
                  </div>
                  <Badge tone={STATE_TONE[c.state]}>{STATE_LABEL[c.state]}</Badge>
                </li>
              ))}
            </ul>
          </Card>

          {recent.length > 0 && (
            <Card title="Resolved in the last week">
              <div className="space-y-4">
                {recent.map((n) => (
                  <div key={n.id}>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium">{n.title}</span>
                      <Badge tone="grey">resolved</Badge>
                    </div>
                    {n.body && <p className="mt-1 whitespace-pre-line text-sm text-muted">{n.body}</p>}
                    <div className="mt-1 text-xs text-muted">
                      {ist(n.created_at)} to {ist(n.resolved_at ?? n.updated_at)} IST
                    </div>
                  </div>
                ))}
              </div>
            </Card>
          )}

          <p className="mt-6 text-center text-xs text-muted">This page refreshes itself every minute.</p>
        </>
      )}
    </main>
  );
}

function NoteCard({ note }: { note: Note }) {
  return (
    <section className="rounded-2xl border border-line bg-surface px-4 py-3.5 shadow-card sm:px-5">
      <div className="flex flex-wrap items-center gap-2">
        <Megaphone size={16} className="shrink-0 text-muted" aria-hidden />
        <h2 className="text-sm font-semibold">{note.title}</h2>
        <Badge tone={IMPACT_TONE[note.impact]}>{IMPACT_LABEL[note.impact]}</Badge>
      </div>
      {note.body && <p className="mt-1.5 whitespace-pre-line text-sm">{note.body}</p>}
      <div className="mt-1.5 text-xs text-muted">
        Posted {ist(note.created_at)} IST{note.updated_at !== note.created_at ? ` · updated ${ist(note.updated_at)}` : ""}
      </div>
    </section>
  );
}
