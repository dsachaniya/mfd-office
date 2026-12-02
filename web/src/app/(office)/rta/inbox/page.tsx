"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Check, Copy, ExternalLink, FlaskConical, Inbox, PlugZap, RefreshCw, RotateCw, Save, Trash2, Unlock } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { ConfirmModal, useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Notice, PageHeader, Select, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type Imap = {
  enabled: boolean; host: string | null; port: number; user: string | null; password_set: boolean; folder: string;
  sender_filter: string | null; processed_action: "label" | "move" | "none"; processed_folder: string;
  last_polled_at: string | null; last_error: string | null; last_uid: number;
};
type Overview = {
  address: string; address_created_at: string; previous: { address: string; accept_until: string }[]; domain: string;
  provider: string; simulated: boolean; imap_simulated: boolean; grace_days: number;
  senders: { builtin: string[]; extra: string[] }; imap: Imap; counts: Record<string, number>; can_edit: boolean;
  two_step_on: boolean;
};
type Attachment = {
  id: number; filename: string; content_type: string | null; size: number; status: string; detail: string | null;
  upload_id: number | null; stored_file_id: number | null;
};
type Message = {
  id: number; channel: "webhook" | "imap" | "test"; provider: string | null; recipient: string | null; from: string | null;
  subject: string | null; message_id: string | null; sent_at: string | null; received_at: string; spf: string | null;
  dkim: string | null; dmarc: string | null; status: string; reason: string | null; confirm_link: string | null;
  confirm_code: string | null; released_at: string | null; processed_at: string | null; job: { id: number; status: string } | null;
  stuck: boolean; attachments: Attachment[];
};
type CheckResult = { ok: boolean; message: string; simulated: boolean };

const STATUS: Record<string, [string, "green" | "amber" | "red" | "grey" | "blue"]> = {
  received: ["waiting", "amber"], processing: ["reading", "blue"], imported: ["imported", "green"], partial: ["partly imported", "amber"],
  failed: ["failed", "red"], held: ["held", "amber"], no_files: ["no files", "grey"], confirm_forwarding: ["confirm forwarding", "blue"],
  dismissed: ["dismissed", "grey"], tested: ["test read", "blue"],
  // attachments
  queued: ["waiting", "amber"], duplicate: ["already imported", "green"], skipped: ["left out", "grey"],
};
const CHANNEL: Record<string, string> = { webhook: "Forwarded", imap: "Mailbox (IMAP)", test: "Test" };
const RUNNING = ["received", "processing"];
const READ_AGAIN = ["failed", "partial"];
const working = (m: Message) => RUNNING.includes(m.status) && !m.stuck;

function StatusBadge({ status }: { status: string }) {
  const [word, tone] = STATUS[status] ?? [status, "grey"];
  return <Badge tone={tone}>{word}</Badge>;
}

function CheckBadge({ label, value }: { label: string; value: string | null }) {
  const v = value ?? "none";
  return <Badge tone={v === "pass" ? "green" : v === "none" ? "grey" : "red"}>{`${label} ${v}`}</Badge>;
}

const FILTERS = [
  { value: "all", label: "All" },
  { value: "held", label: "Held" },
  { value: "imported", label: "Imported" },
  { value: "problems", label: "Problems" },
] as const;
type Filter = (typeof FILTERS)[number]["value"];

function matches(m: Message, f: Filter) {
  if (f === "all") return true;
  if (f === "held") return m.status === "held";
  if (f === "imported") return m.status === "imported" || m.status === "partial";
  return m.status === "failed" || m.status === "partial" || m.status === "no_files" || m.stuck;
}

// ---------------------------------------------------------------- the address

