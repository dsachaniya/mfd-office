"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Download, FileText, Image as ImageIcon, Pencil, Share2, Trash2, Upload } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useArn } from "@/lib/session";

export type VaultDoc = {
  id: number;
  client_id: number;
  client_name: string;
  category: string;
  category_label: string;
  title: string;
  expires_on: string | null;
  days_left: number | null;
  expiry_state: "expired" | "due" | "ok" | null;
  shared_with_investor: boolean;
  source: "office" | "investor";
  uploaded_by_name?: string | null;
  uploaded_by_me: boolean;
  created_at: string;
  file: { id: number; name: string; content_type: string; size: number; type_label: string };
  can_change: boolean;
};
type Limits = { max_mb: number; types: string[]; accept: string; categories: { value: string; label: string }[]; reminder_days: number };
type Expiring = { within_days: number; today: string; documents: VaultDoc[] };
type Member = { id: number; name: string };

const KEY = "documents";

export function fileSize(bytes: number): string {
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function useLimits() {
  return useQuery({ queryKey: [KEY, "limits"], queryFn: () => api.get<Limits>("/documents/limits"), staleTime: 60 * 60_000 });
}

/** "Expired 3 days ago", "Expires in 10 days", or the date when it is far off. */
export function expiryText(d: Pick<VaultDoc, "expires_on" | "days_left">): string {
  if (!d.expires_on || d.days_left == null) return "No expiry";
  const n = Math.abs(d.days_left);
  const days = `${n} day${n === 1 ? "" : "s"}`;
  if (d.days_left < 0) return `Expired ${days} ago`;
  if (d.days_left === 0) return "Expires today";
  if (d.days_left <= 90) return `Expires in ${days}`;
  return `Expires ${fmtDate(d.expires_on)}`;
}

function ExpiryBadge({ doc }: { doc: VaultDoc }) {
  if (!doc.expires_on) return <span className="text-muted">–</span>;
  if (doc.expiry_state === "expired") return <Badge tone="red">{expiryText(doc)}</Badge>;
  if (doc.expiry_state === "due") return <Badge tone="amber">{expiryText(doc)}</Badge>;
  return <span className="num">{fmtDate(doc.expires_on)}</span>;
}

function useOpen() {
  return useMutation({
    mutationFn: async (id: number) => {
      const { url } = await api.get<{ url: string }>(`/documents/${id}/link`);
      window.location.href = url;
    },
  });
}

// ---------------------------------------------------------------- upload and edit

type Draft = { title: string; category: string; expires_on: string; shared: boolean; client_id: number | null };

function UploadForm({
  limits, members, office, defaultClient, onDone,
}: { limits: Limits; members: Member[]; office: boolean; defaultClient: number | null; onDone: () => void }) {
  const queryClient = useQueryClient();
  const [file, setFile] = useState<File | null>(null);
  const [tooBig, setTooBig] = useState(false);
  const [draft, setDraft] = useState<Draft>({ title: "", category: "kyc", expires_on: "", shared: false, client_id: defaultClient ?? members[0]?.id ?? null });
  const save = useMutation({
    meta: { toast: "Document added" },
    mutationFn: () => {
      const body = new FormData();
      if (draft.client_id) body.set("client_id", String(draft.client_id));
      body.set("category", draft.category);
      if (draft.title.trim()) body.set("title", draft.title.trim());
      if (draft.expires_on) body.set("expires_on", draft.expires_on);
      if (office) body.set("shared_with_investor", String(draft.shared));
      body.set("file", file!);
      return api.post<VaultDoc>("/documents", body);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [KEY] });
      onDone();
    },
  });
  const pick = (f: File | null) => {
    setFile(f);
    setTooBig(!!f && f.size > limits.max_mb * 1024 * 1024);
    if (f && !draft.title) setDraft((d) => ({ ...d, title: f.name.replace(/\.[^.]+$/, "") }));
  };
  return (
    <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); if (file && !tooBig) save.mutate(); }}>
      <Field
        label="File"
        hint={`A PDF or a photo (${limits.types.join(", ")}), up to ${limits.max_mb} MB.`}
        error={tooBig ? `This file is larger than ${limits.max_mb} MB. Scan it at a lower resolution or split it.` : undefined}
      >
        <input
          type="file"
          accept={limits.accept}
          onChange={(e) => pick(e.target.files?.[0] ?? null)}
          className="block w-full text-sm file:mr-3 file:h-9 file:cursor-pointer file:rounded-xl file:border file:border-line file:bg-surface-2 file:px-3 file:text-sm file:font-medium"
        />
      </Field>
      {members.length > 1 && (
        <Field label="Whose document">
          <Select value={draft.client_id ?? ""} onChange={(e) => setDraft({ ...draft, client_id: Number(e.target.value) })} options={members.map((m) => ({ value: m.id, label: m.name }))} />
        </Field>
      )}
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Category">
          <Select value={draft.category} onChange={(e) => setDraft({ ...draft, category: e.target.value })} options={limits.categories} />
        </Field>
        <Field label="Expires on" hint="Optional. For a policy, a KYC renewal or an ID.">
          <Input type="date" value={draft.expires_on} onChange={(e) => setDraft({ ...draft, expires_on: e.target.value })} />
        </Field>
      </div>
      <Field label="Title">
        <Input value={draft.title} maxLength={200} placeholder="PAN card, Term policy 2026…" onChange={(e) => setDraft({ ...draft, title: e.target.value })} />
      </Field>
      {office ? (
        <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-1" checked={draft.shared} onChange={(e) => setDraft({ ...draft, shared: e.target.checked })} />
          <span>Show it to the investor in their app</span>
        </label>
      ) : (
        <p className="text-xs text-muted">Your adviser can see the documents you add.</p>
      )}
      <ErrorNote error={save.error} />
      <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
        <Button type="button" onClick={onDone} className="w-full lg:w-auto">Cancel</Button>
        <Button variant="primary" type="submit" disabled={!file || tooBig || !draft.client_id || save.isPending} className="w-full lg:w-auto">
          <Upload size={14} /> {save.isPending ? "Uploading…" : "Upload"}
        </Button>
      </div>
    </form>
  );
}

