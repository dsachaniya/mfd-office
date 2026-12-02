"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, MessageCircle, Pencil, Plus, Trash2, XCircle } from "lucide-react";
import { useMemo, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { ShareWhatsAppModal } from "@/components/share-whatsapp";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Select, Stat, StatGrid, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, titleCase } from "@/lib/format";
import { useArn } from "@/lib/session";
import { StatusBadge } from "../shared";

type ChannelStatus = { mode: string; provider: string; simulated: boolean; problems: string[] };
type Status = {
  whatsapp: ChannelStatus & { link_days: number; approved_templates: number; kinds_without_template: string[]; opt_ins: number };
  sms: ChannelStatus & { sender_id: string | null; entity_id_set: boolean; templates: number };
  kinds: string[]; param_fields: string[]; template_categories: string[]; template_statuses: string[]; dlt_categories: string[];
  opt_in_sources: string[];
};
type OptInRow = {
  client_id: number; client: string; mobile: string | null; number: string | null; valid: boolean; opted_in: boolean; mismatch: boolean;
  source: string | null; note: string | null; given_at: string | null;
};
type OptIns = { rows: OptInRow[]; matched: number; opted_in: number; no_number: number };
type WaTemplate = { id: number; name: string; language: string; category: string; body: string; params: string[]; uses: string[]; status: string; updated_at: string };
type SmsTemplate = { id: number; name: string; dlt_template_id: string; body: string; category: string; uses: string[]; variables: number; updated_at: string };
type LinkRow = {
  id: number; client_id: number; client: string; kind: string; document: string | null; created_at: string; created_by: string | null;
  expires_at: string; state: string; open_count: number; last_opened_at: string | null;
};
type SendRow = {
  id: number; message_id: number; channel: string; client: string | null; kind: string; to: string | null; provider: string;
  template: string | null; status: string; provider_status: string; error: string | null; note: string | null; created_at: string;
};
type SmsCheck = { template: SmsTemplate | null; segments: number; characters: number };

type Tab = "share" | "opt_ins" | "templates" | "sms" | "links" | "sent";
const TABS: { value: Tab; label: string }[] = [
  { value: "share", label: "Share" },
  { value: "opt_ins", label: "Opt-ins" },
  { value: "templates", label: "WhatsApp templates" },
  { value: "sms", label: "SMS templates" },
  { value: "links", label: "Shared links" },
  { value: "sent", label: "Recent messages" },
];
const KIND_LABEL: Record<string, string> = { campaign: "Campaigns", greeting: "Greetings", reminder: "Reminders", report: "Reports" };
const FIELD_LABEL: Record<string, string> = { client_name: "Client name", firm_name: "Firm name", message: "The message", subject: "The subject" };
const SOURCE_LABEL: Record<string, string> = { office: "Told the office", form: "Signed form", import: "Imported list", investor: "Turned on by the investor", reply: "Replied on WhatsApp" };
const placeholderCount = (body: string) => new Set([...body.matchAll(/\{\{\s*(\d+)\s*\}\}/g)].map((m) => m[1])).size;

