"use client";

import clsx from "clsx";
import { ArrowDownRight, ArrowUpRight } from "lucide-react";
import Link from "next/link";
import { Sparkline } from "./charts";
import { AnimatedValue } from "./ui";

/** The big number at the top of a home screen, on the firm's colour. */
export function Hero({ eyebrow, label, value, delta, deltaLabel, note, trend, children }: {
  eyebrow?: string;
  label: string;
  value: string;
  /** a gain or loss; its sign picks the arrow */
  delta?: { text: string; positive: boolean } | null;
  deltaLabel?: string;
  note?: React.ReactNode;
  trend?: number[];
  children?: React.ReactNode;
}) {
  return (
    <section className="relative mb-5 overflow-hidden rounded-[28px] bg-brand-deep px-5 pb-5 pt-5 text-white shadow-lg shadow-brand-deep/25 lg:mb-6 lg:px-7 lg:pt-6 animate-rise">
      {/* soft light shapes over the brand colour */}
      <div className="pointer-events-none absolute -right-16 -top-24 h-64 w-64 rounded-full bg-white/15 blur-3xl" />
      <div className="pointer-events-none absolute -bottom-24 -left-10 h-56 w-56 rounded-full bg-black/15 blur-3xl" />
      <div className="relative grid gap-4 lg:grid-cols-[1fr_minmax(0,420px)] lg:items-end">
        <div className="min-w-0">
          {eyebrow && <div className="mb-3 text-sm text-white/80">{eyebrow}</div>}
          <div className="text-xs font-medium uppercase tracking-wider text-white/70">{label}</div>
          <div className="num mt-1 text-[40px] font-semibold leading-none tracking-tight lg:text-5xl">
            <AnimatedValue value={value} />
          </div>
          {(delta || note) && (
            <div className="mt-3 flex flex-wrap items-center gap-2 text-sm">
              {delta && (
                <span className={clsx("inline-flex items-center gap-1 rounded-full px-2.5 py-1 font-medium backdrop-blur", delta.positive ? "bg-white/20" : "bg-black/20")}>
                  {delta.positive ? <ArrowUpRight size={14} /> : <ArrowDownRight size={14} />}
                  {delta.text}
                </span>
              )}
              {deltaLabel && <span className="text-white/80">{deltaLabel}</span>}
              {note && <span className="text-white/80">{note}</span>}
            </div>
          )}
        </div>
        {trend && trend.length > 1 && <Sparkline values={trend} height={72} color="#ffffff" className="text-white" />}
      </div>
      {children && <div className="relative mt-5">{children}</div>}
    </section>
  );
}

/** Small figures inside the hero, on a frosted strip. */
export function HeroFigures({ items }: { items: { label: string; value: string; sub?: string }[] }) {
  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
      {items.map((it) => (
        <div key={it.label} className="min-w-0 rounded-2xl bg-white/12 px-3 py-2.5 backdrop-blur-sm">
          <div className="truncate text-[11px] text-white/75">{it.label}</div>
          <div className="num truncate text-[15px] font-semibold"><AnimatedValue value={it.value} /></div>
          {it.sub && <div className="truncate text-[11px] text-white/70">{it.sub}</div>}
        </div>
      ))}
    </div>
  );
}

/** Round shortcut tiles under a hero: the few things people come to do. */
export function QuickActions({ items }: { items: { href: string; label: string; icon: React.ComponentType<{ size?: number }> }[] }) {
  return (
    <div className="no-scrollbar -mx-4 mb-5 flex gap-2 overflow-x-auto px-4 lg:mx-0 lg:mb-6 lg:grid lg:grid-cols-4 lg:px-0">
      {items.map(({ href, label, icon: Icon }) => (
        <Link
          key={href}
          href={href}
          className="flex min-w-[88px] shrink-0 flex-col items-center gap-2 rounded-2xl border border-line bg-surface px-3 py-3 text-center text-xs font-medium shadow-card transition active:scale-[0.97] lg:flex-row lg:justify-center lg:py-3.5 lg:text-sm hover:border-brand/40"
        >
          <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-brand/10 text-brand">
            <Icon size={18} />
          </span>
          {label}
        </Link>
      ))}
    </div>
  );
}
