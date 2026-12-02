"use client";

import { keepPreviousData, useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Download, RotateCcw } from "lucide-react";
import { useEffect, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Field, Input, Loading, Modal, Select } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { titleCase } from "@/lib/format";

type Person = { id: number; name: string; email: string | null };

export type AuditEvent = {
  id: number; at: string; firm_id: number | null; firm: string | null; actor: Person | null; actor_role: string | null;
  impersonator: Person | null; action: string; method: string | null; route: string | null; path: string | null;
  params: Record<string, unknown> | null; entity: string | null; entity_id: string | null; status_code: number | null;
  ok: boolean; note: string | null; ip: string | null; user_agent: string | null; request_id: string | null;
  body: unknown; before: unknown; after: unknown;
};

type Page = { events: AuditEvent[]; more: boolean; next_before_id: number | null };
type Facets = { actions: string[]; actors: (Person & { role: string })[]; firms?: { id: number; name: string }[] };

type Filters = { from: string; to: string; actor_id: string; action: string; outcome: string; q: string; firm: string };

const blank: Filters = { from: "", to: "", actor_id: "", action: "", outcome: "", q: "", firm: "" };

const NAMED: Record<string, string> = {
  "auth.login": "Signed in",
  "auth.login.failed": "Sign-in failed",
  "auth.login.second_step": "Password accepted, code asked",
  "auth.login.mfa": "Signed in with a two-step code",
  "auth.login.mfa_failed": "Two-step code refused at sign-in",
  "auth.mfa.enable": "Turned on two-step sign-in",
  "auth.mfa.recovery_code_used": "Used a recovery code",
  "auth.logout": "Signed out",
  "auth.password": "Changed own password",
  "audit.export": "Downloaded the audit log",
};
const VERBS: Record<string, string> = { create: "Added", update: "Changed", delete: "Removed" };
const ROLE: Record<string, string> = { owner: "Platform owner", partner: "Partner", staff: "Team", client: "Investor" };

/** "client.delete" → "Removed client"; "client.portal_login" → "Client: portal login". */
export function actionLabel(action: string): string {
  if (NAMED[action]) return NAMED[action];
  const parts = action.split(".");
  const verb = parts[parts.length - 1];
  const thing = parts.slice(0, -1).join(" ").replace(/_/g, " ");
  if (VERBS[verb] && thing) return `${VERBS[verb]} ${thing}`;
  return parts.length > 1 ? `${titleCase(parts[0])}: ${parts.slice(1).join(" ").replace(/_/g, " ")}` : titleCase(action);
}