export default function WhatsAppPage() {
  const [tab, setTab] = useState<Tab>("share");
  const status = useQuery({ queryKey: ["whatsapp", "status"], queryFn: () => api.get<Status>("/whatsapp/status") });

  return (
    <>
      <PageHeader title="WhatsApp & SMS" hint="Share reports and greetings from your own WhatsApp, and keep what a business provider needs: opt-ins and approved templates." />
      <ErrorNote error={status.error} />
      {status.data && <ModeNotice status={status.data} />}
      {status.data && (
        <StatGrid>
          <Stat label="WhatsApp sending" value={status.data.whatsapp.simulated ? "Simulated" : status.data.whatsapp.provider} sub={status.data.whatsapp.simulated ? "No provider connected" : undefined} />
          <Stat label="Clients opted in" value={status.data.whatsapp.opt_ins} />
          <Stat label="Approved templates" value={status.data.whatsapp.approved_templates} />
          <Stat label="SMS sending" value={status.data.sms.simulated ? "Simulated" : status.data.sms.provider} sub={`${status.data.sms.templates} DLT templates`} />
        </StatGrid>
      )}
      <div className="mt-5">
        <Tabs tabs={TABS} value={tab} onChange={setTab} />
      </div>
      {!status.data ? (
        status.isLoading && <Loading />
      ) : tab === "share" ? (
        <ShareTab days={status.data.whatsapp.link_days} />
      ) : tab === "opt_ins" ? (
        <OptInsTab sources={status.data.opt_in_sources} />
      ) : tab === "templates" ? (
        <TemplatesTab status={status.data} />
      ) : tab === "sms" ? (
        <SmsTab status={status.data} />
      ) : tab === "links" ? (
        <LinksTab />
      ) : (
        <SentTab />
      )}
    </>
  );
}

