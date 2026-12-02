"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileDown, Settings2 } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Stat, StatGrid, Tabs, Textarea } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { fmtDate, inr2, monthLabel } from "@/lib/format";

type Skip = { reason: string; label: string; lines: number; amount: number; codes?: string[] };
type Run = {
  id: number; month: string; status: "draft" | "verified" | "posted" | "reversed"; gst_percent: number; tds_percent: number;
  lines: number; brokerage: number; subbroker_payout: number; rm_incentive: number; tds: number; already_paid: number; net_payable: number;
  skipped: Skip[]; processed_at: string | null; processed_by: string | null; verified_at: string | null; verified_by: string | null;
  posted_at: string | null; posted_by: string | null; reversed_at: string | null; reversed_by: string | null; reversal_reason: string | null;
};
type Payee = {
  id: number; kind: "subbroker" | "rm"; name: string; code: string | null; lines: number; brokerage: number; payout: number;
  tds_percent: number; tds: number; net: number; already_paid: number; net_payable: number; paid_on: string | null; payment_mode: string | null; payment_ref: string | null;
};
type RunDetail = Run & { payees: Payee[] };
type MonthRow = { month: string; lines: number; brokerage: number; run_id: number | null; status: Run["status"] | null };
type Runs = { runs: Run[]; months: MonthRow[] };
type Line = {
  id: number; payee_id: number; kind: string; investor: string | null; folio: string | null; amc: string | null; scheme: string | null;
  type: string; date: string | null; amount: number; gst_stripped: boolean; base: number; percent: number; phase: string | null; payout: number;
};
type Item = { type: string; label: string; lines: number; amount: number };
type Invoice = {
  id: number; number: string; date: string; status: "issued" | "cancelled"; amc_id: number; buyer_name: string; buyer_gstin: string | null;
  taxable: number; cgst: number; sgst: number; igst: number; total: number; lines_total: number; lines: number; items: Item[];
};
type InvoiceRow = {
  amc_id: number; amc: string; lines: number; lines_total: number; gst_in_lines: number; items: Item[]; gstin: string | null;
  taxable: number | null; tax: number | null; total: number | null; problem: string | null; invoice: Invoice | null;
};
type InvoiceMonth = {
  month: string; gst_percent: number; rows: InvoiceRow[]; without_amc: { lines: number; amount: number };
  profile: { legal_name: string; gstin: string; prefix: string; amounts_include_gst: boolean } | null;
};

const VIEWS = [
  { value: "payouts" as const, label: "Sub-broker and RM payouts" },
  { value: "invoices" as const, label: "Commission invoices" },
];
const STATUS_TONE = { draft: "grey", verified: "blue", posted: "green", reversed: "red" } as const;

function StatusBadge({ status }: { status: Run["status"] }) {
  return <Badge tone={STATUS_TONE[status]}>{status}</Badge>;
}

const thisMonth = () => new Date().toISOString().slice(0, 7);

export default function PayoutsPage() {
  const [view, setView] = useState<"payouts" | "invoices">("payouts");
  return (
    <>
      <PageHeader title="Payouts and commission invoices" hint="Pay your sub-brokers and RMs from the brokerage you received, and invoice fund houses for commission.">
        <Link href="/settings/payout-rules">
          <Button>
            <Settings2 size={15} /> Payout rules
          </Button>
        </Link>
      </PageHeader>
      <Tabs value={view} onChange={setView} tabs={VIEWS} />
      {view === "payouts" ? <Payouts /> : <Invoices />}
    </>
  );
}

// ---------------------------------------------------------------- payouts

