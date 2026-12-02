"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type Opt = { value: string; label: string };
type Category = { id: number; name: string; line_types: string[]; is_active: boolean };
type Options = {
  sub_brokers: { id: number; code: string; name: string; is_active: boolean }[];
  rms: { id: number; name: string; role: string }[];
  amcs: { id: number; name: string; in_brokerage: boolean }[];
  categories: Category[];
  line_types: Opt[];
  gst_percent: number;
  tds_percent: number;
  states: Opt[];
};
type Rule = {
  id: number; sub_broker_id: number | null; category_id: number | null; amc_id: number | null; percent: number; basis: "gross" | "net";
  strip_gst: boolean; effective_from: string; effective_to: string | null; note: string | null; used: boolean;
};
type RmRule = {
  id: number; rm_user_id: number | null; client_id: number | null; client: string | null; rate_before: number; rate_after: number;
  basis: "gross" | "net"; strip_gst: boolean; effective_from: string; effective_to: string | null; note: string | null; used: boolean;
};
type Profile = { legal_name: string; address: string; gstin: string; state_code?: string; prefix: string; sac: string; amounts_include_gst: boolean; signatory: string | null };
type AmcGst = { amc_id: number; amc: string; in_brokerage: boolean; legal_name: string | null; gstin: string | null; state_code: string | null; address: string | null };

type View = "rules" | "rm" | "categories" | "invoice";
const VIEWS: { value: View; label: string }[] = [
  { value: "rules", label: "Sub-broker payouts" },
  { value: "rm", label: "RM incentives" },
  { value: "categories", label: "Categories" },
  { value: "invoice", label: "Invoice details" },
];

const today = () => new Date().toISOString().slice(0, 10);
const period = (r: { effective_from: string; effective_to: string | null }) => `${fmtDate(r.effective_from)} – ${r.effective_to ? fmtDate(r.effective_to) : "open"}`;

function useOptions() {
  return useQuery({ queryKey: ["payouts", "options"], queryFn: () => api.get<Options>("/payouts/options") });
}

export default function PayoutRulesPage() {
  const [view, setView] = useState<View>("rules");
  const { data: opts, error, isLoading } = useOptions();
  return (
    <>
      <PageHeader title="Payout rules" hint="What share of the brokerage your sub-brokers and RMs earn, and the details your commission invoices to fund houses carry." />
      <Tabs value={view} onChange={setView} tabs={VIEWS} />
      <ErrorNote error={error} />
      {isLoading || !opts ? (
        !error && <Loading />
      ) : (
        <>
          {view === "rules" && <Rules opts={opts} />}
          {view === "rm" && <RmRules opts={opts} />}
          {view === "categories" && <Categories opts={opts} />}
          {view === "invoice" && <InvoiceDetails opts={opts} />}
        </>
      )}
    </>
  );
}

function Actions({ used, onEdit, onDelete }: { used: boolean; onEdit: () => void; onDelete: () => void }) {
  return (
    <span className="flex justify-end gap-1.5">
      <Button small aria-label="Edit" onClick={onEdit}><Pencil size={13} /></Button>
      <Button small variant="danger" aria-label="Delete" disabled={used} title={used ? "A posted payout used this rule: give it an end date instead" : undefined} onClick={onDelete}>
        <Trash2 size={13} />
      </Button>
    </span>
  );
}

function Dates({ from, to, onFrom, onTo }: { from: string; to: string; onFrom: (v: string) => void; onTo: (v: string) => void }) {
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      <Field label="In force from"><Input type="date" value={from} onChange={(e) => onFrom(e.target.value)} /></Field>
      <Field label="Until" hint="Leave empty while it runs"><Input type="date" value={to} min={from} onChange={(e) => onTo(e.target.value)} /></Field>
    </div>
  );
}

