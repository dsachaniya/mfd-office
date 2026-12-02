"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, CreditCard, FlaskConical } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr } from "@/lib/format";
import { PartnerOnly } from "../shared";

type Plan = {
  id: number; code: string; name: string; description: string | null;
  price_monthly: number; price_yearly: number; price_monthly_with_gst: number; price_yearly_with_gst: number; gst_percent: number;
  limits: { clients: number | null; staff: number | null; investor_logins: number | null; arns: number | null; storage_mb: number | null };
  features: Record<string, boolean>; contact_only: boolean; is_free: boolean; sort_order: number;
  monthly_available: boolean; yearly_available: boolean;
};
type Cycle = "monthly" | "yearly";
type Over = { resource: "clients" | "staff" | "investor_logins" | "arns"; noun: string; used: number; limit: number };
type Access = { state: "full" | "warning" | "read_only"; reason: string; read_only: boolean; banner: string | null; over?: Over[] };

// where each resource a firm is over its plan on can be trimmed
const TRIM: Record<Over["resource"], { href: string; action: string }> = {
  clients: { href: "/clients", action: "Remove clients" },
  staff: { href: "/settings/team", action: "Switch team logins off" },
  investor_logins: { href: "/settings/investor-logins", action: "Switch investor logins off" },
  arns: { href: "/settings/arns", action: "Remove ARNs" },
};
type WaitingCheckout = { plan: Plan | null; cycle: Cycle; subscription_id: string; short_url: string | null; start_at: string | null };
type Subscription = {
  status: string; billed: boolean; cycle: Cycle; plan: Plan | null; checkout: WaitingCheckout | null; next_plan: Plan | null; next_cycle: Cycle | null;
  trial_ends_at: string | null; current_start: string | null; current_end: string | null; grace_until: string | null;
  cancel_at_period_end: boolean; paid_count: number; razorpay_subscription_id: string | null; short_url: string | null;
};
type Usage = Record<"clients" | "staff" | "investor_logins" | "arns" | "storage_mb", { used: number; limit: number | null; label: string }>;
type Payment = {
  id: number; razorpay_payment_id: string; amount: number; status: string; method: string | null; error: string | null;
  period_start: string | null; period_end: string | null; paid_at: string; invoice_status: "none" | "queued" | "done" | "skipped";
};
type Profile = {
  saved: boolean; legal_name: string; address: string; city: string | null; pincode: string | null; state_code: string | null;
  gstin: string | null; billing_email: string | null; states: Record<string, string>;
};
type Billing = {
  mode: "mock" | "test" | "live"; simulated: boolean; practice: boolean; billed: boolean; access: Access; subscription: Subscription | null;
  usage: Usage; plans: Plan[]; payments: Payment[]; profile: Profile; can_manage: boolean; trial_days: number;
};
type Checkout = {
  simulated: boolean; practice: boolean; mode: string; plan_code: string; cycle: Cycle; key_id: string; subscription_id: string; short_url: string | null; script: string;
  name: string; description: string; amount: number; prefill: { name: string | null; email: string | null; contact: string | null };
  notes: Record<string, string>;
};
type ChangeResult = { done: "now" | "scheduled" | "checkout"; message?: string; checkout?: Checkout };

type RazorpayResponse = { razorpay_payment_id: string; razorpay_subscription_id: string; razorpay_signature: string };
type RazorpayCheckout = { open: () => void; on: (event: string, fn: (r: { error?: { description?: string } }) => void) => void };
declare global {
  interface Window {
    Razorpay?: new (options: Record<string, unknown>) => RazorpayCheckout;
  }
}

const FEATURE_LABELS: Record<string, string> = {
  branded_link: "Branded sign-in link",
  rta_auto_import: "Registrar files read by email",
  campaigns: "Email campaigns",
  business_reports: "Business reports",
  priority_support: "Priority support",
};

const STATUS_WORD: Record<string, { word: string; tone: "green" | "amber" | "red" | "grey" | "blue" }> = {
  trial: { word: "free trial", tone: "blue" }, created: { word: "waiting for payment", tone: "amber" },
  authenticated: { word: "payment set up", tone: "green" }, active: { word: "active", tone: "green" },
  pending: { word: "payment failed", tone: "amber" }, halted: { word: "payments stopped", tone: "red" },
  cancelled: { word: "cancelled", tone: "red" }, completed: { word: "ended", tone: "grey" },
  paused: { word: "paused", tone: "amber" }, expired: { word: "expired", tone: "red" },
};

