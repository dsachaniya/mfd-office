"use client";

/**
 * Charts drawn with d3 (scales and shapes) and animated with motion. Each one
 * draws itself in, shows a read-out under the pointer or finger, and is sized to
 * its container. Series in a legend can be switched off with a tap.
 */

import clsx from "clsx";
import { max as d3max, min as d3min } from "d3-array";
import { scaleBand, scaleLinear } from "d3-scale";
import { arc as d3arc, area as d3area, curveMonotoneX, line as d3line, pie as d3pie } from "d3-shape";
import { motion } from "motion/react";
import { useId, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { inr, inrShort } from "@/lib/format";
import { chartPalette, motion as tokens } from "@/lib/tokens";

export const PALETTE = chartPalette;

type Series = { key: string; label: string; color?: string };
type XYProps<T> = { data: T[]; x: keyof T & string; series: Series[]; height?: number; money?: boolean };
type Slice = { name: string; value: number | null };

const TOP = 10;
const BOTTOM = 24;

/** Width of an element, kept up to date. */
function useWidth() {
  const ref = useRef<HTMLDivElement>(null);
  const width = useSyncExternalStore(
    (cb) => {
      const el = ref.current;
      if (!el) return () => {};
      const ro = new ResizeObserver(cb);
      ro.observe(el);
      return () => ro.disconnect();
    },
    () => ref.current?.clientWidth ?? 0,
    () => 0,
  );
  return [ref, width] as const;
}

const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const colorOf = (s: Series, i: number) => s.color ?? chartPalette[i % chartPalette.length];

function fmt(v: number | null, money: boolean, short = false) {
  if (v == null) return "–";
  if (money) return short ? inrShort(v) : inr(v);
  return Math.abs(v) >= 1000 ? v.toLocaleString("en-IN", { maximumFractionDigits: 0 }) : String(Math.round(v * 100) / 100);
}

/** Every k-th label so they never overlap. */
function labelIndexes(n: number, width: number) {
  const fit = Math.max(2, Math.floor(width / 64));
  if (n <= fit) return [...Array(n).keys()];
  const step = Math.ceil(n / fit);
  const out = [];
  for (let i = 0; i < n; i += step) out.push(i);
  return out;
}

function Legend({ series, hidden, onToggle }: { series: Series[]; hidden: Set<string>; onToggle: (key: string) => void }) {
  if (series.length < 2) return null;
  return (
    <div className="mb-2 flex flex-wrap gap-1.5">
      {series.map((s, i) => (
        <button
          key={s.key}
          onClick={() => onToggle(s.key)}
          aria-pressed={!hidden.has(s.key)}
          className={clsx("flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs transition", hidden.has(s.key) ? "border-line text-muted opacity-60" : "border-line bg-surface-2")}
        >
          <span className="h-2 w-2 rounded-full" style={{ background: hidden.has(s.key) ? "var(--line)" : colorOf(s, i) }} />
          {s.label}
        </button>
      ))}
    </div>
  );
}

function Tip({ left, width, title, rows, money }: { left: number; width: number; title: string; rows: { label: string; color: string; value: number | null }[]; money: boolean }) {
  const w = 190;
  const x = Math.min(Math.max(left - w / 2, 0), Math.max(width - w, 0));
  return (
    <div className="pointer-events-none absolute top-0 z-10 rounded-xl border border-line bg-surface/95 px-3 py-2 text-xs shadow-pop backdrop-blur" style={{ left: x, width: w }}>
      <div className="mb-1 font-medium text-muted">{title}</div>
      {rows.map((r) => (
        <div key={r.label} className="flex items-center gap-2">
          <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: r.color }} />
          <span className="flex-1 truncate">{r.label}</span>
          <span className="num font-semibold">{fmt(r.value, money)}</span>
        </div>
      ))}
    </div>
  );
}

function useHidden() {
  const [hidden, setHidden] = useState<Set<string>>(new Set());
  const toggle = (key: string) =>
    setHidden((h) => {
      const n = new Set(h);
      if (n.has(key)) n.delete(key);
      else n.add(key);
      return n;
    });
  return [hidden, toggle] as const;
}

// ---------------------------------------------------------------- lines and areas