function BasisFields({ basis, strip, gst, onBasis, onStrip }: { basis: string; strip: boolean; gst: number; onBasis: (v: "gross" | "net") => void; onStrip: (v: boolean) => void }) {
  return (
    <>
      <Field label="Worked out on">
        <Select value={basis} onChange={(e) => onBasis(e.target.value as "gross" | "net")} options={[{ value: "gross", label: "Gross brokerage" }, { value: "net", label: "Net brokerage (after the fund house's TDS)" }]} />
      </Field>
      <label className="flex items-start gap-2 text-sm">
        <input type="checkbox" className="mt-1" checked={strip} onChange={(e) => onStrip(e.target.checked)} />
        <span>Take GST out first (× 100/{100 + gst}). Tick this when the fund house pays your brokerage with GST included.</span>
      </label>
    </>
  );
}

// ---------------------------------------------------------------- sub-broker rules

const blankRule = { sub_broker_id: "", category_id: "", amc_id: "", percent: "", basis: "gross" as "gross" | "net", strip_gst: false, effective_from: today(), effective_to: "", note: "" };

function Rules({ opts }: { opts: Options }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blankRule);
  const { data, error } = useQuery({ queryKey: ["payouts", "rules"], queryFn: () => api.get<{ rows: Rule[] }>("/payouts/rules") });
  const refresh = () => client.invalidateQueries({ queryKey: ["payouts", "rules"] });
  const save = useMutation({
    meta: { toast: "Rule saved" },
    mutationFn: () => {
      const body = {
        sub_broker_id: form.sub_broker_id ? Number(form.sub_broker_id) : null, category_id: form.category_id ? Number(form.category_id) : null,
        amc_id: form.amc_id ? Number(form.amc_id) : null, percent: Number(form.percent), basis: form.basis, strip_gst: form.strip_gst,
        effective_from: form.effective_from, effective_to: form.effective_to || null, note: form.note || null,
      };
      return editing === "new" ? api.post("/payouts/rules", body) : api.patch(`/payouts/rules/${editing}`, body);
    },
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({ meta: { toast: "Rule deleted" }, mutationFn: (id: number) => api.del(`/payouts/rules/${id}`), onSuccess: refresh });
  const sb = new Map(opts.sub_brokers.map((s) => [s.id, `${s.name} (${s.code})`]));
  const cat = new Map(opts.categories.map((c) => [c.id, c.name]));
  const amc = new Map(opts.amcs.map((a) => [a.id, a.name]));
  function open(r: Rule | null) {
    save.reset();
    setForm(r ? {
      sub_broker_id: r.sub_broker_id ? String(r.sub_broker_id) : "", category_id: r.category_id ? String(r.category_id) : "", amc_id: r.amc_id ? String(r.amc_id) : "",
      percent: String(r.percent), basis: r.basis, strip_gst: r.strip_gst, effective_from: r.effective_from, effective_to: r.effective_to ?? "", note: r.note ?? "",
    } : blankRule);
    setEditing(r ? r.id : "new");
  }
  const cols: Column<Rule>[] = [
    { key: "sub_broker_id", label: "Sub-broker", mobile: "title", render: (r) => (r.sub_broker_id ? sb.get(r.sub_broker_id) : <span className="text-muted">Every sub-broker</span>), value: (r) => (r.sub_broker_id ? sb.get(r.sub_broker_id) : "Every sub-broker") },
    { key: "category_id", label: "Category", render: (r) => (r.category_id ? cat.get(r.category_id) : "All brokerage"), value: (r) => (r.category_id ? cat.get(r.category_id) : "All brokerage") },
    { key: "amc_id", label: "Fund house", render: (r) => (r.amc_id ? amc.get(r.amc_id) : "All"), value: (r) => (r.amc_id ? amc.get(r.amc_id) : "All") },
    { key: "percent", label: "Share", align: "right", render: (r) => `${r.percent}%`, mobile: "value" },
    { key: "basis", label: "On", render: (r) => `${r.basis}${r.strip_gst ? ", less GST" : ""}`, value: (r) => r.basis },
    { key: "effective_from", label: "In force", render: period },
    { key: "used", label: "", render: (r) => (r.used ? <Badge tone="green">used in a posted payout</Badge> : ""), value: (r) => (r.used ? "used" : "") },
    { key: "act", label: "", value: () => "", render: (r) => <Actions used={r.used} onEdit={() => open(r)} onDelete={async () => (await confirm({ title: "Delete this rule?", confirmLabel: "Delete", danger: true })) && remove.mutate(r.id)} /> },
  ];
  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <p className="max-w-3xl text-sm text-muted">
          For each paid brokerage line the rule that fits best on the 1st of the month wins: one naming the sub-broker beats one for every
          sub-broker, then one naming the category, then one naming the fund house. Change terms by ending a rule and adding a new one.
        </p>
        <Button variant="primary" onClick={() => open(null)}><Plus size={16} /> Add rule</Button>
      </div>
      <ErrorNote error={error ?? remove.error} />
      {!data ? !error && <Loading /> : data.rows.length === 0 ? <Empty>No payout rules yet. Add one to start paying sub-brokers.</Empty> : (
        <DataTable rows={data.rows} columns={cols} rowKey={(r) => r.id} exportName="payout-rules" />
      )}
      {opts.sub_brokers.length === 0 && <p className="mt-2 text-xs text-muted">You have no sub-brokers yet. Add them in Settings → Team hierarchy.</p>}
      <Modal title={editing === "new" ? "Add payout rule" : "Edit payout rule"} open={editing !== null} onClose={() => setEditing(null)}>
        <ErrorNote error={save.error} />
        <div className="grid gap-3">
          <Field label="Sub-broker">
            <Select value={form.sub_broker_id} onChange={(e) => setForm({ ...form, sub_broker_id: e.target.value })} options={[{ value: "", label: "Every sub-broker" }, ...opts.sub_brokers.map((s) => ({ value: s.id, label: `${s.name} (${s.code})` }))]} />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Category">
              <Select value={form.category_id} onChange={(e) => setForm({ ...form, category_id: e.target.value })} options={[{ value: "", label: "All brokerage" }, ...opts.categories.filter((c) => c.is_active).map((c) => ({ value: c.id, label: c.name }))]} />
            </Field>
            <Field label="Fund house">
              <Select value={form.amc_id} onChange={(e) => setForm({ ...form, amc_id: e.target.value })} options={[{ value: "", label: "All fund houses" }, ...opts.amcs.map((a) => ({ value: a.id, label: a.name }))]} />
            </Field>
          </div>
          <Field label="Share of the brokerage (%)"><Input type="number" min={0} max={100} step="0.01" value={form.percent} onChange={(e) => setForm({ ...form, percent: e.target.value })} /></Field>
          <BasisFields basis={form.basis} strip={form.strip_gst} gst={opts.gst_percent} onBasis={(basis) => setForm({ ...form, basis })} onStrip={(strip_gst) => setForm({ ...form, strip_gst })} />
          <Dates from={form.effective_from} to={form.effective_to} onFrom={(effective_from) => setForm({ ...form, effective_from })} onTo={(effective_to) => setForm({ ...form, effective_to })} />
          <Field label="Note"><Input value={form.note} maxLength={200} onChange={(e) => setForm({ ...form, note: e.target.value })} /></Field>
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setEditing(null)}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending || form.percent === "" || !form.effective_from} onClick={() => save.mutate()}>Save</Button>
        </div>
      </Modal>
      {dialog}
    </>
  );
}

