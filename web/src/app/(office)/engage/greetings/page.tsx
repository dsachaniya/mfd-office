"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Play, Plus, Send, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr } from "@/lib/format";
import { CHANNELS, type MessageRow, OCCASIONS, occasionLabel, Prose, SimulatedNotice, StatusBadge, type Template } from "../shared";

type Due = {
  occasion: string; client_id: number; client: string; email: string | null; mobile: string | null; date: string; days: number;
  scheme: string | null; amount: number | null;
};
type Festival = { template_id: number; label: string; date: string; days: number; clients: number };
type Upcoming = { days: number; counts: Record<string, number>; rows: Due[]; festivals: Festival[] };
type RunResult = {
  date: string; sent: number; already_sent: number; failed: number;
  templates: { template_id: number; name: string; occasion: string; due: number; sent: number; already_sent: number; failed: number }[];
};

const blank = { occasion: "birthday", name: "", channel: "email", subject: "", body: "", auto_send: false, days_before: "0", festival_date: "" };
const inDays = (n: number) => (n === 0 ? "Today" : n === 1 ? "Tomorrow" : `In ${n} days`);
const fieldsFor = (occasion: string) => ["client_name", "firm_name", ...(occasion === "sip_due" || occasion === "maturity" ? ["scheme", "amount", "date", "days"] : [])];