function LineArea<T extends object>({ data, x, series, height, money, area }: Required<Omit<XYProps<T>, "money">> & { money: boolean; area: boolean }) {
  const [ref, width] = useWidth();
  const [hidden, toggle] = useHidden();
  const [hover, setHover] = useState<number | null>(null);
  const uid = useId().replace(/:/g, "");
  const shown = series.map((s, i) => ({ ...s, color: colorOf(s, i) })).filter((s) => !hidden.has(s.key));
  const rows = data as Record<string, unknown>[];
  const n = rows.length;
  const plotH = height - TOP - BOTTOM;

  const { xs, y, ticks } = useMemo(() => {
    const vals = rows.flatMap((r) => shown.map((s) => num(r[s.key]))).filter((v): v is number => v != null);
    const lo = d3min(vals) ?? 0;
    const hi = d3max(vals) ?? 1;
    // money that only goes up (values, AUM) reads best from a little under its low; flows that cross zero keep zero
    const pad = (hi - lo) * 0.12 || Math.abs(hi) * 0.1 || 1;
    const domain: [number, number] = lo < 0 || (area && lo < hi * 0.35) ? [Math.min(0, lo), hi + pad * 0.3] : [lo - pad, hi + pad * 0.3];
    const y = scaleLinear().domain(domain).nice(4).range([TOP + plotH, TOP]);
    const xs = (i: number) => (n < 2 ? width / 2 : (i / (n - 1)) * width);
    return { xs, y, ticks: y.ticks(4) };
  }, [rows, shown, width, plotH, n, area]);

  const pick = (e: React.PointerEvent<SVGRectElement>) => {
    const box = e.currentTarget.getBoundingClientRect();
    const i = n < 2 ? 0 : Math.round(((e.clientX - box.left) / box.width) * (n - 1));
    setHover(Math.min(Math.max(i, 0), n - 1));
  };

  const labels = labelIndexes(n, width);
  return (
    <div>
      <Legend series={series} hidden={hidden} onToggle={toggle} />
      <div ref={ref} className="relative select-none" style={{ height }}>
        {width > 0 && (
          <svg width={width} height={height} className="overflow-visible">
            <defs>
              <clipPath id={`clip-${uid}`}>
                <motion.rect x={0} y={0} height={height} initial={{ width: 0 }} animate={{ width }} transition={{ duration: 0.9, ease: tokens.easeOut }} />
              </clipPath>
              {shown.map((s) => (
                <linearGradient key={s.key} id={`fill-${uid}-${s.key}`} x1="0" x2="0" y1="0" y2="1">
                  <stop offset="0%" stopColor={s.color} stopOpacity={0.28} />
                  <stop offset="100%" stopColor={s.color} stopOpacity={0} />
                </linearGradient>
              ))}
            </defs>
            {ticks.map((t) => (
              <g key={t}>
                <line x1={0} x2={width} y1={y(t)} y2={y(t)} stroke="var(--line)" strokeDasharray="3 4" />
                <text x={0} y={y(t) - 4} fontSize={10} fill="var(--muted)" className="num">{money ? fmt(t, true, true) : y.tickFormat(4)(t)}</text>
              </g>
            ))}
            <g clipPath={`url(#clip-${uid})`}>
              {shown.map((s) => {
                const defined = (r: Record<string, unknown>) => num(r[s.key]) != null;
                const path = d3line<Record<string, unknown>>().defined(defined).x((_, i) => xs(i)).y((r) => y(num(r[s.key])!)).curve(curveMonotoneX)(rows) ?? "";
                const fill = area
                  ? (d3area<Record<string, unknown>>().defined(defined).x((_, i) => xs(i)).y0(y(Math.max(y.domain()[0], 0))).y1((r) => y(num(r[s.key])!)).curve(curveMonotoneX)(rows) ?? "")
                  : "";
                return (
                  <g key={s.key}>
                    {area && <path d={fill} fill={`url(#fill-${uid}-${s.key})`} />}
                    <path d={path} fill="none" stroke={s.color} strokeWidth={2.2} strokeLinejoin="round" strokeLinecap="round" />
                  </g>
                );
              })}
            </g>
            {labels.map((i) => (
              <text key={i} x={xs(i)} y={height - 6} fontSize={10} fill="var(--muted)" textAnchor={i === 0 ? "start" : i === n - 1 ? "end" : "middle"}>
                {String(rows[i]?.[x] ?? "")}
              </text>
            ))}
            {hover != null && (
              <g>
                <line x1={xs(hover)} x2={xs(hover)} y1={TOP} y2={TOP + plotH} stroke="var(--muted)" strokeOpacity={0.4} />
                {shown.map((s) => {
                  const v = num(rows[hover]?.[s.key]);
                  return v == null ? null : <circle key={s.key} cx={xs(hover)} cy={y(v)} r={4.5} fill="var(--surface)" stroke={s.color} strokeWidth={2.2} />;
                })}
              </g>
            )}
            <rect x={0} y={0} width={width} height={height} fill="transparent" style={{ touchAction: "pan-y" }}
              onPointerMove={pick} onPointerDown={pick} onPointerLeave={() => setHover(null)} />
          </svg>
        )}
        {hover != null && width > 0 && (
          <Tip left={xs(hover)} width={width} money={money} title={String(rows[hover]?.[x] ?? "")}
            rows={shown.map((s) => ({ label: s.label, color: s.color, value: num(rows[hover]?.[s.key]) }))} />
        )}
      </div>
    </div>
  );
}