function EditForm({ doc, limits, office, onDone }: { doc: VaultDoc; limits: Limits; office: boolean; onDone: () => void }) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState({ title: doc.title, category: doc.category, expires_on: doc.expires_on ?? "", shared: doc.shared_with_investor });
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () =>
      api.patch(`/documents/${doc.id}`, {
        title: draft.title,
        category: draft.category,
        expires_on: draft.expires_on || null,
        ...(office ? { shared_with_investor: draft.shared } : {}),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: [KEY] });
      onDone();
    },
  });
  return (
    <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
      <Field label="Title">
        <Input value={draft.title} maxLength={200} required onChange={(e) => setDraft({ ...draft, title: e.target.value })} />
      </Field>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Category">
          <Select value={draft.category} onChange={(e) => setDraft({ ...draft, category: e.target.value })} options={limits.categories} />
        </Field>
        <Field label="Expires on" hint="Leave empty if it does not expire.">
          <Input type="date" value={draft.expires_on} onChange={(e) => setDraft({ ...draft, expires_on: e.target.value })} />
        </Field>
      </div>
      {office && (
        <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-1" checked={draft.shared} onChange={(e) => setDraft({ ...draft, shared: e.target.checked })} />
          <span>Show it to the investor in their app</span>
        </label>
      )}
      <ErrorNote error={save.error} />
      <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
        <Button type="button" onClick={onDone} className="w-full lg:w-auto">Cancel</Button>
        <Button variant="primary" type="submit" disabled={!draft.title.trim() || save.isPending} className="w-full lg:w-auto">
          {save.isPending ? "Saving…" : "Save"}
        </Button>
      </div>
    </form>
  );
}

// ---------------------------------------------------------------- the vault

/**
 * A client's documents: KYC papers, policies, property papers and statements.
 *
 * Office (client page): `<ClientDocuments clientId={id} />` lists every document of the client,
 * with upload, sharing with the investor, editing and deleting.
 * Investor (/my/documents): `<ClientDocuments investor members={members} />` lists what the office
 * shared and what they uploaded themself (for a family head, the family's), and uploads their own.
 */
