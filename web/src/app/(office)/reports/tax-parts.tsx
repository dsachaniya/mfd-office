"use client";

import { Download } from "lucide-react";
import { type Column, DataTable } from "@/components/data-table";
import { moneyCol } from "@/components/report-scope";
import { Field, Select } from "@/components/ui";
import { qs } from "@/lib/api";
import { num } from "@/lib/format";
import { type CgLine, HELD_OPTIONS, type Held, PERIOD_LABEL, type Row112A } from "./types";

/** "Funds" filter: what the firm sold, what the investor holds elsewhere, or both. */
export function HeldSelect({ value, onChange }: { value: Held; onChange: (v: Held) => void }) {
  return (
    <Field label="Funds">
      <Select aria-label="Funds" className="w-full lg:w-48" value={value} onChange={(e) => onChange(e.target.value as Held)} options={HELD_OPTIONS} />
    </Field>
  );
}

/** A file from the API (same-origin, cookie session) as a download button. */
export function DownloadLink({ path, params, children }: { path: string; params: Record<string, string | number | null | undefined>; children: React.ReactNode }) {
  return (
    <a
      href={`/api${path}${qs(params)}`}
      download
      className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-line bg-surface px-3 text-xs font-medium hover:border-brand/40 hover:bg-surface-2"
    >
      <Download size={14} />
      {children}
    </a>
  );
}

const cgColumns: Column<CgLine>[] = [
  { key: "label", label: "Line", className: "min-w-64", render: (r) => (r.period ? `${r.label} · ${PERIOD_LABEL[r.period]}` : r.label), value: (r) => (r.period ? `${r.label} (${PERIOD_LABEL[r.period]})` : r.label) },
  { key: "rate", label: "Rate", align: "right" },
  moneyCol<CgLine>("proceeds", "Sale value"),
  moneyCol<CgLine>("cost", "Cost"),
  moneyCol<CgLine>("cost_for_tax", "Cost for tax"),
  moneyCol<CgLine>("taxable_gain", "Taxable gain", { signed: true }),
];

/** Schedule CG in short: one line per section (and per part of 2024-25). */
export function ScheduleCgTable({ lines, name }: { lines: CgLine[]; name: string }) {
  return <DataTable rows={lines} columns={cgColumns} rowKey={(r) => `${r.line}-${r.period ?? ""}`} exportName={name} empty="Nothing was sold in this year." />;
}

/** What a 112A row holds: the scheme, or for the consolidated row the funds it adds up. */
function rowFunds(r: Row112A): string {
  if (r.acquired === "BE") return r.scheme ?? r.name;
  const n = r.schemes.length;
  return `All units bought after 31 Jan 2018 · ${n} ${n === 1 ? "fund" : "funds"}`;
}

const s112Columns: Column<Row112A>[] = [
  { key: "name", label: "Scheme", className: "min-w-52", value: rowFunds, render: (r) => <span title={r.schemes.join(", ")}>{rowFunds(r)}</span> },
  { key: "isin", label: "ISIN (2)" },
  { key: "acquired", label: "Bought (1a)", value: (r) => (r.acquired === "BE" ? "On or before 31 Jan 2018" : "After 31 Jan 2018") },
  { key: "transferred", label: "Sold (1b)", value: (r) => (r.transferred === "BE" ? PERIOD_LABEL.before : PERIOD_LABEL.after) },
  { key: "units", label: "Units (4)", align: "right", render: (r) => (r.units == null ? "" : num(r.units, 4)) },
  moneyCol<Row112A>("full_value", "Sale value (6)"),
  moneyCol<Row112A>("cost", "Cost (8)"),
  moneyCol<Row112A>("fmv_total", "Value on 31 Jan 2018 (11)"),
  moneyCol<Row112A>("cost_without_indexation", "Cost for tax (7)"),
  moneyCol<Row112A>("balance", "Gain (14)", { signed: true }),
];

/** Schedule 112A rows as the return takes them (column numbers in brackets). Rupees are whole, as in the utility. */
export function Schedule112ATable({ rows, name }: { rows: Row112A[]; name: string }) {
  return (
    <DataTable
      rows={rows}
      columns={s112Columns}
      rowKey={(r, i) => `${r.client_id}-${r.scheme_id ?? r.isin}-${r.acquired}-${r.transferred}-${r.sell_date ?? ""}-${i}`}
      exportName={name}
      empty="No long-term gains on equity funds in this year."
    />
  );
}