export default function GreetingsPage() {
  const client = useQueryClient();
  const [days, setDays] = useState("30");
  const [tab, setTab] = useState("birthday");
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blank);
  const [removing, setRemoving] = useState<Template | null>(null);
  const [sending, setSending] = useState<Due | null>(null);
  const [pick, setPick] = useState("");
  const [sent, setSent] = useState<MessageRow | null>(null);

  const upcoming = useQuery({ queryKey: ["engage", "upcoming", days], queryFn: () => api.get<Upcoming>("/engage/upcoming", { days }) });
  const templates = useQuery({ queryKey: ["engage", "templates"], queryFn: () => api.get<Template[]>("/engage/templates") });
  const refresh = () => {
    client.invalidateQueries({ queryKey: ["engage", "templates"] });
    client.invalidateQueries({ queryKey: ["engage", "upcoming"] });
  };

  const run = useMutation({
    mutationFn: () => api.post<RunResult>("/engage/greetings/run"),
    onSuccess: () => client.invalidateQueries({ queryKey: ["engage", "delivery"] }),
  });
  const save = useMutation({
    mutationFn: () => {
      const body = {
        ...form,
        days_before: Number(form.days_before) || 0,
        festival_date: form.occasion === "festival" ? form.festival_date || null : null,
      };
      return editing === "new" ? api.post("/engage/templates", body) : api.patch(`/engage/templates/${editing}`, body);
    },
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/engage/templates/${id}`),
    onSuccess: () => {
      refresh();
      setRemoving(null);
    },
  });
  const toggle = useMutation({
    mutationFn: (t: Template) => api.patch(`/engage/templates/${t.id}`, { auto_send: !t.auto_send }),
    onSuccess: refresh,
  });
  const sendOne = useMutation({
    mutationFn: () => api.post<MessageRow>(`/engage/templates/${pick}/send`, { client_id: sending?.client_id }),
    onSuccess: (m) => {
      setSent(m);
      client.invalidateQueries({ queryKey: ["engage", "delivery"] });
    },
  });

  const rows = useMemo(() => (upcoming.data?.rows ?? []).filter((r) => r.occasion === tab), [upcoming.data, tab]);
  const forOccasion = (o: string) => (templates.data ?? []).filter((t) => t.occasion === o);
  const set = (key: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));

  function startSend(d: Due) {
    sendOne.reset();
    setSent(null);
    setPick(String(forOccasion(d.occasion)[0]?.id ?? ""));
    setSending(d);
  }
  function startEdit(t: Template | null) {
    save.reset();
    setForm(
      t
        ? { occasion: t.occasion, name: t.name, channel: t.channel, subject: t.subject, body: t.body, auto_send: t.auto_send, days_before: String(t.days_before), festival_date: t.festival_date ?? "" }
        : blank,
    );
    setEditing(t ? t.id : "new");
  }

  const dueColumns: Column<Due>[] = [
    { key: "date", label: "Date", render: (r) => fmtDate(r.date) },
    { key: "days", label: "When", render: (r) => <Badge tone={r.days <= 3 ? "amber" : "grey"}>{inDays(r.days)}</Badge> },
    { key: "client", label: "Client", render: (r) => <span className="font-medium">{r.client}</span> },
    ...(tab === "sip_due" || tab === "maturity"
      ? ([
          { key: "scheme", label: "Scheme" },
          { key: "amount", label: tab === "sip_due" ? "Instalment" : "Value unlocking", align: "right", render: (r) => inr(r.amount), total: true, format: inr },
        ] as Column<Due>[])
      : ([{ key: "email", label: "Email" }, { key: "mobile", label: "Mobile" }] as Column<Due>[])),
    {
      key: "send", label: "", value: () => "",
      render: (r) => (
        <Button small onClick={() => startSend(r)}>
          <Send size={13} /> Send
        </Button>
      ),
    },
  ];
  const templateColumns: Column<Template>[] = [
    { key: "name", label: "Template", render: (t) => <span className="font-medium">{t.name}</span> },
    { key: "occasion", label: "Occasion", render: (t) => occasionLabel(t.occasion), value: (t) => occasionLabel(t.occasion) },
    { key: "channel", label: "Channel", render: (t) => CHANNELS.find((c) => c.value === t.channel)?.label ?? t.channel },
    { key: "subject", label: "Subject" },
    {
      key: "days_before", label: "Goes out",
      value: (t) => t.days_before,
      render: (t) => (t.occasion === "festival" && t.festival_date ? `${fmtDate(t.festival_date)}${t.days_before ? `, ${t.days_before} days before` : ""}` : t.days_before ? `${t.days_before} days before` : "On the day"),
    },
    {
      key: "auto_send", label: "Automatic", value: (t) => (t.auto_send ? "on" : "off"),
      render: (t) => (
        <button onClick={() => toggle.mutate(t)} aria-label={`Automatic sending for ${t.name}`} title="Switch automatic sending on or off">
          <Badge tone={t.auto_send ? "green" : "grey"}>{t.auto_send ? "On" : "Off"}</Badge>
        </button>
      ),
    },
    {
      key: "actions", label: "", value: () => "",
      render: (t) => (
        <span className="flex justify-end gap-1.5">
          <Button small aria-label={`Edit ${t.name}`} onClick={() => startEdit(t)}>
            <Pencil size={13} />
          </Button>
          <Button small variant="danger" aria-label={`Delete ${t.name}`} onClick={() => setRemoving(t)}>
            <Trash2 size={13} />
          </Button>
        </span>
      ),
    },
  ];

  if (upcoming.isLoading || templates.isLoading) return <Loading />;
  if (upcoming.error || templates.error || !upcoming.data || !templates.data) return <ErrorNote error={upcoming.error ?? templates.error ?? "No data"} />;
  const counts = upcoming.data.counts;

  return (
    <>
      <PageHeader title="Greetings & reminders" hint="Birthday, anniversary and festival wishes, SIP due and ELSS lock-in reminders.">
        <Button variant="primary" onClick={() => run.mutate()} disabled={run.isPending}>
          <Play size={15} /> {run.isPending ? "Running…" : "Run today's greetings now"}
        </Button>
      </PageHeader>
      <SimulatedNotice />
      <ErrorNote error={run.error ?? toggle.error} />
      {run.data && (
        <Card className="mb-5" title={`Today's run · ${fmtDate(run.data.date)}`} action={<Button small onClick={() => run.reset()}>Hide</Button>}>
          <p className="text-sm">
            <span className="font-medium">{run.data.sent}</span> sent, <span className="font-medium">{run.data.already_sent}</span> already sent earlier today
            {run.data.failed ? <>, <span className="font-medium text-loss">{run.data.failed}</span> could not be sent (no address)</> : null}.
          </p>
          <ul className="mt-2 space-y-1 text-sm text-muted">
            {run.data.templates.map((t) => (
              <li key={t.template_id}>
                {t.name}: {t.due ? `${t.due} due today, ${t.sent} sent, ${t.already_sent} already sent` : "nobody due today"}
              </li>
            ))}
            {!run.data.templates.length && <li>No template has automatic sending switched on.</li>}
          </ul>
          <p className="mt-2 text-xs text-muted">Once live, this runs by itself every morning. Running it again the same day never sends a message twice.</p>
        </Card>
      )}

      <StatGrid>
        <Stat label="Birthdays" value={counts.birthday} sub={`next ${upcoming.data.days} days`} />
        <Stat label="Anniversaries" value={counts.anniversary} sub={`next ${upcoming.data.days} days`} />
        <Stat label="SIP instalments due" value={counts.sip_due} sub={`next ${upcoming.data.days} days`} />
        <Stat label="ELSS lock-ins ending" value={counts.maturity} sub={`next ${upcoming.data.days} days`} />
      </StatGrid>

      <Card
        className="mb-5"
        title="Coming up"
        action={
          <div className="w-40">
            <Select aria-label="Period" value={days} onChange={(e) => setDays(e.target.value)}
              options={[{ value: "7", label: "Next 7 days" }, { value: "30", label: "Next 30 days" }, { value: "90", label: "Next 90 days" }, { value: "366", label: "Next 12 months" }]} />
          </div>
        }
      >
        <div className="overflow-x-auto">
          <Tabs tabs={OCCASIONS.map((o) => ({ value: o.value, label: `${o.label} (${counts[o.value] ?? 0})` }))} value={tab} onChange={setTab} />
        </div>
        {tab === "festival" ? (
          upcoming.data.festivals.length ? (
            <ul className="space-y-2 text-sm">
              {upcoming.data.festivals.map((f) => (
                <li key={f.template_id} className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">{f.label}</span>
                  <span className="text-muted">{fmtDate(f.date)}</span>
                  <Badge tone="grey">{inDays(f.days)}</Badge>
                  <span className="text-muted">goes to {f.clients} clients</span>
                </li>
              ))}
            </ul>
          ) : (
            <Empty>No festival greeting falls in this period. Festivals come from the templates below: add one with its date.</Empty>
          )
        ) : (
          <DataTable rows={rows} columns={dueColumns} rowKey={(r, i) => `${r.occasion}-${r.client_id}-${r.date}-${i}`} searchable exportName={`upcoming-${tab}`} pageSize={25} empty="Nobody is due in this period." />
        )}
      </Card>

      <Card
        title="Templates"
        action={
          <Button small variant="primary" onClick={() => startEdit(null)}>
            <Plus size={14} /> New template
          </Button>
        }
      >
        <DataTable rows={templates.data} columns={templateColumns} rowKey={(t) => t.id} empty="No templates yet." />
        <p className="mt-3 text-xs text-muted">
          A template with Automatic on is sent by the daily run to everyone due that day. Merge fields such as {"{{client_name}}"} are filled in for each client.
        </p>
      </Card>

      <Modal title={editing === "new" ? "New template" : "Edit template"} open={editing !== null} onClose={() => setEditing(null)} wide>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <ErrorNote error={save.error} />
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label="Occasion">
              <Select value={form.occasion} onChange={set("occasion")} options={OCCASIONS} />
            </Field>
            <Field label="Name">
              <Input value={form.name} onChange={set("name")} required maxLength={120} />
            </Field>
            <Field label="Channel">
              <Select value={form.channel} onChange={set("channel")} options={CHANNELS} />
            </Field>
          </div>
          <Field label="Subject">
            <Input value={form.subject} onChange={set("subject")} required maxLength={200} />
          </Field>
          <Field label="Message" hint={`You can use ${fieldsFor(form.occasion).map((f) => `{{${f}}}`).join("  ")}`}>
            <Textarea className="min-h-40" value={form.body} onChange={set("body")} required />
          </Field>
          <div className="grid gap-3 sm:grid-cols-3">
            {form.occasion === "festival" && (
              <Field label="Festival date">
                <Input type="date" value={form.festival_date} onChange={set("festival_date")} required />
              </Field>
            )}
            <Field label="Send how many days before" hint="0 sends on the day itself.">
              <Input type="number" min={0} max={60} value={form.days_before} onChange={set("days_before")} />
            </Field>
            <label className="flex items-center gap-2 self-center text-sm">
              <input type="checkbox" checked={form.auto_send} onChange={(e) => setForm((f) => ({ ...f, auto_send: e.target.checked }))} />
              Send automatically
            </label>
          </div>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending}>Save</Button>
          </div>
        </form>
      </Modal>

      <Modal title="Delete template" open={!!removing} onClose={() => setRemoving(null)}>
        <ErrorNote error={remove.error} />
        <p className="text-sm">Delete “{removing?.name}”? Messages already sent from it stay in the delivery report.</p>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setRemoving(null)}>Keep</Button>
          <Button variant="danger" disabled={remove.isPending} onClick={() => removing && remove.mutate(removing.id)}>Delete</Button>
        </div>
      </Modal>

      <Modal title={sending ? `Send to ${sending.client}` : "Send"} open={!!sending} onClose={() => setSending(null)}>
        {sending && sent ? (
          <>
            <p className="mb-2 text-sm">
              <StatusBadge status={sent.status} sample={sent.sample} /> Queued for {sent.to_address}; the delivery report shows when it goes.
            </p>
            <div className="rounded-lg border border-line bg-canvas p-3">
              <div className="mb-1 text-sm font-medium">{sent.subject}</div>
              <Prose>{sent.body ?? ""}</Prose>
            </div>
            <div className="mt-4 flex justify-end">
              <Button onClick={() => setSending(null)}>Close</Button>
            </div>
          </>
        ) : sending && forOccasion(sending.occasion).length === 0 ? (
          <Empty>There is no {occasionLabel(sending.occasion).toLowerCase()} template yet. Add one below first.</Empty>
        ) : sending ? (
          <>
            <ErrorNote error={sendOne.error} />
            <Field label={`${occasionLabel(sending.occasion)} template`}>
              <Select value={pick} onChange={(e) => setPick(e.target.value)} options={forOccasion(sending.occasion).map((t) => ({ value: t.id, label: `${t.name} (${t.channel})` }))} />
            </Field>
            <p className="mt-2 text-xs text-muted">If the automatic run comes to the same message for this client later today, it will skip it rather than send it twice.</p>
            <div className="mt-4 flex justify-end gap-2">
              <Button onClick={() => setSending(null)}>Cancel</Button>
              <Button variant="primary" disabled={!pick || sendOne.isPending} onClick={() => sendOne.mutate()}>
                <Send size={14} /> Send
              </Button>
            </div>
          </>
        ) : null}
      </Modal>
    </>
  );
}
