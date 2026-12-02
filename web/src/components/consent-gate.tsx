"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ExternalLink, ShieldCheck } from "lucide-react";
import { usePathname } from "next/navigation";
import { useState } from "react";
import { Button, Card, ErrorNote, Loading } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { PRODUCT } from "@/lib/legal";
import { useMe, useSignOut } from "@/lib/session";

// ---------------------------------------------------------------- types

export type Purpose = {
  code: string;
  label: string;
  description: string;
  required: boolean;
};
export type NoticeBody = string | { list: string[] };
export type NoticeSection = { id: string; heading: string; body: NoticeBody[] };
export type ConsentNotice = {
  id: number;
  version: number;
  template_version: string;
  firm_name: string;
  grievance_name: string | null;
  grievance_email: string | null;
  grievance_phone: string | null;
  purposes: Purpose[];
  published_at: string | null;
  content?: NoticeSection[];
};
export type TermsStatus = {
  terms_version: string;
  dpa_version: string;
  accepted: boolean;
  accepted_at: string | null;
  accepted_by: string | null;
  can_accept: boolean;
  updated?: boolean;
};
type Status = {
  audience: string;
  required: null | "terms" | "notice";
  terms?: TermsStatus;
  notice?: ConsentNotice;
};
/** Each purpose as /consent/me returns it: the notice's words plus the investor's state. */
export type PurposeState = Purpose & {
  given: boolean;
  given_at: string | null;
  notice_version: string | null;
  current: boolean;
};

export const consentKeys = {
  status: ["consent", "status"] as const,
  me: ["consent", "me"] as const,
};

/** After a choice: refresh the consent reads and every page query the gate held back. */
function useReopen() {
  const client = useQueryClient();
  return () => client.invalidateQueries();
}

// ---------------------------------------------------------------- the notice's words

