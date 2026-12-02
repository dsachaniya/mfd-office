"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Trash2, Wand2 } from "lucide-react";
import { useMemo, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort } from "@/lib/format";
import { useArn } from "@/lib/session";
import { PartnerOnly, useIsPartner } from "../shared";

// ---------------------------------------------------------------- types

type Branch = { id: number; name: string; code: string | null; city: string | null; head_user_id: number | null; head: string | null; clients: number; people: number };
type SubBroker = {
  id: number; code: string; name: string; arn_code: string | null; euin: string | null; branch_id: number | null; branch: string | null;
  rm_user_id: number | null; rm: string | null; user_id: number | null; login: string | null; email: string | null; mobile: string | null;
  is_active: boolean; clients: number;
};
type Person = {
  id: number; name: string; email: string; role: string; role_label: string; is_active: boolean; is_me: boolean; last_login: string | null;
  invite: string | null; can_invite: boolean; access_role_id: number | null; access_role: string | null; branch_id: number | null; branch: string | null;
  sub_broker_id: number | null; sub_broker: string | null; scope: string | null; effective_scope: string; scope_label: string; clients: number;
};
type Assignment = {
  client_id: number; name: string; pan: string | null; city: string | null; arn: string | null; rm_user_id: number | null; rm: string | null;
  sub_broker_id: number | null; sub_broker: string | null; sub_broker_code: string | null; branch_id: number | null; branch: string | null;
  source: string | null; codes: string[];
};
type BookRow = { id: number | null; name: string; clients: number; aum: number; sip_book: number; brokerage: number; share: number };
type Book = { by: string; months: number; from: string; rows: BookRow[]; totals: { clients: number; aum: number; sip_book: number; brokerage: number }; brokerage_unlinked: number };
type Code = { code: string; clients: number; last_date: string; sub_broker_id: number | null; sub_broker: string | null; matched_by: "code" | "arn" | null };
type MatchRow = { sub_broker_id: number; sub_broker: string; code: string; arn_code: string | null; matched_by: "code" | "arn"; clients: number };
type Match = {
  applied: boolean; matched: number; changes: number; unchanged: number; skipped: number; matches: MatchRow[];
  unknown_codes: { code: string; clients: number }[];
};
type RoleList = { roles: { id: number; name: string }[] };

type Tab = "book" | "clients" | "people" | "branches" | "subbrokers";
const TABS: { value: Tab; label: string }[] = [
  { value: "book", label: "Book" },
  { value: "clients", label: "Assign clients" },
  { value: "people", label: "People" },
  { value: "branches", label: "Branches" },
  { value: "subbrokers", label: "Sub-brokers" },
];
const BASE = "/hierarchy";
const KEEP = "keep";
const NONE = "";

function useLists() {
  const branches = useQuery({ queryKey: ["hierarchy", "branches"], queryFn: () => api.get<Branch[]>(`${BASE}/branches`) });
  const subBrokers = useQuery({ queryKey: ["hierarchy", "sub-brokers"], queryFn: () => api.get<SubBroker[]>(`${BASE}/sub-brokers`) });
  const people = useQuery({ queryKey: ["hierarchy", "people"], queryFn: () => api.get<Person[]>(`${BASE}/people`) });
  const roles = useQuery({ queryKey: ["hierarchy", "roles"], queryFn: () => api.get<RoleList>(`${BASE}/roles`) });
  return { branches: branches.data ?? [], subBrokers: subBrokers.data ?? [], people: people.data ?? [], roles: roles.data?.roles ?? [],
    error: branches.error ?? subBrokers.error ?? people.error ?? roles.error, loading: branches.isLoading || people.isLoading };
}

const idOrNull = (v: string) => (v === NONE ? null : Number(v));

// ---------------------------------------------------------------- page

export default function HierarchyPage() {
  const partner = useIsPartner();
  const [tab, setTab] = useState<Tab>("book");
  const lists = useLists();

  if (lists.loading) return <Loading />;
  if (lists.error) return <ErrorNote error={lists.error} />;

  return (
    <>
      <PageHeader title="Team hierarchy" hint="Branches, relationship managers and sub-brokers, which clients each looks after, and their share of the book." />
      {!partner && <PartnerOnly />}
      <Tabs tabs={TABS} value={tab} onChange={setTab} />
      {tab === "book" && <BookTab />}
      {tab === "clients" && <ClientsTab partner={partner} lists={lists} />}
      {tab === "people" && <PeopleTab partner={partner} lists={lists} />}
      {tab === "branches" && <BranchesTab partner={partner} lists={lists} />}
      {tab === "subbrokers" && <SubBrokersTab partner={partner} lists={lists} />}
    </>
  );
}

type Lists = ReturnType<typeof useLists>;

// ---------------------------------------------------------------- book