function Payouts() {
  const client = useQueryClient();
  const [open, setOpen] = useState<number | null>(null);
  const [month, setMonth] = useState("");
  const { data, error, isLoading } = useQuery({ queryKey: ["payouts", "runs"], queryFn: () => api.get<Runs>("/payouts/runs") });
  const process = useMutation({
    meta: { toast: "Payout worked out as a draft" },
    mutationFn: (m: string) => api.post<RunDetail>("/payouts/runs", { month: `${m}-01` }),
    onSuccess: (run) => {
      client.invalidateQueries({ queryKey: ["payouts"] });
      setOpen(run.id);
    },
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const picked = month || data.months[0]?.month.slice(0, 7) || thisMonth();

  const monthCols: Column<MonthRow>[] = [
    { key: "month", label: "Month", mobile: "title", render: (r) => monthLabel(r.month), value: (r) => r.month },
    { key: "lines", label: "Brokerage lines", align: "right" },
    { key: "brokerage", label: "Brokerage", align: "right", render: (r) => inr2(r.brokerage), mobile: "value" },
    { key: "status", label: "Payout", render: (r) => (r.status ? <StatusBadge status={r.status} /> : <span className="text-muted">Not processed</span>), value: (r) => r.status ?? "" },
    {
      key: "act", label: "", value: () => "",
      render: (r) =>
        r.run_id ? (
          <Button small onClick={() => setOpen(r.run_id)}>Open</Button>
        ) : (
          <Button small variant="primary" disabled={process.isPending} onClick={() => process.mutate(r.month.slice(0, 7))}>Process</Button>
        ),
    },
  ];
  const runCols: Column<Run>[] = [
    { key: "month", label: "Month", mobile: "title", render: (r) => monthLabel(r.month), value: (r) => r.month },
    { key: "status", label: "Status", render: (r) => <StatusBadge status={r.status} /> },
    { key: "subbroker_payout", label: "Sub-brokers", align: "right", render: (r) => inr2(r.subbroker_payout) },
    { key: "rm_incentive", label: "RM incentives", align: "right", render: (r) => inr2(r.rm_incentive) },
    { key: "net_payable", label: "Net payable", align: "right", render: (r) => inr2(r.net_payable), mobile: "value" },
    { key: "act", label: "", value: () => "", render: (r) => <Button small onClick={() => setOpen(r.id)}>Open</Button> },
  ];

  return (
    <>
      <div className="no-print mb-4 flex flex-wrap items-end gap-3">
        <Field label="Month to process">
          <Input type="month" aria-label="Month to process" className="w-44" value={picked} max={thisMonth()} onChange={(e) => setMonth(e.target.value)} />
        </Field>
        <Button variant="primary" disabled={process.isPending || !picked} onClick={() => process.mutate(picked)}>
          {process.isPending ? "Working…" : "Process month"}
        </Button>
      </div>
      <ErrorNote error={process.error} />
      <p className="mb-4 text-sm text-muted">
        Processing reads the month&apos;s paid brokerage lines and applies your payout rules. Check the draft, verify it, then post it. A posted
        month is locked: reverse it if it has to be worked out again.
      </p>
      {data.months.length === 0 ? (
        <Empty>No brokerage has been imported yet. Upload the registrars&apos; brokerage files first.</Empty>
      ) : (
        <Card title="Months with brokerage" className="mb-5">
          <DataTable rows={data.months} columns={monthCols} rowKey={(r) => r.month} noExport />
        </Card>
      )}
      {data.runs.length > 0 && (
        <Card title="Every payout run">
          <DataTable rows={data.runs} columns={runCols} rowKey={(r) => r.id} exportName="payout-runs" />
        </Card>
      )}
      {open != null && <RunModal id={open} onClose={() => setOpen(null)} onReprocess={(m) => process.mutate(m)} />}
    </>
  );
}

function RunModal({ id, onClose, onReprocess }: { id: number; onClose: () => void; onReprocess: (month: string) => void }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [lines, setLines] = useState<Payee | null>(null);
  const [paying, setPaying] = useState<Payee | null>(null);
  const [reversing, setReversing] = useState(false);
  const { data: run, error } = useQuery({ queryKey: ["payouts", "run", id], queryFn: () => api.get<RunDetail>(`/payouts/runs/${id}`) });
  const done = (r?: RunDetail) => {
    if (r) client.setQueryData(["payouts", "run", id], r);
    client.invalidateQueries({ queryKey: ["payouts", "runs"] });
  };
  const step = useMutation({
    mutationFn: (what: "verify" | "post") => api.post<RunDetail>(`/payouts/runs/${id}/${what}`),
    onSuccess: done,
  });
  const discard = useMutation({
    meta: { toast: "Draft discarded" },
    mutationFn: () => api.del(`/payouts/runs/${id}`),
    onSuccess: () => {
      done();
      onClose();
    },
  });

  const payeeCols: Column<Payee>[] = [
    {
      key: "name", label: "Payee", mobile: "title",
      render: (p) => (
        <span>
          <span className="font-medium">{p.name}</span>
          <span className="ml-1.5 text-xs text-muted">{p.kind === "rm" ? "RM incentive" : p.code}</span>
        </span>
      ),
    },
    { key: "lines", label: "Lines", align: "right" },
    { key: "brokerage", label: "Brokerage", align: "right", render: (p) => inr2(p.brokerage), total: true, format: inr2 },
    { key: "payout", label: "Payout", align: "right", render: (p) => inr2(p.payout), total: true, format: inr2 },
    { key: "tds", label: "TDS", align: "right", render: (p) => (p.kind === "rm" ? <span className="text-muted">with salary</span> : inr2(p.tds)), total: true, format: inr2 },
    { key: "net", label: "After TDS", align: "right", render: (p) => inr2(p.net), total: true, format: inr2 },
    ...(run && run.already_paid !== 0
      ? [{ key: "already_paid", label: "Paid before", align: "right", render: (p) => (p.already_paid ? inr2(p.already_paid) : "–"), total: true, format: inr2 } as Column<Payee>]
      : []),
    { key: "net_payable", label: "Net payable", align: "right", render: (p) => <span className={p.net_payable < 0 ? "text-loss" : ""}>{inr2(p.net_payable)}</span>, total: true, format: inr2, mobile: "value" },
    { key: "paid_on", label: "Paid", render: (p) => (p.paid_on ? `${fmtDate(p.paid_on)}${p.payment_ref ? ` · ${p.payment_ref}` : ""}` : "–"), value: (p) => p.paid_on ?? "" },
    {
      key: "act", label: "", value: () => "",
      render: (p) => (
        <span className="flex justify-end gap-1.5">
          <Button small onClick={() => setLines(p)}>Lines</Button>
          {run?.status === "posted" && <Button small onClick={() => setPaying(p)}>Payment</Button>}
        </span>
      ),
    },
  ];

  return (
    <Modal title={run ? `Payout for ${monthLabel(run.month)}` : "Payout"} open onClose={onClose} wide>
      <ErrorNote error={error ?? step.error ?? discard.error} />
      {!run ? (
        !error && <Loading />
      ) : (
        <>
          <div className="mb-3 flex flex-wrap items-center gap-2 text-sm">
            <StatusBadge status={run.status} />
            <span className="text-muted">
              Processed {fmtDate(run.processed_at)}
              {run.processed_by ? ` by ${run.processed_by}` : ""}
              {run.verified_at ? ` · verified ${fmtDate(run.verified_at)}${run.verified_by ? ` by ${run.verified_by}` : ""}` : ""}
              {run.posted_at ? ` · posted ${fmtDate(run.posted_at)}${run.posted_by ? ` by ${run.posted_by}` : ""}` : ""}
            </span>
          </div>
          {run.status === "reversed" && (
            <Notice>
              Reversed {fmtDate(run.reversed_at)}
              {run.reversed_by ? ` by ${run.reversed_by}` : ""}: {run.reversal_reason}. It is kept on record and no longer counts.
            </Notice>
          )}
          <StatGrid>
            <Stat label="Brokerage read" value={inr2(run.brokerage)} sub={`${run.lines} paid lines`} />
            <Stat label="Sub-broker payouts" value={inr2(run.subbroker_payout)} sub={`TDS ${run.tds_percent}% · ${inr2(run.tds)}`} />
            <Stat label="RM incentives" value={inr2(run.rm_incentive)} />
            <Stat label="Net payable" value={inr2(run.net_payable)} sub={run.already_paid ? `after ${inr2(run.already_paid)} paid on a reversed payout` : undefined} />
          </StatGrid>
          {run.already_paid !== 0 && (
            <Notice>
              {inr2(run.already_paid)} was paid for this month on a payout since reversed. It is shown as paid before, and net payable is what is still owed
              (below zero: paid too much, to recover).
            </Notice>
          )}
          {run.skipped.length > 0 && (
            <p className="mb-3 text-xs text-muted">
              Not paid out: {run.skipped.map((s) => `${s.label.toLowerCase()} (${s.lines} lines, ${inr2(s.amount)}${s.codes?.length ? `: ${s.codes.join(", ")}` : ""})`).join("; ")}.
              {run.skipped.some((s) => s.reason === "unknown_code") && " Add those codes to a sub-broker (code or ARN) in Team hierarchy, then process the month again."}
            </p>
          )}
          {run.payees.length === 0 ? (
            <Empty>No sub-broker or RM earned anything this month. Check that your payout rules cover it.</Empty>
          ) : (
            <DataTable rows={run.payees} columns={payeeCols} rowKey={(p) => p.id} exportName={`payout-${run.month.slice(0, 7)}`} />
          )}
          <div className="mt-4 flex flex-wrap justify-end gap-2">
            {run.status !== "reversed" && (
              <a href={`/api/payouts/runs/${run.id}/payments.csv`} download className="inline-flex">
                <Button>
                  <FileDown size={15} /> Payment details
                </Button>
              </a>
            )}
            {(run.status === "draft" || run.status === "verified") && (
              <>
                <Button
                  variant="danger"
                  disabled={discard.isPending}
                  onClick={async () => (await confirm({ title: "Discard this draft?", message: "The month goes back to not processed. Your rules are kept.", confirmLabel: "Discard", danger: true })) && discard.mutate()}
                >
                  Discard
                </Button>
                <Button onClick={() => onReprocess(run.month.slice(0, 7))}>Process again</Button>
              </>
            )}
            {run.status === "draft" && (
              <Button variant="primary" disabled={step.isPending} onClick={() => step.mutate("verify")}>Mark verified</Button>
            )}
            {run.status === "verified" && (
              <Button
                variant="primary"
                disabled={step.isPending}
                onClick={async () => (await confirm({ title: `Post the payout for ${monthLabel(run.month)}?`, message: "A posted month is locked. To change it later you will have to reverse it and process it again.", confirmLabel: "Post" })) && step.mutate("post")}
              >
                Post
              </Button>
            )}
            {run.status === "posted" && <Button variant="danger" onClick={() => setReversing(true)}>Reverse</Button>}
          </div>
        </>
      )}
      {dialog}
      {lines && run && <LinesModal run={run} payee={lines} onClose={() => setLines(null)} />}
      {paying && run && <PaymentModal run={run} payee={paying} onClose={() => setPaying(null)} />}
      {reversing && run && <ReverseModal run={run} onClose={() => setReversing(false)} />}
    </Modal>
  );
}

function LinesModal({ run, payee, onClose }: { run: RunDetail; payee: Payee; onClose: () => void }) {
  const { data, error } = useQuery({
    queryKey: ["payouts", "lines", run.id, payee.id],
    queryFn: () => api.get<{ rows: Line[] }>(`/payouts/runs/${run.id}/lines`, { payee_id: payee.id }),
  });
  const cols: Column<Line>[] = [
    { key: "scheme", label: "Scheme", mobile: "title", render: (l) => <span>{l.scheme ?? l.amc ?? "–"}<span className="block text-xs text-muted">{[l.investor, l.folio].filter(Boolean).join(" · ")}</span></span> },
    { key: "type", label: "Type", render: (l) => l.type },
    { key: "date", label: "Date", render: (l) => fmtDate(l.date), value: (l) => l.date ?? "" },
    { key: "amount", label: "Brokerage", align: "right", render: (l) => inr2(l.amount), total: true, format: inr2 },
    { key: "base", label: "Base", align: "right", render: (l) => <span title={l.gst_stripped ? "GST taken out" : undefined}>{inr2(l.base)}{l.gst_stripped ? " *" : ""}</span>, total: true, format: inr2 },
    { key: "percent", label: "Rate", align: "right", render: (l) => `${l.percent}%${l.phase ? ` (${l.phase})` : ""}` },
    { key: "payout", label: "Payout", align: "right", render: (l) => inr2(l.payout), total: true, format: inr2, mobile: "value" },
  ];
  return (
    <Modal title={`${payee.name}: ${monthLabel(run.month)}`} open onClose={onClose} wide>
      <ErrorNote error={error} />
      {!data ? !error && <Loading /> : <DataTable rows={data.rows} columns={cols} rowKey={(l) => l.id} exportName={`payout-lines-${run.month.slice(0, 7)}`} searchable />}
      <p className="mt-2 text-xs text-muted">* GST taken out of the brokerage first (× 100/{100 + run.gst_percent}). RM rates say whether the business is dated before or after the day the current RM took the client; for clients assigned before payouts were set up, that is the day their assignment was last changed.</p>
    </Modal>
  );
}

function PaymentModal({ run, payee, onClose }: { run: RunDetail; payee: Payee; onClose: () => void }) {
  const client = useQueryClient();
  const [form, setForm] = useState({ paid_on: payee.paid_on ?? "", payment_mode: payee.payment_mode ?? "NEFT", payment_ref: payee.payment_ref ?? "" });
  const save = useMutation({
    meta: { toast: "Payment saved" },
    mutationFn: () => api.patch(`/payouts/runs/${run.id}/payees/${payee.id}`, { ...form, paid_on: form.paid_on || null }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["payouts", "run", run.id] });
      onClose();
    },
  });
  return (
    <Modal title={`Payment to ${payee.name}`} open onClose={onClose}>
      <p className="mb-3 text-sm text-muted">Net payable {inr2(payee.net_payable)}{payee.already_paid ? ` (${inr2(payee.net)} after TDS, less ${inr2(payee.already_paid)} paid on a reversed payout)` : ""}. Record the transfer you made; nothing is paid from here.</p>
      <ErrorNote error={save.error} />
      <div className="grid gap-3">
        <Field label="Paid on"><Input type="date" value={form.paid_on} onChange={(e) => setForm({ ...form, paid_on: e.target.value })} /></Field>
        <Field label="Mode"><Input value={form.payment_mode} maxLength={20} onChange={(e) => setForm({ ...form, payment_mode: e.target.value })} /></Field>
        <Field label="Reference (UTR or cheque number)"><Input value={form.payment_ref} maxLength={60} onChange={(e) => setForm({ ...form, payment_ref: e.target.value })} /></Field>
      </div>
      <div className="mt-4 flex justify-end gap-2">
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="primary" disabled={save.isPending} onClick={() => save.mutate()}>Save</Button>
      </div>
    </Modal>
  );
}