/** A notice version exactly as published (paragraphs and lists, all plain text). */
export function NoticeText({ sections, className }: { sections: NoticeSection[]; className?: string }) {
  return (
    <div className={clsx("space-y-5 text-sm leading-relaxed", className)}>
      {sections.map((s) => (
        <section key={s.id} aria-labelledby={`notice-${s.id}`}>
          <h3 id={`notice-${s.id}`} className="mb-1.5 font-semibold text-ink">
            {s.heading}
          </h3>
          <div className="space-y-2 text-muted">
            {s.body.map((b, i) =>
              typeof b === "string" ? (
                <p key={i}>{b}</p>
              ) : (
                <ul key={i} className="list-disc space-y-1 pl-5">
                  {b.list.map((item, j) => (
                    <li key={j}>{item}</li>
                  ))}
                </ul>
              ),
            )}
          </div>
        </section>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------- the gate

// pages an investor reaches before agreeing: their choices and their data rights
const OPEN_TO_INVESTORS = ["/my/privacy", "/my/data", "/my/requests", "/my/account"];

/**
 * Holds back the page until the signed-in person has agreed to what the current version asks:
 * an investor to their firm's privacy notice (on the first /my visit after each new version), a
 * partner to the Terms of Service and the Data Processing Agreement (staff wait for a partner).
 * Mount it around the page content inside the shell, for the office and client audiences:
 *
 *   <ConsentGate audience={audience}>{children}</ConsentGate>
 *
 * /my/privacy, /my/data, /my/requests and /my/account stay open, so an investor can always see and
 * change their choices and use their data rights (access, correction, erasure, a complaint) first.
 */
export function ConsentGate({ audience, children }: { audience: "office" | "client" | "admin"; children: React.ReactNode }) {
  const path = usePathname();
  const active = audience !== "admin";
  const { data, isLoading, isError } = useQuery({
    queryKey: consentKeys.status,
    queryFn: () => api.get<Status>("/consent/status"),
    enabled: active,
    staleTime: 5 * 60_000,
  });

  if (!active || isError) return <>{children}</>; // the API refuses on its own; never lock someone out over a failed read
  if (isLoading || !data) return <Loading />;
  if (data.required === "terms" && data.terms) return <TermsGate terms={data.terms} />;
  if (data.required === "notice" && data.notice && !OPEN_TO_INVESTORS.some((p) => path.startsWith(p)))
    return <NoticeGate notice={data.notice} />;
  return <>{children}</>;
}

function GateFrame({ title, hint, children }: { title: string; hint: React.ReactNode; children: React.ReactNode }) {
  return (
    <div className="mx-auto max-w-2xl py-2 lg:py-6">
      <div className="mb-5 flex items-start gap-3">
        <span className="flex size-10 shrink-0 items-center justify-center rounded-2xl bg-brand/10 text-brand">
          <ShieldCheck size={20} aria-hidden />
        </span>
        <div>
          <h1 className="text-xl font-semibold tracking-tight lg:text-2xl">{title}</h1>
          <p className="mt-1 text-sm text-muted">{hint}</p>
        </div>
      </div>
      {children}
    </div>
  );
}

function Tick({
  checked,
  onChange,
  children,
  disabled,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  children: React.ReactNode;
  disabled?: boolean;
}) {
  return (
    <label
      className={clsx(
        "flex cursor-pointer items-start gap-3 rounded-xl border px-3 py-3 transition-colors",
        checked ? "border-brand/40 bg-brand/5" : "border-line bg-surface hover:bg-surface-2",
        disabled && "cursor-default opacity-60",
      )}
    >
      <input
        type="checkbox"
        className="mt-0.5 size-4 shrink-0 accent-brand"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span className="min-w-0 text-sm">{children}</span>
    </label>
  );
}

function DocLink({ href, children }: { href: string; children: React.ReactNode }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener"
      className="inline-flex items-center gap-1 font-medium text-brand hover:underline"
    >
      {children}
      <ExternalLink size={13} aria-hidden />
    </a>
  );
}

function TermsGate({ terms }: { terms: TermsStatus }) {
  const { data: me } = useMe();
  const signOut = useSignOut();
  const reopen = useReopen();
  const [agree, setAgree] = useState(false);
  const firm = me?.firm?.name ?? "your firm";
  const accept = useMutation({
    meta: { toast: "Accepted" },
    mutationFn: () =>
      api.post<TermsStatus>("/consent/terms/accept", {
        terms_version: terms.terms_version,
        dpa_version: terms.dpa_version,
      }),
    onSuccess: reopen,
  });

  return (
    <GateFrame
      title={terms.updated ? "The terms have been updated" : `Welcome to ${PRODUCT}`}
      hint={
        terms.can_accept
          ? `Before ${firm} uses the office, a partner accepts the Terms of Service and the Data Processing Agreement for the firm.`
          : `A partner of ${firm} needs to accept the Terms of Service and the Data Processing Agreement before the office opens.`
      }
    >
      <Card>
        <div className="space-y-3 text-sm leading-relaxed text-muted">
          <p>
            Your firm decides how its clients&apos; personal data is used, so it is the Data Fiduciary under the Digital Personal
            Data Protection Act, 2023. {PRODUCT} processes that data only on the firm&apos;s instructions, as its Data Processor.
            The agreement sets out how.
          </p>
          <div className="flex flex-wrap gap-x-5 gap-y-1.5">
            <DocLink href="/terms">Terms of Service (version {terms.terms_version})</DocLink>
            <DocLink href="/dpa">Data Processing Agreement (version {terms.dpa_version})</DocLink>
          </div>
        </div>
        {terms.can_accept ? (
          <div className="mt-5 space-y-4">
            <Tick checked={agree} onChange={setAgree}>
              I have read the Terms of Service and the Data Processing Agreement and accept them on behalf of {firm}.
            </Tick>
            <ErrorNote error={accept.error} />
            <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
              <Button onClick={signOut} className="w-full lg:w-auto">
                Sign out
              </Button>
              <Button
                variant="primary"
                disabled={!agree || accept.isPending}
                onClick={() => accept.mutate()}
                className="w-full lg:w-auto"
              >
                {accept.isPending ? "Saving…" : "Accept and continue"}
              </Button>
            </div>
            <p className="text-xs text-muted">We record who accepted, when and from where, and email you a copy.</p>
          </div>
        ) : (
          <div className="mt-5 flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
            <p className="text-sm text-muted">Ask a partner to sign in and accept them. This page opens once they have.</p>
            <Button onClick={signOut} className="w-full lg:w-auto">
              Sign out
            </Button>
          </div>
        )}
      </Card>
    </GateFrame>
  );
}

function NoticeGate({ notice }: { notice: ConsentNotice }) {
  const signOut = useSignOut();
  const reopen = useReopen();
  // what they chose under an earlier version, shown as a hint; nothing is ticked for them
  const { data: mine } = useQuery({
    queryKey: consentKeys.me,
    queryFn: () => api.get<{ purposes: PurposeState[] }>("/consent/me"),
  });
  const before = new Set((mine?.purposes ?? []).filter((p) => p.given).map((p) => p.code));
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const required = notice.purposes.filter((p) => p.required).map((p) => p.code);
  const ready = required.every((c) => chosen.has(c));
  const decide = useMutation({
    meta: { toast: "Your choices are saved" },
    mutationFn: () =>
      api.post("/consent/me/decide", {
        notice_id: notice.id,
        purposes: [...chosen],
      }),
    onSuccess: reopen,
  });
  const toggle = (code: string, on: boolean) =>
    setChosen((s) => {
      const next = new Set(s);
      if (on) next.add(code);
      else next.delete(code);
      return next;
    });

  return (
    <GateFrame
      title={before.size ? `${notice.firm_name} has updated its privacy notice` : `Your privacy with ${notice.firm_name}`}
      hint={`Read how your data is used and choose what you agree to. Version ${notice.version}${notice.published_at ? `, ${fmtDate(notice.published_at)}` : ""}.`}
    >
      <Card>
        <div className="max-h-[42vh] overflow-y-auto overscroll-contain rounded-xl border border-line bg-surface-2/60 p-4 lg:max-h-[46vh]">
          {notice.content ? <NoticeText sections={notice.content} /> : null}
        </div>
        <h2 className="mb-2 mt-5 text-sm font-semibold">Your choices</h2>
        <div className="space-y-2">
          {notice.purposes.map((p) => (
            <Tick key={p.code} checked={chosen.has(p.code)} onChange={(v) => toggle(p.code, v)}>
              <span className="font-medium text-ink">
                {p.label}
                {p.required && <span className="ml-1.5 text-xs font-normal text-muted">needed to use the app</span>}
                {!p.required && before.has(p.code) && (
                  <span className="ml-1.5 text-xs font-normal text-muted">you agreed before</span>
                )}
              </span>
              <span className="mt-0.5 block text-muted">{p.description}</span>
            </Tick>
          ))}
        </div>
        <p className="mt-3 text-xs text-muted">
          You can change any of these later under Privacy in your account, as easily as you choose them now. We email you a copy.
        </p>
        <ErrorNote error={decide.error} />
        <div className="mt-4 flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
          <Button onClick={signOut} className="w-full lg:w-auto">
            Not now, sign out
          </Button>
          <Button
            variant="primary"
            disabled={!ready || decide.isPending}
            onClick={() => decide.mutate()}
            className="w-full lg:w-auto"
          >
            {decide.isPending ? "Saving…" : "Agree and continue"}
          </Button>
        </div>
      </Card>
    </GateFrame>
  );
}