const limitText = (n: number | null, noun: string) => (n == null ? `Unlimited ${noun}` : `${n.toLocaleString("en-IN")} ${noun}`);

function loadScript(src: string): Promise<void> {
  return new Promise((resolve, reject) => {
    if (window.Razorpay) return resolve();
    const s = document.createElement("script");
    s.src = src;
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error("Razorpay's payment window could not be loaded. Check your connection and try again."));
    document.body.appendChild(s);
  });
}

/** A question with an optional authenticator code (asked for when the server wants a recent two-step check). */
function ActionModal({ title, message, confirmLabel, danger, run, onClose, onDone }: {
  title: string; message: React.ReactNode; confirmLabel: string; danger?: boolean;
  run: () => Promise<ChangeResult>; onClose: () => void; onDone: (r: ChangeResult) => void;
}) {
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const act = useMutation({
    mutationFn: async () => {
      if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
      return run();
    },
    onSuccess: onDone,
    onError: (err) => {
      if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
    },
  });
  return (
    <Modal title={title} open onClose={act.isPending ? () => {} : onClose}>
      <form onSubmit={(e) => { e.preventDefault(); act.mutate(); }}>
        <div className="text-sm leading-relaxed text-muted">{message}</div>
        <div className="mt-3"><ErrorNote error={act.error} /></div>
        {needCode && (
          <Field label="Code from your authenticator app" className="mb-3">
            <Input inputMode="numeric" autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value.trim())} autoFocus />
          </Field>
        )}
        <div className="mt-4 flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
          <Button type="button" onClick={onClose} disabled={act.isPending} className="w-full lg:w-auto">Not now</Button>
          <Button type="submit" variant={danger ? "danger" : "primary"} disabled={act.isPending || (needCode && !code)} className="w-full lg:w-auto">
            {act.isPending ? "Working…" : confirmLabel}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

/** BILLING_MODE=mock: a stand-in for Razorpay's payment window. Nothing is charged. */
function PracticeCheckout({ checkout, onClose, onPaid }: { checkout: Checkout; onClose: () => void; onPaid: () => void }) {
  const pay = useMutation({
    mutationFn: (outcome: "pay" | "fail") => api.post("/billing/practice", { outcome }),
    onSuccess: onPaid,
  });
  return (
    <Modal title="Practice payment" open onClose={onClose}>
      <Notice>This is a practice payment window. Razorpay is not connected, so nothing is charged and no card or UPI details are asked for.</Notice>
      <p className="text-sm">{checkout.description}</p>
      <p className="num mt-1 text-2xl font-semibold">{inr(checkout.amount)} <span className="text-sm font-normal text-muted">with GST</span></p>
      <div className="mt-3"><ErrorNote error={pay.error} /></div>
      <div className="mt-4 flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
        <Button onClick={() => pay.mutate("fail")} disabled={pay.isPending} className="w-full lg:w-auto">Make it fail</Button>
        <Button variant="primary" onClick={() => pay.mutate("pay")} disabled={pay.isPending} className="w-full lg:w-auto">
          <CreditCard size={15} /> Pay (practice)
        </Button>
      </div>
    </Modal>
  );
}

