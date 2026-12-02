"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Calculator, Plus, Printer, Trash2 } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import {
  CashFlowChart,
  CashFlowTable,
  RETIREMENT_ASSUMPTIONS,
  RETIREMENT_FIELDS,
  RetirementFigures,
  type RetirementInputs,
  type RetirementResult,
  useCalc,
  useFields,
} from "@/components/calculators";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { Button, Card, ErrorNote, Field, Input, Loading, PageHeader, Skeleton, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, pct } from "@/lib/format";
import { useArn, useMe } from "@/lib/session";

type PlanSummary = {
  corpus_needed: number; projected_corpus: number; gap: number; funded_pct: number; additional_sip: number | null;
  lumpsum_needed: number; runs_out_at_age: number | null;
};

type Plan = {
  id: number; client_id: number; client: string | null; family: string | null; name: string; notes: string | null;
  inputs: RetirementInputs; created_at: string; updated_at: string; summary: PlanSummary;
  result?: RetirementResult; as_on?: string;
};

export default function PlanningPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Planning />
    </Suspense>
  );
}

function Planning() {
  const params = useSearchParams();
  const planId = Number(params.get("plan")) || null;
  const clientId = Number(params.get("client_id")) || null;
  if (planId && params.get("print")) return <PrintView id={planId} />;
  if (planId) return <PlanEditor key={planId} id={planId} />;
  if (params.get("new")) return <PlanEditor key={`new-${clientId}`} id={null} clientId={clientId} />;
  return <PlanList clientId={clientId} />;
}

/* ------------------------------------------------------------ the list */

const columns: Column<Plan>[] = [
  { key: "client", label: "Client", render: (p) => <span className="font-medium">{p.client}</span>, mobile: "title" },
  { key: "name", label: "Plan" },
  { key: "corpus_needed", label: "Corpus needed", align: "right", value: (p) => p.summary.corpus_needed, render: (p) => inr(p.summary.corpus_needed) },
  { key: "projected", label: "On course for", align: "right", value: (p) => p.summary.projected_corpus, render: (p) => inr(p.summary.projected_corpus) },
  { key: "funded", label: "Funded", align: "right", value: (p) => p.summary.funded_pct, render: (p) => pct(p.summary.funded_pct, 0), mobile: "value" },
  {
    key: "gap", label: "Further SIP / mo", align: "right", value: (p) => p.summary.additional_sip,
    render: (p) => (p.summary.gap > 0 ? (p.summary.additional_sip == null ? "–" : <span className="text-loss">{inr(p.summary.additional_sip)}</span>) : "None needed"),
  },
  { key: "updated_at", label: "Last changed", render: (p) => fmtDate(p.updated_at) },
];

function PlanList({ clientId }: { clientId: number | null }) {
  const router = useRouter();
  const pathname = usePathname();
  const { arnId } = useArn();
  const { data, error, isLoading } = useQuery({
    queryKey: ["retirement-plans", arnId, clientId],
    queryFn: () => api.get<Plan[]>("/planning/retirement-plans", { arn_id: arnId, client_id: clientId }),
  });
  return (
    <>
      <PageHeader title="Planning" hint="Retirement cash-flow plans saved for clients, worked out afresh each time they are opened">
        <Link href="/calculators">
          <Button>
            <Calculator size={16} /> Calculators
          </Button>
        </Link>
        <Button variant="primary" onClick={() => router.push(`${pathname}?new=1${clientId ? `&client_id=${clientId}` : ""}`)}>
          <Plus size={16} /> New retirement plan
        </Button>
      </PageHeader>
      <ErrorNote error={error} />
      {isLoading ? (
        <Loading />
      ) : (
        <DataTable
          rows={data ?? []}
          columns={columns}
          rowKey={(p) => p.id}
          exportName="retirement-plans"
          searchable
          onRowClick={(p) => router.push(`${pathname}?plan=${p.id}`)}
          empty={clientId ? "No retirement plan has been saved for this client yet." : "No retirement plan has been saved yet. Start one with New retirement plan."}
          toolbar={
            <ClientPicker value={clientId} allLabel="Every client" className="w-56" onChange={(id) => router.replace(id ? `${pathname}?client_id=${id}` : pathname)} />
          }
        />
      )}
    </>
  );
}

/* ------------------------------------------------------------ one plan: make or change it */

