"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ClipboardList, Send } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import {
  type AskQuestion,
  type Assessment,
  type ClientRisk,
  ModelFitView,
  QuestionnaireForm,
  type RiskStatus,
  RiskStatusBadge,
  STATUS_LABEL,
} from "@/components/risk";
import { Button, Card, Empty, ErrorNote, Field, Loading, Modal, Notice, PageHeader, Stat, StatGrid, SubNav, Tabs, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inrShort } from "@/lib/format";
import { useArn } from "@/lib/session";
import { RISK_NAV } from "./nav";
import { type Questionnaire, QuestionnaireBuilder } from "./questionnaire-builder";

type Row = {
  client_id: number; name: string; email: string | null; has_login: boolean; arn_id: number | null;
  status: RiskStatus; status_label: string; profile: string | null; profile_text: string | null;
  score: number | null; max_score: number | null; submitted_at: string | null; valid_until: string | null;
  filled_by: "investor" | "office" | null; requested_at: string | null; value: number | null; drift: number | null; over: boolean;
};
type Report = { today: string; counts: Record<RiskStatus, number>; threshold: number; items: Row[] };
type SendResult = { sent: number; skipped: { client_id: number; name: string; reason: string }[] };
type ClientDetail = ClientRisk & { history: Assessment[]; has_login: boolean };

type View = "clients" | "questionnaire";
type Filter = "all" | RiskStatus;

export default function RiskPage() {
  const [view, setView] = useState<View>("clients");
  return (
    <>
      <PageHeader title="Risk profiles" hint="Who has answered the risk questionnaire, whose profile has lapsed, and whose funds have drifted from their model" />
      <SubNav items={RISK_NAV} />
      <Tabs tabs={[{ value: "clients", label: "Status" }, { value: "questionnaire", label: "Questionnaire" }]} value={view} onChange={setView} />
      {view === "clients" ? <StatusView /> : <BuilderView />}
    </>
  );
}

function BuilderView() {
  const q = useQuery({ queryKey: ["risk", "questionnaire"], queryFn: () => api.get<Questionnaire>("/risk/questionnaire") });
  if (q.isLoading) return <Loading />;
  if (q.error || !q.data) return <ErrorNote error={q.error ?? "No data"} />;
  return <QuestionnaireBuilder key={`${q.data.version}-${q.data.is_default}`} data={q.data} />;
}

