"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, ExternalLink, FileText, TriangleAlert } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Field, Loading, Modal, PageHeader, Stat, StatGrid, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type Status = "email_sent" | "verified" | "pending_review" | "approved" | "rejected";
type Application = {
  id: number; status: Status; firm_id: number; firm_name: string | null; slug: string | null; name: string | null; email: string | null;
  email_verified: boolean; mobile: string; state_code: string; state: string | null; gstin: string | null; arn: string;
  arn_valid_till: string; euin: string | null; card: { id: number; name: string; content_type: string; size: number } | null;
  created_at: string | null; verified_at: string | null; submitted_at: string | null; decided_at: string | null;
  decided_by: string | null; reject_reason: string | null; amfi_search_url: string;
  arn_elsewhere?: number; ip?: string | null; user_agent?: string | null;
};
type Listing = { applications: Application[]; counts: Record<Status, number> };
type View = "pending_review" | "unfinished" | "approved" | "rejected";

const STATUS_WORDS: Record<Status, string> = {
  email_sent: "email not confirmed", verified: "card not uploaded", pending_review: "waiting for review", approved: "approved", rejected: "rejected",
};
const STATUS_TONE: Record<Status, "amber" | "grey" | "green" | "red" | "blue"> = {
  email_sent: "grey", verified: "grey", pending_review: "amber", approved: "green", rejected: "red",
};