function PlanEditor({ id, clientId }: { id: number | null; clientId?: number | null }) {
  const { data: plan, error, isLoading } = useQuery({
    queryKey: ["retirement-plans", "one", id],
    queryFn: () => api.get<Plan>(`/planning/retirement-plans/${id}`),
    enabled: id != null,
  });
  if (id != null && isLoading) return <Loading />;
  if (id != null && (error || !plan))
    return (
      <>
        <ErrorNote error={error ?? "Plan not found"} />
        <Link href="/planning" className="text-sm text-brand">Back to planning</Link>
      </>
    );
  return <EditorBody plan={plan ?? null} clientId={clientId ?? null} />;
}

function EditorBody({ plan, clientId }: { plan: Plan | null; clientId: number | null }) {
  const router = useRouter();
  const qc = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [client, setClient] = useState<number | null>(plan?.client_id ?? clientId);
  const [name, setName] = useState(plan?.name ?? "Retirement plan");
  const [notes, setNotes] = useState(plan?.notes ?? "");
  const { n, inputs } = useFields(RETIREMENT_FIELDS, plan?.inputs);
  const q = useCalc<RetirementResult>("retirement", n);
  const [table, setTable] = useState(false);

  const agesOk = n.retire_age >= n.age && n.life_expectancy > n.retire_age;
  const valid = !!client && name.trim().length >= 2 && agesOk;
  const save = useMutation({
    mutationFn: () => {
      const body = { name: name.trim(), notes: notes.trim() || null, inputs: n };
      return plan ? api.patch<Plan>(`/planning/retirement-plans/${plan.id}`, body) : api.post<Plan>("/planning/retirement-plans", { ...body, client_id: client });
    },
    meta: { toast: "Plan saved" },
    onSuccess: (saved) => {
      qc.invalidateQueries({ queryKey: ["retirement-plans"] });
      if (!plan) router.replace(`/planning?plan=${saved.id}`);
    },
  });
  const remove = useMutation({
    mutationFn: () => api.del(`/planning/retirement-plans/${plan!.id}`),
    meta: { toast: "Plan deleted" },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["retirement-plans"] });
      router.push("/planning");
    },
  });

  return (
    <>
      <Link href={plan ? `/planning?client_id=${plan.client_id}` : "/planning"} className="no-print mb-3 inline-flex items-center gap-1 text-sm text-muted hover:text-ink">
        <ArrowLeft size={14} /> All plans
      </Link>
      <PageHeader
        title={plan ? plan.name : "New retirement plan"}
        hint={plan ? `${plan.client}${plan.family ? ` · ${plan.family}` : ""} · last changed ${fmtDate(plan.updated_at)}` : "Fill in the numbers; the answer follows as you type"}
      >
        {plan && (
          <Link href={`/planning?plan=${plan.id}&print=1`}>
            <Button small>
              <Printer size={14} /> Print view
            </Button>
          </Link>
        )}
        {plan && (
          <Button small variant="danger" disabled={remove.isPending} onClick={async () =>
              (await confirm({ title: `Delete the plan “${plan.name}”?`, message: "The plan and its numbers go; nothing else changes.", confirmLabel: "Delete", danger: true })) && remove.mutate()
            }>
            <Trash2 size={14} /> Delete
          </Button>
        )}
        <Button small variant="primary" disabled={!valid || save.isPending} onClick={() => save.mutate()}>
          {plan ? "Save changes" : "Save plan"}
        </Button>
      </PageHeader>
      <ErrorNote error={save.error ?? remove.error} />
      <div className="grid gap-4 lg:grid-cols-5">
        <Card title="The plan" className="lg:col-span-2">
          <div className="space-y-3">
            {!plan && (
              <Field label="Client">
                <ClientPicker value={client} onChange={setClient} className="w-full" />
              </Field>
            )}
            <Field label="Name of the plan">
              <Input value={name} maxLength={160} onChange={(e) => setName(e.target.value)} />
            </Field>
            {inputs}
            {!agesOk && <p className="text-xs text-loss">Retirement must come after today&apos;s age, and the plan must run past it.</p>}
            <Field label="Notes (optional)">
              <Textarea className="min-h-16" value={notes} maxLength={4000} onChange={(e) => setNotes(e.target.value)} />
            </Field>
          </div>
          <p className="mt-4 text-xs text-muted">{RETIREMENT_ASSUMPTIONS}</p>
        </Card>
        <div className="lg:col-span-3">
          {q.error ? (
            <ErrorNote error={q.error} />
          ) : !q.data ? (
            <Skeleton className="h-64 rounded-2xl" />
          ) : (
            <>
              <RetirementFigures r={q.data} />
              <Card title="Cash flow, year by year" action={<Button small onClick={() => setTable((t) => !t)}>{table ? "Chart" : "Table"}</Button>}>
                {table ? <CashFlowTable r={q.data} /> : <CashFlowChart r={q.data} />}
              </Card>
            </>
          )}
        </div>
      </div>
      {dialog}
    </>
  );
}

