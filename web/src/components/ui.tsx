"use client";

import clsx from "clsx";
import { AlertCircle, Inbox, Info, X } from "lucide-react";
import { animate, AnimatePresence, motion, useDragControls, useReducedMotion } from "motion/react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useId, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import { motion as tokens } from "@/lib/tokens";

// ---------------------------------------------------------------- layout helpers

const PHONE_QUERY = "(max-width: 1023px)";

/** True below the `lg` breakpoint, where the app uses its phone layout. */
export function useIsPhone() {
  return useSyncExternalStore(
    (cb) => {
      const m = window.matchMedia(PHONE_QUERY);
      m.addEventListener("change", cb);
      return () => m.removeEventListener("change", cb);
    },
    () => window.matchMedia(PHONE_QUERY).matches,
    () => false,
  );
}

export function PageHeader({ title, hint, children }: { title: string; hint?: string; children?: React.ReactNode }) {
  return (
    <div className="mb-5 flex flex-wrap items-end justify-between gap-x-4 gap-y-3 lg:mb-6">
      <div className="min-w-0">
        <h1 className="text-[22px] font-semibold tracking-tight lg:text-2xl">{title}</h1>
        {hint && <p className="mt-1 max-w-2xl text-sm text-muted">{hint}</p>}
      </div>
      {children && <div className="no-print flex w-full flex-wrap items-center gap-2 sm:w-auto">{children}</div>}
    </div>
  );
}

export function Card({ title, action, className, children }: { title?: string; action?: React.ReactNode; className?: string; children: React.ReactNode }) {
  return (
    <section className={clsx("rounded-2xl border border-line bg-surface shadow-card", className)}>
      {(title || action) && (
        <header className="flex items-center justify-between gap-3 px-4 pt-4 sm:px-5">
          <h2 className="text-[15px] font-semibold tracking-tight">{title}</h2>
          {action && <div className="text-sm">{action}</div>}
        </header>
      )}
      <div className="p-4 sm:p-5">{children}</div>
    </section>
  );
}

// ---------------------------------------------------------------- numbers

const NUMBER = /-?\d[\d,]*(\.\d+)?/;

/**
 * Shows a value; if it is (or contains) a number, it counts up to it on first show
 * and glides to a new one when it changes. "₹7.57 Cr", "11.21%" and "36" all work.
 */
