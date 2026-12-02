"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, RefreshCw } from "lucide-react";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Stat, StatGrid, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr } from "@/lib/format";

type Limits = { clients: number | null; staff: number | null; investor_logins: number | null; arns: number | null; storage_mb: number | null };
type Plan = {
  id: number; code: string; name: string; description: string | null; price_monthly: number; price_yearly: number;
  price_monthly_with_gst: number; price_yearly_with_gst: number; gst_percent: number; limits: Limits; features: Record<string, boolean>;
  contact_only: boolean; is_free: boolean; sort_order: number; is_public: boolean; is_active: boolean;
  monthly_available: boolean; yearly_available: boolean;
  razorpay_plan_monthly: string | null; razorpay_plan_yearly: string | null; firms: number;
};
type PlansResponse = { plans: Plan[]; features: Record<string, string>; mode: string; gst_percent: number };
type Bucket = "paying" | "trial" | "free" | "warning" | "read_only" | "unbilled";
type FirmRow = {
  firm_id: number; name: string; is_active: boolean; clients: number; plan: string | null; plan_code: string | null; cycle: string | null;
  status: string | null; bucket: Bucket; state: string; read_only: boolean; mrr: number; trial_ends_at: string | null;
  current_end: string | null; grace_until: string | null; cancel_at_period_end: boolean;
};
type PaymentRow = { id: number; firm: string; amount: number; status: string; method: string | null; paid_at: string; invoice_status: string; error: string | null };
type Hook = { id: number; event: string; status: string; note: string | null; firm_id: number | null; received_at: string };
type Overview = {
  mode: string; simulated: boolean; mrr: number; arr: number; buckets: Record<Bucket, number>; collected_30d: number; failed_30d: number;
  by_plan: { plan: string; code: string; firms: number; paying: number; mrr: number }[];
  firms: FirmRow[]; payments: PaymentRow[]; webhooks: Hook[];
};

const BUCKET: Record<Bucket, { word: string; tone: "green" | "amber" | "red" | "grey" | "blue" }> = {
  paying: { word: "paying", tone: "green" }, trial: { word: "trial", tone: "blue" }, free: { word: "free", tone: "grey" },
  warning: { word: "needs payment", tone: "amber" }, read_only: { word: "read-only", tone: "red" }, unbilled: { word: "not billed", tone: "grey" },
};
const LIMIT_FIELDS: { key: keyof Limits; label: string }[] = [
  { key: "clients", label: "Clients" }, { key: "staff", label: "Team logins" }, { key: "investor_logins", label: "Investor logins" },
  { key: "arns", label: "ARNs" }, { key: "storage_mb", label: "Storage (MB)" },
];
const limit = (n: number | null) => (n == null ? "No limit" : n.toLocaleString("en-IN"));

type Form = {
  code: string; name: string; description: string; price_monthly: string; price_yearly: string;
  limits: Record<keyof Limits, string>; features: Record<string, boolean>; contact_only: boolean; is_public: boolean; is_active: boolean; sort_order: string;
};

function toForm(p: Plan | null, features: Record<string, string>): Form {
  return {
    code: p?.code ?? "", name: p?.name ?? "", description: p?.description ?? "",
    price_monthly: p ? String(p.price_monthly) : "", price_yearly: p ? String(p.price_yearly) : "",
    limits: Object.fromEntries(LIMIT_FIELDS.map(({ key }) => [key, p?.limits[key] == null ? "" : String(p.limits[key])])) as Record<keyof Limits, string>,
    features: Object.fromEntries(Object.keys(features).map((k) => [k, p ? !!p.features[k] : false])),
    contact_only: p?.contact_only ?? false, is_public: p?.is_public ?? true, is_active: p?.is_active ?? true, sort_order: String(p?.sort_order ?? 60),
  };
}