/* ------------------------------------------------------------ print view */

const INPUT_LABELS: [keyof RetirementInputs, string, (v: number) => string][] = [
  ["age", "Age today", (v) => `${v} years`],
  ["retire_age", "Retires at", (v) => `${v} years`],
  ["life_expectancy", "Plan runs until", (v) => `age ${v}`],
  ["monthly_expense", "Monthly expenses today", inr],
  ["other_income", "Pension or rent in retirement, a month today", inr],
  ["inflation", "Inflation", (v) => pct(v, 1)],
  ["pre_return", "Return before retirement", (v) => pct(v, 1)],
  ["post_return", "Return after retirement", (v) => pct(v, 1)],
  ["existing_corpus", "Saved for retirement so far", inr],
  ["monthly_sip", "SIP running for it, a month", inr],
  ["sip_step_pct", "SIP raised every year by", (v) => pct(v, 1)],
];

function PrintView({ id }: { id: number }) {
  const { data: me } = useMe();
  const { data: plan, error, isLoading } = useQuery({
    queryKey: ["retirement-plans", "one", id],
    queryFn: () => api.get<Plan>(`/planning/retirement-plans/${id}`),
  });
  if (isLoading) return <Loading />;
  if (error || !plan || !plan.result) return <ErrorNote error={error ?? "Plan not found"} />;
  const r = plan.result;
  return (
    <>
      <Link href={`/planning?plan=${plan.id}`} className="no-print mb-3 inline-flex items-center gap-1 text-sm text-muted hover:text-ink">
        <ArrowLeft size={14} /> Back to the plan
      </Link>
      <PageHeader
        title={`Retirement plan: ${plan.client}`}
        hint={`${plan.name} · as on ${fmtDate(plan.as_on ?? plan.updated_at)}${me ? ` · prepared by ${me.firm.name}` : ""}`}
      >
        <Button small variant="primary" onClick={() => window.print()}>
          <Printer size={14} /> Print / PDF
        </Button>
      </PageHeader>
      <p className="mb-4 rounded-xl border border-line bg-surface px-3 py-2.5 text-sm">
        {r.gap > 0
          ? `The savings and SIPs in place are projected to reach ${inrShort(r.projected_corpus)} at retirement against ${inrShort(r.corpus_needed)} needed. ` +
            (r.additional_sip != null
              ? `A further SIP of ${inr(r.additional_sip)} a month${r.additional_stepup_sip ? ` (or ${inr(r.additional_stepup_sip)} rising 10% a year)` : ""}, or ${inrShort(r.lumpsum_needed)} invested today, closes the gap.`
              : `Only a lump sum of ${inrShort(r.lumpsum_needed)} closes the gap now.`) +
            (r.runs_out_at_age != null ? ` As things stand the money lasts until about age ${Math.floor(r.runs_out_at_age)}.` : "")
          : `The savings and SIPs in place are projected to reach ${inrShort(r.projected_corpus)} at retirement, more than the ${inrShort(r.corpus_needed)} needed; the money lasts the whole plan.`}
      </p>
      <RetirementFigures r={r} />
      <div className="mb-4 grid gap-4 lg:grid-cols-2">
        <Card title="What the plan assumes">
          <dl className="text-sm">
            {INPUT_LABELS.map(([key, label, show]) => (
              <div key={key} className="flex justify-between gap-3 border-b border-line py-1 last:border-0">
                <dt className="text-muted">{label}</dt>
                <dd className="num">{show(plan.inputs[key])}</dd>
              </div>
            ))}
          </dl>
        </Card>
        <Card title="The corpus over the years">
          <CashFlowChart r={r} height={230} />
        </Card>
      </div>
      <section className="break-inside-avoid">
        <Card title="Cash flow, year by year">
          <CashFlowTable r={r} />
        </Card>
      </section>
      {plan.notes && (
        <Card title="Notes" className="mt-4">
          <p className="whitespace-pre-wrap text-sm">{plan.notes}</p>
        </Card>
      )}
      <p className="mt-4 text-xs text-muted">{RETIREMENT_ASSUMPTIONS}</p>
    </>
  );
}