function BookTab() {
  const { arnId } = useArn();
  const [by, setBy] = useState<"rm" | "subbroker" | "branch">("rm");
  const [months, setMonths] = useState(12);
  const { data, error, isLoading } = useQuery({
    queryKey: ["hierarchy", "book", by, months, arnId],
    queryFn: () => api.get<Book>(`${BASE}/book`, { by, months, arn_id: arnId }),
  });
  const label = { rm: "Relationship manager", subbroker: "Sub-broker", branch: "Branch" }[by];
  const columns: Column<BookRow>[] = [
    { key: "name", label, mobile: "title", render: (r) => (r.id === null ? <span className="text-muted">{r.name}</span> : <span className="font-medium">{r.name}</span>) },
    { key: "clients", label: "Clients", align: "right", total: true },
    { key: "aum", label: "AUM", align: "right", render: (r) => inr(r.aum), total: true, format: inr, mobile: "value" },
    { key: "share", label: "Share", align: "right", render: (r) => `${r.share.toFixed(1)}%` },
    { key: "sip_book", label: "SIP book a month", align: "right", render: (r) => inr(r.sip_book), total: true, format: inr },
    { key: "brokerage", label: `Brokerage, ${months} months`, align: "right", render: (r) => inr(r.brokerage), total: true, format: inr },
  ];
  return (
    <>
      <div className="mb-4 flex flex-col gap-3 lg:flex-row lg:items-end">
        <Field label="Group by" className="lg:w-56">
          <Select value={by} onChange={(e) => setBy(e.target.value as typeof by)}
            options={[{ value: "rm", label: "Relationship manager" }, { value: "subbroker", label: "Sub-broker" }, { value: "branch", label: "Branch" }]} />
        </Field>
        <Field label="Brokerage over" className="lg:w-44">
          <Select value={months} onChange={(e) => setMonths(Number(e.target.value))}
            options={[3, 6, 12, 24].map((m) => ({ value: m, label: `Last ${m} months` }))} />
        </Field>
      </div>
      {isLoading ? (
        <Loading />
      ) : error || !data ? (
        <ErrorNote error={error ?? "No data"} />
      ) : (
        <>
          <StatGrid>
            <Stat label="Clients" value={data.totals.clients} />
            <Stat label="AUM" value={inrShort(data.totals.aum)} sub="Funds bought through the firm" />
            <Stat label="SIP book" value={inrShort(data.totals.sip_book)} sub="Running SIPs, a month" />
            <Stat label="Brokerage" value={inrShort(data.totals.brokerage)} sub={`Since ${fmtDate(data.from)}`} />
          </StatGrid>
          <DataTable rows={data.rows} columns={columns} rowKey={(r) => r.id ?? "none"} exportName={`book-by-${by}`} />
          <p className="mt-3 text-xs text-muted">
            AUM is today&apos;s value of funds bought through the firm. A client counts towards the RM, sub-broker and branch they are assigned to on the Assign
            clients tab.
            {data.brokerage_unlinked > 0 && ` ${inr(data.brokerage_unlinked)} of brokerage in the period is not linked to any client and is left out above.`}
          </p>
        </>
      )}
    </>
  );
}

// ---------------------------------------------------------------- clients