export function AnimatedValue({ value }: { value: React.ReactNode }) {
  const ref = useRef<HTMLSpanElement>(null);
  const previous = useRef<number | null>(null);
  const reduce = useReducedMotion();
  const text = typeof value === "number" ? String(value) : typeof value === "string" ? value : null;
  const match = text?.match(NUMBER);

  useLayoutEffect(() => {
    // write into React's own text node, so React can still update it afterwards
    const node = ref.current?.firstChild;
    if (!node || node.nodeType !== Node.TEXT_NODE || !text || !match || reduce) return;
    const raw = match[0];
    const target = Number(raw.replace(/,/g, ""));
    if (!Number.isFinite(target)) return;
    const decimals = match[1] ? match[1].length - 1 : 0;
    const grouped = raw.includes(",");
    const fmt = new Intl.NumberFormat("en-IN", { minimumFractionDigits: decimals, maximumFractionDigits: decimals, useGrouping: grouped });
    const head = text.slice(0, match.index);
    const tail = text.slice((match.index ?? 0) + raw.length);
    const from = previous.current ?? 0;
    previous.current = target;
    if (from === target) return;
    const controls = animate(from, target, {
      duration: Math.abs(target) < 100 && decimals === 0 ? 0.45 : 0.7,
      ease: tokens.easeOut,
      onUpdate: (v) => {
        node.nodeValue = head + fmt.format(v) + tail;
      },
      onComplete: () => {
        node.nodeValue = text;
      },
    });
    return () => {
      controls.stop();
      node.nodeValue = text;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- match is derived from text
  }, [text, reduce]);

  if (text === null) return <>{value}</>;
  return <span ref={ref}>{text}</span>;
}

export function Stat({ label, value, sub, tone }: { label: string; value: React.ReactNode; sub?: React.ReactNode; tone?: string }) {
  return (
    <div className="min-w-0 rounded-2xl border border-line bg-surface px-4 py-3.5 shadow-card transition-colors hover:border-brand/30">
      <div className="truncate text-xs font-medium text-muted">{label}</div>
      <div className={clsx("num mt-1.5 truncate text-[22px] font-semibold leading-tight tracking-tight", tone)}>
        <AnimatedValue value={value} />
      </div>
      {sub && <div className="num mt-1 truncate text-xs text-muted">{sub}</div>}
    </div>
  );
}

export function StatGrid({ children }: { children: React.ReactNode }) {
  return <div className="stagger mb-5 grid grid-cols-2 gap-3 lg:mb-6 lg:grid-cols-4">{children}</div>;
}

// ---------------------------------------------------------------- controls

type ButtonProps = React.ButtonHTMLAttributes<HTMLButtonElement> & { variant?: "primary" | "outline" | "ghost" | "danger"; small?: boolean };

export function Button({ variant = "outline", small, className, ...props }: ButtonProps) {
  return (
    <button
      {...props}
      className={clsx(
        "inline-flex select-none items-center justify-center gap-1.5 whitespace-nowrap rounded-xl font-medium transition-[transform,background-color,border-color,box-shadow,filter] duration-150 active:scale-[0.97] disabled:pointer-events-none disabled:opacity-50",
        small ? "h-9 px-3 text-xs lg:h-8" : "h-11 px-4 text-sm lg:h-9 lg:px-3.5",
        variant === "primary" && "bg-brand text-white shadow-sm shadow-brand/20 hover:brightness-110",
        variant === "outline" && "border border-line bg-surface hover:border-brand/40 hover:bg-surface-2",
        variant === "ghost" && "hover:bg-surface-2",
        variant === "danger" && "border border-loss/25 bg-loss/8 text-loss hover:bg-loss/15",
        className,
      )}
    />
  );
}

const controlBase =
  "h-11 rounded-xl border border-line bg-surface px-3.5 text-sm outline-none transition-[border-color,box-shadow] placeholder:text-muted/70 focus:border-brand focus:ring-4 focus:ring-brand/12 disabled:opacity-60 lg:h-9 lg:px-3";
/**
 * Full width on a phone. A plain width the caller passes (w-40, w-64 …) applies
 * from the computer layout up, so filters never push a phone screen sideways.
 */
const control = (className?: string) => {
  const cls = (className ?? "").replace(/(^|\s)w-(?!full\b)(\S+)/g, "$1w-full lg:w-$2");
  return clsx(controlBase, !/(^|\s)w-/.test(cls) && "w-full", cls);
};

export function Field({ label, hint, error, children, className }: { label: string; hint?: string; error?: string; children: React.ReactNode; className?: string }) {
  return (
    <label className={clsx("block", className)}>
      <span className="mb-1.5 block text-xs font-medium text-muted">{label}</span>
      {children}
      {hint && !error && <span className="mt-1 block text-xs text-muted">{hint}</span>}
      {error && <span className="mt-1 block text-xs text-loss">{error}</span>}
    </label>
  );
}

export function Input(props: React.InputHTMLAttributes<HTMLInputElement>) {
  return <input {...props} className={control(props.className)} />;
}

export function Textarea(props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return <textarea {...props} className={clsx(control(props.className), "h-auto min-h-24 py-2.5")} />;
}

export function Select({ options, ...props }: React.SelectHTMLAttributes<HTMLSelectElement> & { options: (string | { value: string | number; label: string })[] }) {
  return (
    <select {...props} className={clsx(control(props.className), "cursor-pointer appearance-none bg-[length:16px] bg-[right_0.7rem_center] bg-no-repeat pr-9")}
      style={{ backgroundImage: "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23889' stroke-width='2'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E\")", ...props.style }}>
      {options.map((o) => {
        const opt = typeof o === "string" ? { value: o, label: o } : o;
        return (
          <option key={opt.value} value={opt.value}>
            {opt.label}
          </option>
        );
      })}
    </select>
  );
}

const badgeTones = {
  green: "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300",
  red: "bg-red-500/12 text-red-700 dark:text-red-300",
  amber: "bg-amber-500/15 text-amber-800 dark:text-amber-300",
  blue: "bg-sky-500/12 text-sky-700 dark:text-sky-300",
  grey: "bg-slate-500/12 text-slate-600 dark:text-slate-300",
} as const;
const statusTone: Record<string, keyof typeof badgeTones> = {
  active: "green", approved: "green", allotted: "green", verified: "green", sent: "green", delivered: "green", opened: "blue",
  processed: "green", achieved: "green", on_track: "green",
  submitted: "amber", placed: "amber", payment_pending: "amber", pending: "amber", paused: "amber", queued: "amber",
  partial: "amber", draft: "grey", behind: "amber",
  rejected: "red", failed: "red", bounced: "red", cancelled: "red", ceased: "grey", none: "grey", dropped: "grey",
};

/** A status pill; the colour is picked from the status word unless `tone` is given. */
export function Badge({ children, tone }: { children: string; tone?: keyof typeof badgeTones }) {
  const t = tone ?? statusTone[children.toLowerCase().replace(/ /g, "_")] ?? "grey";
  return (
    <span className={clsx("inline-flex items-center whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-medium leading-5", badgeTones[t])}>
      {children.replace(/_/g, " ")}
    </span>
  );
}

// ---------------------------------------------------------------- dialogs

function useBodyLock(on: boolean) {
  useEffect(() => {
    if (!on) return;
    const before = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = before;
    };
  }, [on]);
}