// ---------------------------------------------------------------- RM incentive rules

const blankRm = { rm_user_id: "", client_id: null as number | null, rate_before: "", rate_after: "", basis: "gross" as "gross" | "net", strip_gst: false, effective_from: today(), effective_to: "", note: "" };

function RmRules({ opts }: { opts: Options }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blankRm);
  const { data, error } = useQuery({ queryKey: ["payouts", "rm-rules"], queryFn: () => api.get<{ rows: RmRule[] }>("/payouts/rm-rules") });
  const refresh = () => client.invalidateQueries({ queryKey: ["payouts", "rm-rules"] });
  const save = useMutation({
    meta: { toast: "Rule saved" },
    mutationFn: () => {
      const body = {
        rm_user_id: form.rm_user_id ? Number(form.rm_user_id) : null, client_id: form.client_id, rate_before: Number(form.rate_before), rate_after: Number(form.rate_after),
        basis: form.basis, strip_gst: form.strip_gst, effective_from: form.effective_from, effective_to: form.effective_to || null, note: form.note || null,
      };
      return editing === "new" ? api.post("/payouts/rm-rules", body) : api.patch(`/payouts/rm-rules/${editing}`, body);
    },
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({ meta: { toast: "Rule deleted" }, mutationFn: (id: number) => api.del(`/payouts/rm-rules/${id}`), onSuccess: refresh });
  const rm = new Map(opts.rms.map((u) => [u.id, u.name]));
  function open(r: RmRule | null) {
    save.reset();
    setForm(r ? {
      rm_user_id: r.rm_user_id ? String(r.rm_user_id) : "", client_id: r.client_id, rate_before: String(r.rate_before), rate_after: String(r.rate_after),
      basis: r.basis, strip_gst: r.strip_gst, effective_from: r.effective_from, effective_to: r.effective_to ?? "", note: r.note ?? "",
    } : blankRm);
    setEditing(r ? r.id : "new");
  }
  const cols: Column<RmRule>[] = [
    { key: "rm_user_id", label: "RM", mobile: "title", render: (r) => (r.rm_user_id ? rm.get(r.rm_user_id) : "Every RM"), value: (r) => (r.rm_user_id ? rm.get(r.rm_user_id) : "Every RM") },
    { key: "client", label: "Client", render: (r) => r.client ?? "All their clients", value: (r) => r.client ?? "" },
    { key: "rate_before", label: "Before assignment", align: "right", render: (r) => `${r.rate_before}%` },
    { key: "rate_after", label: "After assignment", align: "right", render: (r) => `${r.rate_after}%`, mobile: "value" },
    { key: "basis", label: "On", render: (r) => `${r.basis}${r.strip_gst ? ", less GST" : ""}`, value: (r) => r.basis },
    { key: "effective_from", label: "In force", render: period },
    { key: "act", label: "", value: () => "", render: (r) => <Actions used={r.used} onEdit={() => open(r)} onDelete={async () => (await confirm({ title: "Delete this rule?", confirmLabel: "Delete", danger: true })) && remove.mutate(r.id)} /> },
  ];
  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <p className="max-w-3xl text-sm text-muted">
          An RM earns a share of the brokerage on the clients assigned to them: one rate on business dated before the client was assigned to them
          (the book they took over), another on business from that day on. The day only moves when the client gets a different RM; for clients assigned before payouts were set up, it is the day their assignment was last changed. A rule for one client beats a rule for the RM, which beats one for every RM.
        </p>
        <Button variant="primary" onClick={() => open(null)}><Plus size={16} /> Add rule</Button>
      </div>
      <ErrorNote error={error ?? remove.error} />
      {!data ? !error && <Loading /> : data.rows.length === 0 ? <Empty>No RM incentive rules yet.</Empty> : (
        <DataTable rows={data.rows} columns={cols} rowKey={(r) => r.id} exportName="rm-incentive-rules" />
      )}
      <Modal title={editing === "new" ? "Add RM incentive" : "Edit RM incentive"} open={editing !== null} onClose={() => setEditing(null)}>
        <ErrorNote error={save.error} />
        <div className="grid gap-3">
          <Field label="RM">
            <Select value={form.rm_user_id} onChange={(e) => setForm({ ...form, rm_user_id: e.target.value })} options={[{ value: "", label: "Every RM" }, ...opts.rms.map((u) => ({ value: u.id, label: u.name }))]} />
          </Field>
          <Field label="Client" hint="Only for a rate that applies to one client">
            <ClientPicker value={form.client_id} onChange={(client_id) => setForm({ ...form, client_id })} allLabel="All their clients" className="w-full" />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Before assignment (%)"><Input type="number" min={0} max={100} step="0.01" value={form.rate_before} onChange={(e) => setForm({ ...form, rate_before: e.target.value })} /></Field>
            <Field label="After assignment (%)"><Input type="number" min={0} max={100} step="0.01" value={form.rate_after} onChange={(e) => setForm({ ...form, rate_after: e.target.value })} /></Field>
          </div>
          <BasisFields basis={form.basis} strip={form.strip_gst} gst={opts.gst_percent} onBasis={(basis) => setForm({ ...form, basis })} onStrip={(strip_gst) => setForm({ ...form, strip_gst })} />
          <Dates from={form.effective_from} to={form.effective_to} onFrom={(effective_from) => setForm({ ...form, effective_from })} onTo={(effective_to) => setForm({ ...form, effective_to })} />
          <Field label="Note"><Input value={form.note} maxLength={200} onChange={(e) => setForm({ ...form, note: e.target.value })} /></Field>
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setEditing(null)}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending || form.rate_before === "" || form.rate_after === "" || !form.effective_from} onClick={() => save.mutate()}>Save</Button>
        </div>
      </Modal>
      {dialog}
    </>
  );
}