function ClientsTab({ partner, lists }: { partner: boolean; lists: Lists }) {
  const client = useQueryClient();
  const { arnId } = useArn();
  const [filters, setFilters] = useState({ q: "", rm: NONE, sb: NONE, branch: NONE, unassigned: false });
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [to, setTo] = useState({ rm: KEEP, sb: KEEP, branch: KEEP });
  const [match, setMatch] = useState<Match | null>(null);
  const params = { q: filters.q.trim() || null, rm_user_id: filters.rm || null, sub_broker_id: filters.sb || null, branch_id: filters.branch || null,
    unassigned: filters.unassigned || null, arn_id: arnId };
  const { data, error, isLoading } = useQuery({
    queryKey: ["hierarchy", "assignments", params],
    queryFn: () => api.get<Assignment[]>(`${BASE}/assignments`, params),
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["hierarchy"] });

  const assign = useMutation({
    meta: { toast: "Assigned" },
    mutationFn: () => {
      const body: Record<string, unknown> = { client_ids: [...picked] };
      if (to.rm !== KEEP) body.rm_user_id = idOrNull(to.rm);
      if (to.sb !== KEEP) body.sub_broker_id = idOrNull(to.sb);
      if (to.branch !== KEEP) body.branch_id = idOrNull(to.branch);
      return api.post<{ updated: number; cleared: number }>(`${BASE}/assignments`, body);
    },
    onSuccess: () => {
      setPicked(new Set());
      setTo({ rm: KEEP, sb: KEEP, branch: KEEP });
      refresh();
    },
  });
  const preview = useMutation({ mutationFn: () => api.post<Match>(`${BASE}/assignments/from-codes`, { apply: false }), onSuccess: setMatch });
  const apply = useMutation({
    meta: { toast: "Clients matched to sub-brokers" },
    mutationFn: (overwrite: boolean) => api.post<Match>(`${BASE}/assignments/from-codes`, { apply: true, overwrite }),
    onSuccess: () => {
      setMatch(null);
      refresh();
    },
  });

  const rms = lists.people.filter((p) => p.role !== "subbroker" && p.is_active);
  const rmOptions = rms.map((p) => ({ value: p.id, label: `${p.name} (${p.role_label})` }));
  const sbOptions = lists.subBrokers.map((s) => ({ value: s.id, label: `${s.name} (${s.code})` }));
  const branchOptions = lists.branches.map((b) => ({ value: b.id, label: b.name }));
  const rows = useMemo(() => data ?? [], [data]);
  const toggle = (id: number) => setPicked((s) => {
    const next = new Set(s);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });
  const set = (key: "q" | "rm" | "sb" | "branch") => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setFilters((f) => ({ ...f, [key]: e.target.value }));
  const nothingChosen = to.rm === KEEP && to.sb === KEEP && to.branch === KEEP;

  const columns: Column<Assignment>[] = [
    ...(partner
      ? ([{
          key: "pick", label: "", value: () => "", mobile: "hide",
          render: (r) => <input type="checkbox" className="size-4 accent-brand" aria-label={`Select ${r.name}`} checked={picked.has(r.client_id)} onChange={() => toggle(r.client_id)} />,
        }] as Column<Assignment>[])
      : []),
    { key: "name", label: "Client", mobile: "title", render: (r) => <span className="font-medium">{r.name}</span> },
    { key: "pan", label: "PAN" },
    { key: "city", label: "City" },
    { key: "rm", label: "RM", render: (r) => r.rm ?? <span className="text-muted">–</span> },
    { key: "sub_broker", label: "Sub-broker", render: (r) => (r.sub_broker ? `${r.sub_broker} (${r.sub_broker_code})` : <span className="text-muted">–</span>) },
    { key: "branch", label: "Branch", render: (r) => r.branch ?? <span className="text-muted">–</span> },
    { key: "codes", label: "Codes in registrar files", value: (r) => r.codes.join(" "), render: (r) => (r.codes.length ? r.codes.join(", ") : <span className="text-muted">–</span>) },
    { key: "source", label: "How", value: (r) => r.source ?? "", render: (r) => (r.source ? <Badge tone="grey">{{ manual: "By hand", code: "By code", created: "Added by them" }[r.source] ?? r.source}</Badge> : null) },
  ];

  return (
    <>
      <div className="mb-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-5 lg:items-end">
        <Field label="Search">
          <Input value={filters.q} onChange={set("q")} placeholder="Name, PAN or city" maxLength={80} />
        </Field>
        <Field label="RM">
          <Select value={filters.rm} onChange={set("rm")} options={[{ value: NONE, label: "Any" }, ...rmOptions]} />
        </Field>
        <Field label="Sub-broker">
          <Select value={filters.sb} onChange={set("sb")} options={[{ value: NONE, label: "Any" }, ...sbOptions]} />
        </Field>
        <Field label="Branch">
          <Select value={filters.branch} onChange={set("branch")} options={[{ value: NONE, label: "Any" }, ...branchOptions]} />
        </Field>
        <label className="flex h-11 items-center gap-2 text-sm lg:h-9">
          <input type="checkbox" className="size-4 accent-brand" checked={filters.unassigned} onChange={(e) => setFilters((f) => ({ ...f, unassigned: e.target.checked }))} />
          No RM or sub-broker yet
        </label>
      </div>

      {partner && (
        <Card className="mb-4">
          <div className="flex flex-col gap-3 lg:flex-row lg:items-end">
            <div className="text-sm lg:w-40 lg:pb-2">
              <span className="font-semibold">{picked.size}</span> selected
            </div>
            <Field label="Set RM" className="lg:flex-1">
              <Select value={to.rm} onChange={(e) => setTo((t) => ({ ...t, rm: e.target.value }))} options={[{ value: KEEP, label: "Leave as is" }, { value: NONE, label: "No RM" }, ...rmOptions]} />
            </Field>
            <Field label="Set sub-broker" className="lg:flex-1">
              <Select value={to.sb} onChange={(e) => setTo((t) => ({ ...t, sb: e.target.value }))} options={[{ value: KEEP, label: "Leave as is" }, { value: NONE, label: "No sub-broker" }, ...sbOptions]} />
            </Field>
            <Field label="Set branch" className="lg:flex-1">
              <Select value={to.branch} onChange={(e) => setTo((t) => ({ ...t, branch: e.target.value }))} options={[{ value: KEEP, label: "Leave as is (or take theirs)" }, { value: NONE, label: "No branch" }, ...branchOptions]} />
            </Field>
            <Button variant="primary" disabled={!picked.size || nothingChosen || assign.isPending} onClick={() => assign.mutate()}>
              {assign.isPending ? "Saving" : `Assign ${picked.size || ""}`.trim()}
            </Button>
          </div>
          <ErrorNote error={assign.error} />
        </Card>
      )}

      {isLoading ? (
        <Loading />
      ) : error ? (
        <ErrorNote error={error} />
      ) : (
        <DataTable
          rows={rows}
          columns={columns}
          rowKey={(r) => r.client_id}
          searchable
          empty="No clients match."
          toolbar={
            partner ? (
              <span className="flex flex-wrap gap-1.5">
                <Button small onClick={() => setPicked(new Set(rows.map((r) => r.client_id)))} disabled={!rows.length}>Select all {rows.length}</Button>
                <Button small onClick={() => setPicked(new Set())} disabled={!picked.size}>Clear selection</Button>
                <Button small onClick={() => preview.mutate()} disabled={preview.isPending}>
                  <Wand2 size={13} /> Match by sub-broker code
                </Button>
              </span>
            ) : undefined
          }
        />
      )}
      <ErrorNote error={preview.error} />
      <p className="mt-3 text-xs text-muted">
        An RM sees only the clients assigned to them and to the sub-brokers they look after; a sub-broker&apos;s login sees only that sub-broker&apos;s clients.
        Leaving the branch as is takes the sub-broker&apos;s branch, or else the RM&apos;s. A client an RM or sub-broker adds is assigned to them.
      </p>

      <Modal title="Match by sub-broker code" open={!!match} onClose={() => setMatch(null)}>
        {match && (
          <div className="space-y-3 text-sm">
            <ErrorNote error={apply.error} />
            <p>
              The registrar files carry a sub-broker code on each transaction. {match.matched} client{match.matched === 1 ? "" : "s"} have a code of a sub-broker
              you have added, by its code or its own ARN; the newest code on a client wins.
            </p>
            {match.matches.length > 0 && (
              <ul className="divide-y divide-line rounded-lg border border-line">
                {match.matches.slice(0, 8).map((m) => (
                  <li key={`${m.sub_broker_id}-${m.matched_by}`} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                    <span className="font-medium">{m.sub_broker}</span>
                    <span className="text-muted">
                      {m.clients} client{m.clients === 1 ? "" : "s"} · by {m.matched_by === "arn" ? `ARN ${m.arn_code}` : `code ${m.code}`}
                    </span>
                  </li>
                ))}
              </ul>
            )}
            <ul className="list-disc space-y-1 pl-5">
              <li><span className="font-semibold">{match.changes}</span> would be assigned to that sub-broker.</li>
              <li>{match.unchanged} already are.</li>
              {match.skipped > 0 && <li>{match.skipped} are on a different sub-broker now and are left alone unless you replace them.</li>}
            </ul>
            {match.unknown_codes.length > 0 && (
              <p className="text-muted">
                Codes with no sub-broker yet: {match.unknown_codes.slice(0, 12).map((c) => `${c.code} (${c.clients})`).join(", ")}
                {match.unknown_codes.length > 12 && "…"}. Add them on the Sub-brokers tab to match those clients too.
              </p>
            )}
            <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
              <Button onClick={() => setMatch(null)}>Cancel</Button>
              {match.skipped > 0 && (
                <Button onClick={() => apply.mutate(true)} disabled={apply.isPending}>Assign and replace {match.skipped}</Button>
              )}
              <Button variant="primary" onClick={() => apply.mutate(false)} disabled={apply.isPending || !match.changes}>
                {apply.isPending ? "Saving" : `Assign ${match.changes}`}
              </Button>
            </div>
          </div>
        )}
      </Modal>
    </>
  );
}

