import {
  ArrowRight, Building2, Check, FileSpreadsheet, Layers, Lock, MapPin, Palette, ShieldCheck, UserRound, Users,
} from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { DISCLAIMERS, HOSTING, PRODUCT, SIGNUP_HREF, TRIAL_DAYS } from "@/lib/legal";
import { chartPalette } from "@/lib/tokens";
import { PublicFrame } from "./(public)/chrome";
import { HomeRedirect } from "./(public)/home-redirect";

export const metadata: Metadata = {
  title: `${PRODUCT}: portfolio software for mutual fund distributors`,
  description:
    "Load your RTA files, give every client a branded app that shows everything they own, and see your business in one place. Nothing is bought or sold here.",
};

const MIX = [
  { label: "Equity funds", share: 54 },
  { label: "Debt funds", share: 18 },
  { label: "Shares", share: 12 },
  { label: "Deposits and gold", share: 16 },
];

/** A sample investor screen drawn in markup, so it follows the theme and never goes stale. */
function SamplePortfolio() {
  return (
    <div className="relative mx-auto w-full max-w-md" aria-label="Sample investor screen with invented figures" role="img">
      <div aria-hidden className="absolute -inset-y-6 inset-x-0 -z-10 rounded-[2rem] bg-brand/10 blur-2xl sm:-inset-x-6" />
      <div className="rounded-3xl border border-line bg-surface p-5 shadow-pop sm:p-6">
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <span className="flex size-9 items-center justify-center rounded-xl bg-brand-deep text-xs font-semibold text-white">SW</span>
            <div className="leading-tight">
              <p className="text-sm font-semibold">Your adviser&apos;s name here</p>
              <p className="text-xs text-muted">Family portfolio</p>
            </div>
          </div>
          <span className="rounded-full bg-surface-2 px-2 py-0.5 text-[11px] text-muted">Sample figures</span>
        </div>

        <p className="mt-6 text-xs text-muted">Everything the family owns</p>
        <p className="num mt-1 text-[32px] font-semibold tracking-tight">₹1,24,38,600</p>
        <p className="num mt-0.5 text-sm">
          <span className="font-medium text-gain">+₹18,62,410</span> <span className="text-muted">gain · 13.4% a year</span>
        </p>

        <div className="mt-5 flex h-2.5 overflow-hidden rounded-full bg-surface-2">
          {MIX.map((m, i) => (
            <span key={m.label} style={{ width: `${m.share}%`, background: chartPalette[i] }} className="h-full first:rounded-l-full last:rounded-r-full" />
          ))}
        </div>
        <ul className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs">
          {MIX.map((m, i) => (
            <li key={m.label} className="flex items-center gap-1.5">
              <span className="size-2 shrink-0 rounded-full" style={{ background: chartPalette[i] }} />
              <span className="truncate text-muted">{m.label}</span>
              <span className="num ml-auto font-medium">{m.share}%</span>
            </li>
          ))}
        </ul>

        <div className="mt-5 divide-y divide-line rounded-2xl border border-line text-sm">
          <div className="flex items-center justify-between gap-3 px-3.5 py-3">
            <span className="text-muted">Through your adviser</span>
            <span className="num font-medium">₹86,10,250</span>
          </div>
          <div className="flex items-center justify-between gap-3 px-3.5 py-3">
            <span className="text-muted">Held elsewhere</span>
            <span className="num font-medium">₹38,28,350</span>
          </div>
        </div>
      </div>
    </div>
  );
}

const SIDES = [
  {
    icon: Building2,
    title: "For your office",
    points: [
      "Load CAMS and KFintech files; folios, transactions and SIPs fill themselves in",
      "AUM, flows, SIP book and brokerage across every ARN",
      "Portfolio, capital gains and family reports in a click",
      "Goals, calculators, birthday and SIP reminders",
    ],
  },
  {
    icon: UserRound,
    title: "For your investors",
    points: [
      "A private sign-in on your own link, with your name and logo",
      "Funds bought through you next to what they hold elsewhere",
      "Shares, deposits, gold, property and loans in the same view",
      "Value, gains and returns, updated with each day's NAV",
    ],
  },
];

