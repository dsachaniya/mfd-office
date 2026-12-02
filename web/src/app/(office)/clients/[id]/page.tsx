"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { Donut, Trend } from "@/components/charts";
import { ClientDocuments } from "@/components/client-documents";
import { ClientTimeline } from "@/components/client-timeline";
import { type Column, DataTable } from "@/components/data-table";
import { useConfirm } from "@/components/confirm";
import { HealthView } from "@/components/health";
import { ShareWhatsAppButton } from "@/components/share-whatsapp";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Stat, StatGrid, Tabs, Textarea } from "@/components/ui";
import { AddHoldings, WealthView } from "@/components/wealth-view";
import { api, ApiError } from "@/lib/api";
import { fmtDate, inr, inrShort, monthLabel, num, pct, titleCase, tone } from "@/lib/format";
import { canSeeMenu, useHierarchyMe } from "@/lib/session";
import { TagInput } from "../shared";

type Detail = {
  id: number; name: string; pan: string | null; email: string | null; mobile: string | null; dob: string | null;
  anniversary: string | null; city: string | null; state: string | null; pincode: string | null; address: string | null;
  occupation: string | null; tax_status: string; family_id: number | null; family: string | null; arn: string | null;
  risk_profile: string | null; kyc_status: string; is_family_head: boolean;
  family_members: { id: number; name: string; is_family_head: boolean }[];
  bank_accounts: Bank[];
  nominees: { folio_no: string; position: number; name: string; relation: string | null; share_pct: number | null; dob: string | null; guardian_name: string | null }[];
  joint_holders: { folio_no: string; position: number; name: string; pan: string | null; client_id: number | null }[];
  folios: Record<"client" | "family", { agent?: number; external?: number }>;
  portal_login: string | null;
  // the office's own fields; an investor's answer has none of them
  notes?: string | null;
  tags?: string[];
  portal_login_state?: "invited" | "active" | "off" | null;
  portal_login_verified?: boolean;
  can_manage_login?: boolean;
};
type Bank = { id: number; bank_name: string; account_no: string; ifsc: string; account_type: string; is_default: boolean };
type Summary = {
  cost: number; value: number; gain: number; abs_return: number | null; xirr: number | null; realised_gain: number;
  holdings: number; sip_count: number; sip_monthly: number; sip_detected_monthly: number; by_category: { name: string; value: number }[];
  /** Some holding is valued at a missing or old NAV while the fund's history is fetched. */
  provisional?: boolean;
  /** What the transactions on file cannot explain, in plain words. */
  data_gaps?: { message: string }[];
};
type Holding = {
  folio_id: number; folio_no: string; scheme_id: number; scheme: string; category: string; units: number; avg_cost: number | null;
  cost: number; nav: number; nav_date: string | null; value: number; gain: number; abs_return: number | null; xirr: number | null;
};
type Txn = { id: number; date: string; scheme: string; folio_no: string; type: string; amount: number; units: number; nav: number; source: string };
type Sip = { id: number; kind: string; scheme: string; target_scheme: string | null; amount: number; day: number; start_date: string; end_date: string | null; status: string };
type History = { date: string; aum: number };