/** 30 Nov 2026, 14:05 on the Indian clock. */
function ist(d: string): string {
  return new Date(d).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

const pretty = (v: unknown) => JSON.stringify(v ?? null, null, 2);

function params(f: Filters, admin: boolean) {
  return {
    from: f.from || undefined,
    to: f.to || undefined,
    actor_id: f.actor_id || undefined,
    action: f.action || undefined,
    outcome: f.outcome || undefined,
    q: f.q.trim() || undefined,
    ...(admin ? (f.firm === "platform" ? { platform: true } : { firm_id: f.firm || undefined }) : {}),
  };
}

/**
 * The audit log, read-only. `base` is "/audit" for a firm's partner (own firm only)
 * or "/admin/audit" for the platform owner (every firm, with a firm filter).
 */
export function AuditLog({ base }: { base: "/audit" | "/admin/audit" }) {
  const admin = base === "/admin/audit";
  const [filters, setFilters] = useState<Filters>(blank);
  const [open, setOpen] = useState<AuditEvent | null>(null);
  // the search box asks the server only once typing pauses
  const [q, setQ] = useState(filters.q);
  useEffect(() => {
    const t = setTimeout(() => setQ(filters.q), 300);
    return () => clearTimeout(t);
  }, [filters.q]);
  const query = params({ ...filters, q }, admin);

  const facets = useQuery({ queryKey: ["audit", base, "facets"], queryFn: () => api.get<Facets>(`${base}/facets`) });
  const pages = useInfiniteQuery({
    queryKey: ["audit", base, query],
    queryFn: ({ pageParam }) => api.get<Page>(base, { ...query, before_id: pageParam ?? undefined, limit: 200 }),
    initialPageParam: null as number | null,
    getNextPageParam: (last) => (last.more ? last.next_before_id : undefined),
    placeholderData: keepPreviousData, // keep the old rows on screen while a new filter loads
  });

  const set = (key: keyof Filters) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setFilters((f) => ({ ...f, [key]: e.target.value }));
  const filtered = Object.values(filters).some(Boolean);
  const badDates = !!(filters.from && filters.to && filters.to < filters.from);

  const rows = pages.data?.pages.flatMap((p) => p.events) ?? [];

  // group the actions by what they act on, so "client" picks every client action
  const groups = [...new Set((facets.data?.actions ?? []).map((a) => a.split(".")[0]))];
  const actionOptions = [
    { value: "", label: "Every action" },
    ...groups.flatMap((g) => {
      const inGroup = (facets.data?.actions ?? []).filter((a) => a.split(".")[0] === g);
      return inGroup.length > 1
        ? [{ value: g, label: `${titleCase(g)}: all` }, ...inGroup.map((a) => ({ value: a, label: `· ${actionLabel(a)}` }))]
        : inGroup.map((a) => ({ value: a, label: actionLabel(a) }));
    }),
  ];

  const columns: Column<AuditEvent>[] = [
    {
      key: "at", label: "When", value: (e) => e.at,
      render: (e) => <span className="whitespace-nowrap">{ist(e.at)}</span>,
    },
    {
      key: "actor", label: "Who", mobile: "title",
      value: (e) => e.actor?.name ?? "",
      render: (e) => (
        <div className="min-w-0">
          <div className="font-medium">{e.actor?.name ?? (e.action.startsWith("auth.login") ? "Someone signing in" : "The system")}</div>
          <div className="truncate text-xs text-muted">
            {e.actor ? (ROLE[e.actor_role ?? ""] ?? e.actor_role) : e.ip ?? ""}
            {e.impersonator && ` · acting as them: ${e.impersonator.name}`}
          </div>
        </div>
      ),
    },
    ...(admin ? [{ key: "firm", label: "Firm", value: (e: AuditEvent) => e.firm ?? "Platform", render: (e: AuditEvent) => e.firm ?? <span className="text-muted">Platform</span> }] : []),
    {
      key: "action", label: "What", value: (e) => actionLabel(e.action),
      render: (e) => (
        <div className="min-w-0">
          <div>{actionLabel(e.action)}{e.entity_id && <span className="text-muted"> #{e.entity_id}</span>}</div>
          {e.note && !e.ok && <div className="line-clamp-1 text-xs text-loss">{e.note}</div>}
        </div>
      ),
    },
    {
      key: "ok", label: "Result", mobile: "value", value: (e) => (e.ok ? "done" : "failed"),
      render: (e) => (e.ok ? <Badge tone="green">done</Badge> : <Badge tone="red">{`failed${e.status_code ? ` · ${e.status_code}` : ""}`}</Badge>),
    },
    { key: "ip", label: "From", className: "font-mono text-xs", value: (e) => e.ip ?? "", render: (e) => e.ip ?? "–" },
  ];

  // a plain link, so the browser saves the file the API streams (with the session cookie)
  const download = () => {
    const link = document.createElement("a");
    link.href = `/api${base}/export${qs(query)}`;
    link.rel = "noopener";
    link.click();
  };

  return (
    <>
      <div className={`mb-4 grid grid-cols-2 gap-3 sm:grid-cols-3 ${admin ? "lg:grid-cols-4 xl:grid-cols-7" : "lg:grid-cols-6"}`}>
        <Field label="From">
          <Input type="date" value={filters.from} onChange={set("from")} max={filters.to || undefined} />
        </Field>
        <Field label="To">
          <Input type="date" value={filters.to} onChange={set("to")} min={filters.from || undefined} />
        </Field>
        {admin && (
          <Field label="Firm">
            <Select value={filters.firm} onChange={set("firm")}
              options={[{ value: "", label: "Every firm" }, { value: "platform", label: "The platform itself" }, ...(facets.data?.firms ?? []).map((f) => ({ value: f.id, label: f.name }))]} />
          </Field>
        )}
        <Field label="Who">
          <Select value={filters.actor_id} onChange={set("actor_id")}
            options={[{ value: "", label: "Everyone" }, ...(facets.data?.actors ?? []).map((a) => ({ value: a.id, label: `${a.name} (${ROLE[a.role] ?? a.role})` }))]} />
        </Field>
        <Field label="Action">
          <Select value={filters.action} onChange={set("action")} options={actionOptions} />
        </Field>
        <Field label="Result">
          <Select value={filters.outcome} onChange={set("outcome")}
            options={[{ value: "", label: "Done or failed" }, { value: "ok", label: "Done" }, { value: "failed", label: "Failed" }]} />
        </Field>
        <Field label="Search">
          <Input value={filters.q} onChange={set("q")} placeholder="Page, action or error" />
        </Field>
      </div>

      {badDates && <ErrorNote error="The end date is before the start date." />}
      <ErrorNote error={pages.error ?? facets.error} />

      {pages.isLoading ? (
        <Loading />
      ) : (
        <div className={pages.isPlaceholderData ? "opacity-60 transition-opacity" : "transition-opacity"}>
          <DataTable
            rows={rows}
            columns={columns}
            rowKey={(e) => e.id}
            onRowClick={setOpen}
            empty={filtered ? "Nothing matches these filters." : "Nothing recorded yet."}
            toolbar={
              <>
                <Button small variant="primary" onClick={download} disabled={badDates}>
                  <Download size={14} /> Download CSV
                </Button>
                {filtered && (
                  <Button small variant="ghost" onClick={() => setFilters(blank)}>
                    <RotateCcw size={13} /> Clear filters
                  </Button>
                )}
              </>
            }
          />
        </div>
      )}
      {pages.hasNextPage && (
        <div className="mt-3 text-center">
          <Button small onClick={() => pages.fetchNextPage()} disabled={pages.isFetchingNextPage}>
            {pages.isFetchingNextPage ? "Loading…" : "Show older"}
          </Button>
        </div>
      )}
      <p className="mt-3 text-xs text-muted">
        Times are Indian (IST). Passwords, codes and keys are never kept; PANs and account numbers keep only a few characters.
        The download holds every event that matches the filters, not only those on screen.
      </p>

      <Modal title={open ? actionLabel(open.action) : "Event"} open={!!open} onClose={() => setOpen(null)} wide>
        {open && <EventDetail event={open} admin={admin} />}
      </Modal>
    </>
  );
}

function EventDetail({ event: e, admin }: { event: AuditEvent; admin: boolean }) {
  const facts: [string, React.ReactNode][] = [
    ["When", ist(e.at)],
    ["Who", e.actor ? `${e.actor.name}${e.actor.email ? ` · ${e.actor.email}` : ""}` : "–"],
    ["Role", e.actor_role ? (ROLE[e.actor_role] ?? e.actor_role) : "–"],
    ...(e.impersonator ? [["Acting as them", e.impersonator.name] as [string, React.ReactNode]] : []),
    ...(admin ? [["Firm", e.firm ?? "Platform"] as [string, React.ReactNode]] : []),
    ["Result", e.ok ? <Badge key="r" tone="green">done</Badge> : <Badge key="r" tone="red">{`failed${e.status_code ? ` · ${e.status_code}` : ""}`}</Badge>],
    ["Record", e.entity ? `${e.entity}${e.entity_id ? ` #${e.entity_id}` : ""}` : "–"],
    ["From", e.ip ?? "–"],
    ["Request", e.request_id ?? "–"],
  ];
  return (
    <div className="space-y-4 text-sm">
      <dl className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3">
        {facts.map(([label, value]) => (
          <div key={label} className="min-w-0">
            <dt className="text-xs text-muted">{label}</dt>
            <dd className="truncate">{value}</dd>
          </div>
        ))}
      </dl>
      {e.note && !e.ok && <ErrorNote error={e.note} />}
      {e.route && (
        <div>
          <div className="mb-1 text-xs font-medium text-muted">Address</div>
          <code className="block break-all rounded-xl border border-line bg-surface-2 px-3 py-2 font-mono text-xs">
            {e.method} {e.path}
            <span className="block text-muted">{e.route}</span>
          </code>
        </div>
      )}
      {e.before != null && <Block title="Before" value={pretty(e.before)} />}
      {e.after != null && <Block title="After" value={pretty(e.after)} />}
      {e.body != null && <Block title="What was sent (secrets removed)" value={pretty(e.body)} />}
      {e.user_agent && <p className="break-words text-xs text-muted">Browser: {e.user_agent}</p>}
    </div>
  );
}

function Block({ title, value }: { title: string; value: string }) {
  return (
    <div>
      <div className="mb-1 text-xs font-medium text-muted">{title}</div>
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-xl border border-line bg-surface-2 p-3 font-mono text-xs">{value}</pre>
    </div>
  );
}