function StatusView() {
  const client = useQueryClient();
  const { arnId } = useArn();
  const { confirm, dialog } = useConfirm();
  const [filter, setFilter] = useState<Filter>("all");
  const [filling, setFilling] = useState<Row | null>(null);
  const [viewing, setViewing] = useState<number | null>(null);
  const [result, setResult] = useState<SendResult | null>(null);
  const report = useQuery({ queryKey: ["risk", "status", arnId], queryFn: () => api.get<Report>("/risk/status", { arn_id: arnId }) });
  const send = useMutation({
    mutationFn: (ids: number[]) => api.post<SendResult>("/risk/requests", { client_ids: ids }),
    onSuccess: (r) => {
      setResult(r);
      client.invalidateQueries({ queryKey: ["risk"] });
    },
  });

  if (report.isLoading) return <Loading />;
  if (report.error || !report.data) return <ErrorNote error={report.error ?? "No data"} />;
  const d = report.data;
  const rows = filter === "all" ? d.items : d.items.filter((r) => r.status === filter);
  const reachable = d.items.filter((r) => (r.status === "pending" || r.status === "expired") && r.has_login && r.email);
  const drifted = d.items.filter((r) => r.over).length;

  async function sendTo(ids: number[], who: string) {
    if (await confirm({ title: `Email ${who} a link to the questionnaire?`, message: "Each investor gets an email asking them to sign in and answer it. Their status shows Link sent until they do.", confirmLabel: "Send" })) {
      send.mutate(ids);
    }
  }

  const columns: Column<Row>[] = [
    {
      key: "name", label: "Client", mobile: "title",
      render: (r) => (
        <div className="min-w-0">
          <Link href={`/clients/${r.client_id}`} className="font-medium hover:underline">{r.name}</Link>
          {!r.has_login && <div className="text-xs text-muted">No investor login</div>}
        </div>
      ),
    },
    { key: "status", label: "Status", value: (r) => STATUS_LABEL[r.status], render: (r) => <RiskStatusBadge status={r.status} /> },
    {
      key: "profile", label: "Profile", value: (r) => r.profile ?? r.profile_text ?? "",
      render: (r) => r.profile ? (
        <span>{r.profile}{r.score != null && <span className="num text-xs text-muted"> · {r.score}/{r.max_score}</span>}</span>
      ) : r.profile_text ? <span className="text-muted">{r.profile_text}</span> : <span className="text-muted">–</span>,
    },
    {
      key: "valid_until", label: "Review by", value: (r) => r.valid_until ?? "",
      render: (r) => r.valid_until ? (
        <span className={r.status === "expired" ? "text-loss" : ""}>{fmtDate(r.valid_until)}</span>
      ) : r.requested_at ? <span className="text-xs text-muted">Sent {fmtDate(r.requested_at)}</span> : "–",
    },
    {
      key: "drift", label: "Drift", align: "right", value: (r) => r.drift,
      render: (r) => r.drift == null ? <span className="text-muted">–</span> : (
        <span className={`num ${r.over ? "font-medium text-loss" : ""}`}>{r.drift.toFixed(0)}%</span>
      ),
    },
    { key: "value", label: "Funds", align: "right", mobile: "value", value: (r) => r.value, render: (r) => (r.value == null ? "–" : inrShort(r.value)) },
    {
      key: "actions", label: "", value: () => "", mobile: "detail",
      render: (r) => (
        <div className="flex justify-end gap-1.5" onClick={(e) => e.stopPropagation()}>
          {r.has_login && r.email && (
            <Button small onClick={() => sendTo([r.client_id], r.name)} disabled={send.isPending}>
              <Send size={14} /> {r.status === "link_sent" ? "Send again" : "Send link"}
            </Button>
          )}
          <Button small onClick={() => setFilling(r)}><ClipboardList size={14} /> Fill in</Button>
        </div>
      ),
    },
  ];

  const filters: { value: Filter; label: string }[] = [
    { value: "all", label: `All ${d.items.length}` },
    ...(["pending", "link_sent", "submitted", "expired"] as RiskStatus[]).map((s) => ({ value: s, label: `${STATUS_LABEL[s]} ${d.counts[s]}` })),
  ];

  return (
    <>
      <StatGrid>
        <Stat label="Pending" value={d.counts.pending} sub="Never answered" />
        <Stat label="Link sent" value={d.counts.link_sent} sub="Waiting for the investor" />
        <Stat label="Submitted" value={d.counts.submitted} sub="Profile current" tone={d.counts.submitted ? "text-gain" : undefined} />
        <Stat label="Expired" value={d.counts.expired} sub={`${drifted} drifted over ${d.threshold}%`} tone={d.counts.expired ? "text-loss" : undefined} />
      </StatGrid>
      <ErrorNote error={send.error} />
      {result && (
        <Notice>
          Sent {result.sent} link{result.sent === 1 ? "" : "s"}.
          {result.skipped.length > 0 && <> Not sent to {result.skipped.map((s) => `${s.name} (${s.reason.toLowerCase()})`).join(", ")}.</>}
        </Notice>
      )}
      <Tabs tabs={filters} value={filter} onChange={setFilter} />
      {d.items.length === 0 ? <Empty>No clients yet.</Empty> : (
        <DataTable
          rows={rows} columns={columns} rowKey={(r) => r.client_id} searchable exportName="risk-profiles"
          onRowClick={(r) => setViewing(r.client_id)} initialSort={{ key: "drift", desc: true }}
          toolbar={reachable.length > 0 ? (
            <Button onClick={() => sendTo(reachable.map((r) => r.client_id), `${reachable.length} client${reachable.length > 1 ? "s" : ""} with no current profile`)} disabled={send.isPending}>
              <Send size={16} /> Send to {reachable.length} without a current profile
            </Button>
          ) : undefined}
          empty="No clients with this status."
        />
      )}
      <p className="mt-3 text-xs text-muted">
        Drift is the share of a client&apos;s money that would have to move to match the model portfolio for their profile, counting every fund they hold here and elsewhere.
      </p>
      {filling && <FillIn row={filling} onClose={() => setFilling(null)} />}
      {viewing != null && <Detail clientId={viewing} onClose={() => setViewing(null)} onFill={(r) => { setViewing(null); setFilling(r); }} rows={d.items} />}
      {dialog}
    </>
  );
}

