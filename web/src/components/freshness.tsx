"use client";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import Link from "next/link";
import { api } from "@/lib/api";
import { allowsMenu, isOffice, useHierarchyMe, useMe } from "@/lib/session";

/** The parts of GET /rta/summary this badge reads. `latest_nav_date` / `nav_stale` arrive with the integrator's change. */
type Summary = { last_import_at: string | null; latest_nav_date?: string | null; nav_stale?: boolean };
type Status = { components: { key: string; state: string; note: string }[] };

const NAV_LATE_WEEKDAYS = 2; // as the API's health check (HEALTH_NAV_STALE_BUSINESS_DAYS)
const IMPORT_QUIET_DAYS = 7; // as the API's health check (HEALTH_RTA_QUIET_DAYS)
const DAY = 86_400_000;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** Weekdays after `from` up to and including `to`: Friday's NAV on Monday is 1 behind. */
export function weekdaysBehind(from: Date, to: Date): number {
  let n = 0;
  const d = new Date(Date.UTC(from.getUTCFullYear(), from.getUTCMonth(), from.getUTCDate()));
  const end = Date.UTC(to.getUTCFullYear(), to.getUTCMonth(), to.getUTCDate());
  for (d.setUTCDate(d.getUTCDate() + 1); d.getTime() <= end; d.setUTCDate(d.getUTCDate() + 1)) {
    if (d.getUTCDay() !== 0 && d.getUTCDay() !== 6) n += 1;
  }
  return n;
}

/** "29 Nov 2026" from the status page's NAV line, as an ISO date. */
export function navDateFromNote(note: string | undefined): string | null {
  const m = note?.match(/(\d{1,2}) ([A-Z][a-z]{2}) (\d{4})/);
  const month = m ? MONTHS.indexOf(m[2]) : -1;
  if (!m || month < 0) return null;
  return `${m[3]}-${String(month + 1).padStart(2, "0")}-${m[1].padStart(2, "0")}`;
}

/** "today", "yesterday", "3 days ago" for a timestamp. */
export function daysAgo(iso: string, now = new Date()): string {
  const days = Math.max(0, Math.floor((startOfDay(now) - startOfDay(new Date(iso))) / DAY));
  return days === 0 ? "today" : days === 1 ? "yesterday" : `${days} days ago`;
}

const startOfDay = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
const shortDate = (iso: string) => {
  const [, m, d] = iso.slice(0, 10).split("-").map(Number);
  return `${d} ${MONTHS[m - 1]}`;
};

/**
 * How fresh the office's numbers are: the date of the latest fund prices (NAV) and when registrar files
 * were last imported. Amber when either is late. Office only (it reads /rta/summary); links to RTA imports.
 */
export function FreshnessBadge({ className, compact }: { className?: string; compact?: boolean }) {
  const { data: me } = useMe();
  const { data: rights } = useHierarchyMe(isOffice(me));
  // any office login that may open RTA files (partners and unrestricted staff always can)
  const office = isOffice(me) && allowsMenu(rights, "rta");
  const { data: summary } = useQuery({
    queryKey: ["rta", "summary", "freshness"],
    queryFn: () => api.get<Summary>("/rta/summary"),
    enabled: office,
    staleTime: 5 * 60_000,
  });
  // Until /rta/summary carries the NAV date, read it from the public status page.
  const needStatus = office && !!summary && summary.latest_nav_date === undefined;
  const { data: status } = useQuery({
    queryKey: ["status"],
    queryFn: () => api.get<Status>("/status"),
    enabled: needStatus,
    staleTime: 5 * 60_000,
  });
  if (!office || !summary) return null;

  const navComponent = status?.components.find((c) => c.key === "nav");
  const navDate = summary.latest_nav_date !== undefined ? summary.latest_nav_date : navDateFromNote(navComponent?.note);
  if (needStatus && !status) return null;
  const now = new Date();
  const navLate =
    summary.nav_stale ??
    (navComponent ? navComponent.state !== "up" : navDate ? weekdaysBehind(new Date(navDate), now) > NAV_LATE_WEEKDAYS : true);
  const importAt = summary.last_import_at;
  const importLate = !importAt || (now.getTime() - new Date(importAt).getTime()) / DAY > IMPORT_QUIET_DAYS;

  const navText = navDate ? `NAV ${shortDate(navDate)}` : "No NAV yet";
  const importText = importAt ? `${compact ? "Import" : "Last import"} ${daysAgo(importAt, now)}` : "No imports yet";
  const title = [
    navDate ? `Fund prices are for ${shortDate(navDate)}${navLate ? ", which is late" : ""}.` : "No fund prices yet.",
    importAt ? `Registrar files were last imported ${daysAgo(importAt, now)}.` : "No registrar file has been imported yet.",
  ].join(" ");

  return (
    <Link
      href="/rta"
      title={title}
      aria-label={title}
      className={clsx(
        "inline-flex items-center gap-2 whitespace-nowrap rounded-full border border-line bg-surface px-2.5 py-1 text-[11px] text-muted transition-colors hover:border-brand/40 hover:text-ink",
        className,
      )}
    >
      <Part late={navLate}>{navText}</Part>
      <span aria-hidden className="h-3 w-px bg-line" />
      <Part late={importLate}>{importText}</Part>
    </Link>
  );
}

function Part({ late, children }: { late: boolean; children: React.ReactNode }) {
  return (
    <span className={clsx("inline-flex items-center gap-1.5", late && "text-amber-800 dark:text-amber-200")}>
      <span aria-hidden className={clsx("size-1.5 rounded-full", late ? "bg-amber-500" : "bg-gain")} />
      {children}
    </span>
  );
}
