import clsx from "clsx";
import { Check, ChevronDown } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { inr } from "@/lib/format";
import { GST_RATE, PLAN_INCLUDES, PLANS, type Plan, PRICING_FAQ, PRODUCT, SIGNUP_HREF, TRIAL_DAYS } from "@/lib/legal";

export const metadata: Metadata = {
  title: "Pricing",
  description: `${PRODUCT} plans for mutual fund distributors, priced by the number of clients. ${TRIAL_DAYS}-day free trial, no card needed.`,
};

function PlanCard({ plan }: { plan: Plan }) {
  return (
    <section
      aria-labelledby={`plan-${plan.code}`}
      className={clsx(
        "relative flex flex-col rounded-2xl border bg-surface p-5 shadow-card sm:p-6",
        plan.featured ? "border-brand/50 ring-2 ring-brand/20" : "border-line",
      )}
    >
      {plan.featured && (
        <span className="absolute -top-3 left-5 rounded-full bg-brand-deep px-2.5 py-0.5 text-[11px] font-semibold text-white">Suits most offices</span>
      )}
      <h2 id={`plan-${plan.code}`} className="text-base font-semibold">{plan.name}</h2>
      <p className="mt-1 min-h-10 text-sm text-muted">{plan.blurb}</p>
      <div className="mt-5">
        {plan.monthly != null ? (
          <p className="flex items-baseline gap-1.5">
            <span className="num text-3xl font-semibold tracking-tight">{inr(plan.monthly)}</span>
            <span className="text-sm text-muted">a month + GST</span>
          </p>
        ) : (
          <p className="text-3xl font-semibold tracking-tight">Quoted</p>
        )}
        <p className="mt-1 text-xs text-muted">
          {plan.clients != null ? `Up to ${plan.clients.toLocaleString("en-IN")} clients` : "Priced for your office"}
        </p>
      </div>
      <ul className="mt-5 flex-1 space-y-2.5 text-sm">
        {plan.features.map((f) => (
          <li key={f} className="flex gap-2">
            <Check size={16} className="mt-0.5 shrink-0 text-brand" aria-hidden />
            <span>{f}</span>
          </li>
        ))}
      </ul>
      <Link
        href={SIGNUP_HREF}
        className={clsx(
          "mt-6 inline-flex h-11 items-center justify-center rounded-xl text-sm font-medium transition-[filter,background-color,border-color] lg:h-10",
          plan.featured ? "bg-brand text-white shadow-sm shadow-brand/20 hover:brightness-110" : "border border-line bg-surface hover:border-brand/40 hover:bg-surface-2",
        )}
      >
        {plan.monthly != null ? "Start free trial" : "Start a trial and ask us"}
      </Link>
    </section>
  );
}

export default function Pricing() {
  return (
    <div className="mx-auto max-w-6xl px-4 pt-10 sm:px-6 sm:pt-16">
      <header className="mx-auto max-w-2xl text-center animate-rise">
        <p className="text-xs font-semibold uppercase tracking-wider text-brand">Pricing</p>
        <h1 className="mt-2 text-[30px] font-semibold leading-tight tracking-tight sm:text-[42px]">Priced by the clients you look after</h1>
        <p className="mt-4 text-[15px] leading-relaxed text-muted sm:text-base">
          One monthly price for your whole office. Investor logins are included for every client. Try everything free for {TRIAL_DAYS} days, no card needed.
        </p>
      </header>

      <div className="stagger mt-12 grid gap-5 sm:grid-cols-2 lg:grid-cols-4">
        {PLANS.map((plan) => (
          <PlanCard key={plan.code} plan={plan} />
        ))}
      </div>
      <p className="mt-4 text-center text-xs text-muted">
        Prices in Indian rupees, billed monthly, before GST at {GST_RATE}%. Cancel any time; see{" "}
        <Link href="/refunds" className="underline underline-offset-2 hover:text-ink">refunds and cancellation</Link>.
      </p>

      <section aria-labelledby="includes" className="mt-16 rounded-2xl border border-line bg-surface p-5 shadow-card sm:p-8">
        <h2 id="includes" className="text-lg font-semibold tracking-tight">Every plan includes</h2>
        <ul className="mt-5 grid gap-x-8 gap-y-3 text-sm sm:grid-cols-2">
          {PLAN_INCLUDES.map((f) => (
            <li key={f} className="flex gap-2">
              <Check size={16} className="mt-0.5 shrink-0 text-gain" aria-hidden />
              <span>{f}</span>
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby="faq" className="mx-auto mt-16 max-w-3xl">
        <h2 id="faq" className="text-center text-lg font-semibold tracking-tight">Questions</h2>
        <div className="mt-6 divide-y divide-line rounded-2xl border border-line bg-surface">
          {PRICING_FAQ.map((item) => (
            <details key={item.q} className="group px-4 sm:px-5">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-3 py-4 text-sm font-medium [&::-webkit-details-marker]:hidden">
                {item.q}
                <ChevronDown size={16} className="shrink-0 text-muted transition-transform group-open:rotate-180" aria-hidden />
              </summary>
              <p className="pb-4 text-sm leading-relaxed text-muted">{item.a}</p>
            </details>
          ))}
        </div>
      </section>
    </div>
  );
}