/** The office goes through the questionnaire with the client and records the answers. */
function FillIn({ row, onClose }: { row: Row; onClose: () => void }) {
  const client = useQueryClient();
  const [notes, setNotes] = useState("");
  const [done, setDone] = useState<Assessment | null>(null);
  const q = useQuery({ queryKey: ["risk", "questionnaire"], queryFn: () => api.get<Questionnaire>("/risk/questionnaire") });
  const save = useMutation({
    meta: { toast: "Risk profile saved" },
    mutationFn: (answers: Record<string, number>) => api.post<Assessment>(`/risk/clients/${row.client_id}/assessments`, { answers, notes: notes || null }),
    onSuccess: (a) => {
      setDone(a);
      client.invalidateQueries({ queryKey: ["risk"] });
      client.invalidateQueries({ queryKey: ["health"] });
    },
  });
  const questions: AskQuestion[] = (q.data?.questions ?? []).map((x) => ({ key: x.key, text: x.text, options: x.options.map((o) => o.label) }));
  return (
    <Modal title={`Risk profile for ${row.name}`} open onClose={onClose} wide>
      {done ? (
        <div className="space-y-3">
          <p className="text-sm text-muted">Score <span className="num font-medium text-ink">{done.score} of {done.max_score}</span></p>
          <p className="text-2xl font-semibold">{done.profile}</p>
          <p className="text-sm text-muted">Review by {fmtDate(done.valid_until)}.</p>
          <div className="flex justify-end"><Button variant="primary" onClick={onClose}>Done</Button></div>
        </div>
      ) : !q.data ? <Loading /> : (
        <>
          <p className="mb-4 text-sm text-muted">Go through these with {row.name.split(" ")[0]} and pick the answer they give. The score and profile are worked out when you save.</p>
          <ErrorNote error={q.error ?? save.error} />
          <QuestionnaireForm
            questions={questions} busy={save.isPending} submitLabel="Save profile" onSubmit={(a) => save.mutate(a)}
            footer={<Field label="Notes for the office (optional)"><Textarea value={notes} onChange={(e) => setNotes(e.target.value)} maxLength={2000} /></Field>}
          />
        </>
      )}
    </Modal>
  );
}

function Detail({ clientId, rows, onClose, onFill }: { clientId: number; rows: Row[]; onClose: () => void; onFill: (r: Row) => void }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const q = useQuery({ queryKey: ["risk", "client", clientId], queryFn: () => api.get<ClientDetail>(`/risk/clients/${clientId}`) });
  const cancel = useMutation({
    meta: { toast: "Link withdrawn" },
    mutationFn: () => api.del(`/risk/clients/${clientId}/request`),
    onSuccess: () => client.invalidateQueries({ queryKey: ["risk"] }),
  });
  const row = rows.find((r) => r.client_id === clientId);
  const d = q.data;
  return (
    <Modal title={d?.name ?? "Risk profile"} open onClose={onClose} wide>
      <ErrorNote error={q.error ?? cancel.error} />
      {!d ? <Loading /> : (
        <div className="space-y-5">
          <div className="flex flex-wrap items-center gap-2">
            <RiskStatusBadge status={d.status} />
            {d.profile && <span className="font-semibold">{d.profile}</span>}
            {d.current && <span className="num text-sm text-muted">score {d.current.score} of {d.current.max_score} · {d.current.filled_by === "office" ? "filled in by the office" : "answered by the investor"} {fmtDate(d.current.submitted_at)} · review by {fmtDate(d.current.valid_until)}</span>}
            {!d.current && d.profile_text && <span className="text-sm text-muted">Recorded as {d.profile_text}, not from the questionnaire</span>}
          </div>
          {d.profile_note && <p className="text-sm text-muted">{d.profile_note}</p>}
          {d.request && (
            <p className="flex flex-wrap items-center gap-2 text-sm">
              Link sent {fmtDate(d.request.requested_at)}.
              <Button small variant="ghost" onClick={async () => (await confirm({ title: "Withdraw the link?", message: "The status goes back to what it was. The email already sent stays in their inbox, but answering it is no longer expected.", confirmLabel: "Withdraw", danger: true })) && cancel.mutate()}>Withdraw</Button>
            </p>
          )}
          {d.fit ? (
            <Card title={`Against the ${d.fit.profile} model`}><ModelFitView fit={d.fit} basis={d.basis} /></Card>
          ) : (
            <p className="text-sm text-muted">No profile yet, so there is no model portfolio to compare with.</p>
          )}
          {d.current?.answers && d.current.answers.length > 0 && (
            <Card title="Answers">
              <ol className="space-y-2.5 text-sm">
                {d.current.answers.map((a, i) => (
                  <li key={i}>
                    <div className="text-muted">{i + 1}. {a.question}</div>
                    <div className="flex justify-between gap-3"><span>{a.answer}</span><span className="num shrink-0 text-xs text-muted">{a.score} pts</span></div>
                  </li>
                ))}
              </ol>
              {d.current.notes && <p className="mt-3 rounded-lg bg-canvas px-3 py-2 text-sm">{d.current.notes}</p>}
            </Card>
          )}
          {d.history.length > 1 && (
            <Card title="Earlier profiles">
              <ul className="space-y-1.5 text-sm">
                {d.history.slice(1).map((h) => (
                  <li key={h.id} className="flex justify-between gap-3"><span>{h.profile} <span className="num text-xs text-muted">· {h.score}/{h.max_score}</span></span><span className="text-muted">{fmtDate(h.submitted_at)}</span></li>
                ))}
              </ul>
            </Card>
          )}
          {row && <div className="flex justify-end"><Button variant="primary" onClick={() => onFill(row)}><ClipboardList size={16} /> Fill in now</Button></div>}
        </div>
      )}
      {dialog}
    </Modal>
  );
}