export function ClientDocuments({
  clientId, familyId, members = [], investor = false, memberId = null,
}: {
  clientId?: number;
  /** Office: show the whole family's documents instead of one client's. */
  familyId?: number | null;
  /** Who a document can be filed for: the family members (office or a family head). */
  members?: Member[];
  investor?: boolean;
  /** Investor: one family member only (null = everyone they may see). */
  memberId?: number | null;
}) {
  const office = !investor;
  const queryClient = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const limits = useLimits();
  const [category, setCategory] = useState("");
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<VaultDoc | null>(null);
  const params = familyId ? { family_id: familyId } : clientId ? { client_id: clientId } : memberId ? { client_id: memberId } : {};
  const docs = useQuery({
    queryKey: [KEY, params, category],
    queryFn: () => api.get<VaultDoc[]>("/documents", { ...params, category: category || undefined }),
  });
  const open = useOpen();
  const invalidate = () => queryClient.invalidateQueries({ queryKey: [KEY] });
  const share = useMutation({
    meta: { toast: "Saved" },
    mutationFn: (d: VaultDoc) => api.patch(`/documents/${d.id}`, { shared_with_investor: !d.shared_with_investor }),
    onSuccess: invalidate,
  });
  const remove = useMutation({
    meta: { toast: "Document deleted" },
    mutationFn: (id: number) => api.del(`/documents/${id}`),
    onSuccess: invalidate,
  });

  const showClient = !!familyId || (investor && members.length > 1 && !memberId);
  const uploadMembers = members.length ? members : clientId ? [{ id: clientId, name: "" }] : [];
  const reminders = (docs.data ?? []).filter((d) => d.expiry_state === "expired" || d.expiry_state === "due");

  const ask = async (d: VaultDoc) => {
    const yes = await confirm({
      title: `Delete ${d.title}?`,
      message: office && d.shared_with_investor ? "The investor will no longer see it either." : "The file is removed from the vault.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (yes) remove.mutate(d.id);
  };

  const columns: Column<VaultDoc>[] = [
    {
      key: "title",
      label: "Document",
      mobile: "title",
      render: (d) => (
        <span className="flex min-w-0 items-start gap-2">
          {d.file.content_type === "application/pdf" ? <FileText size={16} className="mt-0.5 shrink-0 text-muted" /> : <ImageIcon size={16} className="mt-0.5 shrink-0 text-muted" />}
          <span className="min-w-0">
            <button type="button" className="block max-w-full truncate text-left font-medium hover:text-brand" onClick={() => open.mutate(d.id)}>
              {d.title}
            </button>
            <span className="block text-xs text-muted">{d.file.type_label} · {fileSize(d.file.size)}</span>
          </span>
        </span>
      ),
    },
    ...(showClient ? [{ key: "client_name", label: "Whose", mobile: "detail" as const }] : []),
    { key: "category_label", label: "Category", mobile: "detail" },
    { key: "expires_on", label: "Expires", value: (d) => d.expires_on ?? "", render: (d) => <ExpiryBadge doc={d} />, mobile: "detail" },
    ...(office
      ? [{
          key: "shared_with_investor",
          label: "Investor sees it",
          value: (d: VaultDoc) => (d.shared_with_investor ? "Yes" : "No"),
          render: (d: VaultDoc) => (d.source === "investor" ? <Badge tone="blue">they added it</Badge> : d.shared_with_investor ? <Badge tone="green">shared</Badge> : <Badge tone="grey">office only</Badge>),
          mobile: "detail" as const,
        }]
      : []),
    {
      key: "created_at",
      label: "Added",
      value: (d) => d.created_at,
      render: (d) => (
        <span className="text-sm">
          {fmtDate(d.created_at)}
          <span className="block text-xs text-muted">{office ? (d.uploaded_by_name ?? (d.source === "investor" ? "Investor" : "")) : d.uploaded_by_me ? "By you" : "By your adviser"}</span>
        </span>
      ),
      mobile: "detail",
    },
    {
      key: "actions",
      label: "",
      mobile: "detail",
      render: (d) => (
        <span className="flex flex-wrap justify-end gap-1">
          <Button small variant="ghost" aria-label={`Download ${d.title}`} onClick={() => open.mutate(d.id)} disabled={open.isPending}><Download size={14} /></Button>
          {office && d.source === "office" && (
            <Button small variant="ghost" aria-label={d.shared_with_investor ? "Stop sharing" : "Share with the investor"} title={d.shared_with_investor ? "Stop sharing" : "Share with the investor"} onClick={() => share.mutate(d)} disabled={share.isPending}>
              <Share2 size={14} className={clsx(d.shared_with_investor && "text-brand")} />
            </Button>
          )}
          {d.can_change && (
            <>
              <Button small variant="ghost" aria-label={`Edit ${d.title}`} onClick={() => setEditing(d)}><Pencil size={14} /></Button>
              <Button small variant="ghost" aria-label={`Delete ${d.title}`} onClick={() => ask(d)} disabled={remove.isPending}><Trash2 size={14} /></Button>
            </>
          )}
        </span>
      ),
    },
  ];

  if (docs.isLoading || limits.isLoading) return <Loading />;
  if (!docs.data || !limits.data) return <ErrorNote error={docs.error ?? limits.error} />;

  return (
    <div className="space-y-4">
      {reminders.length > 0 && (
        <Card title="Due for renewal">
          <ul className="divide-y divide-line text-sm">
            {reminders.map((d) => (
              <li key={d.id} className="flex items-center justify-between gap-3 py-2.5 first:pt-0 last:pb-0">
                <span className="min-w-0 flex-1">
                  <span className="block truncate font-medium">{d.title}</span>
                  <span className="block text-xs text-muted">{[showClient ? d.client_name : null, d.category_label].filter(Boolean).join(" · ")}</span>
                </span>
                <ExpiryBadge doc={d} />
              </li>
            ))}
          </ul>
        </Card>
      )}
      <ErrorNote error={open.error ?? share.error ?? remove.error} />
      {docs.data.length === 0 && !category ? (
        <Card>
          <Empty>
            {office ? "No documents yet. Add KYC papers, policy copies or statements to keep them with this client." : "No documents yet. Your adviser can share policy copies and statements here, and you can add your own."}
            <Button variant="primary" className="mt-2" onClick={() => setAdding(true)}><Upload size={14} /> Add a document</Button>
          </Empty>
        </Card>
      ) : (
        <DataTable
          rows={docs.data}
          columns={columns}
          rowKey={(d) => d.id}
          searchable
          initialSort={{ key: "created_at", desc: true }}
          empty="No documents in this category."
          toolbar={
            <div className="flex w-full flex-col gap-2 lg:w-auto lg:flex-row">
              <Select aria-label="Category" className="w-44" value={category} onChange={(e) => setCategory(e.target.value)} options={[{ value: "", label: "All categories" }, ...limits.data.categories]} />
              <Button variant="primary" onClick={() => setAdding(true)}><Upload size={14} /> Add a document</Button>
            </div>
          }
        />
      )}
      <p className="text-xs text-muted">Files are kept encrypted. Downloads use a link that works for a few minutes.</p>

      <Modal title="Add a document" open={adding} onClose={() => setAdding(false)}>
        {adding && (
          <UploadForm limits={limits.data} members={uploadMembers} office={office} defaultClient={memberId ?? clientId ?? null} onDone={() => setAdding(false)} />
        )}
      </Modal>
      <Modal title="Edit document" open={!!editing} onClose={() => setEditing(null)}>
        {editing && <EditForm doc={editing} limits={limits.data} office={office} onDone={() => setEditing(null)} />}
      </Modal>
      {dialog}
    </div>
  );
}

// ---------------------------------------------------------------- the firm's reminder list

/**
 * Every client's documents that have expired or expire soon (a policy to renew, KYC to redo),
 * soonest first, each linking to its client. For an office page such as the dashboard:
 * `<ExpiringDocuments />` (follows the ARN switch).
 */
export function ExpiringDocuments({ withinDays, limit = 8 }: { withinDays?: number; limit?: number }) {
  const { arnId } = useArn();
  const [all, setAll] = useState(false);
  const { data, error, isLoading } = useQuery({
    queryKey: [KEY, "expiring", arnId, withinDays],
    queryFn: () => api.get<Expiring>("/documents/expiring", { arn_id: arnId, within_days: withinDays }),
  });
  if (isLoading) return <Card title="Documents to renew"><Loading /></Card>;
  if (!data) return <ErrorNote error={error} />;
  const rows = all ? data.documents : data.documents.slice(0, limit);
  return (
    <Card
      title="Documents to renew"
      action={data.documents.length > limit ? <Button small variant="ghost" onClick={() => setAll(!all)}>{all ? "Show fewer" : `All ${data.documents.length}`}</Button> : undefined}
    >
      {data.documents.length === 0 ? (
        <p className="text-sm text-muted">Nothing expires in the next {data.within_days} days.</p>
      ) : (
        <ul className="divide-y divide-line text-sm">
          {rows.map((d) => (
            <li key={d.id} className="flex items-center justify-between gap-3 py-2.5 first:pt-0 last:pb-0">
              <span className="min-w-0 flex-1">
                <Link href={`/clients/${d.client_id}`} className="block truncate font-medium hover:text-brand">{d.client_name}</Link>
                <span className="block truncate text-xs text-muted">{d.title} · {d.category_label}</span>
              </span>
              <ExpiryBadge doc={d} />
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
