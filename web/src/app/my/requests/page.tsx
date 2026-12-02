"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { FileText, Phone, UserPen } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { REQUEST_KINDS, REQUEST_TOPICS, RequestBadge, type RequestKind, type ServiceRequest, fmtWhen } from "@/components/crm-kit";
import { Button, Card, Empty, ErrorNote, Field, Input, Loading, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";

type Mine = {
  firm: { name: string; contact_email: string | null; phone: string | null };
  members: { id: number; name: string; me: boolean }[];
  requests: ServiceRequest[];
};

const ICON = { call_back: Phone, update_details: UserPen, statement: FileText } as const;
const KEY = ["crm", "my-requests"];

export default function MyRequestsPage() {
  const { data, error, isLoading } = useQuery({
    queryKey: KEY,
    queryFn: () => api.get<Mine>("/crm/my/requests"),
    // the office may answer while the page is open
    refetchInterval: 60_000,
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const open = data.requests.filter((r) => r.open);
  const closed = data.requests.filter((r) => !r.open);

  return (
    <>
      <PageHeader title="Requests" hint={`Ask ${data.firm.name} to call you back, update your details or send you a statement. You get an email when they reply.`} />
      <div className="grid gap-4 lg:grid-cols-5">
        <div className="lg:col-span-2">
          <NewRequest mine={data} />
          {(data.firm.phone || data.firm.contact_email) && (
            <p className="mt-3 text-xs text-muted">
              In a hurry? {data.firm.phone && <>Call <a href={`tel:${data.firm.phone}`} className="text-brand">{data.firm.phone}</a></>}
              {data.firm.phone && data.firm.contact_email && " or email "}
              {!data.firm.phone && data.firm.contact_email && "Email "}
              {data.firm.contact_email && <a href={`mailto:${data.firm.contact_email}`} className="text-brand">{data.firm.contact_email}</a>}.
            </p>
          )}
        </div>
        <div className="space-y-4 lg:col-span-3">
          <h2 className="text-sm font-semibold text-muted">Open</h2>
          {open.length ? open.map((r) => <RequestCard key={r.id} r={r} showWho={data.members.length > 1} />) : <Empty>No open requests.</Empty>}
          {closed.length > 0 && (
            <>
              <h2 className="pt-2 text-sm font-semibold text-muted">Earlier</h2>
              {closed.map((r) => <RequestCard key={r.id} r={r} showWho={data.members.length > 1} />)}
            </>
          )}
        </div>
      </div>
    </>
  );
}

function NewRequest({ mine }: { mine: Mine }) {
  const client = useQueryClient();
  const me = mine.members.find((m) => m.me) ?? mine.members[0];
  const blank = { kind: "call_back" as RequestKind, topic: "", details: "", preferred_time: "", client_id: me ? String(me.id) : "" };
  const [form, setForm] = useState(blank);
  const send = useMutation({
    meta: { toast: `Sent to ${mine.firm.name}` },
    mutationFn: () =>
      api.post<ServiceRequest>("/crm/my/requests", {
        kind: form.kind, topic: form.topic || null, details: form.details.trim() || null,
        preferred_time: form.kind === "call_back" ? form.preferred_time.trim() || null : null,
        client_id: form.client_id ? Number(form.client_id) : null,
      }),
    onSuccess: () => {
      setForm(blank);
      client.invalidateQueries({ queryKey: KEY });
    },
  });
  const topics = REQUEST_TOPICS[form.kind];

  return (
    <Card title="New request">
      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          send.mutate();
        }}
      >
        <ErrorNote error={send.error} />
        <div role="radiogroup" aria-label="What do you need" className="grid gap-2">
          {REQUEST_KINDS.map((k) => {
            const Icon = ICON[k.value];
            const on = form.kind === k.value;
            return (
              <button
                key={k.value}
                type="button"
                role="radio"
                aria-checked={on}
                onClick={() => setForm((f) => ({ ...f, kind: k.value, topic: "" }))}
                className={clsx(
                  "flex items-start gap-3 rounded-xl border px-3 py-2.5 text-left transition-colors",
                  on ? "border-brand bg-brand/8" : "border-line hover:border-brand/40",
                )}
              >
                <Icon size={18} className={clsx("mt-0.5 shrink-0", on ? "text-brand" : "text-muted")} />
                <span>
                  <span className="block text-sm font-medium">{k.label}</span>
                  <span className="block text-xs text-muted">{k.hint}</span>
                </span>
              </button>
            );
          })}
        </div>
        {mine.members.length > 1 && (
          <Field label="For">
            <Select value={form.client_id} onChange={(e) => setForm((f) => ({ ...f, client_id: e.target.value }))}
              options={mine.members.map((m) => ({ value: m.id, label: m.me ? `${m.name} (you)` : m.name }))} />
          </Field>
        )}
        {topics.length > 0 ? (
          <Field label={form.kind === "statement" ? "Which statement" : "What to update"}>
            <Select required value={form.topic} onChange={(e) => setForm((f) => ({ ...f, topic: e.target.value }))}
              options={[{ value: "", label: "Choose one" }, ...topics]} />
          </Field>
        ) : (
          <Field label="Best time to call" hint="Optional">
            <Input maxLength={80} value={form.preferred_time} onChange={(e) => setForm((f) => ({ ...f, preferred_time: e.target.value }))} placeholder="Weekday evenings after 6" />
          </Field>
        )}
        <Field
          label={form.kind === "update_details" ? "The new details" : "Anything else"}
          hint={form.kind === "update_details" ? "Do not type bank account numbers or passwords here. The office will ask for documents if they need them." : "Optional"}
        >
          <Textarea maxLength={4000} rows={3} required={form.kind === "update_details"} value={form.details} onChange={(e) => setForm((f) => ({ ...f, details: e.target.value }))} />
        </Field>
        <div className="flex justify-end">
          <Button variant="primary" disabled={send.isPending}>{send.isPending ? "Sending…" : "Send request"}</Button>
        </div>
      </form>
    </Card>
  );
}

function RequestCard({ r, showWho }: { r: ServiceRequest; showWho: boolean }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const cancel = useMutation({
    meta: { toast: "Request cancelled" },
    mutationFn: () => api.post<ServiceRequest>(`/crm/my/requests/${r.id}/cancel`),
    onSuccess: () => client.invalidateQueries({ queryKey: KEY }),
  });
  const Icon = ICON[r.kind];
  return (
    <Card>
      <ErrorNote error={cancel.error} />
      <div className="flex items-start gap-3">
        <Icon size={18} className="mt-0.5 shrink-0 text-muted" />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="font-medium">
              {r.kind_label}
              {r.topic ? `: ${r.topic}` : ""}
            </p>
            <RequestBadge r={r} />
          </div>
          <p className="mt-0.5 text-xs text-muted">
            {[showWho ? r.client_name : null, `Asked ${fmtWhen(r.created_at)}`, r.closed_at ? `closed ${fmtWhen(r.closed_at)}` : null].filter(Boolean).join(" · ")}
          </p>
          {r.details && <p className="mt-2 whitespace-pre-wrap break-words text-sm">{r.details}</p>}
          {r.preferred_time && <p className="mt-1 text-xs text-muted">Best time to call: {r.preferred_time}</p>}
          {r.response && (
            <div className="mt-3 rounded-xl bg-surface-2 px-3 py-2.5 text-sm">
              <div className="mb-0.5 text-xs font-medium text-muted">Reply from the office</div>
              <p className="whitespace-pre-wrap break-words">{r.response}</p>
            </div>
          )}
          {r.open && (
            <div className="mt-3 flex justify-end">
              <Button
                small
                variant="ghost"
                disabled={cancel.isPending}
                onClick={async () => (await confirm({ title: "Cancel this request?", message: "The office is told you no longer need it.", confirmLabel: "Cancel request", cancelLabel: "Keep it", danger: true })) && cancel.mutate()}
              >
                Cancel request
              </Button>
            </div>
          )}
        </div>
      </div>
      {dialog}
    </Card>
  );
}
