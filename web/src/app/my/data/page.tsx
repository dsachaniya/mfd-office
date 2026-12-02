"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, FileArchive, Send } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type Kind = "access" | "correction" | "erasure" | "grievance";
type Status = "open" | "in_progress" | "completed" | "rejected" | "withdrawn";
type DataRequest = {
  id: number; kind: Kind; kind_label: string; status: Status; status_label: string; details: string | null; response: string | null;
  client_name: string | null; created_at: string; due_at: string; closed_at: string | null; overdue: boolean;
};
type Export = {
  id: number; status: "queued" | "running" | "ready" | "failed" | "expired"; include_raw: boolean; size: number | null; error: string | null;
  created_at: string; expires_at: string | null; can_download: boolean;
};
type Mine = {
  firm: { name: string; contact_email: string | null; phone: string | null };
  requests: DataRequest[];
  exports: Export[];
  timeline: { request_due_days: number; export_link_hours: number; ledger_hold_years: number };
};

const KINDS: { value: Kind; label: string; hint: string }[] = [
  { value: "access", label: "A copy of my data", hint: "Or download it yourself above, straight away." },
  { value: "correction", label: "Correct my data", hint: "Say what is wrong and what it should be." },
  { value: "erasure", label: "Erase my data", hint: "Your sign-in and personal details are deleted. Records the law makes us keep stay, without your name." },
  { value: "grievance", label: "A complaint about my data", hint: "Tell us what went wrong with how your data was handled." },
];
const STATUS_TONE: Record<Status, "green" | "amber" | "red" | "grey" | "blue"> = {
  open: "blue", in_progress: "amber", completed: "green", rejected: "red", withdrawn: "grey",
};
const KEY = ["data", "mine"];

