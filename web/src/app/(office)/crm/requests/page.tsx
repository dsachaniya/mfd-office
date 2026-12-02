"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { ClipboardList, Plus } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import {
  REQUEST_KINDS, REQUEST_STATUSES, REQUEST_TOPICS, RequestBadge, type RequestKind, type ServiceRequest, TaskForm, fmtWhen,
  teamOptions, useCrmRefresh, useTeam,
} from "@/components/crm-kit";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { Button, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";

type Filter = "open" | "closed" | "all";

const columns: Column<ServiceRequest>[] = [
  { key: "created_at", label: "Received", value: (r) => r.created_at, render: (r) => fmtWhen(r.created_at) },
  { key: "client_name", label: "Client", mobile: "title", render: (r) => <span className="font-medium">{r.client_name}</span> },
  {
    key: "kind", label: "Request", value: (r) => `${r.kind_label} ${r.topic ?? ""}`,
    render: (r) => (
      <span>
        {r.kind_label}
        {r.topic && <span className="text-muted">: {r.topic}</span>}
        {r.details && <span className="block max-w-sm truncate text-xs text-muted">{r.details}</span>}
      </span>
    ),
  },
  { key: "status", label: "Status", value: (r) => r.status_label, mobile: "value", render: (r) => <RequestBadge r={r} /> },
  { key: "assigned_to_name", label: "Handled by", render: (r) => r.assigned_to_name ?? <span className="text-muted">Not assigned</span> },
  { key: "channel", label: "Came in", render: (r) => (r.channel === "office" ? `Logged by ${r.raised_by_name ?? "the office"}` : "From /my") },
];

export default function RequestsPage() {
  const router = useRouter();
  const [filter, setFilter] = useState<Filter>("open");
  const [mine, setMine] = useState(false);
  const [logging, setLogging] = useState(false);
  // "/crm/requests?open=12" opens that request
  const [openId, setOpenId] = useState<number | null>(() => {
    const v = typeof window === "undefined" ? null : new URLSearchParams(window.location.search).get("open");
    return v ? Number(v) : null;
  });
  useEffect(() => {
    if (window.location.search) router.replace("/crm/requests");
  }, [router]);
  const { data, error, isLoading } = useQuery({
    queryKey: ["crm", "requests", filter, mine],
    queryFn: () => api.get<ServiceRequest[]>("/crm/requests", { status: filter, mine: mine || null }),
    refetchInterval: 60_000,
  });
  const current = data?.find((r) => r.id === openId) ?? null;

  return (
    <>
      <PageHeader title="Service requests" hint="What investors ask for on their own pages: a call back, a change of details or a statement. They get an email whenever you change the status or answer.">
        <Button variant="primary" onClick={() => setLogging(true)}>
          <Plus size={16} /> Log a request
        </Button>
      </PageHeader>
      <Tabs value={filter} onChange={setFilter} tabs={[{ value: "open", label: "Waiting" }, { value: "closed", label: "Closed" }, { value: "all", label: "All" }]} />
      {isLoading ? (
        <Loading />
      ) : error || !data ? (
        <ErrorNote error={error ?? "No data"} />
      ) : (
        <DataTable
          rows={data}
          columns={columns}
          rowKey={(r) => r.id}
          searchable
          exportName="service-requests"
          onRowClick={(r) => setOpenId(r.id)}
          empty={filter === "open" ? "No requests waiting." : "No requests here."}
          toolbar={
            <Button variant={mine ? "primary" : "outline"} aria-pressed={mine} onClick={() => setMine((m) => !m)}>
              Handled by me
            </Button>
          }
        />
      )}
      <Modal title={current ? `${current.client_name}: ${current.kind_label.toLowerCase()}` : "Request"} open={!!current} onClose={() => setOpenId(null)}>
        {current && <RequestBody key={current.id} r={current} onDone={() => setOpenId(null)} />}
      </Modal>
      <Modal title="Log a request" open={logging} onClose={() => setLogging(false)}>
        {logging && <LogForm onDone={() => setLogging(false)} />}
      </Modal>
    </>
  );
}

// ---------------------------------------------------------------- work one request

function RequestBody({ r, onDone }: { r: ServiceRequest; onDone: () => void }) {
  const { data: team = [] } = useTeam();
  const refresh = useCrmRefresh();
  const [task, setTask] = useState(false);
  const [form, setForm] = useState({ status: r.status as string, response: r.response ?? "", assigned_to: r.assigned_to ? String(r.assigned_to) : "" });
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () =>
      api.patch<ServiceRequest>(`/crm/requests/${r.id}`, {
        status: form.status, response: form.response, assigned_to: form.assigned_to ? Number(form.assigned_to) : null,
      }),
    onSuccess: () => {
      refresh();
      onDone();
    },
  });
  const tellsInvestor = form.status !== r.status || (form.response.trim() || null) !== (r.response ?? null);
  const facts: [string, React.ReactNode][] = [
    ["Asked", fmtWhen(r.created_at)],
    ["Request", r.topic ? `${r.kind_label}: ${r.topic}` : r.kind_label],
    ...(r.preferred_time ? [["Best time to call", r.preferred_time] as [string, React.ReactNode]] : []),
    ["Came in", r.channel === "office" ? `Logged by ${r.raised_by_name ?? "the office"}` : "From the investor's page"],
  ];

  return (
    <>
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          save.mutate();
        }}
      >
        <ErrorNote error={save.error} />
        <dl className="grid grid-cols-2 gap-x-4 gap-y-3 text-sm">
          {facts.map(([k, v]) => (
            <div key={k}>
              <dt className="text-xs text-muted">{k}</dt>
              <dd className="mt-0.5">{v}</dd>
            </div>
          ))}
        </dl>
        {r.details && <p className="whitespace-pre-wrap rounded-xl bg-surface-2 px-3 py-2.5 text-sm">{r.details}</p>}
        <Link href={`/clients/${r.client_id}`} className="inline-block text-sm text-brand">Open {r.client_name}</Link>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Status">
            <Select value={form.status} onChange={(e) => setForm((f) => ({ ...f, status: e.target.value }))} options={REQUEST_STATUSES} />
          </Field>
          <Field label="Handled by">
            <Select value={form.assigned_to} onChange={(e) => setForm((f) => ({ ...f, assigned_to: e.target.value }))} options={teamOptions(team, "Nobody yet")} />
          </Field>
        </div>
        <Field label="Answer to the investor" hint="The investor sees this on their Requests page and in the email.">
          <Textarea maxLength={4000} value={form.response} onChange={(e) => setForm((f) => ({ ...f, response: e.target.value }))}
            placeholder={r.kind === "statement" ? "Sent to your email on file." : r.kind === "update_details" ? "Updated with the fund houses; it shows in 7 to 10 days." : "Spoke on the phone."} />
        </Field>
        <p className="text-xs text-muted">{tellsInvestor ? "Saving emails the investor the new status and your answer." : "Nothing the investor sees has changed."}</p>
        <div className="flex flex-wrap justify-between gap-2">
          <Button type="button" onClick={() => setTask(true)}>
            <ClipboardList size={16} /> Add a task for this
          </Button>
          <div className="flex gap-2">
            <Button type="button" onClick={onDone}>Cancel</Button>
            <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Saving…" : "Save"}</Button>
          </div>
        </div>
      </form>
      {/* outside the form: React passes a submit up through portals */}
      <TaskForm open={task} links={{ service_request_id: r.id }} about={`${r.client_name}'s request`} onClose={() => setTask(false)} />
    </>
  );
}