/** Filled trend line over time. `x` is the key holding the label for each point. */
export function Trend<T extends object>({ data, x, series, height = 240, money = true }: XYProps<T>) {
  return <LineArea data={data} x={x} series={series} height={height} money={money} area />;
}

/** Plain lines, for comparing schemes or a goal's projected path. */
export function Lines<T extends object>({ data, x, series, height = 260, money = false }: XYProps<T>) {
  return <LineArea data={data} x={x} series={series} height={height} money={money} area={false} />;
}

// ---------------------------------------------------------------- bars

export function Bars<T extends object>({ data, x, series, height = 240, money = true, stacked }: XYProps<T> & { stacked?: boolean }) {
  const [ref, width] = useWidth();
  const [hidden, toggle] = useHidden();
  const [hover, setHover] = useState<number | null>(null);
  const shown = series.map((s, i) => ({ ...s, color: colorOf(s, i) })).filter((s) => !hidden.has(s.key));
  const rows = data as Record<string, unknown>[];
  const n = rows.length;
  const plotH = height - TOP - BOTTOM;

  const { band, inner, y } = useMemo(() => {
    const totals = rows.map((r) => (stacked ? shown.reduce((a, s) => a + Math.max(num(r[s.key]) ?? 0, 0), 0) : 0));
    const vals = stacked ? totals : rows.flatMap((r) => shown.map((s) => num(r[s.key]) ?? 0));
    const y = scaleLinear().domain([Math.min(0, d3min(vals) ?? 0), Math.max(0, d3max(vals) ?? 1) || 1]).nice(4).range([TOP + plotH, TOP]);
    const band = scaleBand<number>().domain([...Array(n).keys()]).range([0, width]).paddingInner(0.28).paddingOuter(0.1);
    const inner = scaleBand<string>().domain(shown.map((s) => s.key)).range([0, band.bandwidth()]).padding(0.12);
    return { band, inner, y };
  }, [rows, shown, width, plotH, n, stacked]);

  const pick = (e: React.PointerEvent<SVGRectElement>) => {
    const box = e.currentTarget.getBoundingClientRect();
    const px = e.clientX - box.left;
    const step = band.step();
    setHover(Math.min(Math.max(Math.floor((px - band.paddingOuter() * step) / step), 0), n - 1));
  };
  const zero = y(0);
  const labels = labelIndexes(n, width);
  return (
    <div>
      <Legend series={series} hidden={hidden} onToggle={toggle} />
      <div ref={ref} className="relative select-none" style={{ height }}>
        {width > 0 && (
          <svg width={width} height={height} className="overflow-visible">
            {y.ticks(4).map((t) => (
              <g key={t}>
                <line x1={0} x2={width} y1={y(t)} y2={y(t)} stroke="var(--line)" strokeDasharray={t === 0 ? undefined : "3 4"} />
                <text x={0} y={y(t) - 4} fontSize={10} fill="var(--muted)" className="num">{fmt(t, money, true)}</text>
              </g>
            ))}
            {hover != null && <rect x={band(hover)! - 3} y={TOP} width={band.bandwidth() + 6} height={plotH} rx={6} fill="var(--surface-2)" />}
            {rows.map((r, i) => {
              let stack = 0;
              return shown.map((s) => {
                const v = num(r[s.key]) ?? 0;
                let top: number, bottom: number, bx: number, bw: number;
                if (stacked) {
                  bottom = y(stack);
                  stack += Math.max(v, 0);
                  top = y(stack);
                  bx = band(i)!;
                  bw = band.bandwidth();
                } else {
                  top = Math.min(y(v), zero);
                  bottom = Math.max(y(v), zero);
                  bx = band(i)! + inner(s.key)!;
                  bw = inner.bandwidth();
                }
                const h = Math.max(bottom - top, v ? 1 : 0);
                return (
                  <motion.rect
                    key={s.key}
                    x={bx}
                    width={bw}
                    rx={Math.min(4, bw / 2)}
                    fill={s.color}
                    fillOpacity={hover == null || hover === i ? 1 : 0.55}
                    initial={{ y: v < 0 ? zero : stacked ? bottom : zero, height: 0 }}
                    animate={{ y: top, height: h }}
                    transition={{ duration: 0.55, ease: tokens.easeOut, delay: Math.min(i * 0.015, 0.3) }}
                  />
                );
              });
            })}
            {labels.map((i) => (
              <text key={i} x={band(i)! + band.bandwidth() / 2} y={height - 6} fontSize={10} fill="var(--muted)" textAnchor="middle">
                {String(rows[i]?.[x] ?? "")}
              </text>
            ))}
            <rect x={0} y={0} width={width} height={height} fill="transparent" style={{ touchAction: "pan-y" }}
              onPointerMove={pick} onPointerDown={pick} onPointerLeave={() => setHover(null)} />
          </svg>
        )}
        {hover != null && width > 0 && (
          <Tip left={band(hover)! + band.bandwidth() / 2} width={width} money={money} title={String(rows[hover]?.[x] ?? "")}
            rows={shown.map((s) => ({ label: s.label, color: s.color, value: num(rows[hover]?.[s.key]) }))} />
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- donut

/** Donut with a legend listing each slice's share. Point at a slice or a legend row to read it. */
export function Donut({ data, height = 220 }: { data: Slice[]; height?: number }) {
  const [active, setActive] = useState<number | null>(null);
  const uid = useId().replace(/:/g, "");
  const rows = data.filter((d) => (d.value ?? 0) > 0) as { name: string; value: number }[];
  const total = rows.reduce((a, d) => a + d.value, 0);
  const size = height;
  const r = size / 2 - 6;
  const arcs = useMemo(() => d3pie<{ name: string; value: number }>().value((d) => d.value).sort(null).padAngle(rows.length > 1 ? 0.014 : 0)(rows), [rows]);
  if (!total) return <div className="py-8 text-center text-sm text-muted">No data</div>;

  const base = d3arc<(typeof arcs)[number]>().innerRadius(r * 0.66).outerRadius(r).cornerRadius(5);
  const big = d3arc<(typeof arcs)[number]>().innerRadius(r * 0.66 - 2).outerRadius(r + 5).cornerRadius(5);
  const focus = active != null ? rows[active] : null;
  const mid = r * 0.83;

  return (
    <div className="flex flex-col items-center gap-5 sm:flex-row sm:items-center">
      <div className="relative shrink-0" style={{ width: size, height: size }}>
        <svg width={size} height={size} viewBox={`${-size / 2} ${-size / 2} ${size} ${size}`} onPointerLeave={() => setActive(null)}>
          <defs>
            <mask id={`reveal-${uid}`}>
              <motion.circle r={mid} fill="none" stroke="white" strokeWidth={r * 0.5} transform="rotate(-90)"
                initial={{ pathLength: 0 }} animate={{ pathLength: 1 }} transition={{ duration: 0.85, ease: tokens.easeOut }} />
            </mask>
          </defs>
          <g mask={`url(#reveal-${uid})`}>
            {arcs.map((a, i) => (
              <path
                key={a.data.name}
                d={(active === i ? big : base)(a) ?? ""}
                fill={chartPalette[i % chartPalette.length]}
                opacity={active == null || active === i ? 1 : 0.35}
                className="cursor-pointer transition-opacity duration-150"
                onPointerEnter={() => setActive(i)}
                onPointerDown={() => setActive(i)}
              />
            ))}
          </g>
        </svg>
        <div className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center px-8 text-center">
          <div className="max-w-full truncate text-[11px] text-muted">{focus ? focus.name : "Total"}</div>
          <div className="num text-lg font-semibold leading-tight">{inrShort(focus ? focus.value : total)}</div>
          {focus && <div className="num text-[11px] text-muted">{((focus.value / total) * 100).toFixed(1)}%</div>}
        </div>
      </div>
      <ul className="w-full min-w-0 flex-1 space-y-0.5 text-sm">
        {rows.map((d, i) => (
          <li
            key={d.name}
            onPointerEnter={() => setActive(i)}
            onPointerLeave={() => setActive(null)}
            onClick={() => setActive(active === i ? null : i)}
            className={clsx("flex cursor-default items-center gap-2 rounded-lg px-2 py-1.5 transition-colors", active === i && "bg-surface-2")}
          >
            <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: chartPalette[i % chartPalette.length] }} />
            <span className="min-w-0 flex-1 truncate">{d.name}</span>
            <span className="num text-xs text-muted">{((d.value / total) * 100).toFixed(1)}%</span>
            <span className="num w-20 text-right font-medium">{inrShort(d.value)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

// ---------------------------------------------------------------- small pieces

/** A tiny trend line with no axes, for hero cards. Draws in left to right. */
export function Sparkline({ values, height = 56, color = "currentColor", className }: { values: number[]; height?: number; color?: string; className?: string }) {
  const [ref, width] = useWidth();
  const uid = useId().replace(/:/g, "");
  const pts = values.filter((v) => Number.isFinite(v));
  if (pts.length < 2) return <div ref={ref} style={{ height }} className={className} />;
  const lo = Math.min(...pts), hi = Math.max(...pts);
  const y = scaleLinear().domain([lo - (hi - lo) * 0.1 || lo - 1, hi + (hi - lo) * 0.1 || hi + 1]).range([height - 2, 2]);
  const x = (i: number) => (i / (pts.length - 1)) * width;
  const line = d3line<number>().x((_, i) => x(i)).y((v) => y(v)).curve(curveMonotoneX)(pts) ?? "";
  const fill = d3area<number>().x((_, i) => x(i)).y0(height).y1((v) => y(v)).curve(curveMonotoneX)(pts) ?? "";
  return (
    <div ref={ref} style={{ height }} className={className}>
      {width > 0 && (
        <svg width={width} height={height} className="overflow-visible">
          <defs>
            <linearGradient id={`spark-${uid}`} x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" stopColor={color} stopOpacity={0.35} />
              <stop offset="100%" stopColor={color} stopOpacity={0} />
            </linearGradient>
            <clipPath id={`sclip-${uid}`}>
              <motion.rect y={-4} height={height + 8} initial={{ width: 0 }} animate={{ width: width + 6 }} transition={{ duration: 1, ease: tokens.easeOut, delay: 0.15 }} />
            </clipPath>
          </defs>
          <g clipPath={`url(#sclip-${uid})`}>
            <path d={fill} fill={`url(#spark-${uid})`} />
            <path d={line} fill="none" stroke={color} strokeWidth={2} strokeLinecap="round" />
            <circle cx={x(pts.length - 1)} cy={y(pts[pts.length - 1])} r={3.5} fill={color} />
          </g>
        </svg>
      )}
    </div>
  );
}

/** One bar split into shares, with a legend: "where is it held" at a glance. */
export function SplitBar({ data, money = true }: { data: Slice[]; money?: boolean }) {
  const rows = data.filter((d) => (d.value ?? 0) > 0) as { name: string; value: number }[];
  const total = rows.reduce((a, d) => a + d.value, 0);
  const [active, setActive] = useState<number | null>(null);
  if (!total) return <div className="py-4 text-center text-sm text-muted">No data</div>;
  return (
    <div className="@container">
      <div className="flex h-3.5 gap-[3px] overflow-hidden rounded-full" onPointerLeave={() => setActive(null)}>
        {rows.map((d, i) => (
          <motion.div
            key={d.name}
            className="h-full first:rounded-l-full last:rounded-r-full"
            style={{ background: chartPalette[i % chartPalette.length], opacity: active == null || active === i ? 1 : 0.35 }}
            initial={{ width: 0 }}
            animate={{ width: `${(d.value / total) * 100}%` }}
            transition={{ duration: 0.7, ease: tokens.easeOut, delay: 0.05 * i }}
            onPointerEnter={() => setActive(i)}
          />
        ))}
      </div>
      <ul className="mt-3 grid grid-cols-1 gap-x-6 gap-y-1 @lg:grid-cols-2">
        {rows.map((d, i) => (
          <li key={d.name} onPointerEnter={() => setActive(i)} onPointerLeave={() => setActive(null)}
            className={clsx("flex items-center gap-2 rounded-lg px-1.5 py-1 text-sm transition-colors", active === i && "bg-surface-2")}>
            <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: chartPalette[i % chartPalette.length] }} />
            <span className="min-w-0 flex-1 truncate">{d.name}</span>
            <span className="num text-xs text-muted">{((d.value / total) * 100).toFixed(0)}%</span>
            <span className="num w-20 text-right font-medium">{money ? inrShort(d.value) : d.value}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