const holdingCols: Column<Holding>[] = [
  { key: "scheme", label: "Scheme", render: (h) => <><div className="font-medium">{h.scheme}</div><div className="text-xs text-muted">{h.category} · Folio {h.folio_no}</div></> },
  { key: "units", label: "Units", align: "right", render: (h) => num(h.units, 3) },
  { key: "avg_cost", label: "Avg cost", align: "right", render: (h) => num(h.avg_cost) },
  { key: "nav", label: "NAV", align: "right", render: (h) => num(h.nav) },
  { key: "cost", label: "Invested", align: "right", render: (h) => inr(h.cost), total: true, format: inr },
  { key: "value", label: "Value", align: "right", render: (h) => inr(h.value), total: true, format: inr },
  { key: "gain", label: "Gain", align: "right", render: (h) => <span className={tone(h.gain)}>{inr(h.gain)}</span>, total: true, format: inr },
  { key: "abs_return", label: "Abs %", align: "right", render: (h) => <span className={tone(h.abs_return)}>{pct(h.abs_return)}</span> },
  { key: "xirr", label: "XIRR", align: "right", render: (h) => <span className={tone(h.xirr)}>{pct(h.xirr)}</span> },
];
const txnCols: Column<Txn>[] = [
  { key: "date", label: "Date", render: (t) => fmtDate(t.date) },
  { key: "scheme", label: "Scheme" },
  { key: "folio_no", label: "Folio" },
  { key: "type", label: "Type", render: (t) => titleCase(t.type) },
  { key: "amount", label: "Amount", align: "right", render: (t) => inr(t.amount) },
  { key: "units", label: "Units", align: "right", render: (t) => num(t.units, 3) },
  { key: "nav", label: "NAV", align: "right", render: (t) => num(t.nav) },
  { key: "source", label: "Source", render: (t) => t.source.toUpperCase() },
];
const sipCols: Column<Sip>[] = [
  { key: "kind", label: "Type" },
  { key: "scheme", label: "Scheme", render: (s) => (s.target_scheme ? `${s.scheme} → ${s.target_scheme}` : s.scheme) },
  { key: "amount", label: "Amount", align: "right", render: (s) => inr(s.amount), total: true, format: inr },
  { key: "day", label: "Day", align: "right" },
  { key: "start_date", label: "Start", render: (s) => fmtDate(s.start_date) },
  { key: "end_date", label: "End", render: (s) => (s.end_date ? fmtDate(s.end_date) : "Until cancelled") },
  { key: "status", label: "Status", render: (s) => <Badge>{s.status}</Badge> },
];

type Tab = "overview" | "analysis" | "holdings" | "transactions" | "sips" | "wealth" | "add" | "documents" | "profile";