// ---------------------------------------------------------------- a request made by phone or in person

function LogForm({ onDone }: { onDone: () => void }) {
  const { data: team = [] } = useTeam();
  const refresh = useCrmRefresh();
  const [form, setForm] = useState({ client_id: null as number | null, kind: "call_back" as RequestKind, topic: "", details: "", preferred_time: "", assigned_to: "" });
  const save = useMutation({
    meta: { toast: "Request logged" },
    mutationFn: () =>
      api.post<ServiceRequest>("/crm/requests", {
        client_id: form.client_id, kind: form.kind, topic: form.topic || null, details: form.details.trim() || null,
        preferred_time: form.kind === "call_back" ? form.preferred_time.trim() || null : null,
        // the empty choice is "Me": leave the field out and the server gives it to whoever logs it
        ...(form.assigned_to ? { assigned_to: Number(form.assigned_to) } : {}),
      }),
    onSuccess: () => {
      refresh();
      onDone();
    },
  });
  const topics = REQUEST_TOPICS[form.kind];
  return (
    <form
      className="grid gap-3 sm:grid-cols-2"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate();
      }}
    >
      <div className="sm:col-span-2">
        <ErrorNote error={save.error} />
        <p className="text-sm text-muted">For a request made by phone or at the office. The client sees it on their Requests page.</p>
      </div>
      <Field label="Client" className="sm:col-span-2">
        <ClientPicker value={form.client_id} onChange={(id) => setForm((f) => ({ ...f, client_id: id }))} className="w-full" />
      </Field>
      <Field label="Request">
        <Select value={form.kind} onChange={(e) => setForm((f) => ({ ...f, kind: e.target.value as RequestKind, topic: "" }))} options={REQUEST_KINDS} />
      </Field>
      {topics.length > 0 ? (
        <Field label={form.kind === "statement" ? "Which statement" : "Which detail"}>
          <Select value={form.topic} onChange={(e) => setForm((f) => ({ ...f, topic: e.target.value }))} options={[{ value: "", label: "Choose" }, ...topics]} />
        </Field>
      ) : (
        <Field label="Best time to call">
          <Input maxLength={80} value={form.preferred_time} onChange={(e) => setForm((f) => ({ ...f, preferred_time: e.target.value }))} placeholder="Weekday mornings" />
        </Field>
      )}
      <Field label="Handled by">
        <Select value={form.assigned_to} onChange={(e) => setForm((f) => ({ ...f, assigned_to: e.target.value }))} options={teamOptions(team, "Me")} />
      </Field>
      <Field label="Details" className="sm:col-span-2">
        <Textarea maxLength={4000} value={form.details} onChange={(e) => setForm((f) => ({ ...f, details: e.target.value }))} />
      </Field>
      <div className="flex justify-end gap-2 sm:col-span-2">
        <Button type="button" onClick={onDone}>Cancel</Button>
        <Button variant="primary" disabled={save.isPending || !form.client_id}>{save.isPending ? "Saving…" : "Log request"}</Button>
      </div>
    </form>
  );
}