function size(bytes: number | null): string {
  if (bytes == null) return "";
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** An investor's own data: download a copy, and ask their distributor to correct or erase it. */
export default function MyData() {
  const queryClient = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [raw, setRaw] = useState(false);
  const [kind, setKind] = useState<Kind>("access");
  const [details, setDetails] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const [code, setCode] = useState("");
  const { data, isLoading, error } = useQuery({
    queryKey: KEY,
    queryFn: () => api.get<Mine>("/data/mine"),
    refetchInterval: (q) => ((q.state.data?.exports ?? []).some((e) => e.status === "queued" || e.status === "running") ? 3000 : false),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: KEY });
  const start = useMutation({
    meta: { toast: "We are putting it together. We will email you the link." },
    mutationFn: async () => {
      if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
      return api.post("/data/exports", { scope: "client", include_raw: raw });
    },
    onSuccess: () => { setNeedCode(false); setCode(""); refresh(); },
    onError: (err) => { if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true); },
  });
  const download = useMutation({
    mutationFn: async (id: number) => {
      const { url } = await api.get<{ url: string }>(`/data/exports/${id}/link`);
      window.location.href = url;
    },
  });
  const ask = useMutation({
    meta: { toast: "Request sent" },
    mutationFn: () => api.post("/data/requests", { kind, details }),
    onSuccess: () => { setDetails(""); refresh(); },
  });
  const withdraw = useMutation({
    meta: { toast: "Request withdrawn" },
    mutationFn: (id: number) => api.post(`/data/requests/${id}/withdraw`),
    onSuccess: refresh,
  });

  if (isLoading) return <Loading />;
  if (!data) return <ErrorNote error={error} />;

  const send = async () => {
    if (kind === "erasure") {
      const yes = await confirm({
        title: "Ask to erase your data?",
        message: `Once ${data.firm.name} carries it out, you can no longer sign in and your investments stop showing here. Download a copy first if you want one.`,
        confirmLabel: "Send request",
        danger: true,
      });
      if (!yes) return;
    }
    ask.mutate();
  };
  const chosen = KINDS.find((k) => k.value === kind)!;
  const exports = data.exports.filter((e) => e.status !== "expired").slice(0, 5);

  return (
    <>
      <PageHeader title="My data" hint={`Download a copy of what ${data.firm.name} holds about you, or ask them to correct or erase it.`} />
      <div className="grid items-start gap-4 lg:grid-cols-2">
        <div className="space-y-4">
          <Card title="Download my data">
            <p className="mb-3 text-sm text-muted">
              Your details, folios, transactions, SIPs, goals and other assets (and your family&apos;s, if you are its head) as a ZIP of CSV and JSON
              files that open in any spreadsheet. We email you a link; it works for {data.timeline.export_link_hours} hours.
            </p>
            <label className="mb-3 flex items-start gap-2 text-sm">
              <input type="checkbox" className="mt-1" checked={raw} onChange={(e) => setRaw(e.target.checked)} />
              <span>Include the statements and documents you uploaded</span>
            </label>
            {needCode && (
              <Field label="Code from your authenticator app" className="mb-3">
                <Input inputMode="numeric" autoComplete="one-time-code" maxLength={11} value={code} onChange={(e) => setCode(e.target.value)} autoFocus />
              </Field>
            )}
            <ErrorNote error={start.error ?? download.error} />
            <Button variant="primary" onClick={() => start.mutate()} disabled={start.isPending || (needCode && !code)}>
              <FileArchive size={15} /> {start.isPending ? "Starting…" : "Download my data"}
            </Button>
            {exports.length > 0 && (
              <ul className="mt-4 divide-y divide-line text-sm">
                {exports.map((e) => (
                  <li key={e.id} className="flex items-center justify-between gap-3 py-2.5">
                    <div>
                      <div>{fmtDate(e.created_at)} {size(e.size) && <span className="text-muted">· {size(e.size)}</span>}</div>
                      {e.status === "failed" && <div className="text-xs text-loss">{e.error}</div>}
                      {e.can_download && e.expires_at && <div className="text-xs text-muted">Link works until {new Date(e.expires_at).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" })}</div>}
                    </div>
                    {e.can_download ? (
                      <Button small onClick={() => download.mutate(e.id)} disabled={download.isPending}><Download size={13} /> Download</Button>
                    ) : (
                      <Badge tone={e.status === "failed" ? "red" : "amber"}>{e.status === "failed" ? "failed" : "being made"}</Badge>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </Card>
          <Card title="Ask about your data">
            <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); send(); }}>
              <Field label="I would like" hint={chosen.hint}>
                <Select value={kind} onChange={(e) => setKind(e.target.value as Kind)} options={KINDS} />
              </Field>
              <Field label="Details" hint="Optional.">
                <Textarea value={details} maxLength={4000} onChange={(e) => setDetails(e.target.value)} />
              </Field>
              <ErrorNote error={ask.error} />
              <Button variant="primary" type="submit" disabled={ask.isPending}><Send size={14} /> {ask.isPending ? "Sending…" : "Send request"}</Button>
              <p className="text-xs text-muted">
                {data.firm.name} must answer within {data.timeline.request_due_days} days.
                {data.firm.contact_email ? ` You can also write to ${data.firm.contact_email}.` : ""}
              </p>
            </form>
          </Card>
        </div>
        <Card title="Your requests">
          <ErrorNote error={withdraw.error} />
          {data.requests.length === 0 ? (
            <Empty>You have not made any requests.</Empty>
          ) : (
            <ul className="divide-y divide-line">
              {data.requests.map((r) => (
                <li key={r.id} className="space-y-1.5 py-3 first:pt-0 last:pb-0">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-sm font-medium">{r.kind_label}</span>
                    <Badge tone={STATUS_TONE[r.status]}>{r.status_label}</Badge>
                  </div>
                  <p className="text-xs text-muted">
                    Made {fmtDate(r.created_at)}
                    {r.status === "open" || r.status === "in_progress" ? ` · answer due by ${fmtDate(r.due_at)}` : r.closed_at ? ` · closed ${fmtDate(r.closed_at)}` : ""}
                  </p>
                  {r.details && <p className="whitespace-pre-wrap text-sm text-muted">{r.details}</p>}
                  {r.response && <p className="whitespace-pre-wrap rounded-xl bg-surface-2 px-3 py-2 text-sm">{r.response}</p>}
                  {(r.status === "open" || r.status === "in_progress") && (
                    <Button small variant="ghost" onClick={() => withdraw.mutate(r.id)} disabled={withdraw.isPending}>Withdraw</Button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
      {dialog}
    </>
  );
}