export default function ClientPage() {
  const id = Number(useParams<{ id: string }>().id);
  const router = useRouter();
  const client = useQueryClient();
  const [tab, setTab] = useState<Tab>("overview");
  const [scope, setScope] = useState<"client" | "family">("client");
  const [heldChoice, setHeld] = useState<"agent" | "all" | null>(null);
  const [editing, setEditing] = useState(false);
  const [login, setLogin] = useState(false);
  const { confirm, dialog } = useConfirm();
  const { data: rights } = useHierarchyMe();

  const { data: c, error, isLoading } = useQuery({ queryKey: ["client", id], queryFn: () => api.get<Detail>(`/clients/${id}`) });
  const counts = c?.folios[scope === "family" && c.family_id ? "family" : "client"] ?? {};
  // A client with nothing through the firm (only outside holdings) opens on everything they hold.
  const held = heldChoice ?? (!counts.agent && counts.external ? "all" : "agent");
  const params = { ...(scope === "family" && c?.family_id ? { family_id: c.family_id } : { client_id: id }), held };
  const key = [scope, scope === "family" ? c?.family_id : id, held];
  const summary = useQuery({ queryKey: ["summary", ...key], queryFn: () => api.get<Summary>("/portfolio/summary", params), enabled: !!c });
  const holdings = useQuery({ queryKey: ["holdings", ...key], queryFn: () => api.get<Holding[]>("/portfolio/holdings", params), enabled: !!c });
  const history = useQuery({ queryKey: ["history", ...key], queryFn: () => api.get<History[]>("/portfolio/history", params), enabled: !!c && tab === "overview" });
  const txns = useQuery({ queryKey: ["txns", ...key], queryFn: () => api.get<Txn[]>("/portfolio/transactions", params), enabled: !!c && tab === "transactions" });
  const sips = useQuery({ queryKey: ["sips", ...key], queryFn: () => api.get<Sip[]>("/portfolio/sips", params), enabled: !!c && tab === "sips" });

  const remove = useMutation({
    mutationFn: () => api.del(`/clients/${id}`),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["clients"] });
      router.replace("/clients");
    },
  });

  if (isLoading) return <Loading />;
  if (error || !c) return <ErrorNote error={error ?? "Client not found"} />;
  const s = summary.data;
  const familyMembers = scope === "family" ? c.family_members.map(({ id, name }) => ({ id, name })) : [];

  return (
    <>
      <PageHeader title={c.name} hint={[c.family, c.pan, c.city, c.arn].filter(Boolean).join(" · ")}>
        {c.family_id && (
          <Select
            aria-label="Show"
            className="w-44"
            value={scope}
            onChange={(e) => setScope(e.target.value as "client" | "family")}
            options={[{ value: "client", label: "This client" }, { value: "family", label: "Whole family" }]}
          />
        )}
        {!!counts.external && (
          <Select
            aria-label="Holdings"
            className="w-48"
            value={held}
            onChange={(e) => setHeld(e.target.value as "agent" | "all")}
            options={[{ value: "agent", label: "Through your firm" }, { value: "all", label: "Everything they hold" }]}
          />
        )}
        <Link href={`/reports/valuation?client_id=${id}`}><Button>Reports</Button></Link>
        <Link href={`/goals?client_id=${id}`}><Button>Goals</Button></Link>
        <ShareWhatsAppButton clientId={c.id} clientName={c.name} defaultAttach="portfolio" small={false} />
      </PageHeader>
      <div className="no-print -mt-2 mb-4 flex flex-wrap gap-x-4 gap-y-1 text-sm lg:-mt-3">
        {canSeeMenu(rights, "planning") && <Link href="/risk" className="font-medium text-brand hover:underline">Risk profile</Link>}
        {canSeeMenu(rights, "rta") && <Link href={`/corrections?client=${c.id}`} className="font-medium text-brand hover:underline">Corrections</Link>}
        <Link href="/holdings" className="font-medium text-brand hover:underline">Policies and deposits</Link>
      </div>

      <StatGrid>
        <Stat label={held === "all" ? "Value, everywhere" : "Value through your firm"} value={inrShort(s?.value)} sub={`Invested ${inrShort(s?.cost)}`} />
        <Stat label="Unrealised gain" value={inrShort(s?.gain)} tone={tone(s?.gain)} sub={`Absolute ${pct(s?.abs_return)}`} />
        <Stat label="XIRR" value={pct(s?.xirr)} tone={tone(s?.xirr)} sub={`Realised so far ${inrShort(s?.realised_gain)}`} />
        <Stat
          label="Monthly SIP"
          value={inr(s?.sip_monthly || s?.sip_detected_monthly)}
          sub={s && !s.sip_monthly && s.sip_detected_monthly ? `Seen in statements · ${s.holdings} holdings` : `${s?.sip_count ?? 0} live · ${s?.holdings ?? 0} holdings`}
        />
      </StatGrid>

      {s?.provisional && <Notice>Some values use an older NAV while the fund&apos;s price history is fetched.</Notice>}
      {!!s?.data_gaps?.length && (
        <Notice>
          <ul className="space-y-1">
            {s.data_gaps.map((g, i) => <li key={i}>{g.message}</li>)}
          </ul>
        </Notice>
      )}

      <Tabs
        value={tab}
        onChange={setTab}
        tabs={[
          { value: "overview", label: "Overview" },
          { value: "analysis", label: "Analysis" },
          { value: "holdings", label: "Holdings" },
          { value: "transactions", label: "Transactions" },
          { value: "sips", label: "SIP / STP / SWP" },
          { value: "wealth", label: "Whole picture" },
          { value: "add", label: "Add outside holdings" },
          { value: "documents", label: "Documents" },
          { value: "profile", label: "Profile" },
        ]}
      />

      {tab === "overview" && (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card title="Asset allocation">{s ? <Donut data={s.by_category} /> : <Loading />}</Card>
          <Card title="Value, last 12 months">
            {history.data ? <Trend data={history.data.map((h) => ({ ...h, month: monthLabel(h.date) }))} x="month" series={[{ key: "aum", label: "Value" }]} height={220} /> : <Loading />}
          </Card>
          <Card title="Largest holdings" className="lg:col-span-2">
            <ul className="divide-y divide-line text-sm">
              {(holdings.data ?? []).slice(0, 6).map((h) => (
                <li key={`${h.folio_id}-${h.scheme_id}`} className="flex items-center justify-between gap-3 py-2.5">
                  <span className="min-w-0 flex-1 truncate">{h.scheme}</span>
                  <span className="num shrink-0 text-right">
                    <span className="block font-medium">{inr(h.value)}</span>
                    <span className={`block text-xs ${tone(h.xirr)}`}>{pct(h.xirr)} a year</span>
                  </span>
                </li>
              ))}
            </ul>
          </Card>
          <ClientTimeline clientId={c.id} className="lg:col-span-2" />
        </div>
      )}
      {tab === "analysis" && <HealthView who={params} />}
      {tab === "holdings" && (holdings.data ? <DataTable rows={holdings.data} columns={holdingCols} rowKey={(h) => `${h.folio_id}-${h.scheme_id}`} exportName={`${c.name}-holdings`} searchable /> : <Loading />)}
      {tab === "transactions" && (txns.data ? <DataTable rows={txns.data} columns={txnCols} rowKey={(t) => t.id} exportName={`${c.name}-transactions`} searchable /> : <Loading />)}
      {tab === "sips" && (sips.data ? <DataTable rows={sips.data} columns={sipCols} rowKey={(x) => x.id} exportName={`${c.name}-sips`} empty="No SIP, STP or SWP registered." /> : <Loading />)}

      {tab === "wealth" && <WealthView who={scope === "family" && c.family_id ? { family_id: c.family_id } : { client_id: id }} showClient={scope === "family"} />}
      {tab === "add" && (
        <AddHoldings
          members={scope === "family" && c.family_members.length ? c.family_members : [{ id, name: c.name }]}
          who={scope === "family" && c.family_id ? { family_id: c.family_id } : { client_id: id }}
        />
      )}
      {tab === "documents" && <ClientDocuments clientId={c.id} familyId={scope === "family" ? c.family_id : null} members={familyMembers} />}

      {tab === "profile" && (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card title="Personal details" action={<Button small onClick={() => setEditing(true)}>Edit</Button>}>
            <dl className="grid grid-cols-2 gap-x-4 gap-y-3 text-sm">
              {[
                ["PAN", c.pan], ["Tax status", c.tax_status], ["Email", c.email], ["Mobile", c.mobile],
                ["Date of birth", c.dob && fmtDate(c.dob)], ["Anniversary", c.anniversary && fmtDate(c.anniversary)],
                ["Occupation", c.occupation], ["Risk profile", c.risk_profile], ["City", c.city],
                ["State", [c.state, c.pincode].filter(Boolean).join(" ")], ["Address", c.address],
              ].map(([label, value]) => (
                <div key={label as string} className={label === "Address" ? "col-span-2" : undefined}>
                  <dt className="text-xs text-muted">{label}</dt>
                  <dd className="[overflow-wrap:anywhere]">{value || "–"}</dd>
                </div>
              ))}
            </dl>
            {c.notes && (
              <div className="mt-3 border-t border-line pt-3 text-sm">
                <p className="mb-1 text-xs text-muted">Notes, for your team only</p>
                <p className="whitespace-pre-line text-muted">{c.notes}</p>
              </div>
            )}
          </Card>
          <div className="space-y-4">
            <Card title="Status">
              <ul className="space-y-2.5 text-sm">
                <li className="flex justify-between"><span>KYC</span><Badge>{c.kyc_status}</Badge></li>
                <li><LoginRow c={c} onCreate={() => setLogin(true)} confirm={confirm} /></li>
              </ul>
            </Card>
            <Card title="Tags">
              <ClientTags c={c} />
            </Card>
          </div>
          <Card title="Family" action={c.family_id ? <Link href={`/families?id=${c.family_id}`} className="text-sm font-medium text-brand hover:underline">Manage family</Link> : <Link href="/families" className="text-sm font-medium text-brand hover:underline">Families</Link>}>
            {c.family_members.length ? (
              <ul className="divide-y divide-line text-sm">
                {c.family_members.map((m) => (
                  <li key={m.id} className="flex justify-between py-2">
                    <Link href={`/clients/${m.id}`} className={m.id === c.id ? "font-medium" : "hover:text-brand"}>{m.name}</Link>
                    {m.is_family_head && <Badge tone="blue">Head</Badge>}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-sm text-muted">Not part of a family. Add them to one on the Families page.</p>
            )}
          </Card>
          <BankAccounts c={c} confirm={confirm} />
          <Card title="Nominees and joint holders" className="lg:col-span-2">
            <NomineesAndHolders c={c} />
          </Card>
          <div className="lg:col-span-2">
            <Button
              variant="danger"
              onClick={async () =>
                (await confirm({
                  title: `Delete ${c.name}?`,
                  message: "All their folios, transactions and goals go with them. This cannot be undone.",
                  confirmLabel: "Delete",
                  danger: true,
                })) && remove.mutate()
              }
            >
              Delete client
            </Button>
            <ErrorNote error={remove.error} />
          </div>
        </div>
      )}

      {editing && <EditClient c={c} onClose={() => setEditing(false)} />}
      {login && <PortalLogin c={c} onClose={() => setLogin(false)} />}
      {dialog}
    </>
  );
}

type Confirm = ReturnType<typeof useConfirm>["confirm"];

function EditClient({ c, onClose }: { c: Detail; onClose: () => void }) {
  const client = useQueryClient();
  const [f, setF] = useState({
    name: c.name, pan: c.pan ?? "", email: c.email ?? "", mobile: c.mobile ?? "", dob: c.dob ?? "", anniversary: c.anniversary ?? "",
    city: c.city ?? "", state: c.state ?? "", pincode: c.pincode ?? "", address: c.address ?? "", occupation: c.occupation ?? "",
    risk_profile: c.risk_profile ?? "", kyc_status: c.kyc_status, notes: c.notes ?? "",
  });
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) => setF((x) => ({ ...x, [k]: e.target.value }));
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => {
      const body: Record<string, string | null> = {};
      for (const [k, v] of Object.entries(f)) body[k] = v.trim() === "" ? null : k === "pan" ? v.trim().toUpperCase() : v.trim();
      return api.patch(`/clients/${c.id}`, body);
    },
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["client", c.id] });
      client.invalidateQueries({ queryKey: ["clients"] });
      onClose();
    },
  });
  return (
    <Modal title="Edit client" open onClose={onClose} wide>
      <form className="grid grid-cols-2 gap-3 md:grid-cols-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <div className="col-span-full"><ErrorNote error={save.error} /></div>
        <Field label="Full name"><Input required minLength={2} maxLength={160} value={f.name} onChange={set("name")} /></Field>
        <Field label="PAN"><Input value={f.pan} onChange={set("pan")} maxLength={10} pattern="[A-Za-z]{5}[0-9]{4}[A-Za-z]" /></Field>
        <Field label="KYC"><Select value={f.kyc_status} onChange={set("kyc_status")} options={["pending", "verified", "on_hold", "rejected"]} /></Field>
        <Field label="Email" hint="Their contact email. Their login email is changed under Investor login."><Input type="email" maxLength={200} value={f.email} onChange={set("email")} /></Field>
        <Field label="Mobile"><Input type="tel" maxLength={20} value={f.mobile} onChange={set("mobile")} /></Field>
        <Field label="Occupation"><Input maxLength={80} value={f.occupation} onChange={set("occupation")} /></Field>
        <Field label="Date of birth"><Input type="date" value={f.dob} onChange={set("dob")} /></Field>
        <Field label="Anniversary"><Input type="date" value={f.anniversary} onChange={set("anniversary")} /></Field>
        <Field label="Risk profile"><Select value={f.risk_profile} onChange={set("risk_profile")} options={[{ value: "", label: "Not assessed" }, "Conservative", "Moderate", "Growth", "Aggressive"]} /></Field>
        <Field label="City"><Input maxLength={80} value={f.city} onChange={set("city")} /></Field>
        <Field label="State"><Input maxLength={80} value={f.state} onChange={set("state")} /></Field>
        <Field label="Pincode"><Input inputMode="numeric" maxLength={6} pattern="[1-9][0-9]{5}" value={f.pincode} onChange={set("pincode")} /></Field>
        <Field label="Address" className="col-span-full"><Input maxLength={500} value={f.address} onChange={set("address")} /></Field>
        <Field label="Notes" hint="For your team only. The investor never sees these." className="col-span-full">
          <Textarea maxLength={4000} value={f.notes} onChange={set("notes")} />
        </Field>
        <div className="col-span-full flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>Save</Button>
        </div>
      </form>
    </Modal>
  );
}