/**
 * A dialog: centred on a computer, a bottom sheet on a phone that can be
 * dragged down to close. Rendered at the end of <body>.
 */
export function Modal({ title, open, onClose, children, wide }: { title: string; open: boolean; onClose: () => void; children: React.ReactNode; wide?: boolean }) {
  const phone = useIsPhone();
  const drag = useDragControls();
  useBodyLock(open);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);
  if (typeof document === "undefined") return null;

  return createPortal(
    <AnimatePresence>
      {open && (
        <div className="fixed inset-0 z-50">
          <motion.div
            className="absolute inset-0 bg-slate-950/45 backdrop-blur-[2px]"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.18 }}
            onClick={onClose}
          />
          {phone ? (
            <motion.div
              role="dialog"
              aria-modal="true"
              aria-label={title}
              className="absolute inset-x-0 bottom-0 flex max-h-[92dvh] flex-col rounded-t-[28px] bg-surface shadow-pop"
              initial={{ y: "100%" }}
              animate={{ y: 0 }}
              exit={{ y: "100%" }}
              transition={tokens.spring}
              drag="y"
              dragControls={drag}
              dragListener={false}
              dragConstraints={{ top: 0, bottom: 0 }}
              dragElastic={{ top: 0, bottom: 0.7 }}
              onDragEnd={(_, info) => (info.offset.y > 110 || info.velocity.y > 600) && onClose()}
            >
              <header className="cursor-grab touch-none px-5 pb-2 pt-2.5 active:cursor-grabbing" onPointerDown={(e) => drag.start(e)}>
                <div className="mx-auto mb-3 h-1.5 w-10 rounded-full bg-line" />
                <div className="flex items-center justify-between">
                  <h2 className="text-base font-semibold">{title}</h2>
                  <button onClick={onClose} aria-label="Close" className="-mr-1 rounded-full p-2 text-muted hover:bg-surface-2">
                    <X size={18} />
                  </button>
                </div>
              </header>
              <div className="overflow-y-auto overscroll-contain px-5 pb-[calc(1.25rem+var(--safe-bottom))] pt-2">{children}</div>
            </motion.div>
          ) : (
            <div className="pointer-events-none absolute inset-0 flex items-start justify-center overflow-y-auto p-4 pt-[8vh]">
              <motion.div
                role="dialog"
                aria-modal="true"
                aria-label={title}
                className={clsx("pointer-events-auto w-full rounded-2xl border border-line bg-surface shadow-pop", wide ? "max-w-3xl" : "max-w-lg")}
                initial={{ opacity: 0, y: 12, scale: 0.98 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={{ opacity: 0, y: 8, scale: 0.98 }}
                transition={{ duration: 0.2, ease: tokens.easeOut }}
              >
                <header className="flex items-center justify-between px-6 pb-1 pt-5">
                  <h2 className="text-base font-semibold">{title}</h2>
                  <button onClick={onClose} aria-label="Close" className="-mr-2 rounded-full p-1.5 text-muted hover:bg-surface-2">
                    <X size={18} />
                  </button>
                </header>
                <div className="px-6 pb-6 pt-3">{children}</div>
              </motion.div>
            </div>
          )}
        </div>
      )}
    </AnimatePresence>,
    document.body,
  );
}

