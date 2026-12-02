"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileDown, Mail, ReceiptText, RefreshCw } from "lucide-react";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, Notice, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { fmtDate, inr2 } from "@/lib/format";

type Invoice = {
  id: number; kind: "invoice" | "credit_note"; number: string; date: string; description: string;
  taxable: number; cgst: number; sgst: number; igst: number; total: number; rate_percent: number;
  place_of_supply: string; place_of_supply_name: string; buyer_name: string; buyer_gstin: string | null;
  original_invoice_id: number | null; reason: string | null; emailed_at: string | null; emailed_to: string | null;
  practice: boolean; razorpay_payment_id: string | null; firm_id: number | null; buyer_firm_id: number;
  firm_deleted: boolean; retain_until: string; credited?: number; creditable?: number;
};
type Sums = { count: number; total: number; taxable: number; igst: number; cgst: number; sgst: number };
type Totals = Record<"invoice" | "credit_note", Sums> & { practice_count: number };
type Settings = {
  supplier: { name: string; address: string; gstin: string | null; state_code: string; email: string | null };
  sac: string; prefix: string; credit_prefix: string; gst_percent: number; practice: boolean;
  practice_reason: string | null; billing_mode: string; practice_prefix: string; practice_credit_prefix: string;
  retention_months: number; email: boolean; problems: string[];
};
type AdminInvoices = { invoices: Invoice[]; waiting: number; month: string | null; totals: Totals | null; settings: Settings };

