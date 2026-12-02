"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Eye, Pencil, Plus, Send, Trash2 } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { useClientOptions } from "@/components/pickers";
import { Badge, Button, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, pct } from "@/lib/format";
import type { Arn } from "@/lib/session";
import { type Audience, type Campaign, CHANNELS, type Preview, Prose, SimulatedNotice, StatusBadge, useMailStatus } from "../shared";

type Queued = Campaign & { queued: number; job_id: number; simulated: boolean };

type Form = {
  name: string; subject: string; body: string; channel: string;
  to: "all" | "client_ids" | "city" | "family_id" | "arn_id" | "sip_with" | "sip_without";
  client_ids: number[]; city: string; family_id: string; arn_id: string;
};
const blank: Form = {
  name: "", subject: "", channel: "email", to: "all", client_ids: [], city: "", family_id: "", arn_id: "",
  body: "Dear {{client_name}},\n\n\n\n{{firm_name}}",
};
const AUDIENCES = [
  { value: "all", label: "All clients" },
  { value: "client_ids", label: "Chosen clients" },
  { value: "city", label: "By city" },
  { value: "family_id", label: "By family" },
  { value: "arn_id", label: "By ARN" },
  { value: "sip_with", label: "Clients with an active SIP" },
  { value: "sip_without", label: "Clients without an active SIP" },
];

function audienceOf(f: Form): Audience | null {
  if (f.to === "all") return { all: true };
  if (f.to === "client_ids") return f.client_ids.length ? { client_ids: f.client_ids } : null;
  if (f.to === "city") return f.city ? { city: f.city } : null;
  if (f.to === "family_id") return f.family_id ? { family_id: Number(f.family_id) } : null;
  if (f.to === "arn_id") return f.arn_id ? { arn_id: Number(f.arn_id) } : null;
  return { sip: f.to === "sip_with" ? "with" : "without" };
}
function formOf(c: Campaign): Form {
  const a = c.audience as Record<string, unknown>;
  const base = { ...blank, name: c.name, subject: c.subject, body: c.body, channel: c.channel };
  if ("client_ids" in a) return { ...base, to: "client_ids", client_ids: a.client_ids as number[] };
  if ("city" in a) return { ...base, to: "city", city: String(a.city) };
  if ("family_id" in a) return { ...base, to: "family_id", family_id: String(a.family_id) };
  if ("arn_id" in a) return { ...base, to: "arn_id", arn_id: String(a.arn_id) };
  if ("sip" in a) return { ...base, to: a.sip === "with" ? "sip_with" : "sip_without" };
  return base;
}

function PreviewBox({ preview }: { preview: Preview }) {
  return (
    <div className="rounded-lg border border-line bg-canvas p-3 text-sm">
      <p>
        <span className="font-semibold">{preview.recipients}</span> recipient{preview.recipients === 1 ? "" : "s"} · {preview.audience_label}
        {preview.no_address > 0 && <span className="text-loss"> · {preview.no_address} have no address on file and will be skipped</span>}
      </p>
      {preview.sample ? (
        <div className="mt-2 rounded-lg border border-line bg-surface p-3">
          <div className="text-xs text-muted">
            As {preview.sample.client} will get it{preview.sample.to ? ` (${preview.sample.to})` : ""}
          </div>
          <div className="mt-1 font-medium">{preview.sample.subject}</div>
          <Prose className="mt-1">{preview.sample.body}</Prose>
        </div>
      ) : (
        <p className="mt-1 text-muted">Nobody matches this audience.</p>
      )}
    </div>
  );
}

