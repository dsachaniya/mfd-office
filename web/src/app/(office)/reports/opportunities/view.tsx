"use client";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol } from "@/components/report-scope";
import { Badge, Card, ErrorNote, Loading, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, num, pct } from "@/lib/format";
import { useArn } from "@/lib/session";

type Row = {
  client_id: number; client: string | null; mobile: string | null; email: string | null;
  aum?: number; scheme?: string; amount?: number; start_date?: string; end_date?: string | null;
  folio_no?: string; buy_date?: string; unlock_date?: string; days_left?: number; units?: number; value?: number;
  date?: string; pan?: string | null; kyc_status?: string;
  debt_value?: number; share?: number | null;
  /** no_login only: an invite not yet accepted, a login switched off, or none at all (null). */
  login?: "invited" | "off" | null;
};
type Block = { key: string; title: string; hint: string; count: number; rows: Row[] };

const who: Column<Row>[] = [clientCol<Row>(), { key: "mobile", label: "Mobile" }, { key: "email", label: "Email" }];
const aum = moneyCol<Row>("aum", "AUM");
const sip: Column<Row>[] = [...who, { key: "scheme", label: "Scheme", className: "min-w-52" }, moneyCol<Row>("amount", "SIP amount"), dateCol<Row>("start_date", "Started")];
const status = (key: "kyc_status", label: string): Column<Row> => ({ key, label, render: (r) => <Badge>{r[key] ?? "none"}</Badge> });
/** What to do from the client page, by the state of the investor's login. */
const LOGIN_LABEL: Record<"none" | "invited" | "off", string> = {
  none: "No login: invite",
  invited: "Invited: resend the invite",
  off: "Switched off: turn back on",
};
const loginCol: Column<Row> = {
  key: "login",
  label: "Login",
  value: (r) => LOGIN_LABEL[r.login ?? "none"],
  render: (r) => <Badge>{LOGIN_LABEL[r.login ?? "none"]}</Badge>,
};

const COLUMNS: Record<string, Column<Row>[]> = {
  no_sip: [...who, aum],
  sip_ending: [...sip, dateCol<Row>("end_date", "Ends")],
  sip_ceased: [...sip, dateCol<Row>("end_date", "Ceased")],
  elss_unlock: [
    ...who, { key: "scheme", label: "Scheme", className: "min-w-52" }, { key: "folio_no", label: "Folio" }, dateCol<Row>("buy_date", "Bought"),
    dateCol<Row>("unlock_date", "Unlocks"), { key: "days_left", label: "Days left", align: "right" },
    { key: "units", label: "Units", align: "right", render: (r) => num(r.units, 3) }, moneyCol<Row>("value", "Value now"),
  ],
  big_redemption: [...who, dateCol<Row>("date", "Date"), { key: "scheme", label: "Scheme", className: "min-w-52" }, moneyCol<Row>("amount", "Redeemed")],
  kyc_pending: [...who, { key: "pan", label: "PAN" }, status("kyc_status", "KYC"), aum],
  no_login: [...who, loginCol, aum],
  idle_money: [...who, moneyCol<Row>("debt_value", "In debt / liquid funds"), aum, { key: "share", label: "Share of AUM", align: "right", render: (r) => pct(r.share, 1) }],
  no_goal: [...who, aum],
};

/** The business opportunity report; shown under Reports and under Business. */
export function Opportunities() {
  const { arnId } = useArn();
  const [open, setOpen] = useState<string | null>(null);
  const { data, error, isLoading } = useQuery({
    queryKey: ["reports", "opportunities", arnId],
    queryFn: () => api.get<{ as_on: string; lists: Block[] }>("/reports/opportunities", { arn_id: arnId }),
  });
  const lists = data?.lists ?? [];
  const current = lists.find((b) => b.key === open) ?? lists.find((b) => b.count > 0) ?? lists[0];

  return (
    <>
      <PageHeader
        title="Business opportunities"
        hint={`Lists the office can act on${data ? `, as on ${fmtDate(data.as_on)}` : ""}${arnId ? " · one ARN" : ""}`}
      />
      <ErrorNote error={error} />
      {isLoading ? (
        <Loading />
      ) : (
        current && (
          <>
            <div className="no-print mb-5 grid grid-cols-2 gap-3 md:grid-cols-3">
              {lists.map((b) => (
                <button
                  key={b.key}
                  onClick={() => setOpen(b.key)}
                  aria-pressed={b.key === current.key}
                  className={clsx(
                    "rounded-xl border bg-surface px-4 py-3 text-left transition hover:border-brand",
                    b.key === current.key ? "border-brand ring-2 ring-brand/15" : "border-line",
                  )}
                >
                  <div className="num text-xl font-semibold">{b.count}</div>
                  <div className="mt-0.5 text-xs text-muted">{b.title}</div>
                </button>
              ))}
            </div>
            <Card title={`${current.title} (${current.count})`}>
              <p className="mb-3 text-sm text-muted">{current.hint}</p>
              <DataTable
                key={current.key}
                rows={current.rows}
                columns={COLUMNS[current.key] ?? who}
                rowKey={(_, i) => i}
                exportName={`opportunity-${current.key.replace(/_/g, "-")}`}
                searchable
                empty="Nobody on this list today."
              />
            </Card>
          </>
        )
      )}
    </>
  );
}
