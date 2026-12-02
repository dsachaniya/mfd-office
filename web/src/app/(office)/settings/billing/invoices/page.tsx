"use client";

import { useQuery } from "@tanstack/react-query";
import { FileDown } from "lucide-react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Card, ErrorNote, Loading, Notice, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr2 } from "@/lib/format";

type Invoice = {
  id: number; kind: "invoice" | "credit_note"; number: string; date: string; description: string;
  taxable: number; cgst: number; sgst: number; igst: number; total: number; rate_percent: number;
  place_of_supply: string; place_of_supply_name: string; buyer_name: string; buyer_gstin: string | null;
  original_invoice_id: number | null; reason: string | null; period_start: string | null; period_end: string | null;
  emailed_at: string | null; practice: boolean;
};
type InvoicesData = {
  invoices: Invoice[]; waiting: number; practice: boolean; practice_reason: string | null; retention_months: number;
  supplier: { name: string; gstin: string | null };
};

function PdfLink({ inv }: { inv: Invoice }) {
  return (
    <a
      href={`/api/billing/invoices/${inv.id}/pdf`}
      download
      onClick={(e) => e.stopPropagation()}
      className="inline-flex items-center gap-1 text-sm font-medium text-brand hover:underline"
    >
      <FileDown size={14} /> PDF
    </a>
  );
}

export default function InvoicesPage() {
  const { data, error, isLoading } = useQuery({
    queryKey: ["billing", "invoices"],
    queryFn: () => api.get<InvoicesData>("/billing/invoices"),
  });

  const numbers = new Map((data?.invoices ?? []).map((i) => [i.id, i.number]));
  const columns: Column<Invoice>[] = [
    { key: "number", label: "Number", mobile: "title", render: (i) => <span className="num font-medium">{i.number}</span> },
    { key: "date", label: "Date", render: (i) => fmtDate(i.date), value: (i) => i.date },
    {
      key: "kind", label: "Type",
      render: (i) =>
        i.practice ? (
          <Badge tone="amber">{i.kind === "credit_note" ? "test credit note" : "test, not a tax invoice"}</Badge>
        ) : (
          <Badge tone={i.kind === "credit_note" ? "amber" : "blue"}>{i.kind === "credit_note" ? "credit note" : "tax invoice"}</Badge>
        ),
      value: (i) => (i.practice ? `test ${i.kind}` : i.kind),
    },
    {
      key: "description", label: "For",
      render: (i) => (
        <div className="min-w-0">
          <div>{i.description}</div>
          {i.kind === "credit_note" ? (
            <div className="text-xs text-muted">
              Against {numbers.get(i.original_invoice_id ?? 0) ?? "an earlier invoice"}{i.reason ? `: ${i.reason}` : ""}
            </div>
          ) : (
            i.period_start && <div className="text-xs text-muted">{fmtDate(i.period_start)} to {fmtDate(i.period_end)}</div>
          )}
        </div>
      ),
    },
    { key: "taxable", label: "Before GST", align: "right", render: (i) => inr2(i.taxable), mobile: "detail" },
    {
      key: "gst", label: "GST", align: "right", value: (i) => i.cgst + i.sgst + i.igst,
      render: (i) => (
        <div>
          <div>{inr2(i.cgst + i.sgst + i.igst)}</div>
          <div className="text-xs text-muted">{i.igst ? `IGST ${i.rate_percent}%` : `CGST + SGST ${i.rate_percent / 2}% each`}</div>
        </div>
      ),
    },
    {
      key: "total", label: "Total", align: "right", mobile: "value",
      render: (i) => <span className={i.kind === "credit_note" ? "text-gain" : ""}>{i.kind === "credit_note" ? `-${inr2(i.total)}` : inr2(i.total)}</span>,
    },
    { key: "pdf", label: "", render: (i) => <PdfLink inv={i} />, value: () => "" },
  ];

  return (
    <>
      <PageHeader
        title="GST invoices"
        hint={`A tax invoice for every payment and a credit note for every refund, also emailed to your partners and billing address. Kept for ${data?.retention_months ?? 72} months.`}
      />
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          {data.practice && (
            <Notice>Test payments: {data.practice_reason ?? "the documents made now are test ones, not tax invoices."}</Notice>
          )}
          {data.waiting > 0 && (
            <p className="mb-4 rounded-xl border border-line bg-surface px-3 py-2.5 text-sm text-muted">
              {data.waiting === 1 ? "One payment's invoice is" : `${data.waiting} payments' invoices are`} being prepared. They appear here within the hour.
            </p>
          )}
          <Card>
            <DataTable
              rows={data.invoices}
              columns={columns}
              rowKey={(i) => i.id}
              exportName="gst-invoices"
              searchable={data.invoices.length > 10}
              empty="No invoices yet. Your first one is made when a payment goes through."
            />
          </Card>
          <p className="mt-3 text-xs text-muted">
            Issued by {data.supplier.name}{data.supplier.gstin ? ` (GSTIN ${data.supplier.gstin})` : ""}. To change the name, address or GSTIN on
            future invoices, edit the billing details on the Billing page.
          </p>
        </>
      )}
    </>
  );
}
