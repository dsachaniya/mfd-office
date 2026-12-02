"use client";

import { useQuery } from "@tanstack/react-query";
import { Badge, Notice } from "@/components/ui";
import { api } from "@/lib/api";

export type Article = { id: number; category: string; title: string; summary: string | null; shipped: boolean; created_at: string; body?: string };
export type Template = {
  id: number; occasion: string; name: string; channel: string; subject: string; body: string; auto_send: boolean;
  days_before: number; festival_date: string | null; kind: string; fields: string[];
};
/** Counts for a set of messages. `sent` is what a real provider accepted; `simulated` what the mock recorded. */
export type Stats = {
  recipients: number; queued: number; simulated: number; sent: number; delivered: number; opened: number; bounced: number;
  complained: number; suppressed: number; failed: number;
  delivery_rate: number | null; open_rate: number | null; bounce_rate: number | null;
};
export type Audience = { all: true } | { client_ids: number[] } | { city: string } | { family_id: number } | { arn_id: number } | { sip: "with" | "without" };
export type Campaign = {
  id: number; name: string; subject: string; body: string; channel: string; audience: Audience; audience_label: string;
  article_id: number | null; status: string; created_at: string; sent_at: string | null; stats: Stats | null;
  /** a seeded example campaign; flagged (and its messages shown as simulated) only while mail is simulated */
  sample: boolean;
};
export type Preview = {
  recipients: number; reachable: number; no_address: number; audience_label: string;
  sample: { client_id: number; client: string; to: string | null; subject: string; body: string } | null;
};
export type MessageRow = {
  id: number; campaign_id: number | null; campaign: string | null; client_id: number | null; client: string | null; kind: string;
  channel: string; to_address: string | null; subject: string; status: string; error: string | null; created_at: string;
  sent_at: string | null; body?: string | null; sample?: boolean;
};
export type MailStatus = {
  mail_mode: string; simulated: boolean; provider: string; from_domain: string;
  channels: { name: string; label: string; simulated: boolean }[];
};

export const CHANNELS = [
  { value: "email", label: "Email" },
  { value: "sms", label: "SMS" },
  { value: "whatsapp", label: "WhatsApp" },
];
export const OCCASIONS: { value: string; label: string }[] = [
  { value: "birthday", label: "Birthday" },
  { value: "anniversary", label: "Anniversary" },
  { value: "festival", label: "Festival" },
  { value: "sip_due", label: "SIP due" },
  { value: "maturity", label: "ELSS lock-in ending" },
];
export const occasionLabel = (o: string) => OCCASIONS.find((x) => x.value === o)?.label ?? o;

/** How mail is sent right now (MAIL_MODE), and which channels are only simulated. */
export function useMailStatus() {
  return useQuery({ queryKey: ["engage", "status"], queryFn: () => api.get<MailStatus>("/engage/status"), staleTime: 600_000 });
}

/** Says plainly what is simulated: everything while mail is mocked, else only the channels with no provider. */
export function SimulatedNotice() {
  const { data } = useMailStatus();
  if (!data) return null;
  if (data.simulated)
    return (
      <Notice>
        Simulated sending: no email provider is connected, so nothing leaves this office. Each message is recorded as simulated, never
        as delivered. Campaigns marked Sample are seeded examples, and nothing in them was sent.
      </Notice>
    );
  const mock = data.channels.filter((c) => c.simulated).map((c) => c.label);
  if (!mock.length) return null;
  return (
    <Notice>
      {mock.join(" and ")} {mock.length === 1 ? "is" : "are"} not connected yet: those messages are recorded as simulated and not sent. Email
      goes out through {data.provider}.
    </Notice>
  );
}

const STATUS_LABEL: Record<string, string> = { suppressed: "not sent", complained: "marked spam" };
const STATUS_TONE: Record<string, "green" | "red" | "amber" | "blue" | "grey"> = {
  simulated: "grey", suppressed: "grey", complained: "red", sending: "amber",
};

/** A message or campaign status; sample data says so in the pill. */
export function StatusBadge({ status, sample }: { status: string; sample?: boolean }) {
  const label = STATUS_LABEL[status] ?? status;
  if (sample) return <Badge tone="amber">{`${label} · sample`}</Badge>;
  return <Badge tone={STATUS_TONE[status]}>{label}</Badge>;
}

/** Text typed by people, shown as text with its line breaks. */
export function Prose({ children, className }: { children: string; className?: string }) {
  return <div className={`whitespace-pre-wrap break-words text-sm leading-relaxed ${className ?? ""}`}>{children}</div>;
}