function AddressCard({ o }: { o: Overview }) {
  const queryClient = useQueryClient();
  const [copied, setCopied] = useState(false);
  const [asking, setAsking] = useState(false);
  const rotate = useMutation({
    mutationFn: () => api.post<{ address: string }>("/inbound/address/rotate"),
    onSuccess: () => {
      setAsking(false);
      queryClient.invalidateQueries({ queryKey: ["inbound"] });
    },
    meta: { toast: "New address made" },
  });
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(o.address);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };
  return (
    <Card title="Your inbound address">
      <p className="mb-3 text-sm text-muted">Forward registrar mail to this address and its files are imported on their own. It belongs to your firm only.</p>
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
        <code className="num min-w-0 flex-1 break-all rounded-xl border border-line bg-surface-2 px-3 py-2 text-sm">{o.address}</code>
        <Button onClick={copy}>{copied ? <Check size={15} /> : <Copy size={15} />} {copied ? "Copied" : "Copy"}</Button>
      </div>
      {o.previous.length > 0 && (
        <p className="mt-2 text-xs text-muted">
          Still accepted for a while: {o.previous.map((p) => `${p.address} (until ${fmtDate(p.accept_until)})`).join(", ")}.
        </p>
      )}
      {o.can_edit && (
        <div className="mt-3">
          <Button small onClick={() => setAsking(true)}><RefreshCw size={13} /> Make a new address</Button>
        </div>
      )}
      <ConfirmModal
        title="Make a new inbound address?"
        open={asking}
        onClose={() => setAsking(false)}
        onConfirm={() => rotate.mutate()}
        busy={rotate.isPending}
        confirmLabel="Make a new address"
        cancelLabel="Keep this one"
        message={
          <div className="space-y-3">
            <p>
              Do this if the address got into the wrong hands. The current one keeps working for {o.grace_days} days, then mail to it is dropped.
              Change your forwarding rule to the new address before then.
            </p>
            <ErrorNote error={rotate.error} />
          </div>
        }
      />
    </Card>
  );
}

function TestCard({ o }: { o: Overview }) {
  const queryClient = useQueryClient();
  const send = useMutation({
    mutationFn: () => api.post<{ message_id: number; job_id: number }>("/inbound/test"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["inbound"] }),
    meta: { toast: "Test mail sent" },
  });
  const counts = o.counts;
  return (
    <Card title="Send a test">
      <p className="mb-3 text-sm text-muted">
        Puts a made-up CAMS mail with a WBR2 file (zipped with your saved CAMS password, if you have one) through the same path as real mail.
        It is read up to the import, which is skipped, so nothing is added to your books.
      </p>
      <ErrorNote error={send.error} />
      <Button variant="primary" onClick={() => send.mutate()} disabled={send.isPending}>
        <FlaskConical size={15} /> {send.isPending ? "Sending…" : "Send test mail"}
      </Button>
      <div className="mt-4 flex flex-wrap gap-x-5 gap-y-1 text-sm">
        <span><span className="num font-semibold">{(counts.imported ?? 0) + (counts.partial ?? 0)}</span> <span className="text-muted">imported</span></span>
        <span><span className="num font-semibold">{counts.held ?? 0}</span> <span className="text-muted">held</span></span>
        <span><span className="num font-semibold">{counts.failed ?? 0}</span> <span className="text-muted">failed</span></span>
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------- forwarding confirmations

function Confirmations({ rows }: { rows: Message[] }) {
  const queryClient = useQueryClient();
  const done = useMutation({
    mutationFn: (id: number) => api.post(`/inbound/messages/${id}/dismiss`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["inbound"] }),
  });
  if (!rows.length) return null;
  return (
    <div className="mb-5 space-y-3">
      {rows.map((m) => (
        <div key={m.id} className="rounded-2xl border border-sky-500/30 bg-sky-500/8 p-4 text-sm">
          <div className="mb-1 font-semibold">Confirm forwarding to this address</div>
          <p className="text-muted">{m.reason}</p>
          <p className="mt-1 text-xs text-muted">“{m.subject}” · {fmtDate(m.received_at)}</p>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            {m.confirm_link && (
              <a href={m.confirm_link} target="_blank" rel="noopener noreferrer"
                className="inline-flex h-9 items-center gap-1.5 rounded-xl bg-brand px-3.5 text-sm font-medium text-white hover:brightness-110">
                <ExternalLink size={14} /> Open the confirm link
              </a>
            )}
            {m.confirm_code && <span className="text-sm">Code: <span className="num font-semibold tracking-wider">{m.confirm_code}</span></span>}
            <Button small onClick={() => done.mutate(m.id)} disabled={done.isPending}><Check size={13} /> Done</Button>
          </div>
          <p className="mt-2 text-xs text-muted">Only open it if you asked your mail service to forward to this address. We never open it for you.</p>
        </div>
      ))}
      <ErrorNote error={done.error} />
    </div>
  );
}

