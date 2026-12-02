"use client";

import { useQuery } from "@tanstack/react-query";
import { type AlertSeverity, SEVERITY_TONE } from "@/components/alerts-bell";
import { Badge, Card, Empty, ErrorNote, Loading, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useMe } from "@/lib/session";

type MyAlert = {
  id: number; kind: string; kind_label: string; group: string; severity: AlertSeverity; title: string; detail: string | null;
  client_id: number | null; client: string | null; due_on: string | null; first_seen_at: string | null;
};

const WORD: Record<AlertSeverity, string> = { critical: "Act now", warning: "Needs attention", info: "Coming up" };

export default function MyAlertsPage() {
  const { data: me } = useMe();
  const { data, error, isLoading } = useQuery({ queryKey: ["alerts", "mine"], queryFn: () => api.get<{ items: MyAlert[] }>("/alerts/mine") });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const people = new Set(data.items.map((a) => a.client_id));
  const firm = me?.firm?.name;

  return (
    <>
      <PageHeader
        title="Alerts"
        hint={`SIP instalments that did not go through, SIPs stopping or ending, lock-ins ending and funds maturing${firm ? `, from ${firm}` : ""}.`}
      />
      {data.items.length === 0 ? (
        <Empty>Nothing needs your attention right now.</Empty>
      ) : (
        <div className="grid gap-3">
          {data.items.map((a) => (
            <Card key={a.id}>
              <div className="flex flex-wrap items-center gap-1.5">
                <Badge tone={SEVERITY_TONE[a.severity]}>{WORD[a.severity]}</Badge>
                <span className="text-xs text-muted">{a.kind_label}</span>
              </div>
              <p className="mt-2 font-medium">{a.title}</p>
              {a.detail && <p className="mt-1 text-sm text-muted">{a.detail}</p>}
              <p className="mt-2 text-xs text-muted">
                {[people.size > 1 ? a.client : null, a.due_on ? fmtDate(a.due_on) : null].filter(Boolean).join(" · ")}
              </p>
            </Card>
          ))}
        </div>
      )}
      <p className="mt-4 text-xs text-muted">
        {firm ?? "Your adviser"} sees these too and may get in touch. Questions? Reply to any email from them or use the contact details on your account page.
      </p>
    </>
  );
}
