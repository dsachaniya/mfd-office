"use client";

import { Area, AreaChart, Bar, BarChart, CartesianGrid, Cell, Legend, Line, LineChart, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { inr, inrShort } from "@/lib/format";

export const PALETTE = ["#0f766e", "#2563eb", "#d97706", "#7c3aed", "#db2777", "#0891b2", "#65a30d", "#64748b", "#dc2626", "#ca8a04"];

type Slice = { name: string; value: number | null };

/** Donut with a legend listing each slice's share. */
export function Donut({ data, height = 220 }: { data: Slice[]; height?: number }) {
  const rows = data.filter((d) => (d.value ?? 0) > 0) as { name: string; value: number }[];
  const total = rows.reduce((a, d) => a + d.value, 0);
  if (!total) return <div className="py-8 text-center text-sm text-muted">No data</div>;
  return (
    <div className="flex flex-wrap items-center gap-4">
      <div style={{ width: height, height }}>
        <ResponsiveContainer>
          <PieChart>
            <Pie data={rows} dataKey="value" nameKey="name" innerRadius="60%" outerRadius="95%" paddingAngle={1} stroke="none">
              {rows.map((_, i) => (
                <Cell key={i} fill={PALETTE[i % PALETTE.length]} />
              ))}
            </Pie>
            <Tooltip formatter={(v) => inr(Number(v))} />
          </PieChart>
        </ResponsiveContainer>
      </div>
      <ul className="min-w-40 flex-1 space-y-1.5 text-sm">
        {rows.map((d, i) => (
          <li key={d.name} className="flex items-center gap-2">
            <span className="h-2.5 w-2.5 shrink-0 rounded-sm" style={{ background: PALETTE[i % PALETTE.length] }} />
            <span className="flex-1 truncate">{d.name}</span>
            <span className="num text-muted">{((d.value / total) * 100).toFixed(1)}%</span>
            <span className="num w-24 text-right">{inrShort(d.value)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

type Series = { key: string; label: string; color?: string };

/** Filled trend line over time. `x` is the key holding the label for each point. */
export function Trend<T extends object>({ data, x, series, height = 240, money = true }: { data: T[]; x: keyof T & string; series: Series[]; height?: number; money?: boolean }) {
  const fmt = (v: number) => (money ? inrShort(v) : String(v));
  return (
    <div style={{ height }}>
      <ResponsiveContainer>
        <AreaChart data={data as object[]} margin={{ top: 8, right: 8, bottom: 0, left: 8 }}>
          <CartesianGrid stroke="#e2e8f0" vertical={false} />
          <XAxis dataKey={x as string} tick={{ fontSize: 11 }} tickLine={false} axisLine={false} />
          <YAxis tick={{ fontSize: 11 }} tickLine={false} axisLine={false} tickFormatter={fmt} width={70} />
          <Tooltip formatter={(v) => (money ? inr(Number(v)) : String(v))} />
          {series.length > 1 && <Legend wrapperStyle={{ fontSize: 12 }} />}
          {series.map((s, i) => (
            <Area key={s.key} type="monotone" dataKey={s.key} name={s.label} stroke={s.color ?? PALETTE[i]} fill={s.color ?? PALETTE[i]} fillOpacity={0.12} strokeWidth={2} />
          ))}
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}

export function Bars<T extends object>({ data, x, series, height = 240, money = true, stacked }: { data: T[]; x: keyof T & string; series: Series[]; height?: number; money?: boolean; stacked?: boolean }) {
  return (
    <div style={{ height }}>
      <ResponsiveContainer>
        <BarChart data={data as object[]} margin={{ top: 8, right: 8, bottom: 0, left: 8 }}>
          <CartesianGrid stroke="#e2e8f0" vertical={false} />
          <XAxis dataKey={x as string} tick={{ fontSize: 11 }} tickLine={false} axisLine={false} />
          <YAxis tick={{ fontSize: 11 }} tickLine={false} axisLine={false} tickFormatter={(v) => (money ? inrShort(v) : String(v))} width={70} />
          <Tooltip formatter={(v) => (money ? inr(Number(v)) : String(v))} />
          {series.length > 1 && <Legend wrapperStyle={{ fontSize: 12 }} />}
          {series.map((s, i) => (
            <Bar key={s.key} dataKey={s.key} name={s.label} fill={s.color ?? PALETTE[i]} radius={[3, 3, 0, 0]} stackId={stacked ? "a" : undefined} />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

/** Plain lines, for comparing schemes or a goal's projected path. */
export function Lines<T extends object>({ data, x, series, height = 260, money = false }: { data: T[]; x: keyof T & string; series: Series[]; height?: number; money?: boolean }) {
  return (
    <div style={{ height }}>
      <ResponsiveContainer>
        <LineChart data={data as object[]} margin={{ top: 8, right: 8, bottom: 0, left: 8 }}>
          <CartesianGrid stroke="#e2e8f0" vertical={false} />
          <XAxis dataKey={x as string} tick={{ fontSize: 11 }} tickLine={false} axisLine={false} minTickGap={40} />
          <YAxis tick={{ fontSize: 11 }} tickLine={false} axisLine={false} tickFormatter={(v) => (money ? inrShort(v) : String(v))} width={70} domain={["auto", "auto"]} />
          <Tooltip formatter={(v) => (money ? inr(Number(v)) : Number(v).toFixed(2))} />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          {series.map((s, i) => (
            <Line key={s.key} type="monotone" dataKey={s.key} name={s.label} stroke={s.color ?? PALETTE[i]} strokeWidth={2} dot={false} connectNulls />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}