/** The platform owner's queue of distributors who signed up: check the ARN, then approve or reject. */
export default function ApprovalsPage() {
  const [view, setView] = useState<View>("pending_review");
  const [openId, setOpenId] = useState<number | null>(null);
  const { data, error, isLoading } = useQuery({
    queryKey: ["admin", "approvals", view],
    queryFn: () => api.get<Listing>("/admin/approvals", { status: view }),
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const c = data.counts;

  const columns: Column<Application>[] = [
    {
      key: "firm_name", label: "Applicant", mobile: "title",
      render: (a) => (
        <div>
          <div className="font-medium">{a.firm_name}</div>
          <div className="text-xs text-muted">{a.name} · {a.email}</div>
        </div>
      ),
    },
    { key: "arn", label: "ARN", render: (a) => (<><div className="font-medium tabular-nums">{a.arn}</div><div className="text-xs text-muted">valid till {fmtDate(a.arn_valid_till)}</div></>) },
    { key: "state", label: "State" },
    {
      key: "submitted_at", label: view === "pending_review" ? "Waiting since" : "Applied",
      value: (a) => a.submitted_at ?? a.created_at ?? "",
      render: (a) => fmtDate(a.submitted_at ?? a.created_at),
    },
    {
      key: "status", label: "Status", mobile: "value",
      value: (a) => STATUS_WORDS[a.status],
      render: (a) => <Badge tone={STATUS_TONE[a.status]}>{STATUS_WORDS[a.status]}</Badge>,
    },
  ];

  return (
    <>
      <PageHeader title="Approvals" hint="Distributors who signed up themselves. Check each ARN on AMFI's register before you open their office." />
      <StatGrid>
        <Stat label="Waiting for review" value={c.pending_review} />
        <Stat label="Not finished" value={c.email_sent + c.verified} sub={`${c.email_sent} email not confirmed`} />
        <Stat label="Approved" value={c.approved} />
        <Stat label="Rejected" value={c.rejected} />
      </StatGrid>
      <Tabs<View>
        value={view}
        onChange={setView}
        tabs={[
          { value: "pending_review", label: `Waiting (${c.pending_review})` },
          { value: "unfinished", label: "Not finished" },
          { value: "approved", label: "Approved" },
          { value: "rejected", label: "Rejected" },
        ]}
      />
      <DataTable
        rows={data.applications}
        columns={columns}
        rowKey={(a) => a.id}
        onRowClick={(a) => setOpenId(a.id)}
        searchable
        exportName={`applications-${view}`}
        empty={view === "pending_review" ? "Nobody is waiting for review." : "No applications here."}
      />
      {openId !== null && <Review id={openId} onClose={() => setOpenId(null)} />}
    </>
  );
}

function Review({ id, onClose }: { id: number; onClose: () => void }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [copied, setCopied] = useState(false);
  const { data: a, error, isLoading } = useQuery({ queryKey: ["admin", "approval", id], queryFn: () => api.get<Application>(`/admin/approvals/${id}`) });
  const done = (next: Application) => {
    client.setQueryData(["admin", "approval", id], next);
    client.invalidateQueries({ queryKey: ["admin", "approvals"] });
    client.invalidateQueries({ queryKey: ["admin", "agents"] });
    setRejecting(false);
  };
  const approve = useMutation({
    mutationFn: () => api.post<Application>(`/admin/approvals/${id}/approve`),
    onSuccess: done,
    meta: { toast: "Approved. The trial has started and the applicant is emailed." },
  });
  const reject = useMutation({
    mutationFn: () => api.post<Application>(`/admin/approvals/${id}/reject`, { reason: reason.trim() }),
    onSuccess: done,
    meta: { toast: "Rejected. The applicant is emailed the reason." },
  });

  const open = a && (a.status === "email_sent" || a.status === "verified" || a.status === "pending_review");
  const row = (label: string, value: React.ReactNode) => (
    <div className="grid grid-cols-[8.5rem_1fr] gap-3 py-1.5 text-sm">
      <dt className="text-muted">{label}</dt>
      <dd className="min-w-0 break-words">{value ?? "–"}</dd>
    </div>
  );

  return (
    <Modal title={a?.firm_name ?? "Application"} open onClose={onClose} wide>
      {isLoading && <div className="h-48" />}
      <ErrorNote error={error ?? approve.error ?? reject.error} />
      {a && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone={STATUS_TONE[a.status]}>{STATUS_WORDS[a.status]}</Badge>
            {a.decided_at && <span className="text-xs text-muted">{a.status} {fmtDate(a.decided_at)}{a.decided_by ? ` by ${a.decided_by}` : ""}</span>}
          </div>
          {!!a.arn_elsewhere && (
            <div className="flex items-start gap-2 rounded-xl border border-loss/25 bg-loss/8 px-3 py-2.5 text-sm text-loss">
              <TriangleAlert size={16} className="mt-0.5 shrink-0" /> Another firm on the platform already holds {a.arn}.
            </div>
          )}
          {a.reject_reason && <div className="rounded-xl border border-line bg-surface-2 px-3 py-2.5 text-sm">Reason given: {a.reject_reason}</div>}

          <dl className="divide-y divide-line/60">
            {row("Firm", a.firm_name)}
            {row("Applicant", a.name)}
            {row("Email", <>{a.email} {a.email_verified ? <Badge tone="green">confirmed</Badge> : <Badge tone="grey">not confirmed</Badge>}</>)}
            {row("Mobile", a.mobile)}
            {row("State", a.state)}
            {row("GSTIN", a.gstin)}
            {row("ARN", <span className="font-medium tabular-nums">{a.arn}</span>)}
            {row("ARN valid till", fmtDate(a.arn_valid_till))}
            {row("EUIN", a.euin)}
            {row("Applied", fmtDate(a.created_at))}
            {row("Card uploaded", a.submitted_at ? fmtDate(a.submitted_at) : null)}
            {row("Sign-in link", a.slug ? `/p/${a.slug}` : null)}
          </dl>

          <div className="flex flex-wrap gap-2">
            {a.card ? (
              <a href={`/api/admin/approvals/${a.id}/arn-card`} target="_blank" rel="noopener noreferrer"
                className="inline-flex h-11 items-center gap-1.5 rounded-xl border border-line px-4 text-sm font-medium hover:border-brand/40 lg:h-9">
                <FileText size={15} /> Open the ARN card
              </a>
            ) : (
              <span className="inline-flex h-11 items-center text-sm text-muted lg:h-9">No ARN card uploaded yet</span>
            )}
            <a href={a.amfi_search_url} target="_blank" rel="noopener noreferrer"
              className="inline-flex h-11 items-center gap-1.5 rounded-xl border border-line px-4 text-sm font-medium hover:border-brand/40 lg:h-9">
              <ExternalLink size={15} /> Search the ARN on AMFI
            </a>
            <Button onClick={() => navigator.clipboard.writeText(a.arn).then(() => setCopied(true))}>
              <Copy size={14} /> {copied ? "Copied" : `Copy ${a.arn}`}
            </Button>
          </div>
          <p className="text-xs text-muted">
            On AMFI&apos;s page, search by ARN and check the name, the validity date and that the registration is not suspended. This is a manual check;
            nothing is fetched from AMFI automatically.
          </p>

          {open && !rejecting && (
            <div className="flex flex-col-reverse gap-2 border-t border-line pt-4 lg:flex-row lg:justify-end">
              <Button variant="danger" onClick={() => setRejecting(true)}>Reject</Button>
              <Button
                variant="primary"
                disabled={a.status !== "pending_review" || approve.isPending}
                title={a.status !== "pending_review" ? "The applicant has not uploaded the ARN card yet" : undefined}
                onClick={async () =>
                  (await confirm({
                    title: `Approve ${a.firm_name}?`,
                    message: `Their office opens with a free trial from today, and ${a.email} is emailed to sign in. Approve only after checking ${a.arn} on AMFI.`,
                    confirmLabel: "Approve",
                  })) && approve.mutate()
                }
              >
                {approve.isPending ? "Approving" : "Approve and start the trial"}
              </Button>
            </div>
          )}
          {open && rejecting && (
            <form
              className="space-y-3 border-t border-line pt-4"
              onSubmit={(e) => {
                e.preventDefault();
                reject.mutate();
              }}
            >
              <Field label="Reason" hint="The applicant reads this in an email. Say what was wrong and whether they can put it right.">
                <Textarea required minLength={5} maxLength={2000} value={reason} onChange={(e) => setReason(e.target.value)} autoFocus
                  placeholder="The name on the ARN card does not match the AMFI register." />
              </Field>
              <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
                <Button type="button" onClick={() => setRejecting(false)}>Cancel</Button>
                <Button variant="danger" type="submit" disabled={reason.trim().length < 5 || reject.isPending}>
                  {reject.isPending ? "Rejecting" : "Reject and email the reason"}
                </Button>
              </div>
            </form>
          )}
        </div>
      )}
      {dialog}
    </Modal>
  );
}
