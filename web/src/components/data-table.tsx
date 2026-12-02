"use client";

import clsx from "clsx";
import { ArrowDown, ArrowUp, ChevronDown, ChevronRight, Download, Printer, Search, X } from "lucide-react";
import { useCallback, useMemo, useState } from "react";
import { useCanExportHere } from "@/lib/session";
import { Button, Empty, useIsPhone } from "./ui";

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
  /**
   * Where the column goes when rows become cards on a phone. By default the first
   * column is the card's title, the "value" column (or the last summed one) sits on
   * the right, and the rest are details.
   */
  mobile?: "title" | "value" | "detail" | "hide";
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
  /** Hide the Excel (CSV) button. It is hidden anyway on an office page whose menu the login may not export. */
  noExport?: boolean;
};

function raw<T>(col: Column<T>, row: T) {
  return col.value ? col.value(row) : ((row as Record<string, unknown>)[col.key] as string | number | null | undefined);
}

function cell<T>(col: Column<T>, row: T): React.ReactNode {
  return col.render ? col.render(row) : (raw(col, row) ?? "–");
}

/** A number as the file should hold it: floating-point noise from sums and differences worked out in
 * the browser (948987.5300000003) dropped, real decimals (units, NAVs) kept. */
function csvNumber(n: number): string {
  return Number.isFinite(n) ? String(Number(n.toFixed(6))) : "";
}

function toCsv<T>(rows: T[], columns: Column<T>[]): string {
  const esc = (v: unknown) => {
    const s = v == null ? "" : typeof v === "number" ? csvNumber(v) : String(v);
    // leading = + - @ would run as a formula in a spreadsheet
    const safe = /^[=+\-@]/.test(s) && typeof v !== "number" ? `'${s}` : s;
    return /[",\n]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
  };
  const cols = columns.filter((c) => c.label);
  return [cols.map((c) => esc(c.label)).join(","), ...rows.map((r) => cols.map((c) => esc(raw(c, r))).join(","))].join("\n");
}

export function downloadCsv(name: string, csv: string) {
  const url = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `${name}.csv`;
  a.click();
  URL.revokeObjectURL(url);
}

function footer<T>(c: Column<T>, rows: T[]): React.ReactNode {
  if (typeof c.total === "function") return c.total(rows);
  if (!c.total) return null;
  const sum = rows.reduce((acc, r) => acc + (Number(raw(c, r)) || 0), 0);
  return c.format ? c.format(sum) : sum.toLocaleString("en-IN", { maximumFractionDigits: 2 });
}

/** Whether a sideways-scrolling box has more to show on its left and right, kept up to date as it
 * scrolls or changes size. */
function useScrollEdges() {
  const [edges, setEdges] = useState({ left: false, right: false });
  const measure = useCallback((el: HTMLElement) => {
    const left = el.scrollLeft > 1;
    const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 1;
    setEdges((e) => (e.left === left && e.right === right ? e : { left, right }));
  }, []);
  // a callback ref: the box exists only while the table shows (not on a phone, not when empty)
  const attach = useCallback(
    (el: HTMLDivElement | null) => {
      if (!el) return;
      measure(el);
      const watch = new ResizeObserver(() => measure(el));
      watch.observe(el);
      if (el.firstElementChild) watch.observe(el.firstElementChild);
      return () => watch.disconnect();
    },
    [measure],
  );
  const onScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => measure(e.currentTarget), [measure]);
  return { attach, edges, onScroll };
}

/** Splits columns into the parts of a phone card. */
function cardLayout<T>(columns: Column<T>[]) {
  const shown = columns.filter((c) => c.mobile !== "hide");
  const title = shown.find((c) => c.mobile === "title") ?? shown.find((c) => c.label) ?? shown[0];
  const value =
    shown.find((c) => c.mobile === "value") ??
    shown.find((c) => c !== title && c.key === "value") ??
    [...shown].reverse().find((c) => c !== title && c.align === "right" && c.total);
  const actions = shown.filter((c) => c !== title && c !== value && !c.label);
  const details = shown.filter((c) => c !== title && c !== value && c.label && c.mobile !== "title");
  return { title, value, actions, details };
}