function ClientTags({ c }: { c: Detail }) {
  const client = useQueryClient();
  const save = useMutation({
    mutationFn: (tags: string[]) => api.put(`/clients/${c.id}/tags`, { tags }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["client", c.id] });
      client.invalidateQueries({ queryKey: ["clients"] });
    },
  });
  return (
    <div className="space-y-2">
      <ErrorNote error={save.error} />
      <TagInput value={c.tags ?? []} onChange={(tags) => save.mutate(tags)} />
      <p className="text-xs text-muted">Tags help you find and group clients in Segments. Only your team sees them.</p>
    </div>
  );
}

const LOGIN_STATE: Record<string, [string, "green" | "amber" | "grey"]> = {
  active: ["active", "green"], invited: ["invite sent", "amber"], off: ["switched off", "grey"],
};

/** The investor's own login: partners create it (by invite), resend the invite, reset the password or move it to another email. */
function LoginRow({ c, onCreate, confirm }: { c: Detail; onCreate: () => void; confirm: Confirm }) {
  const client = useQueryClient();
  const [changing, setChanging] = useState(false);
  const done = () => client.invalidateQueries({ queryKey: ["client", c.id] });
  const resend = useMutation({ meta: { toast: "Invite sent again" }, mutationFn: () => api.post(`/clients/${c.id}/portal-login/invite`), onSuccess: done });
  const reset = useMutation({ meta: { toast: "Reset link sent" }, mutationFn: () => api.post(`/clients/${c.id}/portal-login/reset`), onSuccess: done });
  const [word, tone] = LOGIN_STATE[c.portal_login_state ?? ""] ?? ["none", "grey"];
  return (
    <div>
      <div className="flex items-center justify-between gap-3">
        <span className="min-w-0">
          Investor login
          {c.portal_login && <span className="block truncate text-xs text-muted">{c.portal_login}{c.portal_login_state === "active" && !c.portal_login_verified ? " · email not confirmed yet" : ""}</span>}
        </span>
        {c.portal_login ? <Badge tone={tone}>{word}</Badge> : c.can_manage_login && <Button small onClick={onCreate}>Send invite</Button>}
      </div>
      {c.can_manage_login && c.portal_login && (
        <div className="mt-2 flex flex-wrap gap-2">
          {c.portal_login_state === "invited" && (
            <Button small disabled={resend.isPending} onClick={() => resend.mutate()}>Resend invite</Button>
          )}
          {c.portal_login_state === "active" && (
            <Button
              small
              disabled={reset.isPending}
              onClick={async () =>
                (await confirm({
                  title: `Reset ${c.name}'s password?`,
                  message: "They are signed out everywhere and get an email with a link to choose a new password.",
                  confirmLabel: "Reset password",
                })) && reset.mutate()
              }
            >
              Reset password
            </Button>
          )}
          <Button small onClick={() => setChanging(true)}>Change login email</Button>
          <Link href="/settings/investor-logins" className="self-center text-xs font-medium text-brand hover:underline">Investor logins</Link>
        </div>
      )}
      {!c.can_manage_login && (
        <p className="mt-1 text-xs text-muted">{c.portal_login ? "A partner can resend the invite or reset the password." : "A partner can send the investor an invite."}</p>
      )}
      <ErrorNote error={resend.error ?? reset.error} />
      {changing && <ChangeLoginEmail c={c} onClose={() => setChanging(false)} />}
    </div>
  );
}

