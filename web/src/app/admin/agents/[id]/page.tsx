"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, LifeBuoy } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Stat, StatGrid, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, titleCase } from "@/lib/format";
import { type Agent, BUCKET_LABEL, SIGNUP_STATUSES, STATUS_LABEL, STATUS_TONE } from "../../agents-shared";

type Usage = Record<string, { used: number; limit: number | null; label: string }>;
type Login = { id: number; name: string; email: string; role: string; is_active: boolean; last_login: string | null; two_step: boolean; invite: "invited" | "expired" | null };
type Upload = { id: number; rta: string; file_type: string; filename: string; source: string; uploaded_at: string; status: string; total_rows: number; imported: number; errors: number };
type FailedJob = { id: number; kind: string; status: string; attempts: number; last_error: string | null; updated_at: string };
type Event = { id: number; at: string; action: string; actor: string | null; actor_role: string | null; impersonator: string | null; status_code: number | null; note: string | null };
type Grant = { id: number; allow_write: boolean; note: string | null; created_at: string; expires_at: string; open: boolean; granted_by: string | null };
type SupportRow = { id: number; read_only: boolean; reason: string | null; started_at: string; ended_at: string | null; end_reason: string | null; impersonator: string | null; as_user: string | null };

type Detail = Agent & {
  profile: { tagline: string | null; contact_email: string | null; phone: string | null; address: string | null };
  arn_list: { id: number; code: string; holder_name: string; euin: string | null; valid_till: string | null; is_primary: boolean }[];
  subscription: { status: string; cycle: string; trial_ends_at: string | null; current_end: string | null; grace_until: string | null; cancel_at_period_end: boolean } | null;
  access: { state: string; read_only: boolean; banner: string | null };
  usage: Usage;
  last_ingest: Upload[];
  uploads_30d: number;
  failed_jobs: FailedJob[];
  audit: Event[];
  team_logins: Login[];
  suspension: { reason: string; at: string; by: string | null } | null;
  closure: { closing: boolean; requested_at: string | null; delete_after: string | null; days_left: number | null; grace_days: number };
  support: { grant: Grant | null; sessions: SupportRow[]; session_minutes: number };
};