// ---------------------------------------------------------------- categories

function Categories({ opts }: { opts: Options }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<Category | "new" | null>(null);
  const [form, setForm] = useState({ name: "", line_types: [] as string[], is_active: true });
  const { data, error } = useQuery({ queryKey: ["payouts", "categories"], queryFn: () => api.get<{ rows: Category[]; suggested: { name: string; line_types: string[] }[] }>("/payouts/categories") });
  const refresh = () => {
    client.invalidateQueries({ queryKey: ["payouts", "categories"] });
    client.invalidateQueries({ queryKey: ["payouts", "options"] });
  };
  const defaults = useMutation({ meta: { toast: "Categories added" }, mutationFn: () => api.post("/payouts/categories/defaults"), onSuccess: refresh });
  const save = useMutation({
    meta: { toast: "Category saved" },
    mutationFn: () => (editing === "new" ? api.post("/payouts/categories", form) : api.patch(`/payouts/categories/${(editing as Category).id}`, form)),
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({ meta: { toast: "Category deleted" }, mutationFn: (id: number) => api.del(`/payouts/categories/${id}`), onSuccess: refresh });
  const label = new Map(opts.line_types.map((t) => [t.value, t.label]));
  function open(c: Category | null) {
    save.reset();
    setForm(c ? { name: c.name, line_types: c.line_types, is_active: c.is_active } : { name: "", line_types: [], is_active: true });
    setEditing(c ?? "new");
  }
  const cols: Column<Category>[] = [
    { key: "name", label: "Category", mobile: "title" },
    { key: "line_types", label: "Brokerage it covers", render: (c) => c.line_types.map((t) => label.get(t) ?? t).join(", "), value: (c) => c.line_types.join(", ") },
    { key: "is_active", label: "", render: (c) => (c.is_active ? <Badge tone="green">in use</Badge> : <Badge tone="grey">switched off</Badge>), value: (c) => (c.is_active ? "in use" : "off") },
    {
      key: "act", label: "", value: () => "",
      render: (c) => <Actions used={false} onEdit={() => open(c)} onDelete={async () => (await confirm({ title: `Delete ${c.name}?`, confirmLabel: "Delete", danger: true })) && remove.mutate(c.id)} />,
    },
  ];
  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <p className="max-w-3xl text-sm text-muted">Categories group the kinds of brokerage a registrar reports, so a rule can say &quot;40% of trail&quot;. Each kind belongs to one category.</p>
        <Button variant="primary" onClick={() => open(null)}><Plus size={16} /> Add category</Button>
      </div>
      <ErrorNote error={error ?? remove.error ?? defaults.error} />
      {!data ? !error && <Loading /> : data.rows.length === 0 ? (
        <Card>
          <p className="mb-3 text-sm text-muted">No categories yet. Most firms use {data.suggested.map((s) => s.name).join(", ")}.</p>
          <Button variant="primary" disabled={defaults.isPending} onClick={() => defaults.mutate()}>Add the usual three</Button>
        </Card>
      ) : (
        <DataTable rows={data.rows} columns={cols} rowKey={(c) => c.id} noExport />
      )}
      <Modal title={editing === "new" ? "Add category" : "Edit category"} open={editing !== null} onClose={() => setEditing(null)}>
        <ErrorNote error={save.error} />
        <div className="grid gap-3">
          <Field label="Name"><Input value={form.name} maxLength={60} onChange={(e) => setForm({ ...form, name: e.target.value })} /></Field>
          <fieldset className="grid gap-1.5 text-sm">
            <legend className="mb-1 text-xs font-medium text-muted">Brokerage it covers</legend>
            {opts.line_types.map((t) => (
              <label key={t.value} className="flex items-center gap-2">
                <input type="checkbox" checked={form.line_types.includes(t.value)} onChange={(e) => setForm({ ...form, line_types: e.target.checked ? [...form.line_types, t.value] : form.line_types.filter((x) => x !== t.value) })} />
                {t.label}
              </label>
            ))}
          </fieldset>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={form.is_active} onChange={(e) => setForm({ ...form, is_active: e.target.checked })} /> In use
          </label>
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setEditing(null)}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending || !form.name.trim() || form.line_types.length === 0} onClick={() => save.mutate()}>Save</Button>
        </div>
      </Modal>
      {dialog}
    </>
  );
}