function ChangeLoginEmail({ c, onClose }: { c: Detail; onClose: () => void }) {
  const client = useQueryClient();
  const [email, setEmail] = useState("");
  const save = useMutation({
    meta: { toast: "Login email changed" },
    mutationFn: () => api.patch(`/clients/${c.id}/portal-login`, { email: email.trim() }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["client", c.id] });
      onClose();
    },
  });
  return (
    <Modal title="Change login email" open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <ErrorNote error={save.error} />
        <p className="text-sm text-muted">
          {c.name} signs in with {c.portal_login} today. We&apos;ll email the new address a link to confirm it{c.portal_login_state === "invited" ? " (a fresh invite, since they have not set a password yet)" : ""}. Links sent to the old address stop working.
        </p>
        <Field label="New login email"><Input type="email" required maxLength={200} value={email} onChange={(e) => setEmail(e.target.value)} /></Field>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Saving…" : "Change email"}</Button>
        </div>
      </form>
    </Modal>
  );
}

const blankBank = { bank_name: "", account_no: "", ifsc: "", account_type: "Savings", is_default: false };

function BankAccounts({ c, confirm }: { c: Detail; confirm: Confirm }) {
  const client = useQueryClient();
  const [editing, setEditing] = useState<Bank | "new" | null>(null);
  const remove = useMutation({
    meta: { toast: "Bank account removed" },
    mutationFn: (b: Bank) => api.del(`/clients/${c.id}/banks/${b.id}`),
    onSuccess: () => client.invalidateQueries({ queryKey: ["client", c.id] }),
  });
  return (
    <Card title="Bank accounts" action={c.bank_accounts.length < 10 ? <Button small onClick={() => setEditing("new")}><Plus size={14} /> Add</Button> : undefined}>
      <ErrorNote error={remove.error} />
      <ul className="divide-y divide-line text-sm">
        {c.bank_accounts.map((b) => (
          <li key={b.id} className="flex items-center justify-between gap-3 py-2">
            <span className="min-w-0">
              <span className="block truncate">{b.bank_name} <span className="num text-muted">{b.account_no}</span></span>
              <span className="block text-xs text-muted">{b.ifsc} · {b.account_type}{b.is_default ? " · default" : ""}</span>
            </span>
            <span className="flex shrink-0 gap-1">
              <Button small variant="ghost" aria-label={`Edit ${b.bank_name}`} onClick={() => setEditing(b)}><Pencil size={14} /></Button>
              <Button
                small
                variant="ghost"
                aria-label={`Remove ${b.bank_name}`}
                onClick={async () =>
                  (await confirm({ title: `Remove ${b.bank_name} ${b.account_no}?`, message: "The account is taken off this client's profile.", confirmLabel: "Remove", danger: true })) &&
                  remove.mutate(b)
                }
              >
                <Trash2 size={14} />
              </Button>
            </span>
          </li>
        ))}
        {!c.bank_accounts.length && <li className="py-2 text-muted">No bank account on file.</li>}
      </ul>
      {editing && <BankForm c={c} bank={editing === "new" ? null : editing} onClose={() => setEditing(null)} />}
    </Card>
  );
}