function PlanDialog({ plan, features, gst, onClose }: { plan: Plan | "new"; features: Record<string, string>; gst: number; onClose: () => void }) {
  const client = useQueryClient();
  const editing = plan === "new" ? null : plan;
  const [form, setForm] = useState<Form>(() => toForm(editing, features));
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => {
      const body = {
        name: form.name.trim(), description: form.description.trim() || null,
        price_monthly: Number(form.price_monthly || 0), price_yearly: Number(form.price_yearly || 0),
        ...Object.fromEntries(LIMIT_FIELDS.map(({ key }) => [`max_${key}`, form.limits[key] === "" ? null : Number(form.limits[key])])),
        features: form.features, contact_only: form.contact_only, is_public: form.is_public, is_active: form.is_active,
        sort_order: Number(form.sort_order || 0),
      };
      return editing ? api.patch(`/billing/admin/plans/${editing.id}`, body) : api.post("/billing/admin/plans", { ...body, code: form.code.trim() });
    },
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["admin", "billing"] });
      onClose();
    },
  });
  const monthly = Number(form.price_monthly || 0);
  const withGst = Math.round(monthly * (1 + gst / 100));
  const set = (key: "code" | "name" | "description" | "price_monthly" | "price_yearly" | "sort_order") =>
    (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));
  return (
    <Modal title={editing ? `Edit ${editing.name}` : "New plan"} open onClose={onClose} wide>
      <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }} className="space-y-3">
        <ErrorNote error={save.error} />
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Name"><Input value={form.name} onChange={set("name")} required minLength={2} /></Field>
          <Field label="Code" hint={editing ? "Cannot be changed" : "Lowercase, e.g. growth-plus"}>
            <Input value={form.code} onChange={set("code")} disabled={!!editing} required pattern="[a-z][a-z0-9-]{1,29}" />
          </Field>
          <Field label="Description" className="sm:col-span-2"><Textarea value={form.description} onChange={set("description")} maxLength={300} /></Field>
          <Field label="Monthly price before GST (₹)" hint={monthly ? `${inr(withGst)} with GST; must stay at or under ₹15,000` : undefined}>
            <Input type="number" min={0} step="1" value={form.price_monthly} onChange={set("price_monthly")} />
          </Field>
          <Field label="Yearly price before GST (₹)"
            hint={`${monthly ? `Ten months would be ${inr(monthly * 10)}. ` : ""}With GST it must stay at or under ₹15,000; enter 0 to sell this plan monthly only.`}>
            <Input type="number" min={0} step="1" value={form.price_yearly} onChange={set("price_yearly")} />
          </Field>
        </div>
        <p className="text-xs font-medium text-muted">Limits (leave empty for no limit)</p>
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
          {LIMIT_FIELDS.map(({ key, label }) => (
            <Field key={key} label={label}>
              <Input type="number" min={0} value={form.limits[key]} onChange={(e) => setForm((f) => ({ ...f, limits: { ...f.limits, [key]: e.target.value } }))} />
            </Field>
          ))}
        </div>
        <p className="text-xs font-medium text-muted">Included</p>
        <div className="grid gap-2 sm:grid-cols-2">
          {Object.entries(features).map(([key, label]) => (
            <label key={key} className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={!!form.features[key]} onChange={(e) => setForm((f) => ({ ...f, features: { ...f.features, [key]: e.target.checked } }))} />
              {label}
            </label>
          ))}
        </div>
        <div className="grid gap-2 sm:grid-cols-3">
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={form.is_public} onChange={(e) => setForm((f) => ({ ...f, is_public: e.target.checked }))} /> Shown to agents
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={form.is_active} onChange={(e) => setForm((f) => ({ ...f, is_active: e.target.checked }))} /> Can be chosen
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={form.contact_only} onChange={(e) => setForm((f) => ({ ...f, contact_only: e.target.checked }))} /> Contact us (no online payment)
          </label>
        </div>
        <Field label="Order on the page" className="w-32"><Input type="number" value={form.sort_order} onChange={set("sort_order")} /></Field>
        {editing && (editing.razorpay_plan_monthly || editing.razorpay_plan_yearly) && (
          <p className="text-xs text-muted">Razorpay plans cannot change price. A new price needs new Razorpay plans (Set up in Razorpay); agents already paying keep the old price until they change plan.</p>
        )}
        <div className="flex justify-end gap-2 pt-1">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" disabled={save.isPending}>Save plan</Button>
        </div>
      </form>
    </Modal>
  );
}