function PlanCard({ plan, cycle, current, canManage, onChoose }: { plan: Plan; cycle: Cycle; current: boolean; canManage: boolean; onChoose: () => void }) {
  const price = cycle === "yearly" ? plan.price_yearly : plan.price_monthly;
  const withGst = cycle === "yearly" ? plan.price_yearly_with_gst : plan.price_monthly_with_gst;
  const offered = plan.contact_only || plan.is_free || (cycle === "yearly" ? plan.yearly_available : plan.monthly_available);
  const features = Object.entries(plan.features).filter(([k, on]) => on && FEATURE_LABELS[k]);
  return (
    <div className={`flex flex-col rounded-2xl border p-4 ${current ? "border-brand bg-brand/5" : "border-line bg-surface"}`}>
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-[15px] font-semibold">{plan.name}</h3>
        {current && <Badge tone="green">Your plan</Badge>}
      </div>
      {plan.description && <p className="mt-1 text-xs text-muted">{plan.description}</p>}
      <div className="mt-3">
        {plan.contact_only ? (
          <p className="text-lg font-semibold">Talk to us</p>
        ) : plan.is_free ? (
          <p className="num text-lg font-semibold">₹0</p>
        ) : !offered ? (
          <>
            <p className="text-lg font-semibold">Monthly only</p>
            <p className="text-xs text-muted">A year&apos;s charge would go over ₹15,000, which the auto-debit cannot take without your approval.</p>
          </>
        ) : (
          <>
            <p className="num text-lg font-semibold">{inr(price)}<span className="text-sm font-normal text-muted"> / {cycle === "yearly" ? "year" : "month"} + GST</span></p>
            <p className="num text-xs text-muted">{inr(withGst)} with {plan.gst_percent}% GST{cycle === "yearly" ? ", two months free" : ""}</p>
          </>
        )}
      </div>
      <ul className="mt-3 flex-1 space-y-1 text-xs">
        <li className="font-medium">{limitText(plan.limits.clients, "clients")}</li>
        <li className="text-muted">{limitText(plan.limits.staff, "team logins")}</li>
        <li className="text-muted">{limitText(plan.limits.arns, "ARNs")}</li>
        {features.map(([k]) => (
          <li key={k} className="flex items-center gap-1 text-muted"><Check size={12} className="text-gain" /> {FEATURE_LABELS[k]}</li>
        ))}
      </ul>
      {canManage && !current && offered && (
        <Button small className="mt-4" variant={plan.contact_only ? "outline" : "primary"} onClick={onChoose}>
          {plan.contact_only ? "Contact us" : plan.is_free ? "Move to Free" : "Choose"}
        </Button>
      )}
    </div>
  );
}

function ProfileForm({ profile, canManage }: { profile: Profile; canManage: boolean }) {
  const client = useQueryClient();
  const [form, setForm] = useState({
    legal_name: profile.legal_name ?? "", address: profile.address ?? "", city: profile.city ?? "", pincode: profile.pincode ?? "",
    state_code: profile.state_code ?? "", gstin: profile.gstin ?? "", billing_email: profile.billing_email ?? "",
  });
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => api.put<Profile>("/billing/profile", {
      ...form, city: form.city || null, pincode: form.pincode || null, gstin: form.gstin.trim() || null, billing_email: form.billing_email.trim() || null,
    }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["billing"] }),
  });
  const set = (key: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));
  const states = [{ value: "", label: "Choose the state" }, ...Object.entries(profile.states).map(([code, name]) => ({ value: code, label: `${name} (${code})` }))];
  return (
    <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
      <ErrorNote error={save.error} />
      <fieldset disabled={!canManage} className="grid gap-3 sm:grid-cols-2">
        <Field label="Legal name" hint="As registered for GST, or your own name">
          <Input value={form.legal_name} onChange={set("legal_name")} required minLength={2} />
        </Field>
        <Field label="GSTIN" hint="Leave empty if you are not registered for GST">
          <Input value={form.gstin} onChange={set("gstin")} maxLength={15} className="uppercase" placeholder="27AAPFU0939F1ZV" />
        </Field>
        <Field label="Address" className="sm:col-span-2">
          <Input value={form.address} onChange={set("address")} required minLength={5} />
        </Field>
        <Field label="City"><Input value={form.city} onChange={set("city")} /></Field>
        <Field label="PIN code"><Input value={form.pincode} onChange={set("pincode")} inputMode="numeric" maxLength={6} /></Field>
        <Field label="State" hint="Decides whether the invoice shows IGST or CGST and SGST">
          <Select value={form.state_code} onChange={set("state_code")} options={states} required />
        </Field>
        <Field label="Send invoices to"><Input type="email" value={form.billing_email} onChange={set("billing_email")} /></Field>
      </fieldset>
      {canManage && (
        <div className="mt-4 flex justify-end">
          <Button variant="primary" type="submit" disabled={save.isPending || !form.state_code}>Save billing details</Button>
        </div>
      )}
    </form>
  );
}

type Pending = { kind: "change"; plan: Plan; cycle: Cycle } | { kind: "cancel" };

