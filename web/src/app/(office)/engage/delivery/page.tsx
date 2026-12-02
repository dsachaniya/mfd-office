"use client";

import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, pct, titleCase } from "@/lib/format";
import { type MessageRow, Prose, SimulatedNotice, type Stats, StatusBadge } from "../shared";

type CampaignLine = Stats & { id: number; name: string; channel: string; sent_at: string | null; status: string; sample: boolean };
type Report = {
  totals: Record<string, number>; summary: Stats; matching: number; rows: MessageRow[]; campaigns: CampaignLine[]; simulated: boolean;
  mail_mode: string;
};
// the statuses each mode can produce; others are offered only when some message has them
const LIVE_STATUSES = ["queued", "sent", "delivered", "opened", "bounced", "complained", "suppressed", "failed"];
const MOCK_STATUSES = ["queued", "simulated", "suppressed", "failed"];
const KINDS = ["campaign", "greeting", "reminder", "report"];

const nameColumn: Column<CampaignLine> = {
  key: "name", label: "Campaign",
  render: (c) => (
    <span className="flex flex-wrap items-center gap-1.5">
      <span className="font-medium">{c.name}</span>
      {c.sample && <Badge tone="amber">Sample</Badge>}
      {c.status === "sending" && <StatusBadge status="sending" />}
    </span>
  ),
};
const notSent = (c: Stats) => c.failed + c.suppressed;

const liveColumns: Column<CampaignLine>[] = [
  nameColumn,
  { key: "sent_at", label: "Sent on", render: (c) => fmtDate(c.sent_at) },
  { key: "recipients", label: "Recipients", align: "right", total: true },
  { key: "queued", label: "Waiting", align: "right", total: true },
  { key: "sent", label: "Sent", align: "right", total: true },
  { key: "delivered", label: "Delivered", align: "right", total: true },
  { key: "opened", label: "Opened", align: "right", total: true },
  { key: "bounced", label: "Bounced", align: "right", total: true },
  { key: "not_sent", label: "Not sent", align: "right", total: true, value: notSent },
  { key: "delivery_rate", label: "Delivery rate", align: "right", render: (c) => pct(c.delivery_rate, 1) },
  { key: "open_rate", label: "Open rate", align: "right", render: (c) => pct(c.open_rate, 1) },
  { key: "bounce_rate", label: "Bounce rate", align: "right", render: (c) => pct(c.bounce_rate, 1) },
];
// while mail is simulated nothing is delivered, so only what was recorded is counted
const mockColumns: Column<CampaignLine>[] = [
  nameColumn,
  { key: "sent_at", label: "Sent on", render: (c) => fmtDate(c.sent_at) },
  { key: "recipients", label: "Recipients", align: "right", total: true },
  { key: "queued", label: "Waiting", align: "right", total: true },
  { key: "simulated", label: "Simulated", align: "right", total: true },
  { key: "not_sent", label: "Not sent", align: "right", total: true, value: notSent },
];

