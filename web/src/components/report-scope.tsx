"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { createContext, Suspense, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { api } from "@/lib/api";
import { fmtDate, inr, tone } from "@/lib/format";
import { useArn } from "@/lib/session";
import type { Column } from "./data-table";
import { ClientPicker, useClientOptions } from "./pickers";
import { Field, Loading, Select } from "./ui";

type Family = { id: number; name: string; members: number };
type Scope = { clientId: number | null; familyId: number | null };
type Ctx = Scope & { setClientId: (id: number | null) => void; setFamilyId: (id: number | null) => void };

const ScopeContext = createContext<Ctx | null>(null);
const NONE: Scope = { clientId: null, familyId: null };

/** `client_id` / `family_id` from a query string; a client wins over a family, as the pickers allow only one. */
export function scopeFromSearch(search: string): Scope {
  const q = new URLSearchParams(search);
  const id = (k: string) => {
    const n = Number(q.get(k));
    return Number.isInteger(n) && n > 0 ? n : null;
  };
  const clientId = id("client_id");
  return { clientId, familyId: clientId ? null : id("family_id") };
}

/** The query string with the scope written in (or taken out), other params kept. */
export function searchWithScope(search: string, scope: Scope): string {
  const q = new URLSearchParams(search);
  q.delete("client_id");
  q.delete("family_id");
  if (scope.clientId) q.set("client_id", String(scope.clientId));
  else if (scope.familyId) q.set("family_id", String(scope.familyId));
  return q.toString();
}

/**
 * The shell remounts a page's whole tree, layouts included, on every path change (`key={path}`), so the
 * scope is handed from the report being left to the one being opened here. It is written the moment the
 * scope changes (a pick, a clear, a URL that brings one), never on unmount: the next report reads it while
 * rendering, which happens before the old report's cleanup runs.
 */
let carried: Scope = NONE;

const sameScope = (a: Scope, b: Scope) => a.clientId === b.clientId && a.familyId === b.familyId;
const hasScope = (s: Scope) => s.clientId != null || s.familyId != null;

/**
 * Holds the client / family a report is run for in the URL (`?client_id=` or `?family_id=`), so a link
 * such as a client's Reports button opens the report for that client, a report can be bookmarked or
 * shared, and the choice survives moving between reports (it is written back onto a report opened
 * without one). Leaving the reports drops it.
 */
export function ReportScopeProvider({ children }: { children: React.ReactNode }) {
  return (
    <Suspense fallback={<Loading />}>
      <UrlScope>{children}</UrlScope>
    </Suspense>
  );
}

function UrlScope({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const path = usePathname();
  const search = useSearchParams().toString();
  const [scope, setScope] = useState<Scope>(() => {
    const fromUrl = scopeFromSearch(search);
    return hasScope(fromUrl) ? fromUrl : carried;
  });
  const kept = useRef(scope);

  // Leaving the reports altogether drops the scope, so the sidebar's Reports link later starts afresh.
  // (Moving to another report keeps `carried` as it is: it already holds this report's scope.)
  useEffect(
    () => () => {
      if (!window.location.pathname.startsWith("/reports/")) carried = NONE;
    },
    [],
  );

  // The URL moved (a link, back/forward, a report tab): take its scope, or put the kept one back on it.
  useEffect(() => {
    const fromUrl = scopeFromSearch(search);
    if (hasScope(fromUrl)) {
      if (!sameScope(fromUrl, kept.current)) {
        kept.current = fromUrl;
        setScope(fromUrl);
      }
    } else if (hasScope(kept.current)) {
      router.replace(`${path}?${searchWithScope(search, kept.current)}`, { scroll: false });
    }
    carried = kept.current;
  }, [path, search, router]);

  const choose = useCallback(
    (next: Scope) => {
      kept.current = next;
      carried = next;
      setScope(next);
      const q = searchWithScope(search, next);
      router.replace(q ? `${path}?${q}` : path, { scroll: false });
    },
    [path, search, router],
  );

  const value = useMemo<Ctx>(
    () => ({
      ...scope,
      setClientId: (clientId) => choose({ ...NONE, clientId }),
      setFamilyId: (familyId) => choose({ ...NONE, familyId }),
    }),
    [scope, choose],
  );
  return <ScopeContext.Provider value={value}>{children}</ScopeContext.Provider>;
}

/** The scope as query params for the API (`params`) and as a query-key part (`key`). */
export function useReportScope() {
  const ctx = useContext(ScopeContext);
  if (!ctx) throw new Error("useReportScope needs a ReportScopeProvider above it");
  const { arnId } = useArn();
  return {
    ...ctx,
    arnId,
    /** No client and no family chosen: the whole firm (or the chosen ARN). */
    all: ctx.clientId == null && ctx.familyId == null,
    params: { client_id: ctx.clientId, family_id: ctx.familyId, arn_id: arnId },
    key: [ctx.clientId, ctx.familyId, arnId] as const,
  };
}

export function useFamilies() {
  return useQuery({ queryKey: ["families"], queryFn: () => api.get<Family[]>("/families"), staleTime: 60_000 });
}

/** Client and family pickers every report starts with; `children` are the report's own filters. */
export function ScopeBar({ children }: { children?: React.ReactNode }) {
  const { clientId, familyId, setClientId, setFamilyId, arnId } = useReportScope();
  const { data: families = [] } = useFamilies();
  const { data: clients = [] } = useClientOptions();
  const who = clientId
    ? (clients.find((c) => c.id === clientId)?.name ?? "One client")
    : familyId
      ? `${families.find((f) => f.id === familyId)?.name ?? "One"} family`
      : "All clients";
  return (
    <>
      <div className="no-print mb-4 grid grid-cols-2 items-end gap-3 lg:flex lg:flex-wrap">
        <Field label="Client">
          <ClientPicker value={clientId} onChange={setClientId} allLabel="All clients" className="w-full lg:w-64" />
        </Field>
        <Field label="Family">
          <Select
            aria-label="Family"
            className="w-full lg:w-52"
            value={familyId ?? ""}
            onChange={(e) => setFamilyId(e.target.value ? Number(e.target.value) : null)}
            options={[{ value: "", label: "All families" }, ...families.map((f) => ({ value: f.id, label: `${f.name} (${f.members})` }))]}
          />
        </Field>
        {children}
      </div>
      <p className="mb-3 hidden text-sm print:block">
        For: {who}
        {arnId ? " · one ARN" : ""} · printed {fmtDate(new Date())}
      </p>
    </>
  );
}

type Opts = { total?: boolean; signed?: boolean };

/** Rupee column, right aligned, summed in the footer unless `total: false`. `signed` colours gains and losses. */
export function moneyCol<T>(key: keyof T & string, label: string, opts: Opts = {}): Column<T> {
  return {
    key,
    label,
    align: "right",
    render: (row) => {
      const v = row[key] as number | null | undefined;
      return opts.signed ? <span className={tone(v)}>{inr(v)}</span> : inr(v);
    },
    total: opts.total ?? true,
    format: inr,
  };
}

export function dateCol<T>(key: keyof T & string, label: string): Column<T> {
  return { key, label, render: (row) => fmtDate(row[key] as string | null), className: "whitespace-nowrap" };
}

/** Client name linking to the client's page. */
export function clientCol<T extends { client_id: number; client: string | null }>(): Column<T> {
  return {
    key: "client",
    label: "Client",
    render: (row) => (
      <Link href={`/clients/${row.client_id}`} className="text-brand hover:underline" onClick={(e) => e.stopPropagation()}>
        {row.client ?? `Client ${row.client_id}`}
      </Link>
    ),
  };
}