function BankForm({ c, bank, onClose }: { c: Detail; bank: Bank | null; onClose: () => void }) {
  const client = useQueryClient();
  const [f, setF] = useState(bank ? { ...blankBank, bank_name: bank.bank_name, ifsc: bank.ifsc, account_type: bank.account_type, is_default: bank.is_default } : blankBank);
  const save = useMutation({
    meta: { toast: bank ? "Bank account saved" : "Bank account added" },
    mutationFn: () => {
      const body = { bank_name: f.bank_name.trim(), ifsc: f.ifsc.trim().toUpperCase(), account_type: f.account_type, is_default: f.is_default,
        ...(f.account_no.trim() ? { account_no: f.account_no.replace(/\s/g, "") } : {}) };
      return bank ? api.patch(`/clients/${c.id}/banks/${bank.id}`, body) : api.post(`/clients/${c.id}/banks`, body);
    },
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["client", c.id] });
      onClose();
    },
  });
  return (
    <Modal title={bank ? "Edit bank account" : "Add bank account"} open onClose={onClose}>
      <form className="grid grid-cols-2 gap-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <div className="col-span-2"><ErrorNote error={save.error} /></div>
        <Field label="Bank" className="col-span-2"><Input required minLength={2} maxLength={120} value={f.bank_name} onChange={(e) => setF({ ...f, bank_name: e.target.value })} /></Field>
        <Field label="Account number" hint={bank ? `Ends ${bank.account_no.slice(-4)}. Leave empty to keep it.` : "Shown masked after saving."} className="col-span-2">
          <Input required={!bank} inputMode="numeric" autoComplete="off" maxLength={34} pattern="[0-9A-Za-z ]{6,34}" value={f.account_no} onChange={(e) => setF({ ...f, account_no: e.target.value })} />
        </Field>
        <Field label="IFSC"><Input required maxLength={11} pattern="[A-Za-z]{4}0[A-Za-z0-9]{6}" value={f.ifsc} onChange={(e) => setF({ ...f, ifsc: e.target.value })} /></Field>
        <Field label="Type"><Select value={f.account_type} onChange={(e) => setF({ ...f, account_type: e.target.value })} options={["Savings", "Current", "NRE", "NRO", "Other"]} /></Field>
        <label className="col-span-2 flex items-center gap-2 text-sm">
          <input type="checkbox" className="size-4 accent-brand" checked={f.is_default} onChange={(e) => setF({ ...f, is_default: e.target.checked })} />
          Default account
        </label>
        <div className="col-span-2 flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Saving…" : "Save"}</Button>
        </div>
      </form>
    </Modal>
  );
}

