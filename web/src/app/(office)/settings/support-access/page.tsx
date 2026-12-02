"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";

type Grant = {
  id: number; allow_write: boolean; note: string | null; created_at: string; expires_at: string; revoked_at: string | null;
  open: boolean; granted_by: string | null; revoked_by: string | null;
};
type SupportRow = {
  id: number; read_only: boolean; reason: string | null; started_at: string; ended_at: string | null; end_reason: string | null;
  impersonator: string | null; as_user: string | null;
};
type Overview = {
  can_change: boolean; open: Grant | null; grants: Grant[]; sessions: SupportRow[];
  default_hours: number; max_hours: number; session_minutes: number;
};

const KEY = ["support-access"];

function dateTime(d: string | null): string {
  if (!d) return "–";
  return new Date(d).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

function lengths(max: number, fallback: number): { value: number; label: string }[] {
  const all = [1, 4, 8, 24, 48, 72, 168].filter((h) => h <= max);
  if (!all.includes(fallback)) all.push(fallback);
  return all.sort((a, b) => a - b).map((h) => ({ value: h, label: h < 24 ? `${h} hour${h === 1 ? "" : "s"}` : `${h / 24} day${h === 24 ? "" : "s"}` }));
}

/** A sensitive action that may ask for a code from the authenticator app first, then runs again with it. */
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

/** The partner lets the platform's support team into the office for a while, and sees who looked. */
export default function SupportAccessPage() {
  const client = useQueryClient();
  const { data, error, isLoading } = useQuery({ queryKey: KEY, queryFn: () => api.get<Overview>("/support-access") });
  const [hours, setHours] = useState<number | null>(null);
  const [allowWrite, setAllowWrite] = useState(false);
  const [note, setNote] = useState("");
  const twoStep = useTwoStep();
  const { confirm, dialog } = useConfirm();
  const refresh = () => client.invalidateQueries({ queryKey: KEY });
  const give = useMutation({
    meta: { toast: "Support access given" },
    mutationFn: async () => {
      await twoStep.confirmFirst();
      return api.post<Grant>("/support-access", { hours: hours ?? data?.default_hours, allow_write: allowWrite, note: note.trim() || null });
    },
    onSuccess: () => { twoStep.reset(); setNote(""); setAllowWrite(false); refresh(); },
    onError: twoStep.onError,
  });
  const end = useMutation({
    meta: { toast: "Support access ended" },
    mutationFn: async (id: number) => {
      await twoStep.confirmFirst();
      return api.del(`/support-access/${id}`);
    },
    onSuccess: () => { twoStep.reset(); refresh(); },
    onError: twoStep.onError,
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const open = data.open;

  const sessionColumns: Column<SupportRow>[] = [
    { key: "started_at", label: "Started", render: (s) => dateTime(s.started_at), value: (s) => s.started_at, mobile: "title" },
    { key: "impersonator", label: "Who", render: (s) => (<>{s.impersonator ?? "Support"}<div className="text-xs text-muted">as {s.as_user}</div></>), value: (s) => s.impersonator ?? "" },
    { key: "read_only", label: "Access", render: (s) => <Badge tone={s.read_only ? "grey" : "amber"}>{s.read_only ? "view only" : "with changes"}</Badge>, value: (s) => (s.read_only ? 0 : 1) },
    { key: "reason", label: "Why", render: (s) => s.reason ?? "–", value: (s) => s.reason ?? "" },
    { key: "ended_at", label: "Ended", render: (s) => (s.ended_at ? dateTime(s.ended_at) : <Badge tone="blue">open now</Badge>), value: (s) => s.ended_at ?? "" },
  ];

  return (
    <>
      <PageHeader title="Support access" hint="Let our support team look at your office to help you. You decide for how long; you can end it at any time." />
      <div className="grid gap-5 lg:grid-cols-2">
        <Card title={open ? "Support can see your office" : "Give support access"}>
          <ErrorNote error={give.error ?? end.error} />
          {open ? (
            <div className="space-y-3 text-sm">
              <p>
                {open.allow_write ? "Support may look and make changes" : "Support may look but not change anything"} until{" "}
                <span className="font-medium">{dateTime(open.expires_at)}</span>.
              </p>
              {open.note && <p className="text-muted">Your note: “{open.note}”</p>}
              <p className="text-xs text-muted">Either way they cannot add or change logins, passwords, two-step verification, registrar or mailbox passwords, domains, billing or this page, export or erase data, or send messages to your investors. Every page they open is recorded in your audit log.</p>
              {twoStep.field}
              {data.can_change && (
                <Button
                  variant="danger"
                  disabled={end.isPending || twoStep.blocked}
                  onClick={async () =>
                    (await confirm({ title: "End support access now?", message: "Anyone from support looking at your office is signed out at once.", confirmLabel: "End access", danger: true })) &&
                    end.mutate(open.id)
                  }
                >
                  End access now
                </Button>
              )}
            </div>
          ) : data.can_change ? (
            <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); give.mutate(); }}>
              <Field label="For how long">
                <Select value={hours ?? data.default_hours} onChange={(e) => setHours(Number(e.target.value))} options={lengths(data.max_hours, data.default_hours)} />
              </Field>
              <label className="flex items-start gap-2 text-sm">
                <input type="checkbox" checked={allowWrite} onChange={(e) => setAllowWrite(e.target.checked)} className="mt-0.5 size-4 shrink-0 accent-brand" />
                <span>Also let them make changes for me: client records, registrar files, corrections and similar. Without this they can only look.</span>
              </label>
              <Field label="Note for support (optional)">
                <Input maxLength={300} value={note} onChange={(e) => setNote(e.target.value)} placeholder="The March CAMS file did not import" />
              </Field>
              {twoStep.field}
              <Button variant="primary" disabled={give.isPending || twoStep.blocked}>Give access</Button>
            </form>
          ) : (
            <Empty>Only a partner can give support access.</Empty>
          )}
        </Card>
        <Card title="How it works">
          <ul className="list-disc space-y-1.5 pl-5 text-sm text-muted">
            <li>Support sees your office as you see it, with a banner that says so.</li>
            <li>Each visit lasts at most {data.session_minutes} minutes and never beyond the time you chose.</li>
            <li>Ending access signs them out at once.</li>
            <li>Every visit and every page they open is listed below and in your audit log.</li>
          </ul>
        </Card>
      </div>
      <div className="mt-5">
        <Card title="Visits by support">
          <DataTable rows={data.sessions} columns={sessionColumns} rowKey={(s) => s.id} empty="Support has not looked at your office." />
        </Card>
      </div>
      {dialog}
    </>
  );
}