// ---------------------------------------------------------------- the log

function Attachments({ m }: { m: Message }) {
  if (!m.attachments.length) return <span className="text-muted">{working(m) ? "…" : "none"}</span>;
  return (
    <ul className="space-y-1.5">
      {m.attachments.map((a) => (
        <li key={a.id} className="text-sm">
          <span className="flex flex-wrap items-center gap-1.5">
            <span className="break-all font-medium">{a.filename}</span> <StatusBadge status={a.status} />
            {a.upload_id && <Link className="text-xs text-brand hover:underline" href={`/rta/uploads/${a.upload_id}`}>see the import</Link>}
          </span>
          {a.detail && <span className="block text-xs text-muted">{a.detail}</span>}
        </li>
      ))}
    </ul>
  );
}

function MessageLog({ o, rows }: { o: Overview; rows: Message[] }) {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<Filter>("all");
  const [releasing, setReleasing] = useState<Message | null>(null);
  const [allowSender, setAllowSender] = useState(false);
  const { confirm, dialog } = useConfirm();
  const release = useMutation({
    mutationFn: ({ id, allow }: { id: number; allow: boolean }) => api.post(`/inbound/messages/${id}/release`, { allow_sender: allow }),
    onSuccess: () => {
      setReleasing(null);
      queryClient.invalidateQueries({ queryKey: ["inbound"] });
    },
    meta: { toast: "Released: reading it now" },
  });
  const dismiss = useMutation({
    mutationFn: (id: number) => api.post(`/inbound/messages/${id}/dismiss`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["inbound"] }),
    meta: { toast: "Dismissed" },
  });
  const retry = useMutation({
    mutationFn: (id: number) => api.post(`/inbound/messages/${id}/retry`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["inbound"] }),
    meta: { toast: "Reading it again" },
  });
  const askDismiss = async (m: Message) => {
    if (await confirm({ title: "Dismiss this mail?", message: "It stays in the log as dismissed and nothing more in it is imported.", confirmLabel: "Dismiss" })) {
      dismiss.mutate(m.id);
    }
  };
  const dismissButton = (m: Message) => (
    <Button small variant="ghost" aria-label="Dismiss" onClick={() => askDismiss(m)}><Trash2 size={13} /></Button>
  );

  const columns: Column<Message>[] = [
    { key: "received_at", label: "Came in", render: (m) => <span className="whitespace-nowrap">{fmtDate(m.received_at)}</span>, mobile: "detail" },
    { key: "subject", label: "Mail", mobile: "title", value: (m) => m.subject ?? "",
      render: (m) => (
        <>
          <div className="font-medium">{m.subject || "(no subject)"}</div>
          <div className="break-all text-xs text-muted">{m.from ?? "unknown sender"} · {CHANNEL[m.channel] ?? m.channel}</div>
          {m.reason && m.status !== "confirm_forwarding" && <div className="mt-1 text-xs text-muted">{m.reason}</div>}
        </>
      ) },
    { key: "checks", label: "Sender checks", value: (m) => `${m.spf} ${m.dkim}`,
      render: (m) => (m.channel === "test" ? <span className="text-xs text-muted">test</span> : (
        <span className="flex flex-wrap gap-1"><CheckBadge label="SPF" value={m.spf} /><CheckBadge label="DKIM" value={m.dkim} /></span>
      )) },
    { key: "attachments", label: "Files", value: (m) => m.attachments.length, render: (m) => <Attachments m={m} /> },
    { key: "status", label: "Status", mobile: "value",
      render: (m) => (m.stuck ? <Badge tone="red">stuck</Badge> : <StatusBadge status={m.status} />) },
    { key: "actions", label: "", mobile: "detail", value: () => "",
      render: (m) => {
        if (m.status === "held") {
          return (
            <span className="flex justify-end gap-1">
              <Button small onClick={() => { setAllowSender(false); setReleasing(m); }}><Unlock size={13} /> Release</Button>
              {dismissButton(m)}
            </span>
          );
        }
        if (READ_AGAIN.includes(m.status) || m.stuck) {
          return (
            <span className="flex justify-end gap-1">
              <Button small onClick={() => retry.mutate(m.id)} disabled={retry.isPending}><RotateCw size={13} /> Read again</Button>
              {m.status !== "partial" && dismissButton(m)}
            </span>
          );
        }
        return null;
      } },
  ];

  const shown = rows.filter((m) => matches(m, filter) && m.status !== "confirm_forwarding");
  return (
    <section className="mb-6">
      <h2 className="mb-2 text-base font-semibold">Inbox log</h2>
      <Tabs tabs={FILTERS.map((f) => ({ value: f.value, label: f.label }))} value={filter} onChange={setFilter} />
      <ErrorNote error={dismiss.error ?? retry.error} />
      <DataTable rows={shown} columns={columns} rowKey={(m) => m.id}
        empty={o.simulated ? "No mail yet. Send a test to see how it works." : "No mail yet. Set up forwarding (below) and registrar mail shows up here."} />
      {dialog}
      <ConfirmModal
        title="Release this mail?"
        open={!!releasing}
        onClose={() => setReleasing(null)}
        onConfirm={() => releasing && release.mutate({ id: releasing.id, allow: allowSender })}
        busy={release.isPending}
        confirmLabel="Release and import"
        cancelLabel="Keep it held"
        message={
          <div className="space-y-3">
            <p>
              Its files are read and imported as if it came from a registrar. Only do this if you know who sent “{releasing?.subject}”
              ({releasing?.from}).
            </p>
            {o.can_edit && (
              <label className="flex items-center gap-2 text-ink">
                <input type="checkbox" checked={allowSender} onChange={(e) => setAllowSender(e.target.checked)} />
                Also allow mail from {releasing?.from} from now on
              </label>
            )}
            <ErrorNote error={release.error} />
          </div>
        }
      />
    </section>
  );
}