function FirmDialog({ firm, plans, onClose }: { firm: FirmRow; plans: Plan[]; onClose: () => void }) {
  const client = useQueryClient();
  const [plan, setPlan] = useState(firm.plan_code ?? "");
  const [days, setDays] = useState("14");
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: (body: { plan_code?: string; extend_trial_days?: number }) => api.patch(`/billing/admin/firms/${firm.firm_id}`, body),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["admin", "billing"] });
      onClose();
    },
  });
  return (
    <Modal title={firm.name} open onClose={onClose}>
      <ErrorNote error={save.error} />
      <p className="mb-3 text-sm text-muted">
        {firm.plan ? `On ${firm.plan}` : "Not billed"}{firm.status ? `, ${firm.status}` : ""}. {firm.clients.toLocaleString("en-IN")} clients.
      </p>
      <div className="flex items-end gap-2">
        <Field label="Put on a plan" hint="For Enterprise contracts or Free. Agents paying through Razorpay change it themselves." className="flex-1">
          <Select value={plan} onChange={(e) => setPlan(e.target.value)} options={[{ value: "", label: "Choose" }, ...plans.map((p) => ({ value: p.code, label: p.name }))]} />
        </Field>
        <Button onClick={() => save.mutate({ plan_code: plan })} disabled={!plan || save.isPending}>Save</Button>
      </div>
      <div className="mt-4 flex items-end gap-2">
        <Field label="Give more trial days" hint="Also lifts read-only for an agent who stopped paying, until then." className="flex-1">
          <Input type="number" min={1} max={365} value={days} onChange={(e) => setDays(e.target.value)} />
        </Field>
        <Button onClick={() => save.mutate({ extend_trial_days: Number(days) })} disabled={!Number(days) || save.isPending}>Add days</Button>
      </div>
    </Modal>
  );
}

type Tab = "plans" | "agents" | "payments";