function dateTime(d: string | null): string {
  if (!d) return "–";
  return new Date(d).toLocaleString("en-IN", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

/** A sensitive action that may first ask for a code from the owner's authenticator app, then runs again with it. */
function useTwoStep() {
  const [needCode, setNeedCode] = useState(false);
  const [code, setCode] = useState("");
  const confirmFirst = async () => {
    if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
  };
  const onError = (err: unknown) => {
    if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
  };
  const reset = () => { setNeedCode(false); setCode(""); };
  const field = needCode ? (
    <Field label="Code from your authenticator app, to confirm it is you">
      <Input inputMode="numeric" autoComplete="one-time-code" maxLength={11} value={code} onChange={(e) => setCode(e.target.value)}
        className="text-center font-mono text-lg tracking-[0.3em] lg:text-base" autoFocus />
    </Field>
  ) : null;
  return { confirmFirst, onError, reset, field, blocked: needCode && !code };
}

export default function AgentPage() {
  const { id } = useParams<{ id: string }>();
  const firmId = Number(id);
  const key = ["admin", "agent", firmId];
  const client = useQueryClient();
  const { data: a, error, isLoading } = useQuery({ queryKey: key, queryFn: () => api.get<Detail>(`/admin/agents/${firmId}`) });
  const refresh = () => client.invalidateQueries({ queryKey: ["admin"] });

  if (isLoading) return <Loading />;
  if (error || !a) return <ErrorNote error={error ?? "No data"} />;

  return (
    <>
      <Link href="/admin" className="mb-3 inline-flex items-center gap-1 text-sm text-muted hover:text-brand"><ArrowLeft size={14} /> Agents</Link>
      <PageHeader title={a.name} hint={[a.arns.join(", "), a.slug ? `/p/${a.slug}` : null].filter(Boolean).join(" · ")}>
        <Badge tone={STATUS_TONE[a.status]}>{STATUS_LABEL[a.status]}</Badge>
        <SuspendButton agent={a} onDone={refresh} />
      </PageHeader>

      {a.suspension && (
        <Notice>
          Suspended on {fmtDate(a.suspension.at)}{a.suspension.by ? ` by ${a.suspension.by}` : ""}. Nobody from this firm can sign in; they are told: “{a.suspension.reason}”.
        </Notice>
      )}
      {a.closure.closing && (
        <Notice>This firm is closing. Everything is deleted on {fmtDate(a.closure.delete_after)} ({a.closure.days_left} days left) unless the closure is cancelled.</Notice>
      )}

      <StatGrid>
        <Stat label="Clients" value={a.clients.toLocaleString("en-IN")} sub={`${a.investor_logins} investor logins · ${a.team} team`} />
        <Stat label="AUM tracked" value={inrShort(a.aum)} sub="Funds bought through the agent" />
        <Stat label="Plan" value={a.plan ?? "Not billed"} sub={`${BUCKET_LABEL[a.bucket] ?? a.bucket}${a.mrr ? ` · ${inr(a.mrr)} a month` : ""}`} />
        <Stat label="Last registrar file" value={a.last_ingest_at ? fmtDate(a.last_ingest_at) : "Never"} sub={`${a.uploads_30d} in the last 30 days`} />
      </StatGrid>

      <div className="grid gap-5 lg:grid-cols-2">
        <ProfileCard agent={a} onDone={refresh} />
        <SupportCard agent={a} />
        <PlanCard agent={a} />
        <TeamCard agent={a} onDone={refresh} />
        <IngestCard agent={a} />
        <JobsCard agent={a} />
      </div>
      <div className="mt-5 space-y-5">
        <AuditCard agent={a} />
        <ClosureCard agent={a} onDone={refresh} />
      </div>
    </>
  );
}

// ---------------------------------------------------------------- suspension

function SuspendButton({ agent, onDone }: { agent: Detail; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const { confirm, dialog } = useConfirm();
  const suspend = useMutation({
    meta: { toast: "Suspended" },
    mutationFn: () => api.post(`/admin/agents/${agent.id}/suspend`, { reason: reason.trim() }),
    onSuccess: () => { setOpen(false); setReason(""); onDone(); },
  });
  const reactivate = useMutation({
    meta: { toast: "Reactivated" },
    mutationFn: () => api.post(`/admin/agents/${agent.id}/reactivate`),
    onSuccess: onDone,
  });
  if (agent.status === "closing") return null;
  // a firm that signed itself up is switched on by approving it, which checks its ARN and starts its trial
  if (SIGNUP_STATUSES.includes(agent.status))
    return agent.status === "rejected" ? null : <Link href="/admin/approvals"><Button variant="primary">Review on Approvals</Button></Link>;
  if (!agent.is_active)
    return (
      <>
        <Button
          variant="primary"
          disabled={reactivate.isPending}
          onClick={async () =>
            (await confirm({ title: `Reactivate ${agent.name}?`, message: "Its team and investors can sign in again.", confirmLabel: "Reactivate" })) &&
            reactivate.mutate()
          }
        >
          Reactivate
        </Button>
        {dialog}
      </>
    );
  return (
    <>
      <Button variant="danger" onClick={() => setOpen(true)}>Suspend</Button>
      <Modal title={`Suspend ${agent.name}?`} open={open} onClose={() => setOpen(false)}>
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); suspend.mutate(); }}>
          <ErrorNote error={suspend.error} />
          <p className="text-sm text-muted">Everyone from this firm, its investors included, is signed out and cannot sign in until you reactivate it. Nothing is deleted.</p>
          <Field label="Reason" hint="Shown to them when they try to sign in. Keep it plain and polite.">
            <Textarea required minLength={3} maxLength={500} rows={3} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="The subscription is unpaid since March" />
          </Field>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setOpen(false)}>Cancel</Button>
            <Button variant="danger" disabled={suspend.isPending || reason.trim().length < 3}>Suspend</Button>
          </div>
        </form>
      </Modal>
    </>
  );
}

// ---------------------------------------------------------------- profile