// ---------------------------------------------------------------- navigation inside a page

/** Link tabs under a section, e.g. Reports → Valuation | Capital gains. Scrolls sideways on a phone.
 *  An item is active on its own path and every path under it, or with `exact` on its own path only. */
export function SubNav({ items }: { items: { href: string; label: string; exact?: boolean }[] }) {
  const path = usePathname();
  const id = useId();
  const bar = useRef<HTMLElement>(null);
  useEffect(() => {
    bar.current?.querySelector<HTMLElement>("[data-active=true]")?.scrollIntoView({ block: "nearest", inline: "center" });
  }, [path]);
  return (
    <nav ref={bar} className="no-print no-scrollbar -mx-4 mb-5 flex gap-1 overflow-x-auto px-4 lg:mx-0 lg:mb-6 lg:px-0">
      {items.map((item) => {
        const active = path === item.href || (!item.exact && path.startsWith(item.href + "/"));
        return (
          <Link
            key={item.href}
            href={item.href}
            data-active={active}
            className={clsx(
              "relative shrink-0 whitespace-nowrap rounded-full px-3.5 py-2 text-sm transition-colors",
              active ? "font-medium text-white" : "text-muted hover:bg-surface hover:text-ink",
            )}
          >
            {active && <motion.span layoutId={`subnav-${id}`} className="absolute inset-0 rounded-full bg-brand" transition={tokens.spring} />}
            <span className="relative">{item.label}</span>
          </Link>
        );
      })}
    </nav>
  );
}

/** Segmented control that switches content inside one page. */
export function Tabs<T extends string>({ tabs, value, onChange }: { tabs: { value: T; label: string }[]; value: T; onChange: (v: T) => void }) {
  const id = useId();
  return (
    <div className="no-print no-scrollbar -mx-4 mb-4 overflow-x-auto px-4 lg:mx-0 lg:px-0">
      <div role="tablist" className="inline-flex rounded-xl border border-line bg-surface-2 p-1">
        {tabs.map((t) => (
          <button
            key={t.value}
            role="tab"
            aria-selected={value === t.value}
            onClick={() => onChange(t.value)}
            className={clsx("relative shrink-0 whitespace-nowrap rounded-lg px-3.5 py-1.5 text-sm transition-colors", value === t.value ? "font-medium text-ink" : "text-muted hover:text-ink")}
          >
            {value === t.value && <motion.span layoutId={`tabs-${id}`} className="absolute inset-0 rounded-lg bg-surface shadow-card" transition={tokens.spring} />}
            <span className="relative">{t.label}</span>
          </button>
        ))}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- states

export function Empty({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center gap-2 rounded-2xl border border-dashed border-line px-4 py-10 text-center text-sm text-muted">
      <Inbox size={22} className="opacity-60" />
      {children}
    </div>
  );
}

export function Skeleton({ className }: { className?: string }) {
  return <div className={clsx("skeleton", className)} />;
}

/** Shimmering placeholder in the shape of a typical page while its data loads. */
export function Loading() {
  return (
    <div aria-busy="true" aria-label="Loading" className="space-y-4">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {[0, 1, 2, 3].map((i) => (
          <Skeleton key={i} className="h-[92px] rounded-2xl" />
        ))}
      </div>
      <Skeleton className="h-64 rounded-2xl" />
      <div className="space-y-2">
        {[0, 1, 2, 3].map((i) => (
          <Skeleton key={i} className="h-12 rounded-xl" />
        ))}
      </div>
    </div>
  );
}

export function ErrorNote({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <div role="alert" className="mb-3 flex items-start gap-2 rounded-xl border border-loss/25 bg-loss/8 px-3 py-2.5 text-sm text-loss">
      <AlertCircle size={16} className="mt-0.5 shrink-0" />
      <span>{error instanceof Error ? error.message : String(error)}</span>
    </div>
  );
}

/** Use around anything that is simulated or sample data, so nobody mistakes it for the real thing. */
export function Notice({ children }: { children: React.ReactNode }) {
  return (
    <div className="mb-4 flex items-start gap-2 rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2.5 text-sm text-amber-800 dark:text-amber-200">
      <Info size={16} className="mt-0.5 shrink-0" />
      <div>{children}</div>
    </div>
  );
}