// ---------------------------------------------------------------- invoice details

function InvoiceDetails({ opts }: { opts: Options }) {
  const client = useQueryClient();
  const { data, error } = useQuery({ queryKey: ["payouts", "profile"], queryFn: () => api.get<{ profile: Profile | null; suggested: Partial<Profile> | null }>("/payouts/invoices/profile") });
  const amcs = useQuery({ queryKey: ["payouts", "amc-gst"], queryFn: () => api.get<{ rows: AmcGst[] }>("/payouts/invoices/amcs") });
  const [form, setForm] = useState<Profile | null>(null);
  const [amc, setAmc] = useState<AmcGst | null>(null);
  const current: Profile | null = form ?? (data ? { prefix: "CI", sac: "997152", amounts_include_gst: false, signatory: null, legal_name: "", address: "", gstin: "", ...(data.suggested ?? {}), ...(data.profile ?? {}) } : null);
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: (p: Profile) => api.put("/payouts/invoices/profile", { ...p, state_code: undefined }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["payouts", "profile"] });
      client.invalidateQueries({ queryKey: ["payouts", "invoices"] });
      setForm(null);
    },
  });
  const states = new Map(opts.states.map((s) => [s.value, s.label]));
  const set = (k: keyof Profile, v: string | boolean) => current && setForm({ ...current, [k]: v });
  const cols: Column<AmcGst>[] = [
    { key: "amc", label: "Fund house", mobile: "title" },
    { key: "gstin", label: "GSTIN", render: (r) => r.gstin ?? <span className="text-muted">Not added</span>, value: (r) => r.gstin ?? "" },
    { key: "state_code", label: "State", render: (r) => (r.state_code ? states.get(r.state_code) : "–"), value: (r) => r.state_code ?? "" },
    { key: "act", label: "", value: () => "", render: (r) => <Button small onClick={() => setAmc(r)}><Pencil size={13} /> Edit</Button> },
  ];
  if (error) return <ErrorNote error={error} />;
  if (!current) return <Loading />;
  return (
    <>
      <Card title="Your GST details" className="mb-5">
        {!data?.profile && <p className="mb-3 text-sm text-muted">Commission invoices to fund houses need your GSTIN. {data?.suggested ? "Filled in from your billing details; check them." : ""}</p>}
        <ErrorNote error={save.error} />
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Legal name"><Input value={current.legal_name} maxLength={160} onChange={(e) => set("legal_name", e.target.value)} /></Field>
          <Field label="GSTIN" hint={current.gstin?.length >= 2 ? states.get(current.gstin.slice(0, 2)) : undefined}><Input value={current.gstin ?? ""} maxLength={15} onChange={(e) => set("gstin", e.target.value.toUpperCase())} /></Field>
          <Field label="Address" className="sm:col-span-2"><Textarea rows={3} value={current.address} onChange={(e) => set("address", e.target.value)} /></Field>
          <Field label="Invoice series" hint={`Numbers read ${current.prefix || "CI"}/26-27/000001`}><Input value={current.prefix} maxLength={5} onChange={(e) => set("prefix", e.target.value.toUpperCase())} /></Field>
          <Field label="SAC"><Input value={current.sac} maxLength={8} onChange={(e) => set("sac", e.target.value)} /></Field>
          <Field label="Signatory"><Input value={current.signatory ?? ""} maxLength={120} onChange={(e) => set("signatory", e.target.value)} /></Field>
        </div>
        <label className="mt-3 flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-1" checked={current.amounts_include_gst} onChange={(e) => set("amounts_include_gst", e.target.checked)} />
          <span>The registrars&apos; gross brokerage already includes GST. The invoice then works the taxable value back from it instead of adding {opts.gst_percent}% on top.</span>
        </label>
        <div className="mt-4 flex justify-end">
          <Button variant="primary" disabled={save.isPending} onClick={() => save.mutate(current)}>Save</Button>
        </div>
      </Card>
      <Card title="Fund houses' GST details">
        <p className="mb-3 text-sm text-muted">The GSTIN decides the place of supply: the same state as yours is CGST and SGST, another state is IGST.</p>
        <ErrorNote error={amcs.error} />
        {!amcs.data ? !amcs.error && <Loading /> : amcs.data.rows.length === 0 ? <Empty>No brokerage from a fund house has been imported yet.</Empty> : (
          <DataTable rows={amcs.data.rows} columns={cols} rowKey={(r) => r.amc_id} noExport searchable />
        )}
      </Card>
      {amc && <AmcModal row={amc} opts={opts} onClose={() => setAmc(null)} />}
    </>
  );
}