function Delivery() {
  const params = useSearchParams();
  const [campaign, setCampaign] = useState(params.get("campaign") ?? "");
  const [kind, setKind] = useState("");
  const [status, setStatus] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [reading, setReading] = useState<number | null>(null);

  const { data, error, isLoading } = useQuery({
    queryKey: ["engage", "delivery", campaign, kind, status, from, to],
    queryFn: () => api.get<Report>("/engage/delivery", { campaign_id: campaign, kind, status, date_from: from, date_to: to }),
    placeholderData: (prev) => prev,
    // while anything waits for the background sender, look again every few seconds
    refetchInterval: (q) => ((q.state.data?.summary.queued ?? 0) > 0 ? 4000 : false),
  });
  const { data: message } = useQuery({
    queryKey: ["engage", "message", reading],
    queryFn: () => api.get<MessageRow>(`/engage/messages/${reading}`),
    enabled: reading !== null,
  });

  const columns: Column<MessageRow>[] = [
    { key: "when", label: "Date", value: (m) => m.sent_at ?? m.created_at, render: (m) => fmtDate(m.sent_at ?? m.created_at) },
    { key: "client", label: "Client", render: (m) => <span className="font-medium">{m.client ?? "–"}</span> },
    { key: "kind", label: "Type", render: (m) => titleCase(m.kind) },
    { key: "campaign", label: "Campaign" },
    { key: "channel", label: "Channel", render: (m) => titleCase(m.channel) },
    { key: "to_address", label: "To" },
    { key: "subject", label: "Subject" },
    { key: "status", label: "Status", render: (m) => <StatusBadge status={m.status} sample={m.sample} /> },
    { key: "error", label: "Reason" },
  ];

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const s = data.summary;
  const statuses = [...new Set([...(data.simulated ? MOCK_STATUSES : LIVE_STATUSES), ...Object.keys(data.totals).filter((k) => k !== "all" && data.totals[k] > 0)])];
  const clear = () => {
    setCampaign("");
    setKind("");
    setStatus("");
    setFrom("");
    setTo("");
  };

  return (
    <>
      <PageHeader title="Delivery report" hint="Every message recorded for a client, and how each campaign did." />
      <SimulatedNotice />
      {data.simulated ? (
        <StatGrid>
          <Stat label="Messages" value={s.recipients} sub={s.queued ? `${s.queued} waiting to go` : "all recorded"} />
          <Stat label="Simulated" value={s.simulated} sub="recorded, not sent" />
          <Stat label="Not sent" value={s.failed + s.suppressed} sub={`${s.failed} failed, ${s.suppressed} unsubscribed or bounced earlier`} tone={s.failed + s.suppressed ? "text-loss" : undefined} />
          <Stat label="Delivered" value="–" sub="needs a connected provider" />
        </StatGrid>
      ) : (
        <StatGrid>
          <Stat label="Messages" value={s.recipients} sub={s.queued ? `${s.sent} sent, ${s.queued} waiting` : `${s.sent} sent`} />
          <Stat label="Delivered" value={s.delivered} sub={`${pct(s.delivery_rate, 1)} of sent`} />
          <Stat label="Opened" value={s.opened} sub={`${pct(s.open_rate, 1)} of delivered`} />
          <Stat
            label="Bounced or not sent"
            value={s.bounced + s.complained + s.failed + s.suppressed}
            sub={`${s.bounced} bounced, ${s.complained} marked spam, ${s.failed + s.suppressed} not sent`}
            tone={s.bounced + s.complained + s.failed + s.suppressed ? "text-loss" : undefined}
          />
        </StatGrid>
      )}

      <Card title="By campaign" className="mb-5">
        <DataTable rows={data.campaigns} columns={data.simulated ? mockColumns : liveColumns} rowKey={(c) => c.id} onRowClick={(c) => setCampaign(String(c.id))} empty="No campaign has been sent yet." exportName="campaign-delivery" />
        <p className="mt-2 text-xs text-muted">
          {data.simulated
            ? "Delivered, opened and bounced counts come from the email provider once one is connected. A campaign marked Sample is a seeded example: nothing in it was sent."
            : "Delivered, opened, bounced and spam reports come from the email provider as it sends them. Bounced, spam-reporting and unsubscribed addresses are kept off later mail."}
        </p>
      </Card>

      <Card title="Messages">
        <div className="no-print mb-3 grid gap-2 sm:grid-cols-3 lg:grid-cols-6">
          <Field label="Campaign">
            <Select value={campaign} onChange={(e) => setCampaign(e.target.value)} options={[{ value: "", label: "All" }, ...data.campaigns.map((c) => ({ value: c.id, label: c.name }))]} />
          </Field>
          <Field label="Type">
            <Select value={kind} onChange={(e) => setKind(e.target.value)} options={[{ value: "", label: "All" }, ...KINDS.map((k) => ({ value: k, label: titleCase(k) }))]} />
          </Field>
          <Field label="Status">
            <Select value={status} onChange={(e) => setStatus(e.target.value)} options={[{ value: "", label: "All" }, ...statuses.map((k) => ({ value: k, label: `${titleCase(k)} (${data.totals[k] ?? 0})` }))]} />
          </Field>
          <Field label="From">
            <Input type="date" value={from} onChange={(e) => setFrom(e.target.value)} />
          </Field>
          <Field label="To">
            <Input type="date" value={to} onChange={(e) => setTo(e.target.value)} />
          </Field>
          <div className="flex items-end">
            <Button onClick={clear} disabled={!campaign && !kind && !status && !from && !to}>Clear filters</Button>
          </div>
        </div>
        <DataTable rows={data.rows} columns={columns} rowKey={(m) => m.id} searchable exportName="delivery-report" pageSize={50} onRowClick={(m) => setReading(m.id)} empty="No message matches these filters." />
        {data.matching > data.rows.length && <p className="mt-2 text-xs text-muted">Showing the latest {data.rows.length} of {data.matching}. Narrow the filters to see the rest.</p>}
      </Card>

      <Modal title="Message" open={reading !== null} onClose={() => setReading(null)} wide>
        {!message || message.id !== reading ? (
          <Loading />
        ) : (
          <>
            <div className="mb-2 flex flex-wrap items-center gap-2 text-sm">
              <StatusBadge status={message.status} sample={message.sample} />
              <span>{message.client ?? "–"}</span>
              <span className="text-muted">{message.to_address ?? "no address"}</span>
              <span className="text-muted">{fmtDate(message.sent_at ?? message.created_at)}</span>
            </div>
            {message.error && <p className="mb-2 text-sm text-loss">{message.error}</p>}
            <div className="rounded-lg border border-line bg-canvas p-3">
              <div className="mb-1 font-medium">{message.subject}</div>
              {message.body ? <Prose>{message.body}</Prose> : <p className="text-sm text-muted">The text of this message was not kept.</p>}
            </div>
          </>
        )}
      </Modal>
    </>
  );
}

export default function DeliveryPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Delivery />
    </Suspense>
  );
}