function ProfileCard({ agent, onDone }: { agent: Detail; onDone: () => void }) {
  const initial = { name: agent.name, slug: agent.slug ?? "", brand_color: agent.brand_color, partner_email: agent.partner_email ?? "" };
  const [form, setForm] = useState(initial);
  const [note, setNote] = useState<string | null>(null);
  const changed = (Object.keys(initial) as (keyof typeof initial)[]).filter((k) => form[k].trim() !== initial[k]);
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => api.patch<Agent & { partner_email_change: "invited" | "confirm" | null }>(
      `/admin/agents/${agent.id}`, Object.fromEntries(changed.map((k) => [k, form[k].trim()])),
    ),
    onSuccess: (r) => {
      setNote(
        r.partner_email_change === "invited" ? "The invite went to the new address; the old link no longer works."
          : r.partner_email_change === "confirm" ? "The partner already uses their login, so we emailed the new address a link. The email changes once they open it."
            : null,
      );
      onDone();
    },
  });
  const set = (k: keyof typeof initial) => (e: React.ChangeEvent<HTMLInputElement>) => setForm((f) => ({ ...f, [k]: e.target.value }));
  return (
    <Card title="Profile">
      <form className="grid grid-cols-1 gap-3 sm:grid-cols-2" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <div className="sm:col-span-2"><ErrorNote error={save.error} /></div>
        <Field label="Firm name" className="sm:col-span-2"><Input required minLength={2} value={form.name} onChange={set("name")} /></Field>
        <Field label="Link name" hint={form.slug ? `/p/${form.slug}` : undefined}>
          <Input required pattern="[a-z0-9][a-z0-9\-]{1,38}[a-z0-9]" value={form.slug} onChange={set("slug")} />
        </Field>
        <Field label="Brand colour"><Input type="color" value={form.brand_color} onChange={set("brand_color")} className="p-1" /></Field>
        <Field label="Partner's email" className="sm:col-span-2" hint={agent.partner ? `${agent.partner}'s sign-in address` : undefined}>
          <Input type="email" required value={form.partner_email} onChange={set("partner_email")} />
        </Field>
        {note && <p className="text-xs text-muted sm:col-span-2">{note}</p>}
        <dl className="grid grid-cols-2 gap-2 text-xs text-muted sm:col-span-2">
          <div><dt>Contact email</dt><dd className="text-ink">{agent.profile.contact_email ?? "–"}</dd></div>
          <div><dt>Phone</dt><dd className="text-ink">{agent.profile.phone ?? "–"}</dd></div>
          <div><dt>Added</dt><dd className="text-ink">{fmtDate(agent.created_at)}</dd></div>
          <div><dt>Partner last signed in</dt><dd className="text-ink">{agent.last_login ? fmtDate(agent.last_login) : "Never"}</dd></div>
        </dl>
        <div className="flex justify-end sm:col-span-2">
          <Button variant="primary" disabled={save.isPending || changed.length === 0}>Save changes</Button>
        </div>
      </form>
      <div className="mt-4 border-t border-line pt-3">
        <div className="mb-2 text-xs font-medium text-muted">ARNs</div>
        {agent.arn_list.length === 0 ? <Empty>No ARN yet. Registrar files do not import until the firm adds one.</Empty> : (
          <ul className="space-y-1 text-sm">
            {agent.arn_list.map((arn) => (
              <li key={arn.id} className="flex flex-wrap items-center gap-2">
                <span className="font-medium">{arn.code}</span>
                <span className="text-muted">{arn.holder_name}</span>
                {arn.euin && <span className="text-xs text-muted">EUIN {arn.euin}</span>}
                {arn.valid_till && <span className="text-xs text-muted">valid till {fmtDate(arn.valid_till)}</span>}
                {arn.is_primary && <Badge tone="blue">primary</Badge>}
              </li>
            ))}
          </ul>
        )}
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------- support access

function SupportCard({ agent }: { agent: Detail }) {
  const grant = agent.support.grant;
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [write, setWrite] = useState(false);
  const twoStep = useTwoStep();
  const start = useMutation({
    mutationFn: async () => {
      await twoStep.confirmFirst();
      return api.post(`/admin/agents/${agent.id}/impersonate`, { reason: reason.trim(), write });
    },
    onSuccess: () => {
      // a full page load, so every query is read again as the firm's partner
      // eslint-disable-next-line @next/next/no-location-assign-relative-destination
      window.location.href = "/dashboard";
    },
    onError: twoStep.onError,
  });
  return (
    <Card title="Support access" action={<LifeBuoy size={16} className="text-muted" />}>
      {grant ? (
        <div className="space-y-2 text-sm">
          <p>
            {grant.granted_by ?? "The partner"} allowed {grant.allow_write ? "support with changes" : "view-only support"} until{" "}
            <span className="font-medium">{dateTime(grant.expires_at)}</span>.
          </p>
          {grant.note && <p className="text-muted">“{grant.note}”</p>}
          <Button variant="primary" disabled={!agent.is_active} onClick={() => setOpen(true)}>Open their office</Button>
          <p className="text-xs text-muted">
            You see the office as {agent.partner ?? "the partner"} sees it, for up to {agent.support.session_minutes} minutes at a time. A banner stays on screen, and every page you open is written to the firm&apos;s audit log.
          </p>
        </div>
      ) : (
        <Empty>The firm has not given support access. The partner can allow it for a day in Settings, Support access.</Empty>
      )}
      {agent.support.sessions.length > 0 && (
        <div className="mt-4 border-t border-line pt-3">
          <div className="mb-2 text-xs font-medium text-muted">Recent support sessions</div>
          <ul className="space-y-1.5 text-sm">
            {agent.support.sessions.map((s) => (
              <li key={s.id} className="flex flex-wrap items-baseline gap-x-2">
                <span>{dateTime(s.started_at)}</span>
                <span className="text-muted">{s.impersonator} as {s.as_user}</span>
                <Badge tone={s.read_only ? "grey" : "amber"}>{s.read_only ? "view only" : "with changes"}</Badge>
                {!s.ended_at && <Badge tone="blue">open</Badge>}
                {s.reason && <span className="w-full text-xs text-muted">{s.reason}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      <Modal title={`Open ${agent.name}'s office`} open={open} onClose={() => { setOpen(false); twoStep.reset(); }}>
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); start.mutate(); }}>
          <ErrorNote error={start.error} />
          <Field label="Why" hint="Written to the firm's audit log and shown to the partner.">
            <Input required minLength={3} maxLength={300} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Checking why the March CAMS file did not import" />
          </Field>
          {grant?.allow_write && (
            <label className="flex items-start gap-2 text-sm">
              <input type="checkbox" checked={write} onChange={(e) => setWrite(e.target.checked)} className="mt-1" />
              <span>Allow changes this time. Without it you can only look. Passwords, two-step, billing and support access stay out of reach either way.</span>
            </label>
          )}
          {twoStep.field}
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setOpen(false)}>Cancel</Button>
            <Button variant="primary" disabled={start.isPending || reason.trim().length < 3 || twoStep.blocked}>Open office</Button>
          </div>
        </form>
      </Modal>
    </Card>
  );
}

// ---------------------------------------------------------------- plan and usage

function PlanCard({ agent }: { agent: Detail }) {
  const sub = agent.subscription;
  return (
    <Card title="Plan and usage" action={<Link href="/admin/plans" className="text-xs text-brand hover:underline">Plans and prices</Link>}>
      <div className="mb-3 flex flex-wrap items-center gap-2 text-sm">
        <span className="font-medium">{agent.plan ?? "Not billed"}</span>
        {sub && <Badge>{sub.status}</Badge>}
        {sub?.cycle && agent.plan && <span className="text-muted">billed {sub.cycle}</span>}
        {agent.access.read_only && <Badge tone="red">read-only</Badge>}
      </div>
      {sub?.trial_ends_at && sub.status === "trial" && <p className="mb-2 text-xs text-muted">Trial ends {fmtDate(sub.trial_ends_at)}</p>}
      {sub?.current_end && <p className="mb-2 text-xs text-muted">Paid until {fmtDate(sub.current_end)}{sub.cancel_at_period_end ? ", then it ends" : ""}</p>}
      {agent.access.banner && <p className="mb-3 text-xs text-muted">{agent.access.banner}</p>}
      <ul className="space-y-2.5">
        {Object.entries(agent.usage).map(([k, u]) => {
          const share = u.limit ? Math.min(1, u.used / u.limit) : 0;
          return (
            <li key={k}>
              <div className="flex justify-between text-xs">
                <span>{titleCase(u.label)}</span>
                <span className="num text-muted">{u.used.toLocaleString("en-IN")}{u.limit != null ? ` of ${u.limit.toLocaleString("en-IN")}` : " · no limit"}</span>
              </div>
              {u.limit != null && (
                <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-surface-2">
                  <div className={share >= 0.9 ? "h-full bg-loss" : "h-full bg-brand"} style={{ width: `${share * 100}%` }} />
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </Card>
  );
}

// ---------------------------------------------------------------- team logins

function TeamCard({ agent, onDone }: { agent: Detail; onDone: () => void }) {
  const { confirm, dialog } = useConfirm();
  const twoStep = useTwoStep();
  const [resetting, setResetting] = useState<Login | null>(null);
  const invite = useMutation({
    meta: { toast: "Invite sent again" },
    mutationFn: (u: Login) => api.post(`/admin/agents/${agent.id}/invite`, { user_id: u.id }),
    onSuccess: onDone,
  });
  const reset = useMutation({
    meta: { toast: "Two-step verification cleared" },
    mutationFn: async (u: Login) => {
      await twoStep.confirmFirst();
      return api.post(`/admin/agents/${agent.id}/reset-2fa`, { user_id: u.id });
    },
    onSuccess: () => { setResetting(null); twoStep.reset(); onDone(); },
    onError: twoStep.onError,
  });
  return (
    <Card title="Team logins">
      <ErrorNote error={invite.error} />
      <ul className="divide-y divide-line">
        {agent.team_logins.map((u) => (
          <li key={u.id} className="flex flex-wrap items-center gap-2 py-2 text-sm">
            <div className="min-w-0 flex-1">
              <div className="font-medium">{u.name} <span className="text-xs font-normal text-muted">{u.role}</span></div>
              <div className="truncate text-xs text-muted">{u.email} · {u.last_login ? `signed in ${fmtDate(u.last_login)}` : "never signed in"}</div>
            </div>
            {!u.is_active && <Badge tone="grey">switched off</Badge>}
            {u.invite && <Badge tone={u.invite === "expired" ? "red" : "amber"}>{u.invite === "expired" ? "invite expired" : "invited"}</Badge>}
            {u.two_step && <Badge tone="green">two-step on</Badge>}
            {u.invite && (
              <Button small disabled={invite.isPending} onClick={() => invite.mutate(u)}>Send invite again</Button>
            )}
            {u.two_step && (
              <Button
                small
                variant="danger"
                onClick={async () =>
                  (await confirm({
                    title: `Clear ${u.name}'s two-step verification?`,
                    message: "Use this when they lost their phone. They are signed out everywhere and set it up again at their next sign-in.",
                    confirmLabel: "Clear it",
                    danger: true,
                  })) && (setResetting(u), reset.mutate(u))
                }
              >
                Reset two-step
              </Button>
            )}
          </li>
        ))}
      </ul>
      {resetting && (twoStep.field || reset.error != null) && (
        <form className="mt-3 space-y-2" onSubmit={(e) => { e.preventDefault(); reset.mutate(resetting); }}>
          <ErrorNote error={reset.error} />
          {twoStep.field}
          <Button small variant="danger" disabled={reset.isPending || twoStep.blocked}>Clear {resetting.name}&apos;s two-step</Button>
        </form>
      )}
      {dialog}
    </Card>
  );
}

// ---------------------------------------------------------------- registrar files, jobs, audit

function IngestCard({ agent }: { agent: Detail }) {
  return (
    <Card title="Registrar files">
      {agent.last_ingest.length === 0 ? <Empty>No registrar file yet.</Empty> : (
        <ul className="divide-y divide-line text-sm">
          {agent.last_ingest.map((u) => (
            <li key={u.id} className="flex flex-wrap items-center gap-2 py-2">
              <div className="min-w-0 flex-1">
                <div className="truncate">{u.filename}</div>
                <div className="text-xs text-muted">{u.rta} · {titleCase(u.file_type)} · {dateTime(u.uploaded_at)} · {u.source}</div>
              </div>
              <span className="num text-xs text-muted">{u.imported.toLocaleString("en-IN")} of {u.total_rows.toLocaleString("en-IN")} rows{u.errors ? `, ${u.errors} errors` : ""}</span>
              <Badge>{u.status}</Badge>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function JobsCard({ agent }: { agent: Detail }) {
  return (
    <Card title="Failed background jobs" action={<Link href="/admin/jobs" className="text-xs text-brand hover:underline">All jobs</Link>}>
      {agent.failed_jobs.length === 0 ? <Empty>Nothing has failed.</Empty> : (
        <ul className="divide-y divide-line text-sm">
          {agent.failed_jobs.map((j) => (
            <li key={j.id} className="py-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium">{j.kind}</span>
                <Badge tone={j.status === "dead" ? "red" : "amber"}>{j.status === "dead" ? "gave up" : "will retry"}</Badge>
                <span className="text-xs text-muted">{j.attempts} tries · {dateTime(j.updated_at)}</span>
              </div>
              {j.last_error && <div className="mt-0.5 line-clamp-2 break-all font-mono text-xs text-muted">{j.last_error}</div>}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function AuditCard({ agent }: { agent: Detail }) {
  const columns: Column<Event>[] = [
    { key: "at", label: "When", render: (e) => dateTime(e.at), value: (e) => e.at, mobile: "title" },
    { key: "action", label: "What", render: (e) => <span className="font-mono text-xs">{e.action}</span> },
    {
      key: "actor", label: "Who", value: (e) => e.actor ?? "",
      render: (e) => (
        <>
          {e.actor ?? "–"}
          {e.impersonator && <div className="text-xs text-muted">through support: {e.impersonator}</div>}
        </>
      ),
    },
    { key: "status_code", label: "Result", render: (e) => (e.status_code == null ? "–" : e.status_code < 400 ? "done" : `refused (${e.status_code})`), value: (e) => e.status_code ?? 0 },
  ];
  return (
    <Card title="Recent activity" action={<Link href="/admin/audit" className="text-xs text-brand hover:underline">Full audit log</Link>}>
      <DataTable rows={agent.audit} columns={columns} rowKey={(e) => e.id} empty="Nothing recorded yet." />
    </Card>
  );
}

// ---------------------------------------------------------------- closure

function ClosureCard({ agent, onDone }: { agent: Detail; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [typed, setTyped] = useState("");
  const twoStep = useTwoStep();
  const { confirm, dialog } = useConfirm();
  const close = useMutation({
    meta: { toast: "Closure started" },
    mutationFn: async () => {
      await twoStep.confirmFirst();
      return api.post(`/admin/agents/${agent.id}/closure`, { firm_name: typed });
    },
    onSuccess: () => { setOpen(false); setTyped(""); twoStep.reset(); onDone(); },
    onError: twoStep.onError,
  });
  const cancel = useMutation({
    meta: { toast: "Closure cancelled" },
    mutationFn: async () => {
      await twoStep.confirmFirst();
      return api.del(`/admin/agents/${agent.id}/closure`);
    },
    onSuccess: () => { twoStep.reset(); onDone(); },
    onError: twoStep.onError,
  });
  return (
    <Card title="Close this firm">
      {agent.closure.closing ? (
        <div className="space-y-2 text-sm">
          <p>Closing since {fmtDate(agent.closure.requested_at)}. The firm is read-only and everything is deleted on {fmtDate(agent.closure.delete_after)}.</p>
          <ErrorNote error={cancel.error} />
          {twoStep.field}
          <Button
            disabled={cancel.isPending || twoStep.blocked}
            onClick={async () =>
              (await confirm({ title: "Cancel the closure?", message: "Nothing is deleted and the firm works as before.", confirmLabel: "Cancel the closure" })) &&
              cancel.mutate()
            }
          >
            Cancel the closure
          </Button>
        </div>
      ) : (
        <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
          <p className="text-muted">The firm becomes read-only for {agent.closure.grace_days} days so it can export its data, then every client, file and login is deleted for good. Its partners are emailed.</p>
          <Button variant="danger" onClick={() => setOpen(true)}>Start closure</Button>
        </div>
      )}
      <Modal title={`Close ${agent.name}?`} open={open} onClose={() => { setOpen(false); twoStep.reset(); }}>
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); close.mutate(); }}>
          <ErrorNote error={close.error} />
          <p className="text-sm text-muted">After {agent.closure.grace_days} days this cannot be undone. Type the firm&apos;s name to confirm.</p>
          <Field label="Firm name"><Input value={typed} onChange={(e) => setTyped(e.target.value)} placeholder={agent.name} /></Field>
          {twoStep.field}
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setOpen(false)}>Back</Button>
            <Button variant="danger" disabled={close.isPending || typed.trim().length === 0 || twoStep.blocked}>Start closure</Button>
          </div>
        </form>
      </Modal>
      {dialog}
    </Card>
  );
}