function AmcModal({ row, opts, onClose }: { row: AmcGst; opts: Options; onClose: () => void }) {
  const client = useQueryClient();
  const [form, setForm] = useState({ legal_name: row.legal_name ?? "", gstin: row.gstin ?? "", state_code: row.state_code ?? "", address: row.address ?? "" });
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => api.put(`/payouts/invoices/amcs/${row.amc_id}`, { ...form, gstin: form.gstin || null, state_code: form.state_code || null }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["payouts", "amc-gst"] });
      client.invalidateQueries({ queryKey: ["payouts", "invoices"] });
      onClose();
    },
  });
  return (
    <Modal title={row.amc} open onClose={onClose}>
      <ErrorNote error={save.error} />
      <div className="grid gap-3">
        <Field label="Legal name on the invoice" hint="Leave empty to use the fund house's name"><Input value={form.legal_name} maxLength={200} onChange={(e) => setForm({ ...form, legal_name: e.target.value })} /></Field>
        <Field label="GSTIN"><Input value={form.gstin} maxLength={15} onChange={(e) => setForm({ ...form, gstin: e.target.value.toUpperCase() })} /></Field>
        <Field label="State" hint="Taken from the GSTIN when you give one">
          <Select value={form.gstin.length >= 2 ? form.gstin.slice(0, 2) : form.state_code} disabled={form.gstin.length >= 2} onChange={(e) => setForm({ ...form, state_code: e.target.value })} options={[{ value: "", label: "Choose a state" }, ...opts.states]} />
        </Field>
        <Field label="Address"><Textarea rows={3} value={form.address} onChange={(e) => setForm({ ...form, address: e.target.value })} /></Field>
      </div>
      <div className="mt-4 flex justify-end gap-2">
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="primary" disabled={save.isPending} onClick={() => save.mutate()}>Save</Button>
      </div>
    </Modal>
  );
}