// ---------------------------------------------------------------- people

const SCOPE_OPTIONS = [
  { value: "all", label: "Whole firm" },
  { value: "branch", label: "Their branch" },
  { value: "own", label: "Their own clients" },
];
const blankPerson = { name: "", email: "", role: "rm", branch_id: NONE, access_role_id: NONE, sub_broker_id: NONE };

function PeopleTab({ partner, lists }: { partner: boolean; lists: Lists }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [inviting, setInviting] = useState(false);
  const [form, setForm] = useState(blankPerson);
  const refresh = () => client.invalidateQueries({ queryKey: ["hierarchy"] });
  const change = useMutation({
    meta: { toast: "Saved" },
    mutationFn: ({ id, ...body }: { id: number } & Record<string, unknown>) => api.patch<Person>(`${BASE}/people/${id}`, body),
    onSuccess: refresh,
  });
  const invite = useMutation({
    meta: { toast: "Invite sent" },
    mutationFn: () => api.post<Person>(`${BASE}/people`, {
      name: form.name, email: form.email, role: form.role, branch_id: idOrNull(form.branch_id), access_role_id: idOrNull(form.access_role_id),
      ...(form.role === "subbroker" ? { sub_broker_id: idOrNull(form.sub_broker_id) } : {}),
    }),
    onSuccess: () => {
      setInviting(false);
      setForm(blankPerson);
      refresh();
    },
  });
  const resend = useMutation({
    meta: { toast: "Invite sent again" },
    mutationFn: (id: number) => api.post(`${BASE}/people/${id}/invite`),
    onSuccess: refresh,
  });
  const reset = useMutation({
    meta: { toast: "Reset link sent" },
    mutationFn: (id: number) => api.post(`${BASE}/people/${id}/password`),
    onSuccess: refresh,
  });
  async function askReset(p: Person) {
    const yes = await confirm({
      title: `Reset ${p.name}'s password?`,
      message: `${p.name} is signed out everywhere and their old password stops working. We email ${p.email} a link to choose a new one.`,
      confirmLabel: "Reset password",
    });
    if (yes) reset.mutate(p.id);
  }
  const roleOptions = [{ value: NONE, label: "Default for the login type" }, ...lists.roles.map((r) => ({ value: r.id, label: r.name }))];
  const branchOptions = [{ value: NONE, label: "No branch" }, ...lists.branches.map((b) => ({ value: b.id, label: b.name }))];
  const sbOptions = [{ value: NONE, label: "None" }, ...lists.subBrokers.map((s) => ({ value: s.id, label: `${s.name} (${s.code})` }))];
  const locked = (p: Person) => !partner || p.is_me || p.role === "partner";

  const columns: Column<Person>[] = [
    {
      key: "name", label: "Name", mobile: "title",
      render: (p) => (
        <span>
          <span className="font-medium">{p.name}</span> {p.is_me && <span className="text-muted">(you)</span>}
          <span className="block text-xs text-muted">{p.email}</span>
          {p.invite && <span className="block text-xs text-muted">{p.invite === "invited" ? "Invite sent" : "Invite ran out"}</span>}
        </span>
      ),
    },
    {
      key: "role", label: "Login type", value: (p) => p.role_label,
      render: (p) =>
        locked(p) ? (
          <Badge tone={p.role === "partner" ? "blue" : "grey"}>{p.role_label}</Badge>
        ) : (
          <div className="lg:w-44">
            <Select aria-label={`Login type of ${p.name}`} value={p.role} onChange={(e) => change.mutate({ id: p.id, role: e.target.value })}
              options={[{ value: "staff", label: "Staff" }, { value: "rm", label: "Relationship manager" }, { value: "subbroker", label: "Sub-broker" }]} />
          </div>
        ),
    },
    {
      key: "access_role", label: "Role", value: (p) => p.access_role ?? "Default",
      render: (p) =>
        locked(p) ? (
          p.role === "partner" ? <span className="text-muted">Every right</span> : (p.access_role ?? "Default")
        ) : (
          <div className="lg:w-44">
            <Select aria-label={`Role of ${p.name}`} value={p.access_role_id ?? NONE} onChange={(e) => change.mutate({ id: p.id, access_role_id: idOrNull(e.target.value) })} options={roleOptions} />
          </div>
        ),
    },
    {
      key: "scope", label: "Sees", value: (p) => p.scope_label,
      render: (p) =>
        locked(p) ? (
          p.scope_label
        ) : (
          <div className="lg:w-40">
            <Select aria-label={`What ${p.name} sees`} value={p.effective_scope} onChange={(e) => change.mutate({ id: p.id, scope: e.target.value })} options={SCOPE_OPTIONS} />
          </div>
        ),
    },
    {
      key: "branch", label: "Branch", value: (p) => p.branch ?? "",
      render: (p) =>
        !partner ? (
          p.branch ?? "–"
        ) : (
          <div className="lg:w-36">
            <Select aria-label={`Branch of ${p.name}`} value={p.branch_id ?? NONE} onChange={(e) => change.mutate({ id: p.id, branch_id: idOrNull(e.target.value) })} options={branchOptions} />
          </div>
        ),
    },
    {
      key: "sub_broker", label: "Sub-broker", value: (p) => p.sub_broker ?? "",
      render: (p) =>
        p.role !== "subbroker" ? (
          <span className="text-muted">–</span>
        ) : locked(p) ? (
          (p.sub_broker ?? "None")
        ) : (
          <div className="lg:w-44">
            <Select aria-label={`Sub-broker of ${p.name}`} value={p.sub_broker_id ?? NONE} onChange={(e) => change.mutate({ id: p.id, sub_broker_id: idOrNull(e.target.value) })} options={sbOptions} />
          </div>
        ),
    },
    { key: "clients", label: "Clients as RM", align: "right" },
    {
      key: "is_active", label: "", value: (p) => (p.is_active ? "Active" : "Off"),
      render: (p) =>
        locked(p) ? (
          p.is_active ? null : <Badge tone="red">Off</Badge>
        ) : (
          <span className="flex flex-wrap justify-end gap-1.5">
            {p.is_active && p.can_invite && (
              <Button small disabled={resend.isPending} onClick={() => resend.mutate(p.id)}>Send invite again</Button>
            )}
            {p.is_active && !p.can_invite && (
              <Button small disabled={reset.isPending} onClick={() => askReset(p)}>Reset password</Button>
            )}
            <Button small variant={p.is_active ? "danger" : "outline"} disabled={change.isPending} onClick={() => change.mutate({ id: p.id, is_active: !p.is_active })}>
              {p.is_active ? "Switch off" : "Switch on"}
            </Button>
          </span>
        ),
    },
  ];

  return (
    <>
      {partner && (
        <div className="mb-3 flex justify-end">
          <Button variant="primary" onClick={() => { invite.reset(); setInviting(true); }}>
            <Plus size={16} /> Invite RM or sub-broker
          </Button>
        </div>
      )}
      <ErrorNote error={change.error ?? resend.error ?? reset.error} />
      <DataTable rows={lists.people} columns={columns} rowKey={(p) => p.id} searchable />
      <p className="mt-3 text-xs text-muted">
        Partners see and do everything; change a partner on the Team page. Send an invite again or reset a password here: they get an email link and choose
        their own password. Staff see the whole firm unless you choose
        otherwise. A relationship manager sees their own clients, and a sub-broker login the clients of its sub-broker. Role picks the menus and rights (Roles
        and permissions page); with the default, staff have every right and RMs and sub-brokers a limited set without delete or export.
      </p>

      <Modal title="Invite RM or sub-broker" open={inviting} onClose={() => setInviting(false)}>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            invite.mutate();
          }}
        >
          <ErrorNote error={invite.error} />
          <Field label="Name">
            <Input value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} required maxLength={160} />
          </Field>
          <Field label="Email" hint="The invite goes here, and they sign in with it.">
            <Input type="email" value={form.email} onChange={(e) => setForm((f) => ({ ...f, email: e.target.value }))} required maxLength={160} autoComplete="off" />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Login type">
              <Select value={form.role} onChange={(e) => setForm((f) => ({ ...f, role: e.target.value }))}
                options={[{ value: "rm", label: "Relationship manager" }, { value: "subbroker", label: "Sub-broker" }, { value: "staff", label: "Staff" }]} />
            </Field>
            <Field label="Branch">
              <Select value={form.branch_id} onChange={(e) => setForm((f) => ({ ...f, branch_id: e.target.value }))} options={branchOptions} />
            </Field>
            <Field label="Role">
              <Select value={form.access_role_id} onChange={(e) => setForm((f) => ({ ...f, access_role_id: e.target.value }))} options={roleOptions} />
            </Field>
            {form.role === "subbroker" && (
              <Field label="Sub-broker" hint="Whose clients this login sees.">
                <Select value={form.sub_broker_id} onChange={(e) => setForm((f) => ({ ...f, sub_broker_id: e.target.value }))} options={sbOptions} />
              </Field>
            )}
          </div>
          <p className="text-xs text-muted">They choose their own password from the email. Nobody types a password for anyone else.</p>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setInviting(false)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={invite.isPending}>{invite.isPending ? "Sending" : "Send invite"}</Button>
          </div>
        </form>
      </Modal>
      {dialog}
    </>
  );
}

