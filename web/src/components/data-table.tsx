"use client";

import clsx from "clsx";
import { ArrowDown, ArrowUp, Download, Printer, Search } from "lucide-react";
import { useMemo, useState } from "react";
import { Button, Empty } from "./ui";

export type Column<T> = {
  key: string;
  label: string;
  /** Cell content; defaults to row[key]. */
  render?: (row: T) => React.ReactNode;
  /** Raw value for sorting, CSV and totals; defaults to row[key]. */
  value?: (row: T) => string | number | null | undefined;
  align?: "right";
  /** Show the column sum in the footer (or pass text / a function for a custom footer cell). */
  total?: boolean | ((rows: T[]) => React.ReactNode);
  /** Formatter used for the summed total. */
  format?: (n: number) => string;
  className?: string;
};

type Props<T> = {
  rows: T[];
  columns: Column<T>[];
  rowKey: (row: T, index: number) => string | number;
  /** File name (without .csv) — also turns on the Export and Print buttons. */
  exportName?: string;
  /** Show a filter box that searches every column's text. */
  searchable?: boolean;
  onRowClick?: (row: T) => void;
  empty?: string;
  initialSort?: { key: string; desc?: boolean };
  /** Extra controls placed on the toolbar's left. */
  toolbar?: React.ReactNode;
  pageSize?: number;
};

function raw<T>(col: Column<T>, row: T) {
  return col.value ? col.value(row) : ((row as Record<string, unknown>)[col.key] as string | number | null | undefined);
}

function toCsv<T>(rows: T[], columns: Column<T>[]): string {
  const cell = (v: unknown) => {
    const s = v == null ? "" : String(v);
    // leading = + - @ would run as a formula in a spreadsheet
    const safe = /^[=+\-@]/.test(s) && typeof v !== "number" ? `'${s}` : s;
    return /[",\n]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
  };
  return [columns.map((c) => cell(c.label)).join(","), ...rows.map((r) => columns.map((c) => cell(raw(c, r))).join(","))].join("\n");
}

export function downloadCsv(name: string, csv: string) {
  const url = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `${name}.csv`;
  a.click();
  URL.revokeObjectURL(url);
}

export function DataTable<T>({ rows, columns, rowKey, exportName, searchable, onRowClick, empty, initialSort, toolbar, pageSize = 100 }: Props<T>) {
  const [sort, setSort] = useState(initialSort ?? null);
  const [query, setQuery] = useState("");
  const [shown, setShown] = useState(pageSize);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    let out = q ? rows.filter((r) => columns.some((c) => String(raw(c, r) ?? "").toLowerCase().includes(q))) : rows;
    if (sort) {
      const col = columns.find((c) => c.key === sort.key);
      if (col) {
        out = [...out].sort((a, b) => {
          const x = raw(col, a), y = raw(col, b);
          if (x == null) return 1;
          if (y == null) return -1;
          const cmp = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
          return sort.desc ? -cmp : cmp;
        });
      }
    }
    return out;
  }, [rows, columns, query, sort]);

  const hasTotals = columns.some((c) => c.total);
  const visible = filtered.slice(0, shown);

  return (
    <div>
      {(searchable || exportName || toolbar) && (
        <div className="no-print mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            {searchable && (
              <div className="relative">
                <Search size={14} className="absolute left-2.5 top-2.5 text-muted" />
                <input
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Filter rows"
                  aria-label="Filter rows"
                  className="h-9 w-56 rounded-lg border border-line bg-surface pl-8 pr-3 text-sm outline-none focus:border-brand"
                />
              </div>
            )}
            {toolbar}
          </div>
          {exportName && (
            <div className="flex gap-2">
              <Button small onClick={() => downloadCsv(exportName, toCsv(filtered, columns))}>
                <Download size={14} /> Excel (CSV)
              </Button>
              <Button small onClick={() => window.print()}>
                <Printer size={14} /> Print / PDF
              </Button>
            </div>
          )}
        </div>
      )}
      {filtered.length === 0 ? (
        <Empty>{empty ?? "Nothing to show."}</Empty>
      ) : (
        <div className="overflow-x-auto rounded-xl border border-line bg-surface">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-line bg-canvas text-left text-xs text-muted">
                {columns.map((c) => (
                  <th key={c.key} className={clsx("whitespace-nowrap px-3 py-2 font-medium", c.align === "right" && "text-right")}>
                    <button
                      className="inline-flex items-center gap-1 hover:text-ink"
                      onClick={() => setSort((s) => (s?.key === c.key ? { key: c.key, desc: !s.desc } : { key: c.key, desc: c.align === "right" }))}
                    >
                      {c.label}
                      {sort?.key === c.key && (sort.desc ? <ArrowDown size={12} /> : <ArrowUp size={12} />)}
                    </button>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {visible.map((row, i) => (
                <tr
                  key={rowKey(row, i)}
                  onClick={onRowClick ? () => onRowClick(row) : undefined}
                  className={clsx("border-b border-line last:border-0", onRowClick && "cursor-pointer hover:bg-canvas")}
                >
                  {columns.map((c) => (
                    <td key={c.key} className={clsx("px-3 py-2", c.align === "right" && "num whitespace-nowrap text-right", c.className)}>
                      {c.render ? c.render(row) : (raw(c, row) ?? "–")}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
            {hasTotals && (
              <tfoot>
                <tr className="border-t border-line bg-canvas font-semibold">
                  {columns.map((c, i) => {
                    let content: React.ReactNode = i === 0 ? "Total" : "";
                    if (typeof c.total === "function") content = c.total(filtered);
                    else if (c.total) {
                      const sum = filtered.reduce((acc, r) => acc + (Number(raw(c, r)) || 0), 0);
                      content = c.format ? c.format(sum) : sum.toLocaleString("en-IN", { maximumFractionDigits: 2 });
                    }
                    return (
                      <td key={c.key} className={clsx("px-3 py-2", c.align === "right" && "num whitespace-nowrap text-right")}>
                        {content}
                      </td>
                    );
                  })}
                </tr>
              </tfoot>
            )}
          </table>
        </div>
      )}
      {filtered.length > shown && (
        <div className="no-print mt-3 text-center">
          <Button small onClick={() => setShown((n) => n + pageSize * 5)}>
            Show more ({filtered.length - shown} left)
          </Button>
        </div>
      )}
    </div>
  );
}
