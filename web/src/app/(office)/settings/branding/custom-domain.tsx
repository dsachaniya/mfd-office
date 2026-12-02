"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, Globe, RefreshCw, Trash2 } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { Badge, Button, Card, ErrorNote, Field, Input, Notice } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type DnsRecord = { type: "TXT" | "CNAME" | "A"; name: string; value: string; purpose: string };
export type Domain = {
  id: number; hostname: string; url: string; verified: boolean; verified_at: string | null;
  tls_status: "waiting" | "ready" | "issued" | "failed"; points_here: boolean | null;
  last_checked_at: string | null; last_error: string | null; records: DnsRecord[];
};
type Listing = { domains: Domain[]; subdomain: string | null; simulated: boolean; cname_target: string | null; server_ips: string[]; max: number };

const KEY = ["settings", "domains"];

function CopyButton({ value }: { value: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      aria-label={`Copy ${value}`}
      onClick={() => navigator.clipboard.writeText(value).then(() => { setDone(true); setTimeout(() => setDone(false), 1500); })}
      className="rounded-md p-1 text-muted transition-colors hover:bg-surface-2 hover:text-ink"
    >
      {done ? <Check size={14} className="text-gain" /> : <Copy size={14} />}
    </button>
  );
}

function checkedAt(iso: string): string {
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60_000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  return `on ${fmtDate(iso)} at ${new Date(iso).toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit" })}`;
}

function status(d: Domain): { label: string; tone: "green" | "amber" | "red" | "grey" } {
  if (!d.verified) return { label: "Waiting for DNS", tone: "amber" };
  if (d.tls_status === "failed") return { label: "Not pointing here", tone: "red" };
  if (d.tls_status === "issued") return { label: "Live", tone: "green" };
  return { label: "Verified", tone: "green" };
}

function Records({ records }: { records: DnsRecord[] }) {
  return (
    <ol className="space-y-2 text-sm">
      {records.map((r, i) => (
        <li key={`${r.type}-${r.value}`} className="rounded-xl border border-line bg-canvas px-3 py-2.5">
          <div className="flex items-center gap-2 text-xs text-muted">
            <span className="num font-semibold text-ink">{i + 1}.</span>
            <span className="rounded bg-surface-2 px-1.5 py-0.5 font-mono font-semibold text-ink">{r.type}</span>
            <span>{r.purpose}</span>
          </div>
          <dl className="mt-1.5 grid grid-cols-[3.5rem_1fr] gap-x-2 gap-y-1 text-xs">
            <dt className="text-muted">Name</dt>
            <dd className="flex min-w-0 items-center gap-1"><code className="truncate font-mono">{r.name}</code><CopyButton value={r.name} /></dd>
            <dt className="text-muted">Value</dt>
            <dd className="flex min-w-0 items-center gap-1"><code className="truncate font-mono">{r.value}</code><CopyButton value={r.value} /></dd>
          </dl>
        </li>
      ))}
    </ol>
  );
}

function DomainRow({ d, partner, simulated }: { d: Domain; partner: boolean; simulated: boolean }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [open, setOpen] = useState(!d.verified);
  const refresh = () => client.invalidateQueries({ queryKey: KEY });
  const check = useMutation({ mutationFn: () => api.post<Domain>(`/domains/${d.id}/check`), onSuccess: refresh });
  const remove = useMutation({ meta: { toast: "Address removed" }, mutationFn: () => api.del(`/domains/${d.id}`), onSuccess: refresh });
  const s = status(d);

  return (
    <li className="py-3 first:pt-0 last:pb-0">
      {dialog}
      <div className="flex flex-wrap items-center gap-2">
        <Globe size={16} className="shrink-0 text-muted" aria-hidden />
        <span className="min-w-0 flex-1 truncate font-medium">{d.hostname}</span>
        <Badge tone={s.tone}>{s.label}</Badge>
      </div>
      <p className="mt-1 text-xs text-muted">
        {d.verified
          ? d.tls_status === "issued"
            ? <>Your clients sign in at <a href={d.url} target="_blank" rel="noreferrer" className="font-medium text-brand hover:underline">{d.url}</a>. The secure (https) certificate is in place.</>
            : <>Verified. The secure (https) certificate is fetched the first time someone opens <span className="font-medium">{d.url}</span>, which can take a minute.</>
          : <>Add the records below at the company where you bought the domain. {simulated ? "" : "Changes can take up to an hour to show; it is checked every few minutes."}</>}
        {d.last_checked_at && <> Last checked {checkedAt(d.last_checked_at)}.</>}
      </p>
      {d.last_error && <p className="mt-1 text-xs text-amber-700 dark:text-amber-300">{d.last_error}</p>}
      <ErrorNote error={check.error ?? remove.error} />
      <div className="mt-2 flex flex-wrap gap-2">
        <Button small type="button" onClick={() => setOpen((o) => !o)}>{open ? "Hide DNS records" : "Show DNS records"}</Button>
        {partner && (
          <Button small type="button" onClick={() => check.mutate()} disabled={check.isPending}>
            <RefreshCw size={13} className={check.isPending ? "animate-spin" : ""} aria-hidden /> Check now
          </Button>
        )}
        {partner && (
          <Button
            small
            variant="danger"
            type="button"
            disabled={remove.isPending}
            onClick={async () => {
              const yes = await confirm({
                title: `Remove ${d.hostname}?`,
                message: d.verified
                  ? "Your clients will no longer be able to sign in at this address. Your sign-in link keeps working."
                  : "The address is removed. You can add it again later.",
                confirmLabel: "Remove",
                danger: true,
              });
              if (yes) remove.mutate();
            }}
          >
            <Trash2 size={13} aria-hidden /> Remove
          </Button>
        )}
      </div>
      {open && <div className="mt-3"><Records records={d.records} /></div>}
    </li>
  );
}