export default function PlansPage() {
  const client = useQueryClient();
  const [tab, setTab] = useState<Tab>("plans");
  const [editing, setEditing] = useState<Plan | "new" | null>(null);
  const [firm, setFirm] = useState<FirmRow | null>(null);
  const plans = useQuery({ queryKey: ["admin", "billing", "plans"], queryFn: () => api.get<PlansResponse>("/billing/admin/plans") });
  const overview = useQuery({ queryKey: ["admin", "billing", "overview"], queryFn: () => api.get<Overview>("/billing/admin/overview"), refetchInterval: 60_000 });
  const toRazorpay = useMutation({
    meta: { toast: "Set up in Razorpay" },
    mutationFn: (id: number) => api.post(`/billing/admin/plans/${id}/razorpay`),
    onSuccess: () => client.invalidateQueries({ queryKey: ["admin", "billing"] }),
  });
  const reconcile = useMutation({
    meta: { toast: "Checking with Razorpay" },
    mutationFn: () => api.post("/billing/admin/reconcile"),
    onSuccess: () => setTimeout(() => client.invalidateQueries({ queryKey: ["admin", "billing"] }), 5000),
  });

  if (plans.isLoading || overview.isLoading) return <Loading />;
  if (plans.error || overview.error || !plans.data || !overview.data) return <ErrorNote error={plans.error ?? overview.error ?? "No data"} />;
  const o = overview.data;
  const p = plans.data;

  const planColumns: Column<Plan>[] = [
    {
      key: "name", label: "Plan", mobile: "title",
      render: (r) => (
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5 font-medium">
            {r.name}
            {!r.is_active && <Badge tone="grey">switched off</Badge>}
            {r.is_active && !r.is_public && <Badge tone="grey">hidden</Badge>}
            {r.contact_only && <Badge tone="blue">contact us</Badge>}
          </div>
          <div className="text-xs text-muted">{r.code}</div>
        </div>
      ),
      value: (r) => r.name,
    },
    { key: "price_monthly", label: "Monthly", align: "right", mobile: "value", render: (r) => (r.contact_only ? "–" : inr(r.price_monthly)) },
    {
      key: "price_yearly", label: "Yearly", align: "right",
      render: (r) => (r.contact_only ? "–" : r.is_free || r.yearly_available ? inr(r.price_yearly) : <span className="text-xs text-muted">monthly only</span>),
    },
    { key: "clients", label: "Clients", align: "right", value: (r) => r.limits.clients ?? Infinity, render: (r) => limit(r.limits.clients) },
    { key: "staff", label: "Team", align: "right", value: (r) => r.limits.staff ?? Infinity, render: (r) => limit(r.limits.staff) },
    { key: "arns", label: "ARNs", align: "right", value: (r) => r.limits.arns ?? Infinity, render: (r) => limit(r.limits.arns) },
    { key: "firms", label: "Agents", align: "right" },
    {
      key: "razorpay", label: "Razorpay", value: (r) => (r.razorpay_plan_monthly ? 1 : 0),
      render: (r) =>
        r.is_free || r.contact_only ? <span className="text-xs text-muted">not charged</span>
          : (!r.monthly_available || r.razorpay_plan_monthly) && (!r.yearly_available || r.razorpay_plan_yearly) ? <Badge tone="green">set up</Badge>
            : <Button small onClick={(e) => { e.stopPropagation(); toRazorpay.mutate(r.id); }} disabled={toRazorpay.isPending}>Set up in Razorpay</Button>,
    },
    {
      key: "edit", label: "", mobile: "hide", value: () => "",
      render: (r) => <Button small aria-label={`Edit ${r.name}`} onClick={(e) => { e.stopPropagation(); setEditing(r); }}><Pencil size={13} /></Button>,
    },
  ];

  const firmColumns: Column<FirmRow>[] = [
    { key: "name", label: "Agent", mobile: "title", render: (f) => <span className="font-medium">{f.name}</span> },
    { key: "plan", label: "Plan", render: (f) => (f.plan ? `${f.plan}${f.cycle && f.bucket === "paying" ? `, ${f.cycle}` : ""}` : "–") },
    { key: "bucket", label: "State", value: (f) => BUCKET[f.bucket].word, render: (f) => <Badge tone={BUCKET[f.bucket].tone}>{BUCKET[f.bucket].word}</Badge> },
    { key: "clients", label: "Clients", align: "right", total: true },
    { key: "mrr", label: "MRR", align: "right", mobile: "value", render: (f) => inr(f.mrr), total: true, format: inr },
    {
      key: "when", label: "Next date",
      value: (f) => f.trial_ends_at ?? f.current_end ?? "",
      render: (f) =>
        f.bucket === "trial" && f.trial_ends_at ? `trial ends ${fmtDate(f.trial_ends_at)}`
          : f.cancel_at_period_end ? `ends ${fmtDate(f.current_end)}`
            : f.current_end ? `renews ${fmtDate(f.current_end)}`
              : f.grace_until ? `grace until ${fmtDate(f.grace_until)}` : "–",
    },
  ];

  const paymentColumns: Column<PaymentRow>[] = [
    { key: "paid_at", label: "Date", render: (r) => fmtDate(r.paid_at) },
    { key: "firm", label: "Agent", mobile: "title" },
    { key: "amount", label: "Amount", align: "right", mobile: "value", render: (r) => inr(r.amount) },
    { key: "status", label: "Status", render: (r) => <Badge tone={r.status === "captured" ? "green" : r.status === "failed" ? "red" : "grey"}>{r.status === "captured" ? "paid" : r.status}</Badge> },
    { key: "method", label: "Method", render: (r) => r.method?.toUpperCase() ?? "–" },
    { key: "invoice_status", label: "GST invoice", render: (r) => (r.status !== "captured" ? (r.error ?? "–") : r.invoice_status === "done" ? "made" : "waiting") },
  ];
  const hookColumns: Column<Hook>[] = [
    { key: "received_at", label: "Received", render: (h) => new Date(h.received_at).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) },
    { key: "event", label: "Event", mobile: "title" },
    { key: "status", label: "Result", render: (h) => <Badge tone={h.status === "applied" ? "green" : h.status === "failed" ? "red" : "grey"}>{h.status}</Badge> },
    { key: "note", label: "Note", render: (h) => h.note ?? "–" },
  ];

  return (
    <>
      <PageHeader title="Plans and revenue" hint="Agents pay monthly or yearly through Razorpay, priced by their number of clients.">
        <Button onClick={() => reconcile.mutate()} disabled={reconcile.isPending}><RefreshCw size={14} /> Check Razorpay now</Button>
        <Button variant="primary" onClick={() => setEditing("new")}><Plus size={14} /> New plan</Button>
      </PageHeader>
      {o.simulated && <Notice>Practice mode (BILLING_MODE=mock): Razorpay is not connected, and the payments below are practice payments. Nothing was charged.</Notice>}
      {o.mode === "test" && <Notice>Razorpay test mode: payments use test cards and no money moves.</Notice>}

      <StatGrid>
        <Stat label="Monthly recurring revenue" value={inr(o.mrr)} sub={`${inr(o.arr)} a year, before GST`} />
        <Stat label="Paying agents" value={o.buckets.paying} sub={`${o.buckets.trial} on trial, ${o.buckets.free} on Free`} />
        <Stat label="Collected, last 30 days" value={inr(o.collected_30d)} sub={o.failed_30d ? `${o.failed_30d} failed charges` : "with GST"} />
        <Stat label="Read-only or unpaid" value={o.buckets.read_only + o.buckets.warning} tone={o.buckets.read_only ? "text-loss" : undefined}
          sub={`${o.buckets.read_only} read-only, ${o.buckets.unbilled} not billed`} />
      </StatGrid>

      <Tabs tabs={[{ value: "plans", label: "Plans" }, { value: "agents", label: "Agents" }, { value: "payments", label: "Payments" }]} value={tab} onChange={setTab} />

      {tab === "plans" && (
        <>
          <ErrorNote error={toRazorpay.error} />
          <Card className="mb-4">
            <DataTable rows={p.plans} columns={planColumns} rowKey={(r) => r.id} onRowClick={(r) => setEditing(r)} />
            <p className="mt-3 text-xs text-muted">
              Prices are before GST ({p.gst_percent}%); Razorpay charges them with GST. Every charge, monthly or yearly, stays at or under ₹15,000 with GST, so the agent&apos;s auto-debit needs no approval each time; a plan whose year would cost more is sold monthly only.
              The trial gives new agents the Growth plan&apos;s limits for 14 days with no card.
            </p>
          </Card>
          {o.by_plan.length > 0 && (
            <Card title="Revenue by plan">
              <DataTable rows={o.by_plan} rowKey={(r) => r.code} columns={[
                { key: "plan", label: "Plan", mobile: "title" },
                { key: "firms", label: "Agents", align: "right", total: true },
                { key: "paying", label: "Paying", align: "right", total: true },
                { key: "mrr", label: "MRR", align: "right", mobile: "value", render: (r) => inr(r.mrr), total: true, format: inr },
              ]} />
            </Card>
          )}
        </>
      )}
      {tab === "agents" && (
        <Card>
          <DataTable rows={o.firms} columns={firmColumns} rowKey={(f) => f.firm_id} onRowClick={setFirm} searchable exportName="agents-billing" />
        </Card>
      )}
      {tab === "payments" && (
        <div className="space-y-4">
          <Card title="Payments">
            <DataTable rows={o.payments} columns={paymentColumns} rowKey={(r) => r.id} empty="No payments yet." />
          </Card>
          <Card title="Razorpay webhooks">
            <DataTable rows={o.webhooks} columns={hookColumns} rowKey={(h) => h.id} empty="No webhooks received yet." />
          </Card>
        </div>
      )}

      {editing && <PlanDialog plan={editing} features={p.features} gst={p.gst_percent} onClose={() => setEditing(null)} />}
      {firm && <FirmDialog firm={firm} plans={p.plans.filter((x) => x.is_active)} onClose={() => setFirm(null)} />}
    </>
  );
}