function Campaigns() {
  const client = useQueryClient();
  const router = useRouter();
  const params = useSearchParams();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState<Form>(blank);
  const [filter, setFilter] = useState("");
  const [confirm, setConfirm] = useState<Campaign | null>(null);
  const [removing, setRemoving] = useState<Campaign | null>(null);
  const [done, setDone] = useState<Queued | null>(null);

  const { data: mail } = useMailStatus();
  const { data: rows, error, isLoading } = useQuery({
    queryKey: ["engage", "campaigns"],
    queryFn: () => api.get<Campaign[]>("/engage/campaigns"),
    // a campaign goes out in the background: follow it until none is sending
    refetchInterval: (q) => (q.state.data?.some((c) => c.status === "sending") ? 4000 : false),
  });
  const { data: people = [] } = useClientOptions();
  const { data: families = [] } = useQuery({ queryKey: ["families"], queryFn: () => api.get<{ id: number; name: string; members: number }[]>("/families") });
  const { data: arns = [] } = useQuery({ queryKey: ["arns"], queryFn: () => api.get<Arn[]>("/arns") });
  const { data: options } = useQuery({ queryKey: ["engage", "audience"], queryFn: () => api.get<{ cities: { city: string; clients: number }[] }>("/engage/audience/options") });
  const refresh = () => {
    client.invalidateQueries({ queryKey: ["engage", "campaigns"] });
    client.invalidateQueries({ queryKey: ["engage", "delivery"] });
  };

  const payload = () => ({ name: form.name, subject: form.subject, body: form.body, channel: form.channel, audience: audienceOf(form) });
  const save = useMutation({
    mutationFn: () => (editing === "new" ? api.post<Campaign>("/engage/campaigns", payload()) : api.patch<Campaign>(`/engage/campaigns/${editing}`, payload())),
    onSuccess: () => {
      refresh();
      close();
    },
  });
  const preview = useMutation({ mutationFn: () => api.post<Preview>("/engage/campaigns/preview", payload()) });
  const saved = useQuery({
    queryKey: ["engage", "campaign-preview", confirm?.id],
    queryFn: () => api.get<Preview>(`/engage/campaigns/${confirm?.id}/preview`),
    enabled: !!confirm,
    staleTime: 0,
  });
  const send = useMutation({
    mutationFn: (id: number) => api.post<Queued>(`/engage/campaigns/${id}/send`),
    onSuccess: (c) => {
      refresh();
      setConfirm(null);
      setDone(c);
    },
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/engage/campaigns/${id}`),
    onSuccess: () => {
      refresh();
      setRemoving(null);
    },
  });

  function open(c: Campaign | null) {
    save.reset();
    preview.reset();
    setFilter("");
    setForm(c ? formOf(c) : blank);
    setEditing(c ? c.id : "new");
  }
  function close() {
    setEditing(null);
    if (params.get("edit")) router.replace("/engage/campaigns");
  }
  // "Send as campaign" in the library lands here with ?edit=<draft id>
  const wanted = params.get("edit");
  const [opened, setOpened] = useState<string | null>(null);
  if (wanted && rows && opened !== wanted) {
    setOpened(wanted);
    const c = rows.find((r) => String(r.id) === wanted && r.status === "draft");
    if (c) {
      setForm(formOf(c));
      setEditing(c.id);
    }
  }

  const set = (key: "name" | "subject" | "body" | "channel" | "to" | "city" | "family_id" | "arn_id") => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => {
    preview.reset();
    setForm((f) => ({ ...f, [key]: e.target.value }));
  };
  const tick = (id: number) => {
    preview.reset();
    setForm((f) => ({ ...f, client_ids: f.client_ids.includes(id) ? f.client_ids.filter((x) => x !== id) : [...f.client_ids, id] }));
  };

  const simulated = mail?.simulated ?? true;
  const columns: Column<Campaign>[] = [
    { key: "name", label: "Campaign", render: (c) => <span className="font-medium">{c.name}</span> },
    { key: "audience_label", label: "Audience" },
    { key: "channel", label: "Channel", render: (c) => CHANNELS.find((x) => x.value === c.channel)?.label ?? c.channel },
    {
      key: "status", label: "Status",
      render: (c) => (
        <span className="flex flex-wrap items-center gap-1">
          <StatusBadge status={c.status} />
          {c.sample && <Badge tone="amber">Sample</Badge>}
        </span>
      ),
    },
    { key: "sent_at", label: "Sent on", render: (c) => fmtDate(c.sent_at) },
    { key: "recipients", label: "Recipients", align: "right", value: (c) => c.stats?.recipients ?? null },
    ...(simulated
      ? [
          { key: "simulated", label: "Simulated", align: "right", value: (c) => c.stats?.simulated ?? null } as Column<Campaign>,
          { key: "queued", label: "Waiting", align: "right", value: (c) => c.stats?.queued || null } as Column<Campaign>,
        ]
      : [
          { key: "delivered", label: "Delivered", align: "right", value: (c) => c.stats?.delivered ?? null } as Column<Campaign>,
          { key: "open_rate", label: "Opened", align: "right", value: (c) => c.stats?.open_rate ?? null, render: (c) => pct(c.stats?.open_rate, 1) } as Column<Campaign>,
        ]),
    {
      key: "actions", label: "", value: () => "",
      render: (c) =>
        c.status === "draft" ? (
          <span className="flex justify-end gap-1.5">
            <Button small aria-label={`Edit ${c.name}`} onClick={() => open(c)}>
              <Pencil size={13} />
            </Button>
            <Button small variant="primary" onClick={() => { send.reset(); setConfirm(c); }}>
              <Send size={13} /> Send
            </Button>
            <Button small variant="danger" aria-label={`Delete ${c.name}`} onClick={() => setRemoving(c)}>
              <Trash2 size={13} />
            </Button>
          </span>
        ) : (
          <span className="flex justify-end">
            <Link href={`/engage/delivery?campaign=${c.id}`} className="text-xs font-medium text-brand hover:underline">
              Delivery report
            </Link>
          </span>
        ),
    },
  ];

  if (isLoading) return <Loading />;
  if (error || !rows) return <ErrorNote error={error ?? "No data"} />;
  const shownPeople = people.filter((p) => p.name.toLowerCase().includes(filter.trim().toLowerCase()));

  return (
    <>
      <PageHeader title="Campaigns" hint="One message to many clients, each with their own name filled in.">
        <Button variant="primary" onClick={() => open(null)}>
          <Plus size={16} /> New campaign
        </Button>
      </PageHeader>
      <SimulatedNotice />
      {done && (
        <div className="mb-4 rounded-lg border border-emerald-500/25 bg-emerald-500/10 px-3 py-2 text-sm text-emerald-800 dark:text-emerald-200">
          “{done.name}” is queued for {done.queued} recipient{done.queued === 1 ? "" : "s"} and goes out in the background
          {done.simulated ? " (simulated: nothing leaves this office)" : ""}. Clients with no address, and those who unsubscribed, are skipped.{" "}
          <Link className="font-medium underline" href={`/engage/delivery?campaign=${done.id}`}>Follow it in the delivery report</Link>
        </div>
      )}
      <DataTable rows={rows} columns={columns} rowKey={(c) => c.id} empty="No campaigns yet." />

      <Modal title={editing === "new" ? "New campaign" : "Edit draft"} open={editing !== null} onClose={close} wide>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <ErrorNote error={save.error ?? preview.error} />
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label="Campaign name" className="sm:col-span-2" hint="For your own records; clients do not see it.">
              <Input value={form.name} onChange={set("name")} required maxLength={160} />
            </Field>
            <Field label="Channel">
              <Select value={form.channel} onChange={set("channel")} options={CHANNELS} />
            </Field>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Send to">
              <Select value={form.to} onChange={set("to")} options={AUDIENCES} />
            </Field>
            {form.to === "city" && (
              <Field label="City">
                <Select value={form.city} onChange={set("city")} options={[{ value: "", label: "Choose a city" }, ...(options?.cities ?? []).map((c) => ({ value: c.city, label: `${c.city} (${c.clients})` }))]} />
              </Field>
            )}
            {form.to === "family_id" && (
              <Field label="Family">
                <Select value={form.family_id} onChange={set("family_id")} options={[{ value: "", label: "Choose a family" }, ...families.map((f) => ({ value: f.id, label: `${f.name} (${f.members})` }))]} />
              </Field>
            )}
            {form.to === "arn_id" && (
              <Field label="ARN">
                <Select value={form.arn_id} onChange={set("arn_id")} options={[{ value: "", label: "Choose an ARN" }, ...arns.map((a) => ({ value: a.id, label: `${a.code} · ${a.holder_name}` }))]} />
              </Field>
            )}
          </div>
          {form.to === "client_ids" && (
            <div>
              <div className="mb-1 flex items-center justify-between">
                <span className="text-xs font-medium text-muted">{form.client_ids.length} chosen</span>
                <div className="w-48"><Input aria-label="Find a client" placeholder="Find a client" value={filter} onChange={(e) => setFilter(e.target.value)} /></div>
              </div>
              <div className="grid max-h-44 gap-x-4 overflow-y-auto rounded-lg border border-line p-2 sm:grid-cols-2">
                {shownPeople.map((p) => (
                  <label key={p.id} className="flex items-center gap-2 py-0.5 text-sm">
                    <input type="checkbox" checked={form.client_ids.includes(p.id)} onChange={() => tick(p.id)} />
                    <span className="truncate">{p.name}</span>
                  </label>
                ))}
                {!shownPeople.length && <span className="text-sm text-muted">No client matches.</span>}
              </div>
            </div>
          )}
          <Field label="Subject">
            <Input value={form.subject} onChange={set("subject")} required maxLength={200} />
          </Field>
          <Field label="Message" hint="You can use {{client_name}} and {{firm_name}}; each client gets their own name.">
            <Textarea className="min-h-48" value={form.body} onChange={set("body")} required />
          </Field>
          {preview.data && <PreviewBox preview={preview.data} />}
          <div className="flex flex-wrap justify-end gap-2">
            <Button type="button" onClick={close}>Cancel</Button>
            <Button type="button" disabled={preview.isPending || !audienceOf(form)} onClick={() => preview.mutate()}>
              <Eye size={14} /> Preview
            </Button>
            <Button variant="primary" type="submit" disabled={save.isPending || !audienceOf(form)}>Save draft</Button>
          </div>
          <p className="text-right text-xs text-muted">Saving does not send anything. Send from the list once you are happy with the draft.</p>
        </form>
      </Modal>

      <Modal title={confirm ? `Send “${confirm.name}”` : "Send"} open={!!confirm} onClose={() => setConfirm(null)} wide>
        <ErrorNote error={send.error ?? saved.error} />
        {saved.isFetching || !saved.data ? <Loading /> : <PreviewBox preview={saved.data} />}
        <p className="mt-3 text-xs text-muted">
          A campaign goes out once and cannot be changed afterwards. It is sent in the background, so you can leave this page. Clients who
          unsubscribed from marketing email are skipped.
          {simulated ? " With no provider connected, each message is only recorded as simulated." : ""}
        </p>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setConfirm(null)}>Not yet</Button>
          <Button variant="primary" disabled={send.isPending || !saved.data?.recipients} onClick={() => confirm && send.mutate(confirm.id)}>
            <Send size={14} /> {send.isPending ? "Queuing…" : `Send to ${saved.data?.recipients ?? ""} recipients`}
          </Button>
        </div>
      </Modal>

      <Modal title="Delete draft" open={!!removing} onClose={() => setRemoving(null)}>
        <ErrorNote error={remove.error} />
        <p className="text-sm">Delete the draft “{removing?.name}”?</p>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setRemoving(null)}>Keep</Button>
          <Button variant="danger" disabled={remove.isPending} onClick={() => removing && remove.mutate(removing.id)}>Delete</Button>
        </div>
      </Modal>
    </>
  );
}

export default function CampaignsPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Campaigns />
    </Suspense>
  );
}