function PhoneCards<T>({ rows, columns, rowKey, onRowClick }: Pick<Props<T>, "rows" | "columns" | "rowKey" | "onRowClick">) {
  const { title, value, actions, details } = useMemo(() => cardLayout(columns), [columns]);
  const [open, setOpen] = useState<Set<string | number>>(new Set());
  const SHOW = 4;
  return (
    <ul className="space-y-2">
      {rows.map((row, i) => {
        const key = rowKey(row, i);
        const expanded = open.has(key);
        const list = expanded ? details : details.slice(0, SHOW);
        const more = details.length > SHOW && !onRowClick;
        const toggle = () => setOpen((s) => { const n = new Set(s); if (n.has(key)) n.delete(key); else n.add(key); return n; });
        return (
          <li
            key={key}
            onClick={onRowClick ? () => onRowClick(row) : more ? toggle : undefined}
            className={clsx("rounded-2xl border border-line bg-surface p-3.5 shadow-card", (onRowClick || more) && "cursor-pointer transition-transform active:scale-[0.99]")}
          >
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0 flex-1 text-[15px] font-medium leading-snug [overflow-wrap:anywhere]">{cell(title, row)}</div>
              {value && <div className="num shrink-0 text-right text-[15px] font-semibold">{cell(value, row)}</div>}
              {onRowClick && <ChevronRight size={18} className="-mr-1 mt-0.5 shrink-0 text-muted" />}
            </div>
            {list.length > 0 && (
              <dl className="mt-2.5 grid grid-cols-2 gap-x-3 gap-y-1.5 text-xs">
                {list.map((c) => (
                  <div key={c.key} className="min-w-0">
                    <dt className="text-muted">{c.label}</dt>
                    <dd className="num truncate text-ink">{cell(c, row)}</dd>
                  </div>
                ))}
              </dl>
            )}
            {more && (
              <div className="mt-2 flex items-center gap-1 text-xs text-brand">
                <ChevronDown size={14} className={clsx("transition-transform", expanded && "rotate-180")} />
                {expanded ? "Less" : `${details.length - SHOW} more`}
              </div>
            )}
            {actions.length > 0 && (
              <div className="mt-3 flex flex-wrap justify-end gap-2 border-t border-line pt-3" onClick={(e) => e.stopPropagation()}>
                {actions.map((c) => (
                  <div key={c.key}>{cell(c, row)}</div>
                ))}
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

export function DataTable<T>({ rows, columns, rowKey, exportName, searchable, onRowClick, empty, initialSort, toolbar, pageSize = 100, noExport }: Props<T>) {
  const phone = useIsPhone();
  const download = useCanExportHere() && !noExport;
  const { attach: watchScroll, edges, onScroll } = useScrollEdges();
  // the first column (usually the name) stays put while the money columns scroll in beside it
  const pin = (i: number) => i === 0 && !!columns[0]?.label;
  const pinned = (bg: string) =>
    clsx("sticky left-0 z-[1]", bg, edges.left && "shadow-[6px_0_8px_-6px_rgb(0_0_0/0.18)]");
  const [sort, setSort] = useState(initialSort ?? null);
  const [query, setQuery] = useState("");
  const [shown, setShown] = useState(phone ? 30 : pageSize);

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

  const totals = columns.filter((c) => c.total);
  const visible = filtered.slice(0, shown);
  const sortable = columns.filter((c) => c.label);

  return (
    <div>
      {(searchable || exportName || toolbar) && (
        <div className="no-print mb-3 flex flex-wrap items-center gap-2">
          {searchable && (
            <div className="relative min-w-0 basis-full sm:max-w-xs sm:basis-auto">
              <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
              <input
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search"
                aria-label="Search rows"
                className="h-11 w-full rounded-xl border border-line bg-surface pl-9 pr-9 text-sm outline-none transition focus:border-brand focus:ring-4 focus:ring-brand/12 sm:w-64 lg:h-9"
              />
              {query && (
                <button aria-label="Clear search" onClick={() => setQuery("")} className="absolute right-2 top-1/2 -translate-y-1/2 rounded-full p-1 text-muted hover:bg-surface-2">
                  <X size={14} />
                </button>
              )}
            </div>
          )}
          {toolbar}
          <div className="ml-auto flex items-center gap-2">
            {phone && sortable.length > 1 && (
              <select
                aria-label="Sort by"
                value={sort ? `${sort.key}:${sort.desc ? "d" : "a"}` : ""}
                onChange={(e) => {
                  const [key, dir] = e.target.value.split(":");
                  setSort(key ? { key, desc: dir === "d" } : null);
                }}
                className="h-11 max-w-36 rounded-xl border border-line bg-surface px-2 text-sm"
              >
                <option value="">Sort</option>
                {sortable.map((c) => [
                  <option key={c.key + "d"} value={`${c.key}:d`}>{c.label} ↓</option>,
                  <option key={c.key + "a"} value={`${c.key}:a`}>{c.label} ↑</option>,
                ])}
              </select>
            )}
            {exportName && (
              <>
                {download && (
                  <Button small onClick={() => downloadCsv(exportName, toCsv(filtered, columns))} aria-label="Download as CSV for Excel" title="Download for Excel">
                    <Download size={14} /> <span className="hidden sm:inline">Excel</span>
                  </Button>
                )}
                <Button small onClick={() => window.print()} aria-label="Print or save as PDF" title="Print or save as PDF">
                  <Printer size={14} /> <span className="hidden sm:inline">Print</span>
                </Button>
              </>
            )}
          </div>
        </div>
      )}

      {filtered.length === 0 ? (
        <Empty>{query ? `Nothing matches “${query}”.` : (empty ?? "Nothing to show.")}</Empty>
      ) : phone ? (
        <>
          {totals.length > 0 && (
            <div className="no-scrollbar -mx-4 mb-2 flex gap-2 overflow-x-auto px-4">
              {totals.map((c) => (
                <div key={c.key} className="shrink-0 rounded-xl bg-surface-2 px-3 py-1.5 text-xs">
                  <span className="text-muted">{c.label} </span>
                  <span className="num font-semibold">{footer(c, filtered)}</span>
                </div>
              ))}
              <div className="shrink-0 rounded-xl bg-surface-2 px-3 py-1.5 text-xs text-muted">{filtered.length} rows</div>
            </div>
          )}
          <PhoneCards rows={visible} columns={columns} rowKey={rowKey} onRowClick={onRowClick} />
        </>
      ) : (
        <div className="relative overflow-hidden rounded-2xl border border-line bg-surface shadow-card">
          <div ref={watchScroll} onScroll={onScroll} className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-line text-left text-xs text-muted">
                {columns.map((c, i) => (
                  <th key={c.key} className={clsx("whitespace-nowrap px-4 py-3 font-medium", c.align === "right" && "text-right", pin(i) && pinned("bg-surface"))}>
                    {c.label ? (
                      <button
                        className={clsx("inline-flex items-center gap-1 hover:text-ink", sort?.key === c.key && "text-ink")}
                        onClick={() => setSort((s) => (s?.key === c.key ? { key: c.key, desc: !s.desc } : { key: c.key, desc: c.align === "right" }))}
                      >
                        {c.label}
                        {sort?.key === c.key && (sort.desc ? <ArrowDown size={12} /> : <ArrowUp size={12} />)}
                      </button>
                    ) : null}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {visible.map((row, i) => (
                <tr
                  key={rowKey(row, i)}
                  onClick={onRowClick ? () => onRowClick(row) : undefined}
                  className={clsx("group/row border-b border-line/70 transition-colors last:border-0 hover:bg-surface-2", onRowClick && "cursor-pointer")}
                >
                  {columns.map((c, ci) => (
                    <td
                      key={c.key}
                      className={clsx("px-4 py-2.5", c.align === "right" && "num whitespace-nowrap text-right", c.className, pin(ci) && pinned("bg-surface transition-colors group-hover/row:bg-surface-2"))}
                    >
                      {cell(c, row)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
            {totals.length > 0 && (
              <tfoot>
                <tr className="border-t border-line bg-surface-2 font-semibold">
                  {columns.map((c, i) => (
                    <td key={c.key} className={clsx("px-4 py-3", c.align === "right" && "num whitespace-nowrap text-right", pin(i) && pinned("bg-surface-2"))}>
                      {footer(c, filtered) ?? (i === 0 ? "Total" : "")}
                    </td>
                  ))}
                </tr>
              </tfoot>
            )}
          </table>
          </div>
          {/* more columns off to the right (or left): a fade on that edge says the table scrolls */}
          {edges.left && !pin(0) && (
            <div aria-hidden className="no-print pointer-events-none absolute inset-y-0 left-0 z-[2] w-10" style={{ background: "linear-gradient(to right, var(--surface), transparent)" }} />
          )}
          {edges.right && (
            <div aria-hidden className="no-print pointer-events-none absolute inset-y-0 right-0 z-[2] w-10" style={{ background: "linear-gradient(to left, var(--surface), transparent)" }} />
          )}
        </div>
      )}
      {filtered.length > shown && (
        <div className="no-print mt-3 text-center">
          <Button small onClick={() => setShown((n) => n + (phone ? 60 : pageSize * 5))}>
            Show more ({filtered.length - shown} left)
          </Button>
        </div>
      )}
    </div>
  );
}