function NomineesAndHolders({ c }: { c: Detail }) {
  const folios = Array.from(new Set([...c.nominees.map((n) => n.folio_no), ...c.joint_holders.map((j) => j.folio_no)])).sort();
  if (!folios.length) return <p className="text-sm text-muted">No nominee or joint holder on file yet. They come in with the registrars&apos; investor files.</p>;
  return (
    <div className="space-y-3">
      {folios.map((folio) => {
        const noms = c.nominees.filter((n) => n.folio_no === folio);
        const joint = c.joint_holders.filter((j) => j.folio_no === folio);
        return (
          <div key={folio} className="rounded-xl border border-line p-3 text-sm">
            <p className="mb-2 text-xs font-medium text-muted">Folio {folio}</p>
            <div className="grid gap-3 md:grid-cols-2">
              <div>
                <p className="mb-1 text-xs text-muted">Nominees</p>
                {noms.length ? (
                  <ul className="space-y-1">
                    {noms.map((n) => (
                      <li key={n.position}>
                        {n.name}
                        <span className="text-muted">
                          {[n.relation, n.share_pct != null ? `${num(n.share_pct, 0)}%` : null, n.guardian_name ? `guardian ${n.guardian_name}` : null].filter(Boolean).map((x) => ` · ${x}`).join("")}
                        </span>
                      </li>
                    ))}
                  </ul>
                ) : <p className="text-muted">None on file</p>}
              </div>
              <div>
                <p className="mb-1 text-xs text-muted">Joint holders</p>
                {joint.length ? (
                  <ul className="space-y-1">
                    {joint.map((j) => (
                      <li key={j.position}>
                        {j.client_id ? <Link href={`/clients/${j.client_id}`} className="hover:text-brand">{j.name}</Link> : j.name}
                        <span className="text-muted"> · {j.position === 2 ? "second" : "third"} holder{j.pan ? ` · ${j.pan}` : ""}</span>
                      </li>
                    ))}
                  </ul>
                ) : <p className="text-muted">Single holder</p>}
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

/** Creating a login emails the investor an invite to set their own password. Partners only; the API refuses staff. */
function PortalLogin({ c, onClose }: { c: Detail; onClose: () => void }) {
  const client = useQueryClient();
  const [email, setEmail] = useState(c.email ?? "");
  const save = useMutation({
    meta: { toast: "Invite sent" },
    mutationFn: () => api.post(`/clients/${c.id}/portal-login`, { email }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["client", c.id] });
      onClose();
    },
  });
  return (
    <Modal title="Invite to sign in" open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <ErrorNote error={save.error} />
        {save.error instanceof ApiError && save.error.status === 409 && (
          <p className="text-sm"><Link href="/settings/investor-logins" className="font-medium text-brand hover:underline">Open Investor logins</Link> to see who uses that email.</p>
        )}
        <p className="text-sm text-muted">
          {c.name} signs in on the same page as you and sees only their own portfolio{c.is_family_head ? " and their family's" : ""}. We&apos;ll email them an invite to set their own password.
        </p>
        <Field label="Login email"><Input type="email" required maxLength={200} value={email} onChange={(e) => setEmail(e.target.value)} /></Field>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Sending…" : "Send invite"}</Button>
        </div>
      </form>
    </Modal>
  );
}