/** The firm's own web address: add it, the DNS records to set, and where it stands. */
export function CustomDomain({ partner }: { partner: boolean }) {
  const client = useQueryClient();
  const { data, error } = useQuery({ queryKey: KEY, queryFn: () => api.get<Listing>("/domains") });
  const [host, setHost] = useState("");
  const add = useMutation({
    meta: { toast: "Address added" },
    mutationFn: (hostname: string) => api.post<Domain>("/domains", { hostname }),
    onSuccess: () => {
      setHost("");
      client.invalidateQueries({ queryKey: KEY });
    },
  });
  const full = !!data && data.domains.length >= data.max;

  return (
    <Card title="Your own web address" className="mt-5">
      <ErrorNote error={error} />
      {data?.simulated && (
        <Notice>
          DNS checks are simulated here: nothing is looked up on the internet. An address ending in .test passes as if
          its records were set; any other address stays waiting.
        </Notice>
      )}
      <div className="grid gap-6 lg:grid-cols-[1fr_1.2fr]">
        <div className="space-y-3 text-sm">
          <p>Clients can sign in at an address of your own, like <span className="font-medium">wealth.yourfirm.in</span>, and install the app under your name and logo.</p>
          <ol className="list-decimal space-y-1.5 pl-5 text-muted">
            <li>Choose the address. A sub-address of your website (wealth.yourfirm.in) is easiest.</li>
            <li>Add it here, then add the DNS records shown at the company where you bought the domain (GoDaddy, Hostinger, Cloudflare and so on).</li>
            <li>Once the TXT record is found the address is verified, and a secure (https) certificate is set up on the first visit.</li>
            <li>Send clients the new address. Only your firm&apos;s logins can sign in there.</li>
          </ol>
          {data?.subdomain && (
            <p className="rounded-xl bg-canvas px-3 py-2">
              Ready now, with nothing to set up: <a href={`https://${data.subdomain}`} target="_blank" rel="noreferrer" className="font-medium text-brand hover:underline">{data.subdomain}</a>
            </p>
          )}
        </div>
        <div>
          {partner && !full && (
            <form className="mb-4 flex items-end gap-2" onSubmit={(e) => { e.preventDefault(); if (host.trim()) add.mutate(host.trim()); }}>
              <Field label="Address" className="flex-1">
                <Input value={host} onChange={(e) => { add.reset(); setHost(e.target.value); }} placeholder="wealth.yourfirm.in" spellCheck={false} autoCapitalize="none" inputMode="url" />
              </Field>
              <Button variant="primary" disabled={add.isPending || !host.trim()}>Add</Button>
            </form>
          )}
          <ErrorNote error={add.error} />
          {full && partner && <p className="mb-3 text-xs text-muted">You have added the most addresses a firm can have ({data?.max}). Remove one to add another.</p>}
          {data && data.domains.length === 0 && <p className="text-sm text-muted">No address of your own yet.</p>}
          {data && data.domains.length > 0 && (
            <ul className="divide-y divide-line">
              {data.domains.map((d) => <DomainRow key={d.id} d={d} partner={partner} simulated={data.simulated} />)}
            </ul>
          )}
        </div>
      </div>
    </Card>
  );
}