// ---------------------------------------------------------------- branches

const blankBranch = { name: "", code: "", city: "", head_user_id: NONE };

function BranchesTab({ partner, lists }: { partner: boolean; lists: Lists }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blankBranch);
  const refresh = () => client.invalidateQueries({ queryKey: ["hierarchy"] });
  const save = useMutation({
    meta: { toast: "Branch saved" },
    mutationFn: () => {
      const body = { name: form.name, code: form.code, city: form.city, head_user_id: idOrNull(form.head_user_id) };
      return editing === "new" ? api.post(`${BASE}/branches`, body) : api.patch(`${BASE}/branches/${editing}`, body);
    },
    onSuccess: () => {
      setEditing(null);
      refresh();
    },
  });
  const remove = useMutation({ meta: { toast: "Branch deleted" }, mutationFn: (id: number) => api.del(`${BASE}/branches/${id}`), onSuccess: refresh });
  function open(b: Branch | null) {
    save.reset();
    setForm(b ? { name: b.name, code: b.code ?? "", city: b.city ?? "", head_user_id: b.head_user_id ? String(b.head_user_id) : NONE } : blankBranch);
    setEditing(b ? b.id : "new");
  }
  async function ask(b: Branch) {
    const yes = await confirm({
      title: `Delete ${b.name}?`,
      message: `${b.clients} client${b.clients === 1 ? "" : "s"} and ${b.people} ${b.people === 1 ? "person" : "people"} are in this branch. They keep their RM and sub-broker but are left with no branch.`,
      confirmLabel: "Delete", danger: true,
    });
    if (yes) remove.mutate(b.id);
  }
  const columns: Column<Branch>[] = [
    { key: "name", label: "Branch", mobile: "title", render: (b) => <span className="font-medium">{b.name}</span> },
    { key: "code", label: "Code" },
    { key: "city", label: "City" },
    { key: "head", label: "Head" },
    { key: "people", label: "People", align: "right", total: true },
    { key: "clients", label: "Clients", align: "right", total: true },
    ...(partner
      ? ([{
          key: "actions", label: "", value: () => "",
          render: (b) => (
            <span className="flex justify-end gap-1.5">
              <Button small aria-label={`Edit ${b.name}`} onClick={() => open(b)}><Pencil size={13} /></Button>
              <Button small variant="danger" aria-label={`Delete ${b.name}`} onClick={() => ask(b)} disabled={remove.isPending}><Trash2 size={13} /></Button>
            </span>
          ),
        }] as Column<Branch>[])
      : []),
  ];
  return (
    <>
      {partner && (
        <div className="mb-3 flex justify-end">
          <Button variant="primary" onClick={() => open(null)}><Plus size={16} /> Add branch</Button>
        </div>
      )}
      <ErrorNote error={remove.error} />
      {lists.branches.length === 0 ? <Empty>No branches yet. A firm with one office does not need any.</Empty> : <DataTable rows={lists.branches} columns={columns} rowKey={(b) => b.id} />}
      <Modal title={editing === "new" ? "Add branch" : "Edit branch"} open={editing !== null} onClose={() => setEditing(null)}>
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
          <ErrorNote error={save.error} />
          <Field label="Name">
            <Input value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} required maxLength={120} placeholder="Pune, FC Road" />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Code" hint="Optional.">
              <Input value={form.code} onChange={(e) => setForm((f) => ({ ...f, code: e.target.value }))} maxLength={20} />
            </Field>
            <Field label="City">
              <Input value={form.city} onChange={(e) => setForm((f) => ({ ...f, city: e.target.value }))} maxLength={80} />
            </Field>
          </div>
          <Field label="Branch head">
            <Select value={form.head_user_id} onChange={(e) => setForm((f) => ({ ...f, head_user_id: e.target.value }))}
              options={[{ value: NONE, label: "None" }, ...lists.people.filter((p) => p.role !== "subbroker").map((p) => ({ value: p.id, label: p.name }))]} />
          </Field>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending}>Save</Button>
          </div>
        </form>
      </Modal>
      {dialog}
    </>
  );
}

