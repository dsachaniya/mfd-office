"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { type ConsentNotice, NoticeText, type PurposeState, consentKeys } from "@/components/consent-gate";
import { useConfirm } from "@/components/confirm";
import { DataTable, type Column } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Loading, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type ConsentRecord = {
  id: number;
  purpose: string;
  label: string;
  notice_version: string;
  given_at: string | null;
  withdrawn_at: string | null;
  ended: null | "withdrawn" | "replaced" | "declined";
};
type Mine = {
  notice: ConsentNotice;
  needs_consent: boolean;
  purposes: PurposeState[];
  history: ConsentRecord[];
  firm: { name: string; contact_email: string | null; phone: string | null };
};

const when = (d: string | null) =>
  d
    ? new Date(d).toLocaleString("en-IN", {
        timeZone: "Asia/Kolkata",
        day: "2-digit",
        month: "short",
        year: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "–";

/** An investor's privacy choices: each purpose of their firm's notice, on or off, with one click either way. */
export default function MyPrivacy() {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [busy, setBusy] = useState<string | null>(null);
  const { data, isLoading, error } = useQuery({
    queryKey: consentKeys.me,
    queryFn: () => api.get<Mine>("/consent/me"),
  });
  const change = useMutation({
    meta: { toast: "Saved" },
    mutationFn: ({ code, on }: { code: string; on: boolean }) => api.post(`/consent/me/${code}/${on ? "give" : "withdraw"}`),
    onMutate: ({ code }) => setBusy(code),
    onSettled: () => {
      setBusy(null);
      // the gate and every page it held back read again
      client.invalidateQueries();
    },
  });

  const flip = async (p: PurposeState, on: boolean) => {
    if (!on && p.required) {
      const yes = await confirm({
        title: `Withdraw “${p.label}”?`,
        message: `The app needs this to show your investments, so it will stop showing them and ask you again the next time you open it. ${data?.firm.name ?? "Your distributor"} may still keep records the law requires.`,
        confirmLabel: "Withdraw",
        danger: true,
      });
      if (!yes) return;
    }
    change.mutate({ code: p.code, on });
  };

  if (isLoading) return <Loading />;
  if (!data) return <ErrorNote error={error} />;

  const columns: Column<ConsentRecord>[] = [
    { key: "label", label: "What", mobile: "title" },
    {
      key: "notice_version",
      label: "Notice version",
      render: (r) => `Version ${r.notice_version}`,
    },
    {
      key: "given_at",
      label: "Recorded",
      render: (r) => when(r.given_at),
      value: (r) => r.given_at ?? "",
    },
    {
      key: "ended",
      label: "Status",
      mobile: "value",
      value: (r) => r.ended ?? "on",
      render: (r) =>
        r.ended === "withdrawn" ? (
          <span className="text-muted">Withdrawn {when(r.withdrawn_at)}</span>
        ) : r.ended === "declined" ? (
          <span className="text-muted">Not agreed</span>
        ) : r.ended === "replaced" ? (
          <span className="text-muted">Agreed again under a newer version</span>
        ) : (
          <Badge tone="green">on</Badge>
        ),
    },
  ];

  return (
    <>
      <PageHeader
        title="Privacy"
        hint={`What ${data.firm.name} may use your data for. Change any choice at any time; we email you a copy.`}
      />
      <ErrorNote error={change.error} />
      <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
        <div className="space-y-4">
          <Card title="Your choices">
            {data.needs_consent && (
              <p className="mb-3 rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2.5 text-sm text-amber-800 dark:text-amber-200">
                {data.purposes.some((p) => p.required && p.given)
                  ? `${data.firm.name} has published version ${data.notice.version} of its notice. Agree to “Show your investments” under it to keep using the app.`
                  : "The app shows your investments only once you agree to “Show your investments”."}
              </p>
            )}
            <ul className="divide-y divide-line">
              {data.purposes.map((p) => {
                const on = p.given && p.current;
                const stale = p.given && !p.current;
                return (
                  <li
                    key={p.code}
                    className="flex flex-col gap-3 py-3 first:pt-0 last:pb-0 sm:flex-row sm:items-start sm:justify-between"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                        {p.label}
                        {p.required && <span className="text-xs font-normal text-muted">needed to use the app</span>}
                      </div>
                      <p className="mt-0.5 text-sm text-muted">{p.description}</p>
                      <p className="mt-1 text-xs text-muted">
                        {p.given ? `On since ${fmtDate(p.given_at)}${stale ? `, under version ${p.notice_version}` : ""}` : "Off"}
                      </p>
                    </div>
                    <div className="flex shrink-0 gap-2">
                      {(!on || stale) && (
                        <Button small variant="primary" disabled={busy === p.code} onClick={() => flip(p, true)}>
                          {stale ? `Agree to version ${data.notice.version}` : "Turn on"}
                        </Button>
                      )}
                      {p.given && (
                        <Button small variant="danger" disabled={busy === p.code} onClick={() => flip(p, false)}>
                          Withdraw
                        </Button>
                      )}
                    </div>
                  </li>
                );
              })}
            </ul>
          </Card>
          <Card title="History">
            <DataTable
              rows={data.history}
              columns={columns}
              rowKey={(r) => r.id}
              empty="You have not made any choices yet."
              pageSize={10}
            />
          </Card>
        </div>
        <Card title={`Privacy notice, version ${data.notice.version}`}>
          <p className="mb-4 text-xs text-muted">
            From {data.notice.firm_name}
            {data.notice.published_at ? `, published ${fmtDate(data.notice.published_at)}` : ""}.
          </p>
          {data.notice.content && <NoticeText sections={data.notice.content} />}
        </Card>
      </div>
      {dialog}
    </>
  );
}