export default function BillingPage() {
  const client = useQueryClient();
  const router = useRouter();
  const [cycle, setCycle] = useState<Cycle>("monthly");
  const [pending, setPending] = useState<Pending | null>(null);
  const [practice, setPractice] = useState<Checkout | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [checkoutError, setCheckoutError] = useState<string | null>(null);
  const { data, error, isLoading } = useQuery({ queryKey: ["billing"], queryFn: () => api.get<Billing>("/billing") });
  const refresh = () => {
    client.invalidateQueries({ queryKey: ["billing"] });
    client.invalidateQueries({ queryKey: ["billing-status"] });
  };
  const verify = useMutation({
    mutationFn: (r: RazorpayResponse) => api.post("/billing/checkout/verify", r),
    onSuccess: () => { setNote("Payment received. Your plan updates in a moment."); refresh(); },
  });
  const simulate = useMutation({
    mutationFn: (outcome: "pay" | "fail" | "halt" | "end") => api.post("/billing/practice", { outcome }),
    onSuccess: refresh,
  });

  async function openCheckout(c: Checkout) {
    if (c.simulated) {
      if (c.practice) return setPractice(c);
      return setCheckoutError("Payments are not switched on here yet, so a plan cannot be paid for. Ask the platform owner.");
    }
    setCheckoutError(null);
    try {
      await loadScript(c.script);
      if (!window.Razorpay) throw new Error("Razorpay's payment window could not be loaded.");
      const rzp = new window.Razorpay({
        key: c.key_id, subscription_id: c.subscription_id, name: c.name, description: c.description, prefill: c.prefill, notes: c.notes,
        handler: (r: RazorpayResponse) => verify.mutate(r),
        modal: { ondismiss: refresh },
      });
      rzp.on("payment.failed", (r) => setCheckoutError(r.error?.description ?? "The payment did not go through."));
      rzp.open();
    } catch (e) {
      setCheckoutError(e instanceof Error ? e.message : String(e));
    }
  }

  function done(r: ChangeResult) {
    setPending(null);
    refresh();
    if (r.checkout) void openCheckout(r.checkout);
    else if (r.message) setNote(r.message);
  }

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const sub = data.subscription;
  const current = sub?.plan ?? null;
  const status = sub ? STATUS_WORD[sub.status] ?? { word: sub.status, tone: "grey" as const } : null;
  const paying = !!sub?.razorpay_subscription_id && ["authenticated", "active", "pending"].includes(sub.status);
  const waiting = sub?.checkout?.plan ? { plan: sub.checkout.plan, cycle: sub.checkout.cycle } : null;
  const plans = data.plans;
  const usageRows: { key: keyof Usage; label: string }[] = [
    { key: "clients", label: "Clients" }, { key: "staff", label: "Team logins" }, { key: "investor_logins", label: "Investor logins" }, { key: "arns", label: "ARNs" },
  ];

  const paymentColumns: Column<Payment>[] = [
    { key: "paid_at", label: "Date", mobile: "title", render: (p) => fmtDate(p.paid_at), value: (p) => p.paid_at },
    { key: "amount", label: "Amount", align: "right", mobile: "value", render: (p) => inr(p.amount) },
    { key: "status", label: "Status", render: (p) => <Badge tone={p.status === "captured" ? "green" : p.status === "failed" ? "red" : "grey"}>{p.status === "captured" ? "paid" : p.status}</Badge> },
    { key: "period", label: "For", render: (p) => (p.period_start ? `${fmtDate(p.period_start)} to ${fmtDate(p.period_end)}` : "–"), value: (p) => p.period_start },
    { key: "method", label: "Paid by", render: (p) => p.method?.toUpperCase() ?? "–" },
    {
      key: "invoice_status", label: "GST invoice",
      render: (p) =>
        p.invoice_status === "skipped" ? "No invoice (nothing charged)"
        : p.status !== "captured" ? (p.error ?? "–")
        : p.invoice_status === "done" ? <Link href="/settings/billing/invoices" className="text-brand hover:underline">Sent</Link>
        : "Being prepared",
    },
  ];

  return (
    <>
      <PageHeader title="Billing" hint="Your plan is priced by the number of clients. Payments are taken monthly or yearly through Razorpay." />
      {!data.can_manage && <PartnerOnly />}
      {data.simulated && (
        <Notice>
          {data.practice
            ? "Practice mode: Razorpay is not connected, so plans are paid with a practice payment window and nothing is charged."
            : "Razorpay is not connected here yet, so plans cannot be paid for."}
        </Notice>
      )}
      {data.access.banner && (
        <div role="status" className={`mb-4 rounded-xl border px-3 py-2.5 text-sm ${data.access.read_only ? "border-loss/25 bg-loss/8 text-loss" : "border-amber-500/25 bg-amber-500/10 text-amber-800 dark:text-amber-200"}`}>
          {data.access.banner}
          {!!data.access.over?.length && (
            <ul className="mt-2 space-y-1">
              {data.access.over.map((o) => (
                <li key={o.resource} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
                  <span>
                    <span className="font-semibold tabular-nums">{o.used.toLocaleString("en-IN")}</span> {o.noun}, your plan allows{" "}
                    <span className="tabular-nums">{o.limit.toLocaleString("en-IN")}</span>
                    <span className="text-xs opacity-80"> ({(o.used - o.limit).toLocaleString("en-IN")} over)</span>
                  </span>
                  {TRIM[o.resource] && (
                    <Link href={TRIM[o.resource].href} className="text-xs font-medium underline underline-offset-2">{TRIM[o.resource].action}</Link>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {note && <p className="mb-4 rounded-xl border border-line bg-surface px-3 py-2.5 text-sm">{note}</p>}
      <ErrorNote error={checkoutError ?? verify.error} />

      <Card title="Your plan" className="mb-4" action={status && data.billed && <Badge tone={status.tone}>{status.word}</Badge>}>
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div className="min-w-0 text-sm">
            {!data.billed ? (
              <p className="text-muted">Your firm is not billed yet. Nothing is limited. Choose a plan below when you are ready.</p>
            ) : (
              <>
                <p className="text-lg font-semibold">{current?.name ?? "–"}{sub && !current?.is_free && !current?.contact_only && sub.status !== "trial" ? <span className="text-sm font-normal text-muted">, {sub.cycle}</span> : null}</p>
                {sub?.status === "trial" && sub.trial_ends_at && <p className="text-muted">Free trial until {fmtDate(sub.trial_ends_at)}. No card needed until then.</p>}
                {sub?.status === "active" && sub.current_end && !sub.cancel_at_period_end && <p className="text-muted">Renews on {fmtDate(sub.current_end)}.</p>}
                {sub?.cancel_at_period_end && <p className="text-muted">Ends on {fmtDate(sub.current_end)}. After that the account is read-only until you choose a plan again. Nothing is deleted.</p>}
                {sub?.next_plan && paying && !sub.cancel_at_period_end && (
                  <p className="text-muted">Moves to {sub.next_plan.name} on {fmtDate(sub.current_end)}.</p>
                )}
              </>
            )}
            {waiting && (
              <p className="mt-1 text-muted">
                You started paying for {waiting.plan.name}, {waiting.cycle}, but the payment is not finished. Nothing changes until it is.
              </p>
            )}
          </div>
          {data.can_manage && (
            <div className="flex flex-wrap gap-2">
              {waiting && (
                <Button variant="primary" onClick={() => setPending({ kind: "change", plan: waiting.plan, cycle: waiting.cycle })}><CreditCard size={15} /> Pay now</Button>
              )}
              {paying && !sub?.cancel_at_period_end && sub?.status !== "authenticated" && (
                <Button variant="danger" onClick={() => setPending({ kind: "cancel" })}>Cancel plan</Button>
              )}
            </div>
          )}
        </div>
      </Card>

      <StatGrid>
        {usageRows.map(({ key, label }) => {
          const u = data.usage[key];
          const full = u.limit != null && u.used >= u.limit;
          const over = u.limit != null && u.used > u.limit;
          return (
            <Stat key={key} label={label} value={u.used.toLocaleString("en-IN")} tone={full ? "text-loss" : undefined}
              sub={u.limit == null ? "no limit" : over ? `over the limit of ${u.limit.toLocaleString("en-IN")}` : full ? `limit of ${u.limit.toLocaleString("en-IN")} reached` : `of ${u.limit.toLocaleString("en-IN")}`} />
          );
        })}
      </StatGrid>

      <Card title="Plans" className="mb-4">
        <Tabs tabs={[{ value: "monthly", label: "Monthly" }, { value: "yearly", label: "Yearly, two months free" }]} value={cycle} onChange={setCycle} />
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
          {plans.map((p) => (
            <PlanCard key={p.id} plan={p} cycle={cycle} canManage={data.can_manage}
              current={!!current && current.id === p.id && sub?.status !== "trial" && (p.is_free || p.contact_only || sub?.cycle === cycle)}
              onChoose={() => (p.contact_only ? router.push("/contact") : setPending({ kind: "change", plan: p, cycle: p.is_free ? "monthly" : cycle }))} />
          ))}
        </div>
        <p className="mt-3 text-xs text-muted">
          Prices are before GST. Every charge stays at or under ₹15,000 with GST, so the auto-debit you set up once (UPI AutoPay or card) needs no approval each time.
          Going over a limit never hides your data: you can still see everything, but cannot add more until you upgrade.
        </p>
      </Card>

      {data.practice && data.can_manage && (sub?.razorpay_subscription_id || waiting) && (
        <Card title="Practice Razorpay events" className="mb-4">
          <p className="mb-3 text-sm text-muted">Try what happens when Razorpay reports a charge. Only in practice mode.</p>
          <ErrorNote error={simulate.error} />
          <div className="flex flex-wrap gap-2">
            <Button small onClick={() => simulate.mutate("pay")} disabled={simulate.isPending}><FlaskConical size={13} /> Next charge goes through</Button>
            <Button small onClick={() => simulate.mutate("fail")} disabled={simulate.isPending}>A charge fails</Button>
            <Button small onClick={() => simulate.mutate("halt")} disabled={simulate.isPending}>Razorpay stops trying</Button>
            <Button small onClick={() => simulate.mutate("end")} disabled={simulate.isPending}>Subscription ends</Button>
          </div>
        </Card>
      )}

      <Card title="Payments" className="mb-4">
        <DataTable rows={data.payments} columns={paymentColumns} rowKey={(p) => p.id} empty="No payments yet." />
      </Card>

      <Card title="Billing details for GST invoices">
        <ProfileForm key={data.profile.saved ? "saved" : "new"} profile={data.profile} canManage={data.can_manage} />
      </Card>

      {pending?.kind === "change" && (
        <ActionModal
          title={pending.plan.is_free ? "Move to Free?" : `Choose ${pending.plan.name}, ${pending.cycle}?`}
          message={
            pending.plan.is_free
              ? paying
                ? "You keep your current plan until the period you paid for ends, then move to Free. Free allows 25 clients."
                : "You move to Free now. Free allows 25 clients; you keep everything you already have."
              : paying
                ? "A bigger plan starts now. A smaller one starts when the period you paid for ends."
                : `You pay ${inr(pending.cycle === "yearly" ? pending.plan.price_yearly_with_gst : pending.plan.price_monthly_with_gst)} with GST ${pending.cycle === "yearly" ? "a year" : "a month"} through Razorpay${sub?.status === "trial" ? ", starting when your trial ends" : ""}. Nothing changes until the payment is set up. You can cancel any time.`
          }
          confirmLabel={pending.plan.is_free ? "Move to Free" : paying ? "Change plan" : "Continue to payment"}
          run={() => api.post<ChangeResult>("/billing/change", { plan_code: pending.plan.code, cycle: pending.cycle })}
          onClose={() => setPending(null)}
          onDone={done}
        />
      )}
      {pending?.kind === "cancel" && (
        <ActionModal
          title="Cancel your plan?"
          message="Your plan runs until the end of the period you paid for. After that the account is read-only: you can still see and export everything, and nothing is deleted. Choose a plan again at any time."
          confirmLabel="Cancel plan" danger
          run={() => api.post<ChangeResult>("/billing/cancel")}
          onClose={() => setPending(null)}
          onDone={done}
        />
      )}
      {practice && (
        <PracticeCheckout checkout={practice} onClose={() => { setPractice(null); refresh(); }}
          onPaid={() => { setPractice(null); setNote("Practice payment done."); refresh(); }} />
      )}
    </>
  );
}
