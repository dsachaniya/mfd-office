"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { DownloadStatement, useStatements } from "@/components/download-statement";
import { Badge, Card, ErrorNote, Field, Input, Loading, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, today } from "@/lib/format";
import { MemberSwitch, useFamily } from "../portfolio/members";

type SentRow = {
  id: number; client_id: number; client: string | null; period: string; status: string; reports: string[]; report_keys: string[];
  created_at: string;
};

/** The investor's own statements: any statement as a PDF now, and the ones their adviser emailed. */
export default function MyStatements() {
  const { profile, members } = useFamily();
  const overview = useStatements();
  const [member, setMember] = useState<number | null>(null);
  const [kindKey, setKindKey] = useState("valuation");
  const [period, setPeriod] = useState({ as_on: "", start: "", end: "", fy: "" });
  const [protect, setProtect] = useState(true);
  // a family head without a member chosen gets the whole family; everyone else gets their own
  const who = members.length > 1 ? member : (profile?.id ?? null);
  const sent = useQuery({
    queryKey: ["statements", "sent", "mine", who],
    queryFn: () => api.get<SentRow[]>("/reports/statements/sent", { client_id: who }),
    enabled: !!profile,
  });
  const data = overview.data;
  const kind = data?.kinds.find((k) => k.key === kindKey);
  const fy = period.fy || data?.years[0] || "";
  const needsOne = kind?.one_client && members.length > 1 && member == null;
  const params = {
    client_id: who,
    as_on: kind?.period === "as_on" ? period.as_on || null : null,
    start: kind?.period === "range" ? period.start || null : null,
    end: kind?.period === "range" ? period.end || null : null,
    fy: kind?.period === "fy" ? fy : null,
  };

  const columns: Column<SentRow>[] = [
    { key: "period", label: "Period", mobile: "title" },
    ...(members.length > 1 ? [{ key: "client", label: "For" } as Column<SentRow>] : []),
    { key: "created_at", label: "Emailed", render: (r) => fmtDate(r.created_at), className: "whitespace-nowrap" },
    {
      key: "reports", label: "Statements", value: (r) => r.reports.join(", "),
      render: (r) =>
        r.status === "sent" ? (
          <span className="flex flex-wrap gap-1.5" onClick={(e) => e.stopPropagation()}>
            {r.report_keys.map((k, i) => (
              <DownloadStatement key={k} kind={k} params={{}} path={`/reports/statements/sent/${r.id}/${k}.pdf`} label={r.reports[i] ?? k} />
            ))}
          </span>
        ) : (
          <Badge>{r.status}</Badge>
        ),
    },
  ];

  return (
    <>
      <PageHeader title="Statements" hint="Your statements as PDFs, with your adviser's name and ARN on every page.">
        <MemberSwitch members={members} value={member} onChange={setMember} />
      </PageHeader>
      <ErrorNote error={overview.error ?? sent.error} />
      {!data || !profile ? (
        <Loading />
      ) : (
        <>
          <div className="mb-5">
            <Card title="Get a statement">
              <div className="mb-3 grid grid-cols-1 items-end gap-3 lg:flex lg:flex-wrap">
                <Field label="Statement">
                  <Select aria-label="Statement" className="w-56" value={kindKey} onChange={(e) => setKindKey(e.target.value)}
                    options={data.kinds.map((k) => ({ value: k.key, label: k.label }))} />
                </Field>
                {kind?.period === "as_on" && (
                  <Field label="As on" hint="Blank means today">
                    <Input type="date" aria-label="As on" max={today()} value={period.as_on} onChange={(e) => setPeriod({ ...period, as_on: e.target.value })} className="w-44" />
                  </Field>
                )}
                {kind?.period === "range" && (
                  <>
                    <Field label="From">
                      <Input type="date" aria-label="From" max={today()} value={period.start} onChange={(e) => setPeriod({ ...period, start: e.target.value })} className="w-44" />
                    </Field>
                    <Field label="To">
                      <Input type="date" aria-label="To" max={today()} value={period.end} onChange={(e) => setPeriod({ ...period, end: e.target.value })} className="w-44" />
                    </Field>
                  </>
                )}
                {kind?.period === "fy" && (
                  <Field label="Financial year">
                    <Select aria-label="Financial year" className="w-36" value={fy} onChange={(e) => setPeriod({ ...period, fy: e.target.value })}
                      options={data.years.map((y) => ({ value: y, label: y }))} />
                  </Field>
                )}
              </div>
              {kind && <p className="mb-3 text-sm text-muted">{kind.description}</p>}
              <div className="flex flex-wrap items-start gap-4">
                <label className="flex h-9 items-center gap-2 text-sm">
                  <input type="checkbox" checked={protect} onChange={(e) => setProtect(e.target.checked)} className="size-4 accent-brand" />
                  Lock it with {members.length > 1 && member == null ? "the family head's" : "your"} PAN
                </label>
                {needsOne ? (
                  <p className="text-sm text-muted">Choose a family member above: each person files their own return.</p>
                ) : (
                  <DownloadStatement kind={kindKey} params={params} protect={protect} label="Download PDF" variant="primary" />
                )}
              </div>
              {protect && (
                <p className="mt-2 text-xs text-muted">The PDF opens with the PAN in capital letters, for example ABCDE1234F.</p>
              )}
            </Card>
          </div>
          <Card title="Emailed to you">
            {sent.isLoading ? (
              <Loading />
            ) : (
              <DataTable rows={(sent.data ?? []).filter((r) => r.status === "sent")} columns={columns} rowKey={(r) => r.id} noExport
                empty="Nothing yet. Statements your adviser emails on a schedule show up here." />
            )}
          </Card>
        </>
      )}
    </>
  );
}