// ---------------------------------------------------------------- sub-brokers

const blankSb = { code: "", name: "", arn_code: "", euin: "", branch_id: NONE, rm_user_id: NONE, email: "", mobile: "", is_active: true };

function SubBrokersTab({ partner, lists }: { partner: boolean; lists: Lists }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blankSb);
  const codes = useQuery({ queryKey: ["hierarchy", "codes"], queryFn: () => api.get<Code[]>(`${BASE}/sub-broker-codes`) });
  const refresh = () => client.invalidateQueries({ queryKey: ["hierarchy"] });
  const save = useMutation({
    meta: { toast: "Sub-broker saved" },
    mutationFn: () => {
      const body = { ...form, branch_id: idOrNull(form.branch_id), rm_user_id: idOrNull(form.rm_user_id) };
      return editing === "new" ? api.post(`${BASE}/sub-brokers`, body) : api.patch(`${BASE}/sub-brokers/${editing}`, body);
    },
    onSuccess: () => {
      setEditing(null);
      refresh();
    },
  });
  const remove = useMutation({ meta: { toast: "Sub-broker deleted" }, mutationFn: (id: number) => api.del(`${BASE}/sub-brokers/${id}`), onSuccess: refresh });
  function open(s: SubBroker | null, code?: string) {
    save.reset();
    setForm(s
      ? { code: s.code, name: s.name, arn_code: s.arn_code ?? "", euin: s.euin ?? "", branch_id: s.branch_id ? String(s.branch_id) : NONE,
          rm_user_id: s.rm_user_id ? String(s.rm_user_id) : NONE, email: s.email ?? "", mobile: s.mobile ?? "", is_active: s.is_active }
      : { ...blankSb, code: code ?? "" });
    setEditing(s ? s.id : "new");
  }
  async function ask(s: SubBroker) {
    const yes = await confirm({
      title: `Delete ${s.name}?`,
      message: `${s.clients} client${s.clients === 1 ? " is" : "s are"} assigned to this sub-broker. They keep their RM and branch but are left with no sub-broker${s.login ? `, and ${s.login}'s login sees no clients until you link it again` : ""}.`,
      confirmLabel: "Delete", danger: true,
    });
    if (yes) remove.mutate(s.id);
  }
  const set = (key: keyof typeof blankSb) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));
  const columns: Column<SubBroker>[] = [
    { key: "name", label: "Sub-broker", mobile: "title", render: (s) => <span className="font-medium">{s.name}</span> },
    { key: "code", label: "Code" },
    { key: "arn_code", label: "ARN" },
    { key: "branch", label: "Branch" },
    { key: "rm", label: "Looked after by" },
    { key: "login", label: "Login", render: (s) => s.login ?? <span className="text-muted">None</span> },
    { key: "clients", label: "Clients", align: "right", total: true },
    { key: "is_active", label: "", value: (s) => (s.is_active ? "Active" : "Inactive"), render: (s) => (s.is_active ? null : <Badge tone="grey">Inactive</Badge>) },
    ...(partner
      ? ([{
          key: "actions", label: "", value: () => "",
          render: (s) => (
            <span className="flex justify-end gap-1.5">
              <Button small aria-label={`Edit ${s.name}`} onClick={() => open(s)}><Pencil size={13} /></Button>
              <Button small variant="danger" aria-label={`Delete ${s.name}`} onClick={() => ask(s)} disabled={remove.isPending}><Trash2 size={13} /></Button>
            </span>
          ),
        }] as Column<SubBroker>[])
      : []),
  ];
  const unknown = (codes.data ?? []).filter((c) => !c.sub_broker_id);
  return (
    <>
      {partner && (
        <div className="mb-3 flex justify-end">
          <Button variant="primary" onClick={() => open(null)}><Plus size={16} /> Add sub-broker</Button>
        </div>
      )}
      <ErrorNote error={remove.error} />
      {lists.subBrokers.length === 0 ? <Empty>No sub-brokers yet.</Empty> : <DataTable rows={lists.subBrokers} columns={columns} rowKey={(s) => s.id} searchable />}

      <Card title="Sub-broker codes in registrar files" className="mt-4">
        <ErrorNote error={codes.error} />
        {codes.isLoading ? (
          <Loading />
        ) : !codes.data?.length ? (
          <p className="text-sm text-muted">No transaction from the registrars carries a sub-broker code yet.</p>
        ) : (
          <>
            <p className="mb-3 text-sm text-muted">
              {unknown.length ? `${unknown.length} code${unknown.length === 1 ? " has" : "s have"} no sub-broker yet.` : "Every code has a sub-broker."} Then use Match by
              sub-broker code on the Assign clients tab.
            </p>
            <ul className="divide-y divide-line text-sm">
              {codes.data.map((c) => (
                <li key={c.code} className="flex flex-wrap items-center justify-between gap-2 py-2">
                  <span>
                    <span className="font-medium">{c.code}</span> <span className="text-muted">· {c.clients} client{c.clients === 1 ? "" : "s"} · last on {fmtDate(c.last_date)}</span>
                  </span>
                  {c.sub_broker ? <Badge tone="green">{c.matched_by === "arn" ? `${c.sub_broker}, by ARN` : c.sub_broker}</Badge> : partner && <Button small onClick={() => open(null, c.code)}><Plus size={13} /> Add as sub-broker</Button>}
                </li>
              ))}
            </ul>
          </>
        )}
      </Card>

      <Modal title={editing === "new" ? "Add sub-broker" : "Edit sub-broker"} open={editing !== null} onClose={() => setEditing(null)}>
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
          <ErrorNote error={save.error} />
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Sub-broker code" hint="As the registrar prints it (SUBBROK). Their ARN below matches too.">
              <Input value={form.code} onChange={set("code")} required maxLength={30} />
            </Field>
            <Field label="Name">
              <Input value={form.name} onChange={set("name")} required maxLength={160} />
            </Field>
            <Field label="Their ARN" hint="Optional, like ARN-12345.">
              <Input value={form.arn_code} onChange={set("arn_code")} maxLength={20} />
            </Field>
            <Field label="EUIN" hint="Optional.">
              <Input value={form.euin} onChange={set("euin")} maxLength={20} />
            </Field>
            <Field label="Branch">
              <Select value={form.branch_id} onChange={set("branch_id")} options={[{ value: NONE, label: "No branch" }, ...lists.branches.map((b) => ({ value: b.id, label: b.name }))]} />
            </Field>
            <Field label="Looked after by" hint="This RM also sees the sub-broker's clients.">
              <Select value={form.rm_user_id} onChange={set("rm_user_id")}
                options={[{ value: NONE, label: "Nobody" }, ...lists.people.filter((p) => p.role !== "subbroker").map((p) => ({ value: p.id, label: p.name }))]} />
            </Field>
            <Field label="Email">
              <Input type="email" value={form.email} onChange={set("email")} maxLength={200} />
            </Field>
            <Field label="Mobile">
              <Input value={form.mobile} onChange={set("mobile")} maxLength={20} />
            </Field>
          </div>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" className="size-4 accent-brand" checked={form.is_active} onChange={(e) => setForm((f) => ({ ...f, is_active: e.target.checked }))} />
            Active (inactive sub-brokers are not matched by code)
          </label>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending}>Save</Button>
          </div>
        </form>
      </Modal>
      {dialog}
    </>
  );
}