function ModeNotice({ status }: { status: Status }) {
  const wa = status.whatsapp;
  const sms = status.sms;
  return (
    <>
      {(wa.simulated || sms.simulated) && (
        <Notice>
          {[wa.simulated && "WhatsApp", sms.simulated && "SMS"].filter(Boolean).join(" and ")} from campaigns, greetings and reminders {wa.simulated && sms.simulated ? "are" : "is"} simulated:
          no provider is connected, so each message is recorded as simulated and nothing is sent. Sharing from your own WhatsApp below works now.
        </Notice>
      )}
      {[...wa.problems.map((p) => `WhatsApp: ${p}`), ...sms.problems.map((p) => `SMS: ${p}`)].length > 0 && (
        <Notice>
          <ul className="list-disc pl-4">
            {[...wa.problems.map((p) => `WhatsApp: ${p}`), ...sms.problems.map((p) => `SMS: ${p}`)].map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        </Notice>
      )}
    </>
  );
}

// ---------------------------------------------------------------- share

function ShareTab({ days }: { days: number }) {
  const [clientId, setClientId] = useState<number | null>(null);
  const [open, setOpen] = useState(false);
  const [anyone, setAnyone] = useState(false);
  return (
    <Card title="Share from your own WhatsApp">
      <p className="mb-4 text-sm text-muted">
        WhatsApp opens with the message typed in. Add a link to the client&apos;s portfolio statement or a document from their vault: the link
        works for {days} days and you can withdraw it under Shared links. You press send in WhatsApp; nothing is sent from here, and no opt-in is
        needed because it comes from you.
      </p>
      <div className="flex flex-col gap-2 lg:flex-row lg:items-center">
        <ClientPicker value={clientId} onChange={setClientId} />
        <Button variant="primary" disabled={!clientId} onClick={() => (setAnyone(false), setOpen(true))}>
          <MessageCircle size={15} /> Share with this client
        </Button>
        <Button onClick={() => (setAnyone(true), setOpen(true))}>Write to anyone</Button>
      </div>
      <ShareWhatsAppModal open={open} onClose={() => setOpen(false)} clientId={anyone ? null : clientId} defaultAttach={anyone ? "none" : "portfolio"} />
    </Card>
  );
}

// ---------------------------------------------------------------- opt-ins

function OptInsTab({ sources }: { sources: string[] }) {
  const qc = useQueryClient();
  const { arnId } = useArn();
  const { confirm, dialog } = useConfirm();
  const [state, setState] = useState<"all" | "in" | "none">("all");
  const [recording, setRecording] = useState<OptInRow | null>(null);
  const [source, setSource] = useState("office");
  const [note, setNote] = useState("");
  const [history, setHistory] = useState<OptInRow | null>(null);

  const list = useQuery({
    queryKey: ["whatsapp", "opt-ins", state, arnId],
    queryFn: () => api.get<OptIns>("/whatsapp/opt-ins", { state, arn_id: arnId }),
    placeholderData: (prev) => prev,
  });
  const refresh = () => qc.invalidateQueries({ queryKey: ["whatsapp"] });
  const record = useMutation({
    mutationFn: () => api.post("/whatsapp/opt-ins", { client_id: recording?.client_id, source, note }),
    meta: { toast: "Opt-in recorded" },
    onSuccess: () => {
      refresh();
      setRecording(null);
    },
  });
  const withdraw = useMutation({
    mutationFn: (row: OptInRow) => api.post(`/whatsapp/opt-ins/${row.client_id}/withdraw`, {}),
    meta: { toast: "Opt-in withdrawn" },
    onSuccess: refresh,
  });
  const past = useQuery({
    queryKey: ["whatsapp", "opt-in-history", history?.client_id],
    queryFn: () =>
      api.get<{ id: number; mobile: string; source: string; note: string | null; given_at: string; given_by: string | null; withdrawn_at: string | null; withdrawn_reason: string | null }[]>(
        `/whatsapp/opt-ins/${history?.client_id}/history`,
      ),
    enabled: !!history,
  });

  const columns: Column<OptInRow>[] = [
    { key: "client", label: "Client", render: (r) => <span className="font-medium">{r.client}</span> },
    { key: "mobile", label: "Mobile", render: (r) => r.mobile ?? "–" },
    {
      key: "state", label: "WhatsApp",
      value: (r) => (r.opted_in ? "Opted in" : r.mismatch ? "Other number" : !r.valid ? "No valid number" : "Not opted in"),
      render: (r) =>
        r.opted_in ? <Badge tone="green">Opted in</Badge> : r.mismatch ? <Badge tone="amber">Opt-in was for another number</Badge> : !r.valid ? <Badge tone="grey">No valid number</Badge> : <Badge tone="grey">Not opted in</Badge>,
    },
    { key: "given_at", label: "Since", render: (r) => (r.opted_in ? fmtDate(r.given_at) : "–") },
    { key: "source", label: "How", render: (r) => (r.opted_in && r.source ? SOURCE_LABEL[r.source] ?? titleCase(r.source) : "–"), mobile: "detail" },
    {
      key: "actions", label: "", mobile: "detail",
      render: (r) => (
        <span className="flex gap-1.5" onClick={(e) => e.stopPropagation()}>
          {!r.opted_in && r.valid && (
            <Button small onClick={() => (setSource("office"), setNote(""), setRecording(r))}>
              <CheckCircle2 size={14} /> Record opt-in
            </Button>
          )}
          {r.opted_in && (
            <Button
              small
              variant="danger"
              onClick={async () =>
                (await confirm({
                  title: `Withdraw ${r.client}'s WhatsApp opt-in?`,
                  message: "Campaigns, greetings and reminders on WhatsApp stop going to them until they opt in again. The record is kept.",
                  confirmLabel: "Withdraw",
                  danger: true,
                })) && withdraw.mutate(r)
              }
            >
              <XCircle size={14} /> Withdraw
            </Button>
          )}
          <Button small variant="ghost" onClick={() => setHistory(r)}>
            History
          </Button>
        </span>
      ),
    },
  ];

  return (
    <Card>
      <p className="mb-3 text-sm text-muted">
        A business provider may only message investors who agreed to WhatsApp messages from you, on that number. Record each opt-in with how it
        was given. Investors without one are skipped, and a reply of STOP withdraws it.
      </p>
      <ErrorNote error={list.error ?? withdraw.error} />
      {list.data && list.data.matched > list.data.rows.length && (
        <p className="mb-3 text-sm text-muted">
          Showing the first {list.data.rows.length.toLocaleString("en-IN")} of {list.data.matched.toLocaleString("en-IN")} clients.
        </p>
      )}
      {!list.data ? (
        <Loading />
      ) : (
        <DataTable
          rows={list.data.rows}
          columns={columns}
          rowKey={(r) => r.client_id}
          searchable
          exportName="whatsapp-opt-ins"
          empty="No clients match"
          toolbar={
            <Select
              aria-label="Show"
              className="w-48"
              value={state}
              onChange={(e) => setState(e.target.value as "all" | "in" | "none")}
              options={[
                { value: "all", label: "All clients" },
                { value: "in", label: `Opted in (${list.data.opted_in})` },
                { value: "none", label: "Not opted in" },
              ]}
            />
          }
        />
      )}
      <Modal title={`Record ${recording?.client ?? ""}'s opt-in`} open={!!recording} onClose={() => setRecording(null)}>
        <div className="space-y-3">
          <ErrorNote error={record.error} />
          <p className="text-sm text-muted">For {recording?.mobile}. Only record an opt-in the investor actually gave.</p>
          <Field label="How it was given">
            <Select value={source} onChange={(e) => setSource(e.target.value)} options={sources.map((s) => ({ value: s, label: SOURCE_LABEL[s] ?? titleCase(s) }))} />
          </Field>
          <Field label="Details" hint="When and how, e.g. “Said yes on a call on 2 Dec” or “Ticked the box on the KYC form”.">
            <Input value={note} maxLength={300} onChange={(e) => setNote(e.target.value)} />
          </Field>
          <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
            <Button onClick={() => setRecording(null)} className="w-full lg:w-auto">
              Cancel
            </Button>
            <Button variant="primary" disabled={note.trim().length < 3 || record.isPending} onClick={() => record.mutate()} className="w-full lg:w-auto">
              {record.isPending ? "Saving…" : "Record opt-in"}
            </Button>
          </div>
        </div>
      </Modal>
      <Modal title={`${history?.client ?? ""}: WhatsApp opt-ins`} open={!!history} onClose={() => setHistory(null)}>
        {past.isLoading ? (
          <Loading />
        ) : !past.data?.length ? (
          <Empty>No opt-ins recorded yet.</Empty>
        ) : (
          <ul className="space-y-2 text-sm">
            {past.data.map((h) => (
              <li key={h.id} className="rounded-xl border border-line p-3">
                <div className="flex flex-wrap items-center gap-2">
                  {h.withdrawn_at ? <Badge tone="grey">Withdrawn</Badge> : <Badge tone="green">Open</Badge>}
                  <span className="font-medium">+{h.mobile}</span>
                  <span className="text-muted">
                    {fmtDate(h.given_at)} · {SOURCE_LABEL[h.source] ?? titleCase(h.source)}
                    {h.given_by ? ` · ${h.given_by}` : ""}
                  </span>
                </div>
                {h.note && <p className="mt-1 text-muted">{h.note}</p>}
                {h.withdrawn_at && (
                  <p className="mt-1 text-muted">
                    Withdrawn {fmtDate(h.withdrawn_at)}
                    {h.withdrawn_reason ? `: ${h.withdrawn_reason}` : ""}
                  </p>
                )}
              </li>
            ))}
          </ul>
        )}
      </Modal>
      {dialog}
    </Card>
  );
}

// ---------------------------------------------------------------- WhatsApp templates

const blankWa = { name: "", language: "en", category: "marketing", status: "approved", body: "", params: [] as string[], uses: [] as string[] };

function UsesPicker({ kinds, value, onChange }: { kinds: string[]; value: string[]; onChange: (v: string[]) => void }) {
  return (
    <div className="flex flex-wrap gap-3">
      {kinds.map((k) => (
        <label key={k} className="flex items-center gap-1.5 text-sm">
          <input type="checkbox" className="accent-brand" checked={value.includes(k)} onChange={(e) => onChange(e.target.checked ? [...value, k] : value.filter((v) => v !== k))} />
          {KIND_LABEL[k] ?? titleCase(k)}
        </label>
      ))}
    </div>
  );
}

function TemplatesTab({ status }: { status: Status }) {
  const qc = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blankWa);
  const list = useQuery({ queryKey: ["whatsapp", "templates"], queryFn: () => api.get<WaTemplate[]>("/whatsapp/templates") });
  const refresh = () => qc.invalidateQueries({ queryKey: ["whatsapp"] });
  const save = useMutation({
    mutationFn: () => (editing === "new" ? api.post("/whatsapp/templates", form) : api.patch(`/whatsapp/templates/${editing}`, form)),
    meta: { toast: "Template saved" },
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({ mutationFn: (id: number) => api.del(`/whatsapp/templates/${id}`), meta: { toast: "Template removed" }, onSuccess: refresh });
  const count = placeholderCount(form.body);
  const params = useMemo(() => Array.from({ length: count }, (_, i) => form.params[i] ?? ""), [count, form.params]);

  const columns: Column<WaTemplate>[] = [
    { key: "name", label: "Name", render: (t) => <span className="font-mono text-xs font-medium">{t.name}</span> },
    { key: "language", label: "Language" },
    { key: "category", label: "Category", render: (t) => titleCase(t.category) },
    { key: "uses", label: "Carries", value: (t) => t.uses.join(", "), render: (t) => t.uses.map((u) => KIND_LABEL[u] ?? u).join(", ") },
    { key: "status", label: "Status", render: (t) => <Badge>{t.status}</Badge> },
    { key: "body", label: "Text", className: "max-w-80 truncate", mobile: "detail" },
    {
      key: "actions", label: "", mobile: "detail",
      render: (t) => (
        <span className="flex gap-1.5" onClick={(e) => e.stopPropagation()}>
          <Button small variant="ghost" aria-label={`Edit ${t.name}`} onClick={() => (setForm({ ...t }), setEditing(t.id))}>
            <Pencil size={14} />
          </Button>
          <Button
            small
            variant="ghost"
            aria-label={`Remove ${t.name}`}
            onClick={async () => (await confirm({ title: `Remove ${t.name}?`, message: "Live WhatsApp messages stop using it. It stays approved at Meta.", confirmLabel: "Remove", danger: true })) && remove.mutate(t.id)}
          >
            <Trash2 size={14} />
          </Button>
        </span>
      ),
    },
  ];

  return (
    <Card title="Approved templates" action={<Button small onClick={() => (setForm(blankWa), setEditing("new"))}><Plus size={14} /> Add template</Button>}>
      <p className="mb-3 text-sm text-muted">
        A business provider only sends WhatsApp messages you start in a template Meta approved. Register each one here exactly as approved, and
        choose what fills its placeholders. {status.whatsapp.kinds_without_template.length > 0 && <>No approved template yet for: {status.whatsapp.kinds_without_template.map((k) => KIND_LABEL[k] ?? k).join(", ")}.</>}
      </p>
      <ErrorNote error={list.error ?? remove.error} />
      {!list.data ? <Loading /> : <DataTable rows={list.data} columns={columns} rowKey={(t) => t.id} empty="No templates registered yet" />}
      <Modal title={editing === "new" ? "Add an approved template" : "Edit template"} open={editing !== null} onClose={() => setEditing(null)} wide>
        <div className="space-y-3">
          <ErrorNote error={save.error} />
          <div className="grid gap-3 lg:grid-cols-2">
            <Field label="Name at Meta" hint="Small letters, digits and _, e.g. diwali_greeting">
              <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </Field>
            <Field label="Language code" hint="en, en_US, hi …">
              <Input value={form.language} onChange={(e) => setForm({ ...form, language: e.target.value })} />
            </Field>
            <Field label="Category">
              <Select value={form.category} onChange={(e) => setForm({ ...form, category: e.target.value })} options={status.template_categories.map((c) => ({ value: c, label: titleCase(c) }))} />
            </Field>
            <Field label="Status at Meta">
              <Select value={form.status} onChange={(e) => setForm({ ...form, status: e.target.value })} options={status.template_statuses.map((c) => ({ value: c, label: titleCase(c) }))} />
            </Field>
          </div>
          <Field label="Approved text" hint="Paste it as approved, with {{1}}, {{2}} … where values go.">
            <Textarea rows={4} value={form.body} maxLength={1024} onChange={(e) => setForm({ ...form, body: e.target.value })} />
          </Field>
          {count > 0 && (
            <div className="grid gap-3 lg:grid-cols-2">
              {params.map((p, i) => (
                <Field key={i} label={`{{${i + 1}}} is filled with`}>
                  <Select
                    value={p}
                    onChange={(e) => setForm({ ...form, params: params.map((x, j) => (j === i ? e.target.value : x)) })}
                    options={[{ value: "", label: "Choose" }, ...status.param_fields.map((f) => ({ value: f, label: FIELD_LABEL[f] ?? titleCase(f) }))]}
                  />
                </Field>
              ))}
            </div>
          )}
          <Field label="Used for" hint="Campaigns and greetings need the marketing category.">
            <UsesPicker kinds={status.kinds} value={form.uses} onChange={(uses) => setForm({ ...form, uses })} />
          </Field>
          <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
            <Button onClick={() => setEditing(null)} className="w-full lg:w-auto">
              Cancel
            </Button>
            <Button variant="primary" disabled={save.isPending} onClick={() => save.mutate()} className="w-full lg:w-auto">
              {save.isPending ? "Saving…" : "Save template"}
            </Button>
          </div>
        </div>
      </Modal>
      {dialog}
    </Card>
  );
}

// ---------------------------------------------------------------- SMS templates

const blankSms = { name: "", dlt_template_id: "", category: "service_implicit", body: "", uses: [] as string[] };

function SmsTab({ status }: { status: Status }) {
  const qc = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blankSms);
  const [text, setText] = useState("");
  const [kind, setKind] = useState("reminder");
  const list = useQuery({ queryKey: ["whatsapp", "sms-templates"], queryFn: () => api.get<SmsTemplate[]>("/whatsapp/sms-templates") });
  const refresh = () => qc.invalidateQueries({ queryKey: ["whatsapp"] });
  const save = useMutation({
    mutationFn: () => (editing === "new" ? api.post("/whatsapp/sms-templates", form) : api.patch(`/whatsapp/sms-templates/${editing}`, form)),
    meta: { toast: "Template saved" },
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({ mutationFn: (id: number) => api.del(`/whatsapp/sms-templates/${id}`), meta: { toast: "Template removed" }, onSuccess: refresh });
  const check = useMutation({ mutationFn: () => api.post<SmsCheck>("/whatsapp/sms-templates/check", { text, kind }) });

  const columns: Column<SmsTemplate>[] = [
    { key: "name", label: "Name", render: (t) => <span className="font-medium">{t.name}</span> },
    { key: "dlt_template_id", label: "DLT template id", render: (t) => <span className="font-mono text-xs">{t.dlt_template_id}</span> },
    { key: "category", label: "Category", render: (t) => titleCase(t.category) },
    { key: "uses", label: "Carries", value: (t) => t.uses.join(", "), render: (t) => t.uses.map((u) => KIND_LABEL[u] ?? u).join(", ") },
    { key: "body", label: "Registered text", className: "max-w-96 truncate", mobile: "detail" },
    {
      key: "actions", label: "", mobile: "detail",
      render: (t) => (
        <span className="flex gap-1.5" onClick={(e) => e.stopPropagation()}>
          <Button small variant="ghost" aria-label={`Edit ${t.name}`} onClick={() => (setForm({ ...t }), setEditing(t.id))}>
            <Pencil size={14} />
          </Button>
          <Button
            small
            variant="ghost"
            aria-label={`Remove ${t.name}`}
            onClick={async () => (await confirm({ title: `Remove ${t.name}?`, message: "Texts that match only this template can no longer go out by SMS.", confirmLabel: "Remove", danger: true })) && remove.mutate(t.id)}
          >
            <Trash2 size={14} />
          </Button>
        </span>
      ),
    },
  ];

  return (
    <div className="space-y-4">
      <Card title="DLT templates" action={<Button small onClick={() => (setForm(blankSms), setEditing("new"))}><Plus size={14} /> Add template</Button>}>
        <p className="mb-3 text-sm text-muted">
          In India an SMS must match a template registered on your DLT platform, under your entity id and sender id
          {status.sms.sender_id ? ` (${status.sms.sender_id})` : ""}. Each message is checked against these before it goes; {"{#var#}"} stands for up to 30
          characters.
        </p>
        <ErrorNote error={list.error ?? remove.error} />
        {!list.data ? <Loading /> : <DataTable rows={list.data} columns={columns} rowKey={(t) => t.id} empty="No DLT templates registered yet" />}
      </Card>
      <Card title="Check a text">
        <div className="space-y-3">
          <Textarea rows={3} value={text} onChange={(e) => (setText(e.target.value), check.reset())} placeholder="Dear Asha Mehta, your SIP of ₹5,000 is due on 5 Dec." />
          <div className="flex flex-col gap-2 lg:flex-row">
            <Select className="w-48" value={kind} onChange={(e) => (setKind(e.target.value), check.reset())} options={status.kinds.map((k) => ({ value: k, label: KIND_LABEL[k] ?? k }))} />
            <Button disabled={!text.trim() || check.isPending} onClick={() => check.mutate()}>
              Check
            </Button>
          </div>
          <ErrorNote error={check.error} />
          {check.data && (
            <p className="text-sm">
              {check.data.template ? (
                <>
                  Matches <b>{check.data.template.name}</b> ({check.data.template.dlt_template_id}).
                </>
              ) : (
                <span className="text-loss">No registered template matches this text, so a gateway would refuse it.</span>
              )}{" "}
              <span className="text-muted">
                {check.data.characters} characters, {check.data.segments} SMS.
              </span>
            </p>
          )}
        </div>
      </Card>
      <Modal title={editing === "new" ? "Add a DLT template" : "Edit DLT template"} open={editing !== null} onClose={() => setEditing(null)} wide>
        <div className="space-y-3">
          <ErrorNote error={save.error} />
          <div className="grid gap-3 lg:grid-cols-2">
            <Field label="Name">
              <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </Field>
            <Field label="DLT template id" hint="The 19-digit number from your DLT platform">
              <Input inputMode="numeric" value={form.dlt_template_id} onChange={(e) => setForm({ ...form, dlt_template_id: e.target.value })} />
            </Field>
            <Field label="DLT category">
              <Select value={form.category} onChange={(e) => setForm({ ...form, category: e.target.value })} options={status.dlt_categories.map((c) => ({ value: c, label: titleCase(c) }))} />
            </Field>
          </div>
          <Field label="Registered text" hint="Paste it as registered, with {#var#} where a value goes.">
            <Textarea rows={4} value={form.body} maxLength={2000} onChange={(e) => setForm({ ...form, body: e.target.value })} />
          </Field>
          <Field label="Used for" hint="Campaigns and greetings need a promotional or service-explicit template.">
            <UsesPicker kinds={status.kinds} value={form.uses} onChange={(uses) => setForm({ ...form, uses })} />
          </Field>
          <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
            <Button onClick={() => setEditing(null)} className="w-full lg:w-auto">
              Cancel
            </Button>
            <Button variant="primary" disabled={save.isPending} onClick={() => save.mutate()} className="w-full lg:w-auto">
              {save.isPending ? "Saving…" : "Save template"}
            </Button>
          </div>
        </div>
      </Modal>
      {dialog}
    </div>
  );
}

// ---------------------------------------------------------------- shared links and recent messages

const LINK_TONE: Record<string, "green" | "grey" | "red"> = { active: "green", expired: "grey", revoked: "red" };

function LinksTab() {
  const qc = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const list = useQuery({ queryKey: ["whatsapp", "links"], queryFn: () => api.get<LinkRow[]>("/whatsapp/links") });
  const revoke = useMutation({
    mutationFn: (id: number) => api.post(`/whatsapp/links/${id}/revoke`),
    meta: { toast: "Link withdrawn" },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["whatsapp", "links"] }),
  });
  const columns: Column<LinkRow>[] = [
    { key: "client", label: "Client", render: (r) => <span className="font-medium">{r.client}</span> },
    { key: "kind", label: "Link to", value: (r) => r.document ?? "Portfolio statement", render: (r) => (r.kind === "portfolio" ? "Portfolio statement" : r.document ?? "Document") },
    { key: "created_at", label: "Shared", render: (r) => `${fmtDate(r.created_at)}${r.created_by ? ` by ${r.created_by}` : ""}` },
    { key: "expires_at", label: "Works until", render: (r) => fmtDate(r.expires_at) },
    { key: "open_count", label: "Opened", align: "right", render: (r) => (r.open_count ? `${r.open_count}× (last ${fmtDate(r.last_opened_at)})` : "Not yet") },
    { key: "state", label: "State", render: (r) => <Badge tone={LINK_TONE[r.state]}>{r.state === "revoked" ? "withdrawn" : r.state}</Badge> },
    {
      key: "actions", label: "", mobile: "detail",
      render: (r) =>
        r.state === "active" ? (
          <Button
            small
            variant="danger"
            onClick={async (e) => {
              e.stopPropagation();
              if (await confirm({ title: "Withdraw this link?", message: `${r.client} will see "this link has been withdrawn" if they open it.`, confirmLabel: "Withdraw", danger: true }))
                revoke.mutate(r.id);
            }}
          >
            Withdraw
          </Button>
        ) : null,
    },
  ];
  return (
    <Card>
      <ErrorNote error={list.error ?? revoke.error} />
      {!list.data ? <Loading /> : <DataTable rows={list.data} columns={columns} rowKey={(r) => r.id} searchable empty="No links shared yet" />}
      {dialog}
    </Card>
  );
}

function SentTab() {
  const [channel, setChannel] = useState("");
  const list = useQuery({
    queryKey: ["whatsapp", "sends", channel],
    queryFn: () => api.get<SendRow[]>("/whatsapp/sends", { channel }),
    placeholderData: (prev) => prev,
  });
  const columns: Column<SendRow>[] = [
    { key: "created_at", label: "Date", render: (r) => fmtDate(r.created_at) },
    { key: "client", label: "Client", render: (r) => <span className="font-medium">{r.client ?? "–"}</span> },
    { key: "channel", label: "Channel", render: (r) => (r.channel === "sms" ? "SMS" : "WhatsApp") },
    { key: "kind", label: "Type", render: (r) => titleCase(r.kind) },
    { key: "to", label: "To" },
    { key: "template", label: "Template", render: (r) => r.template ?? "–" },
    { key: "status", label: "Status", render: (r) => <StatusBadge status={r.status} /> },
    { key: "reason", label: "Note", value: (r) => r.error ?? r.note ?? "", render: (r) => r.error ?? r.note ?? "", mobile: "detail" },
  ];
  return (
    <Card>
      <p className="mb-3 text-sm text-muted">The latest WhatsApp and SMS messages from campaigns, greetings and reminders, with the template each used. The Delivery report has them all.</p>
      <ErrorNote error={list.error} />
      {!list.data ? (
        <Loading />
      ) : (
        <DataTable
          rows={list.data}
          columns={columns}
          rowKey={(r) => r.id}
          empty="No WhatsApp or SMS messages yet"
          toolbar={
            <Select
              aria-label="Channel"
              className="w-40"
              value={channel}
              onChange={(e) => setChannel(e.target.value)}
              options={[
                { value: "", label: "Both channels" },
                { value: "whatsapp", label: "WhatsApp" },
                { value: "sms", label: "SMS" },
              ]}
            />
          }
        />
      )}
    </Card>
  );
}