// ---------------------------------------------------------------- senders

function SendersCard({ o }: { o: Overview }) {
  const queryClient = useQueryClient();
  const [text, setText] = useState(o.senders.extra.join("\n"));
  const save = useMutation({
    mutationFn: () => api.put("/inbound/senders", { extra: text.split(/[\s,]+/).filter(Boolean) }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["inbound"] }),
    meta: { toast: "Senders saved" },
  });
  return (
    <Card title="Allowed senders">
      <p className="mb-3 text-sm text-muted">
        Only mail from these senders is imported, and only when we can prove it really came from them: by checking the sender’s mail signature
        (DKIM) ourselves, or by what the receiving mail server checked. Anything else is held here for you to look at.
      </p>
      <div className="mb-3 flex flex-wrap gap-1.5">
        {o.senders.builtin.map((s) => <Badge key={s} tone="green">{s}</Badge>)}
      </div>
      {o.can_edit ? (
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
          <Field label="Your additions" hint="One per line: a domain (mail.example.in) or an address (ops@example.in).">
            <Textarea value={text} onChange={(e) => setText(e.target.value)} rows={3} />
          </Field>
          <ErrorNote error={save.error} />
          <Button type="submit" disabled={save.isPending}><Save size={15} /> {save.isPending ? "Saving…" : "Save senders"}</Button>
        </form>
      ) : (
        <p className="text-sm">{o.senders.extra.length ? o.senders.extra.join(", ") : "No additions."}</p>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- IMAP

function ImapCard({ o }: { o: Overview }) {
  const queryClient = useQueryClient();
  const i = o.imap;
  const [form, setForm] = useState({
    enabled: i.enabled || !i.host, host: i.host ?? "", port: String(i.port || 993), user: i.user ?? "", password: "", folder: i.folder || "INBOX",
    sender_filter: i.sender_filter ?? "", processed_action: i.processed_action, processed_folder: i.processed_folder,
  });
  const [checked, setChecked] = useState<CheckResult | null>(null);
  const [removing, setRemoving] = useState(false);
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  // the saved app password goes only to the server and user it was given for
  const moved = !!i.host && (form.host.trim().toLowerCase() !== i.host || Number(form.port) !== i.port || form.user.trim() !== (i.user ?? ""));
  const needPassword = !i.password_set || moved;
  const confirmed = async () => {
    if (needCode) {
      await api.post("/auth/mfa/confirm", { otp: code });
      setNeedCode(false);
      setCode("");
    }
  };
  const askCode = (err: unknown) => {
    if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
  };
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
    setForm({ ...form, [k]: e.target.type === "checkbox" ? (e.target as HTMLInputElement).checked : e.target.value });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["inbound"] });
  const save = useMutation({
    mutationFn: async () => {
      await confirmed();
      return api.put<Imap>("/inbound/imap", { ...form, port: Number(form.port) || 993, password: form.password || null,
        sender_filter: form.sender_filter || null });
    },
    onSuccess: refresh,
    onError: askCode,
    meta: { toast: "Mailbox saved" },
  });
  const check = useMutation({
    mutationFn: async () => {
      await confirmed();
      return api.post<CheckResult>("/inbound/imap/check");
    },
    onSuccess: setChecked,
    onError: askCode,
  });
  const poll = useMutation({ mutationFn: () => api.post("/inbound/imap/poll"), onSuccess: refresh, meta: { toast: "Checking the mailbox now" } });
  const remove = useMutation({
    mutationFn: async () => {
      await confirmed();
      return api.del("/inbound/imap");
    },
    onSuccess: () => { setRemoving(false); refresh(); },
    onError: askCode,
    meta: { toast: "Mailbox removed" },
  });
  const canChange = o.can_edit && o.two_step_on;

  return (
    <Card title="Or: read a mailbox you own (IMAP)">
      <p className="mb-3 text-sm text-muted">
        Instead of forwarding, we can look in the mailbox registrar mail goes to, every 15 minutes. Only mail from the allowed senders is opened;
        the rest of your mailbox is never read. Use an app password, not your normal one.
      </p>
      {o.imap_simulated && <Notice>IMAP is simulated here: no real mail server is contacted, so a check always succeeds and finds no mail.</Notice>}
      {o.can_edit && !o.two_step_on && (
        <p className="mb-3 text-sm text-muted">
          Turn on two-step verification in your account to connect or change a mailbox. The app password opens your whole mailbox, so you are
          asked for a code each time.
        </p>
      )}
      {canChange ? (
        <form className="grid gap-3 sm:grid-cols-2" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
          <Field label="Server" hint="For Gmail: imap.gmail.com. For Outlook: outlook.office365.com.">
            <Input value={form.host} onChange={set("host")} required maxLength={200} placeholder="imap.gmail.com" />
          </Field>
          <Field label="Port" hint="993 (TLS) or 143 (STARTTLS).">
            <Input value={form.port} onChange={set("port")} inputMode="numeric" maxLength={5} />
          </Field>
          <Field label="User name"><Input value={form.user} onChange={set("user")} required maxLength={200} autoComplete="off" /></Field>
          <Field label="App password"
            hint={!i.password_set ? "Kept encrypted and never shown again."
              : moved ? "Type it again: the server, port or user name changed." : "Saved and encrypted. Leave empty to keep it."}>
            <Input type="password" value={form.password} onChange={set("password")} maxLength={300} autoComplete="new-password"
              required={needPassword} placeholder={needPassword ? "" : "••••••••"} />
          </Field>
          <Field label="Folder"><Input value={form.folder} onChange={set("folder")} maxLength={200} /></Field>
          <Field label="Only mail from" hint="Optional. Empty uses the allowed senders.">
            <Input value={form.sender_filter} onChange={set("sender_filter")} maxLength={300} placeholder="camsonline.com kfintech.com" />
          </Field>
          <Field label="After a mail is imported">
            <Select aria-label="After a mail is imported" value={form.processed_action} onChange={set("processed_action")}
              options={[{ value: "label", label: "Label it" }, { value: "move", label: "Move it to a folder" }, { value: "none", label: "Leave it" }]} />
          </Field>
          <Field label={form.processed_action === "move" ? "Folder to move to" : "Label"}>
            <Input value={form.processed_folder} onChange={set("processed_folder")} maxLength={200} disabled={form.processed_action === "none"} />
          </Field>
          <label className="flex items-center gap-2 text-sm sm:col-span-2">
            <input type="checkbox" checked={form.enabled} onChange={set("enabled")} /> Check this mailbox every 15 minutes
          </label>
          {needCode && (
            <div className="sm:col-span-2">
              <Field label="Code from your authenticator app, to confirm it is you">
                <Input inputMode="numeric" autoComplete="one-time-code" maxLength={11} value={code} onChange={(e) => setCode(e.target.value)}
                  className="text-center font-mono text-lg tracking-[0.3em] lg:text-base" autoFocus />
              </Field>
            </div>
          )}
          <div className="sm:col-span-2"><ErrorNote error={save.error ?? check.error ?? poll.error} /></div>
          {checked && (
            <div className="flex items-start gap-2 rounded-xl border border-line px-3 py-2.5 text-sm sm:col-span-2">
              <Badge tone={checked.ok ? "green" : "red"}>{checked.ok ? "works" : "does not work"}</Badge>
              <span>{checked.message}</span>
            </div>
          )}
          <div className="flex flex-wrap gap-2 sm:col-span-2">
            <Button variant="primary" type="submit" disabled={save.isPending || (needCode && !code)}>
              <Save size={15} /> {save.isPending ? "Saving…" : "Save mailbox"}
            </Button>
            {i.password_set && (
              <>
                <Button type="button" onClick={() => check.mutate()} disabled={check.isPending || (needCode && !code)}>
                  <PlugZap size={15} /> {check.isPending ? "Checking…" : "Check sign-in"}
                </Button>
                <Button type="button" onClick={() => poll.mutate()} disabled={poll.isPending || !i.enabled}><Inbox size={15} /> Check for mail now</Button>
                <Button type="button" variant="danger" onClick={() => setRemoving(true)}><Trash2 size={15} /> Remove</Button>
              </>
            )}
          </div>
        </form>
      ) : (
        <p className="text-sm">
          {i.host ? `${i.user} on ${i.host}.` : "No mailbox is connected."}
          {!o.can_edit && " Only the firm’s partner can change this."}
        </p>
      )}
      {(i.last_polled_at || i.last_error) && (
        <p className={`mt-3 text-xs ${i.last_error ? "text-loss" : "text-muted"}`}>
          {i.last_polled_at && `Last checked ${fmtDate(i.last_polled_at)}. `}
          {i.last_error && `Problem: ${i.last_error}`}
        </p>
      )}
      <ConfirmModal
        title="Remove this mailbox?"
        open={removing}
        onClose={() => setRemoving(false)}
        onConfirm={() => remove.mutate()}
        busy={remove.isPending}
        confirmLabel="Remove mailbox"
        cancelLabel="Keep it"
        danger
        message={
          <div className="space-y-3">
            <p>The saved app password is deleted and the mailbox is no longer checked. Mail already imported stays.</p>
            {needCode && (
              <Field label="Code from your authenticator app">
                <Input inputMode="numeric" autoComplete="one-time-code" maxLength={11} value={code} onChange={(e) => setCode(e.target.value)}
                  className="text-center font-mono text-lg tracking-[0.3em] lg:text-base" />
              </Field>
            )}
            <ErrorNote error={remove.error} />
          </div>
        }
      />
    </Card>
  );
}

// ---------------------------------------------------------------- setup guide

function Guide({ o }: { o: Overview }) {
  const senders = o.senders.builtin.join(" OR ");
  return (
    <Card title="Setting it up">
      <div className="grid gap-5 text-sm lg:grid-cols-2">
        <div>
          <h3 className="mb-1.5 font-semibold">1. Forward registrar mail (Gmail)</h3>
          <ol className="list-decimal space-y-1 pl-5 text-muted">
            <li>In Gmail, open Settings → See all settings → Forwarding and POP/IMAP → Add a forwarding address.</li>
            <li>Paste <span className="num text-ink">{o.address}</span>. Gmail sends a confirmation here: it appears at the top of this page with its link.</li>
            <li>Open the link, then go back to Gmail. Under Filters and blocked addresses, create a filter with From: <span className="num text-ink">{senders}</span> and Has attachment.</li>
            <li>Choose Forward it to your inbound address and save the filter.</li>
          </ol>
          <h3 className="mb-1.5 mt-4 font-semibold">Outlook</h3>
          <ol className="list-decimal space-y-1 pl-5 text-muted">
            <li>Open Settings → Mail → Rules → Add new rule.</li>
            <li>Condition: From contains camsonline.com, kfintech.com or karvymfs.com. Action: Forward to <span className="num text-ink">{o.address}</span>.</li>
            <li>On a work account, your administrator may have to allow forwarding outside the organisation.</li>
          </ol>
          <p className="mt-2 text-xs text-muted">Use Forward (or automatic forwarding), not Forward as attachment, so the registrar’s signature stays on the mail.</p>
        </div>
        <div>
          <h3 className="mb-1.5 font-semibold">2. Ask CAMS for daily mailbacks</h3>
          <ul className="list-disc space-y-1 pl-5 text-muted">
            <li>In CAMS’s mailback service for distributors, request WBR2 (transactions, with Exclude TICOB), WBR9 (investor master), WBR49 (SIP register) and WBR77 (brokerage).</li>
            <li>Choose DBF as the format and a rolling period of the last 3 business days.</li>
            <li>Use Schedule this job so the reports arrive every day without asking again.</li>
          </ul>
          <h3 className="mb-1.5 mt-4 font-semibold">3. Subscribe at KFintech</h3>
          <ul className="list-disc space-y-1 pl-5 text-muted">
            <li>In KFintech’s distributor services, open DSS Subscription Services.</li>
            <li>Subscribe to MFSD307, MFSD311, MFSD313 and MFSD205 to be mailed to your registered address.</li>
          </ul>
          <p className="mt-3 text-xs text-muted">
            Zipped reports open with the passwords on <Link className="text-brand hover:underline" href="/rta/passwords">Zip passwords</Link>. Your firm’s ARN
            must be saved first; rows of other ARNs are set aside, never imported.
          </p>
        </div>
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------- page

export default function InboxPage() {
  const overview = useQuery({ queryKey: ["inbound", "overview"], queryFn: () => api.get<Overview>("/inbound") });
  const messages = useQuery({
    queryKey: ["inbound", "messages"],
    queryFn: () => api.get<Message[]>("/inbound/messages"),
    refetchInterval: (q) => (q.state.data?.some(working) ? 2500 : false),
  });
  const o = overview.data;
  const rows = messages.data ?? [];

  return (
    <>
      <Link href="/rta" className="mb-2 inline-flex items-center gap-1 text-sm text-muted hover:text-brand">
        <ArrowLeft size={14} /> RTA files
      </Link>
      <PageHeader title="Mail inbox" hint="Registrar mail that reaches your inbound address, or that we read from your mailbox, is imported without an upload." />
      <ErrorNote error={overview.error ?? messages.error} />
      {!o ? (
        !overview.error && <Loading />
      ) : (
        <>
          {o.simulated && (
            <Notice>
              Mail from outside is not received in this environment: inbound mail is simulated. Send a test to see a mail go through the whole path.
            </Notice>
          )}
          <Confirmations rows={rows.filter((m) => m.status === "confirm_forwarding")} />
          <div className="mb-5 grid gap-4 lg:grid-cols-[3fr_2fr]">
            <AddressCard o={o} />
            <TestCard o={o} />
          </div>
          {messages.isLoading ? <Loading /> : <MessageLog o={o} rows={rows} />}
          <div className="mb-5 grid items-start gap-4 lg:grid-cols-[2fr_3fr]">
            <SendersCard key={o.senders.extra.join(",")} o={o} />
            <ImapCard key={JSON.stringify(o.imap)} o={o} />
          </div>
          <Guide o={o} />
        </>
      )}
    </>
  );
}
