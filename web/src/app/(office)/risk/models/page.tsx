"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RotateCcw } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { SplitBar } from "@/components/charts";
import { useConfirm } from "@/components/confirm";
import { Badge, Button, Card, ErrorNote, Input, Loading, PageHeader, SubNav } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { RISK_NAV } from "../nav";

type Bucket = { key: string; label: string; hint: string };
type Model = { profile: string; note: string; weights: Record<string, number>; is_default: boolean; notes: string | null; updated_at: string | null };
type Models = { buckets: Bucket[]; threshold: number; models: Model[] };

export default function ModelsPage() {
  const q = useQuery({ queryKey: ["risk", "models"], queryFn: () => api.get<Models>("/risk/models") });
  return (
    <>
      <PageHeader title="Risk profiles" hint="The mix of fund types each risk profile should hold. Clients are compared with the model for their profile." />
      <SubNav items={RISK_NAV} />
      {q.isLoading ? <Loading /> : q.error || !q.data ? <ErrorNote error={q.error ?? "No data"} /> : (
        <>
          <p className="mb-4 text-sm text-muted">
            A client is flagged when more than <span className="num font-medium text-ink">{q.data.threshold}%</span> of their money would have to move to match their model.
            {" "}Change that in <Link href="/settings/alerts" className="font-medium text-brand hover:underline">alert settings</Link> (Drift from the model portfolio).
          </p>
          <div className="grid gap-4 xl:grid-cols-2">
            {q.data.models.map((m) => <ModelCard key={`${m.profile}-${m.updated_at ?? "default"}`} model={m} buckets={q.data.buckets} />)}
          </div>
        </>
      )}
    </>
  );
}

function ModelCard({ model, buckets }: { model: Model; buckets: Bucket[] }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [weights, setWeights] = useState<Record<string, string>>(() => Object.fromEntries(buckets.map((b) => [b.key, String(model.weights[b.key] ?? 0)])));
  const values = Object.fromEntries(Object.entries(weights).map(([k, v]) => [k, Number(v) || 0]));
  const total = Math.round(Object.values(values).reduce((a, v) => a + v, 0) * 100) / 100;
  const changed = buckets.some((b) => (values[b.key] ?? 0) !== (model.weights[b.key] ?? 0));
  const done = (m: Models) => {
    client.setQueryData(["risk", "models"], m);
    client.invalidateQueries({ queryKey: ["risk"] });
    client.invalidateQueries({ queryKey: ["health"] });
  };
  const save = useMutation({
    meta: { toast: `${model.profile} model saved` },
    mutationFn: () => api.put<Models>(`/risk/models/${encodeURIComponent(model.profile)}`, { weights: values }),
    onSuccess: done,
  });
  const reset = useMutation({
    meta: { toast: `${model.profile} model back to the default` },
    mutationFn: () => api.del<Models>(`/risk/models/${encodeURIComponent(model.profile)}`),
    onSuccess: done,
  });

  return (
    <Card title={model.profile} action={model.is_default ? <Badge tone="grey">Default</Badge> : <Badge tone="blue">Your own</Badge>}>
      <p className="mb-3 text-sm text-muted">{model.note}</p>
      <SplitBar data={buckets.map((b) => ({ name: b.label, value: values[b.key] ?? 0 }))} money={false} />
      <ul className="mt-4 space-y-2">
        {buckets.map((b) => (
          <li key={b.key} className="flex items-center gap-3">
            <span className="min-w-0 flex-1">
              <span className="block text-sm">{b.label}</span>
              <span className="block truncate text-xs text-muted" title={b.hint}>{b.hint}</span>
            </span>
            <div className="w-24 shrink-0">
              <Input type="number" min={0} max={100} step={1} value={weights[b.key]} aria-label={`${b.label} percent`}
                onChange={(e) => setWeights((w) => ({ ...w, [b.key]: e.target.value }))} className="text-right" />
            </div>
            <span className="text-sm text-muted">%</span>
          </li>
        ))}
      </ul>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <span className={`num text-sm ${total === 100 ? "text-muted" : "font-medium text-loss"}`}>Total {total}%{total === 100 ? "" : " (must be 100%)"}</span>
        <div className="flex gap-2">
          {!model.is_default && (
            <Button small onClick={async () => (await confirm({ title: `Use the default ${model.profile} model?`, message: "Your own weights for this profile are removed.", confirmLabel: "Use the default", danger: true })) && reset.mutate()}>
              <RotateCcw size={14} /> Default
            </Button>
          )}
          <Button small variant="primary" disabled={!changed || total !== 100 || save.isPending} onClick={() => save.mutate()}>Save</Button>
        </div>
      </div>
      {model.updated_at && <p className="mt-2 text-xs text-muted">Saved {fmtDate(model.updated_at)}</p>}
      <div className="mt-2"><ErrorNote error={save.error ?? reset.error} /></div>
      {dialog}
    </Card>
  );
}