function ReverseModal({ run, onClose }: { run: RunDetail; onClose: () => void }) {
  const client = useQueryClient();
  const [reason, setReason] = useState("");
  const reverse = useMutation({
    meta: { toast: "Payout reversed" },
    mutationFn: () => api.post<RunDetail>(`/payouts/runs/${run.id}/reverse`, { reason }),
    onSuccess: (r) => {
      client.setQueryData(["payouts", "run", run.id], r);
      client.invalidateQueries({ queryKey: ["payouts", "runs"] });
      onClose();
    },
  });
  return (
    <Modal title={`Reverse the payout for ${monthLabel(run.month)}?`} open onClose={onClose}>
      <p className="mb-3 text-sm text-muted">The posted payout is kept on record, marked reversed, and the month can be processed again. Payments recorded on it are carried to the next processing as paid before, so nobody is paid twice.</p>
      <ErrorNote error={reverse.error} />
      <Field label="Why"><Textarea rows={3} value={reason} maxLength={300} onChange={(e) => setReason(e.target.value)} /></Field>
      <div className="mt-4 flex justify-end gap-2">
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="danger" disabled={reverse.isPending || reason.trim().length < 3} onClick={() => reverse.mutate()}>Reverse</Button>
      </div>
    </Modal>
  );
}