const STEPS = [
  { icon: FileSpreadsheet, title: "Load your registrar files", text: "Drop in the files CAMS and KFintech send you. Clients, folios and transactions are built from them." },
  { icon: Palette, title: "Put your name on it", text: "Add your logo and colour. Your clients sign in at your own link and see your firm, not ours." },
  { icon: Users, title: "Invite your clients", text: "Each client gets a login. They can add a CAS statement to bring in what they hold elsewhere." },
];

const TRUST = [
  { icon: MapPin, title: "Kept in India", text: `Hosted in ${HOSTING.region.replace(", ap-south-1", "")}. Data and backups never leave the country.` },
  { icon: Lock, title: "Encrypted and kept apart", text: "Encrypted in transit and at rest. Each firm's data is walled off from every other firm's." },
  { icon: ShieldCheck, title: "Never transacts", text: "No orders, no money, no units move through it. It shows investments; it does not touch them." },
];

export default function Home() {
  return (
    <PublicFrame>
      <HomeRedirect />

      <section className="mx-auto grid max-w-6xl items-center gap-12 px-4 pb-8 pt-10 sm:px-6 sm:pt-16 lg:grid-cols-[1.1fr_1fr] lg:gap-16 lg:pt-24">
        <div className="animate-rise">
          <p className="inline-flex items-center gap-1.5 rounded-full border border-line bg-surface px-3 py-1 text-xs font-medium text-muted">
            <Layers size={13} className="text-brand" aria-hidden /> For mutual fund distributors
          </p>
          <h1 className="mt-5 text-[34px] font-semibold leading-[1.1] tracking-tight sm:text-5xl lg:text-[56px]">
            Your clients&apos; whole portfolio, <span className="text-brand">under your name.</span>
          </h1>
          <p className="mt-5 max-w-xl text-base leading-relaxed text-muted sm:text-lg">
            {PRODUCT} reads your registrar files and gives every client a branded app that shows everything they own, wherever they
            bought it. Your office gets the reports and business numbers. Nothing is bought or sold here.
          </p>
          <div className="mt-8 flex flex-col gap-3 sm:flex-row sm:items-center">
            <Link
              href={SIGNUP_HREF}
              className="inline-flex h-12 items-center justify-center gap-2 rounded-xl bg-brand px-5 text-sm font-medium text-white shadow-sm shadow-brand/25 transition-[filter] hover:brightness-110"
            >
              Start free trial <ArrowRight size={16} aria-hidden />
            </Link>
            <Link
              href="/pricing"
              className="inline-flex h-12 items-center justify-center rounded-xl border border-line bg-surface px-5 text-sm font-medium transition-colors hover:border-brand/40 hover:bg-surface-2"
            >
              See pricing
            </Link>
          </div>
          <p className="mt-4 text-xs text-muted">{TRIAL_DAYS} days free, no card needed. Already a member? <Link href="/login" className="font-medium text-brand hover:underline">Sign in</Link></p>
        </div>
        <SamplePortfolio />
      </section>

      <section aria-labelledby="sides" className="mx-auto max-w-6xl px-4 pt-16 sm:px-6 sm:pt-24">
        <h2 id="sides" className="max-w-2xl text-2xl font-semibold tracking-tight sm:text-3xl">One app, two sides</h2>
        <p className="mt-2 max-w-2xl text-[15px] text-muted">The office runs the book; each investor sees their own money, clearly.</p>
        <div className="stagger mt-8 grid gap-5 md:grid-cols-2">
          {SIDES.map((side) => (
            <div key={side.title} className="rounded-2xl border border-line bg-surface p-5 shadow-card sm:p-6">
              <div className="flex items-center gap-2.5">
                <span className="flex size-9 items-center justify-center rounded-xl bg-brand/10 text-brand">
                  <side.icon size={18} aria-hidden />
                </span>
                <h3 className="text-base font-semibold">{side.title}</h3>
              </div>
              <ul className="mt-4 space-y-2.5 text-sm">
                {side.points.map((p) => (
                  <li key={p} className="flex gap-2.5">
                    <Check size={16} className="mt-0.5 shrink-0 text-brand" aria-hidden />
                    <span>{p}</span>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      </section>

      <section aria-labelledby="how" className="mx-auto max-w-6xl px-4 pt-16 sm:px-6 sm:pt-24">
        <h2 id="how" className="text-2xl font-semibold tracking-tight sm:text-3xl">Up and running in an afternoon</h2>
        <ol className="stagger mt-8 grid gap-5 md:grid-cols-3">
          {STEPS.map((step, i) => (
            <li key={step.title} className="rounded-2xl border border-line bg-surface p-5 shadow-card">
              <div className="flex items-center justify-between">
                <step.icon size={20} className="text-brand" aria-hidden />
                <span className="num text-sm font-semibold text-muted">{i + 1}</span>
              </div>
              <h3 className="mt-4 font-semibold">{step.title}</h3>
              <p className="mt-1.5 text-sm leading-relaxed text-muted">{step.text}</p>
            </li>
          ))}
        </ol>
      </section>

      <section aria-labelledby="trust" className="mx-auto max-w-6xl px-4 pt-16 sm:px-6 sm:pt-24">
        <div className="rounded-3xl border border-line bg-surface-2 p-5 sm:p-8">
          <div className="flex flex-wrap items-end justify-between gap-3">
            <h2 id="trust" className="text-2xl font-semibold tracking-tight sm:text-3xl">Built for your clients&apos; trust</h2>
            <Link href="/security" className="inline-flex items-center gap-1 text-sm font-medium text-brand hover:underline">
              How we keep data safe <ArrowRight size={14} aria-hidden />
            </Link>
          </div>
          <div className="mt-6 grid gap-6 md:grid-cols-3">
            {TRUST.map((t) => (
              <div key={t.title}>
                <t.icon size={20} className="text-brand" aria-hidden />
                <h3 className="mt-3 font-semibold">{t.title}</h3>
                <p className="mt-1 text-sm leading-relaxed text-muted">{t.text}</p>
              </div>
            ))}
          </div>
        </div>
      </section>

      <section className="mx-auto max-w-6xl px-4 pt-16 sm:px-6 sm:pt-24">
        <div className="relative overflow-hidden rounded-3xl bg-brand-deep px-6 py-10 text-white sm:px-10 sm:py-14">
          <div aria-hidden className="absolute -right-20 -top-24 size-72 rounded-full bg-white/10 blur-3xl" />
          <div className="relative max-w-2xl">
            <h2 className="text-2xl font-semibold tracking-tight sm:text-3xl">See your own book in it this week</h2>
            <p className="mt-3 text-white/80">
              Start the {TRIAL_DAYS}-day trial, load last month&apos;s registrar files, and invite one family to try it.
            </p>
            <div className="mt-6 flex flex-col gap-3 sm:flex-row">
              <Link href={SIGNUP_HREF} className="inline-flex h-12 items-center justify-center gap-2 rounded-xl bg-white px-5 text-sm font-medium text-black/85 transition-opacity hover:opacity-90">
                Start free trial <ArrowRight size={16} aria-hidden />
              </Link>
              <Link href="/pricing" className="inline-flex h-12 items-center justify-center rounded-xl px-5 text-sm font-medium text-white ring-1 ring-white/40 transition-colors hover:bg-white/10">
                See pricing
              </Link>
            </div>
          </div>
        </div>
        <p className="mt-6 text-xs leading-relaxed text-muted">{DISCLAIMERS.accuracy}</p>
      </section>
    </PublicFrame>
  );
}