function thisMonth(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

/** Record a refund as a credit note. The server asks for a recent authenticator code. */
function CreditNoteDialog({ invoice, onClose }: { invoice: Invoice; onClose: () => void }) {
  const client = useQueryClient();
  const [amount, setAmount] = useState(String(invoice.creditable ?? invoice.total));
  const [reason, setReason] = useState("");
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const save = useMutation({
    meta: { toast: "Credit note issued" },
    mutationFn: async () => {
      if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
      return api.post<Invoice>(`/admin/invoices/${invoice.id}/credit-note`, { amount: Number(amount), reason: reason.trim() });
    },
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["admin", "invoices"] });
      onClose();
    },
    onError: (err) => {
      if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
    },
  });
  const value = Number(amount);
  const tooMuch = invoice.creditable != null && value > invoice.creditable;
  return (
    <Modal title={`Credit note against ${invoice.number}`} open onClose={save.isPending ? () => {} : onClose}>
      <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <p className="mb-4 text-sm leading-relaxed text-muted">
          A credit note records a refund to {invoice.buyer_name}. Refund the money itself in Razorpay&apos;s dashboard: when Razorpay
          reports that refund, no second credit note is made. The note is numbered in the {invoice.number.split("/")[0]} credit series
          and emailed to the firm.
        </p>
        <ErrorNote error={save.error} />
        <Field label="Amount, GST included (₹)" hint={`Up to ${inr2(invoice.creditable ?? invoice.total)} is left to credit`}
          error={tooMuch ? "That is more than is left on this invoice" : undefined} className="mb-3">
          <Input type="number" inputMode="decimal" min="0.01" step="0.01" value={amount} onChange={(e) => setAmount(e.target.value)} autoFocus />
        </Field>
        <Field label="Reason" className="mb-3">
          <Input value={reason} maxLength={300} placeholder="Refund on cancelling in the first week" onChange={(e) => setReason(e.target.value)} />
        </Field>
        {needCode && (
          <Field label="Code from your authenticator app" className="mb-3">
            <Input inputMode="numeric" autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value.trim())} />
          </Field>
        )}
        <div className="mt-4 flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
          <Button type="button" onClick={onClose} disabled={save.isPending} className="w-full lg:w-auto">Cancel</Button>
          <Button type="submit" variant="primary" className="w-full lg:w-auto"
            disabled={save.isPending || !(value > 0) || tooMuch || reason.trim().length < 3 || (needCode && !code)}>
            {save.isPending ? "Issuing…" : "Issue credit note"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

export default function AdminInvoicesPage() {
  const client = useQueryClient();
  const [month, setMonth] = useState(thisMonth);
  const [search, setSearch] = useState("");
  const [crediting, setCrediting] = useState<Invoice | null>(null);
  const q = search.trim();
  const { data, error, isLoading } = useQuery({
    queryKey: ["admin", "invoices", month, q],
    queryFn: () => api.get<AdminInvoices>("/admin/invoices", q ? { q } : { month }),
  });
  const sweep = useMutation({
    meta: { toast: "Started: waiting payments are being invoiced" },
    mutationFn: () => api.post("/admin/invoices/sweep"),
    onSuccess: () => setTimeout(() => client.invalidateQueries({ queryKey: ["admin", "invoices"] }), 3000),
  });
  const resend = useMutation({
    meta: { toast: "Emailed again" },
    mutationFn: (id: number) => api.post(`/admin/invoices/${id}/resend`),
    onSuccess: () => client.invalidateQueries({ queryKey: ["admin", "invoices"] }),
  });

  const columns: Column<Invoice>[] = [
    {
      key: "number", label: "Number", mobile: "title",
      render: (i) => (
        <div>
          <div className="num font-medium">{i.number}</div>
          {i.kind === "credit_note" && <Badge tone="amber">credit note</Badge>}
          {i.practice && <Badge tone="amber">test, not in GSTR-1</Badge>}
        </div>
      ),
    },
    { key: "date", label: "Date", render: (i) => fmtDate(i.date), value: (i) => i.date },
    {
      key: "buyer_name", label: "Firm",
      render: (i) => (
        <div className="min-w-0">
          <div className="truncate">{i.buyer_name}</div>
          <div className="text-xs text-muted">
            {i.buyer_gstin ?? "Unregistered"}
            {i.firm_deleted && " · firm deleted, invoice kept"}
          </div>
        </div>
      ),
    },
    { key: "place_of_supply", label: "Place of supply", render: (i) => `${i.place_of_supply_name} (${i.place_of_supply})`, mobile: "detail" },
    { key: "taxable", label: "Taxable", align: "right", render: (i) => inr2(i.taxable), mobile: "detail" },
    {
      key: "gst", label: "GST", align: "right", value: (i) => i.cgst + i.sgst + i.igst,
      render: (i) => (
        <div>
          <div>{inr2(i.cgst + i.sgst + i.igst)}</div>
          <div className="text-xs text-muted">{i.igst ? "IGST" : "CGST + SGST"}</div>
        </div>
      ),
    },
    {
      key: "total", label: "Total", align: "right", mobile: "value",
      render: (i) => (
        <div>
          <div>{i.kind === "credit_note" ? `-${inr2(i.total)}` : inr2(i.total)}</div>
          {!!i.credited && <div className="text-xs text-muted">{inr2(i.credited)} credited</div>}
        </div>
      ),
    },
    {
      key: "actions", label: "", value: () => "",
      render: (i) => (
        <div className="flex flex-wrap items-center justify-end gap-1" onClick={(e) => e.stopPropagation()}>
          <a href={`/api/admin/invoices/${i.id}/pdf`} download title="Download the PDF"
            className="inline-flex h-8 items-center gap-1 rounded-lg px-2 text-xs font-medium text-brand hover:bg-surface-2">
            <FileDown size={14} /> PDF
          </a>
          {!i.firm_deleted && (
            <Button small variant="ghost" title="Email it to the firm again" disabled={resend.isPending} onClick={() => resend.mutate(i.id)}>
              <Mail size={14} /> Resend
            </Button>
          )}
          {i.kind === "invoice" && (i.creditable ?? 0) > 0 && (
            <Button small variant="ghost" onClick={() => setCrediting(i)}>
              <ReceiptText size={14} /> Credit note
            </Button>
          )}
        </div>
      ),
    },
  ];

  const s = data?.settings;
  const t = data?.totals;
  return (
    <>
      <PageHeader title="GST invoices" hint="Every subscription payment's tax invoice and every refund's credit note, numbered per financial year. Download the month's GSTR-1 file for filing.">
        <Button onClick={() => sweep.mutate()} disabled={sweep.isPending}>
          <RefreshCw size={15} /> Invoice waiting payments
        </Button>
        {!q && (
          <a href={`/api/admin/invoices/gstr1.csv${qs({ month })}`} download
            className="inline-flex h-11 items-center gap-1.5 rounded-xl bg-brand px-4 text-sm font-medium text-white hover:brightness-110 lg:h-9 lg:px-3.5">
            <FileDown size={15} /> GSTR-1 for {month}
          </a>
        )}
      </PageHeader>
      <ErrorNote error={error ?? sweep.error ?? resend.error} />
      {s && s.practice && (
        <Notice>
          Test documents: {s.practice_reason} They are numbered {s.practice_prefix}/… and {s.practice_credit_prefix}/… and left out of
          GSTR-1 and the totals.
        </Notice>
      )}
      {s && s.problems.length > 0 && (
        <Notice>
          Before live payments, set: {s.problems.join("; ")}.
        </Notice>
      )}

      <div className="mb-4 flex flex-wrap items-end gap-3">
        <Field label="Month" className="w-44">
          <Input type="month" value={month} onChange={(e) => setMonth(e.target.value || thisMonth())} disabled={!!q} />
        </Field>
        <Field label="Find by number, firm, GSTIN or payment" className="min-w-0 flex-1 sm:max-w-sm">
          <Input type="search" value={search} placeholder="MO/26-27/000123" onChange={(e) => setSearch(e.target.value)} />
        </Field>
      </div>

      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          {t && !q && (
            <StatGrid>
              <Stat label="Tax invoices" value={t.invoice.count.toLocaleString("en-IN")} sub={inr2(t.invoice.total)} />
              <Stat label="Taxable value" value={inr2(t.invoice.taxable - t.credit_note.taxable)} sub="after credit notes" />
              <Stat label="GST" value={inr2(t.invoice.igst + t.invoice.cgst + t.invoice.sgst - t.credit_note.igst - t.credit_note.cgst - t.credit_note.sgst)}
                sub={`IGST ${inr2(t.invoice.igst - t.credit_note.igst)} · CGST + SGST ${inr2(t.invoice.cgst + t.invoice.sgst - t.credit_note.cgst - t.credit_note.sgst)}`} />
              <Stat label="Credit notes" value={t.credit_note.count.toLocaleString("en-IN")} sub={inr2(t.credit_note.total)} />
            </StatGrid>
          )}
          {t && !q && t.practice_count > 0 && (
            <p className="mb-4 text-xs text-muted">
              {t.practice_count === 1 ? "One test document" : `${t.practice_count} test documents`} this month {t.practice_count === 1 ? "is" : "are"} listed below but left out of these totals and GSTR-1.
            </p>
          )}
          {data.waiting > 0 && (
            <p className="mb-4 rounded-xl border border-line bg-surface px-3 py-2.5 text-sm text-muted">
              {data.waiting === 1 ? "One captured payment is" : `${data.waiting} captured payments are`} waiting for an invoice. The hourly sweep makes them, or start it now.
            </p>
          )}
          <Card className="mb-4">
            <DataTable rows={data.invoices} columns={columns} rowKey={(i) => i.id} exportName={`gst-invoices-${q ? "search" : month}`}
              empty={q ? "Nothing matches." : "No invoices or credit notes in this month."} />
          </Card>
          {s && (
            <Card title="Supplier details on every invoice">
              <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
                <div><dt className="text-xs text-muted">Legal name</dt><dd>{s.supplier.name}</dd></div>
                <div><dt className="text-xs text-muted">GSTIN</dt><dd className="num">{s.supplier.gstin ?? "Not set"}</dd></div>
                <div><dt className="text-xs text-muted">Address</dt><dd className="whitespace-pre-line">{s.supplier.address || "Not set"}</dd></div>
                <div><dt className="text-xs text-muted">State code</dt><dd>{s.supplier.state_code}</dd></div>
                <div><dt className="text-xs text-muted">SAC and rate</dt><dd>{s.sac}, GST {s.gst_percent}%</dd></div>
                <div><dt className="text-xs text-muted">Number series</dt><dd className="num">{s.prefix}/yy-yy/… and {s.credit_prefix}/yy-yy/… for credit notes; test payments {s.practice_prefix}/… and {s.practice_credit_prefix}/…</dd></div>
              </dl>
              <p className="mt-3 text-xs text-muted">
                Set with the INVOICE_SUPPLIER_* settings on the server. Invoices are kept {s.retention_months} months after the year&apos;s annual return,
                also when the firm is deleted.
              </p>
            </Card>
          )}
        </>
      )}
      {crediting && <CreditNoteDialog invoice={crediting} onClose={() => setCrediting(null)} />}
    </>
  );
}