// ---------------------------------------------------------------- commission invoices

function Invoices() {
  const client = useQueryClient();
  const [month, setMonth] = useState(() => {
    const d = new Date();
    d.setUTCDate(1);
    d.setUTCMonth(d.getUTCMonth() - 1);
    return d.toISOString().slice(0, 7);
  });
  const [cancelling, setCancelling] = useState<Invoice | null>(null);
  const key = ["payouts", "invoices", month];
  const { data, error, isLoading } = useQuery({ queryKey: key, queryFn: () => api.get<InvoiceMonth>("/payouts/invoices", { month: `${month}-01` }) });
  const issue = useMutation({
    meta: { toast: "Invoices issued" },
    mutationFn: (amc_ids: number[]) => api.post<{ issued: Invoice[]; refused: { amc_id: number; reason: string }[] }>("/payouts/invoices", { month: `${month}-01`, amc_ids }),
    onSuccess: () => client.invalidateQueries({ queryKey: key }),
  });
  const ready = (data?.rows ?? []).filter((r) => !r.invoice && !r.problem).map((r) => r.amc_id);

  const cols: Column<InvoiceRow>[] = [
    { key: "amc", label: "Fund house", mobile: "title", render: (r) => <span>{r.amc}<span className="block text-xs text-muted">{r.gstin ?? "GSTIN not added"}</span></span> },
    { key: "lines", label: "Lines", align: "right" },
    { key: "lines_total", label: "Brokerage lines", align: "right", render: (r) => inr2(r.lines_total), total: true, format: inr2 },
    { key: "taxable", label: "Taxable value", align: "right", render: (r) => inr2(r.invoice?.taxable ?? r.taxable) },
    { key: "tax", label: "GST", align: "right", render: (r) => inr2(r.invoice ? r.invoice.cgst + r.invoice.sgst + r.invoice.igst : r.tax) },
    { key: "total", label: "Invoice value", align: "right", render: (r) => inr2(r.invoice?.total ?? r.total), mobile: "value" },
    {
      key: "invoice", label: "Invoice", value: (r) => r.invoice?.number ?? "",
      render: (r) =>
        r.invoice ? (
          <span className="flex flex-wrap items-center gap-2">
            <a href={`/api/payouts/invoices/${r.invoice.id}.pdf`} target="_blank" rel="noopener noreferrer" className="num inline-flex items-center gap-1 font-medium text-brand hover:underline">
              <FileDown size={14} /> {r.invoice.number}
            </a>
            <Button small variant="ghost" onClick={() => setCancelling(r.invoice)}>Cancel</Button>
          </span>
        ) : r.problem ? (
          <span className="text-xs text-muted">{r.problem}</span>
        ) : (
          <Button small variant="primary" disabled={issue.isPending} onClick={() => issue.mutate([r.amc_id])}>Issue</Button>
        ),
    },
  ];

  return (
    <>
      <div className="no-print mb-4 flex flex-wrap items-end gap-3">
        <Field label="Commission for">
          <Input type="month" aria-label="Commission for" className="w-44" value={month} max={thisMonth()} onChange={(e) => e.target.value && setMonth(e.target.value)} />
        </Field>
        {ready.length > 1 && (
          <Button variant="primary" disabled={issue.isPending} onClick={() => issue.mutate(ready)}>Issue all {ready.length}</Button>
        )}
        <a href={`/api/payouts/invoices/register.csv${qs({ month: `${month}-01` })}`} download className="inline-flex">
          <Button><FileDown size={15} /> Invoice register</Button>
        </a>
      </div>
      <ErrorNote error={error ?? issue.error} />
      {issue.data?.refused.length ? <ErrorNote error={issue.data.refused.map((r) => r.reason).join(" ")} /> : null}
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          {!data.profile ? (
            <Notice>
              Add your GSTIN, legal name and invoice series in <Link href="/settings/payout-rules" className="font-medium underline">Payout rules → Invoice details</Link> before invoicing fund houses.
            </Notice>
          ) : (
            <p className="mb-3 text-sm text-muted">
              From {data.profile.legal_name} ({data.profile.gstin}), series {data.profile.prefix}. Each invoice adds up to that fund house&apos;s brokerage lines for the month
              {data.profile.amounts_include_gst ? ", which already include GST" : `, with GST at ${data.gst_percent}% on top`}. Forfeited lines are left out.
            </p>
          )}
          {data.rows.length === 0 ? (
            <Empty>No brokerage with a fund house is recorded for {monthLabel(`${month}-01`)}.</Empty>
          ) : (
            <DataTable rows={data.rows} columns={cols} rowKey={(r) => r.amc_id} exportName={`commission-${month}`} />
          )}
          {data.without_amc.lines > 0 && (
            <p className="mt-2 text-xs text-muted">{data.without_amc.lines} brokerage lines ({inr2(data.without_amc.amount)}) have no fund house and are not invoiced.</p>
          )}
        </>
      )}
      {cancelling && <CancelInvoice inv={cancelling} onClose={() => setCancelling(null)} onDone={() => client.invalidateQueries({ queryKey: key })} />}
    </>
  );
}

function CancelInvoice({ inv, onClose, onDone }: { inv: Invoice; onClose: () => void; onDone: () => void }) {
  const [reason, setReason] = useState("");
  const cancel = useMutation({
    meta: { toast: "Invoice cancelled" },
    mutationFn: () => api.post(`/payouts/invoices/${inv.id}/cancel`, { reason }),
    onSuccess: () => {
      onDone();
      onClose();
    },
  });
  return (
    <Modal title={`Cancel invoice ${inv.number}?`} open onClose={onClose}>
      <p className="mb-3 text-sm text-muted">The number stays used and the invoice is kept, marked cancelled. You can then issue a new one, which takes the next number.</p>
      <ErrorNote error={cancel.error} />
      <Field label="Why"><Textarea rows={3} value={reason} maxLength={300} onChange={(e) => setReason(e.target.value)} /></Field>
      <div className="mt-4 flex justify-end gap-2">
        <Button onClick={onClose}>Keep it</Button>
        <Button variant="danger" disabled={cancel.isPending || reason.trim().length < 3} onClick={() => cancel.mutate()}>Cancel invoice</Button>
      </div>
    </Modal>
  );
}
