"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, KeyRound, RefreshCw, ShieldCheck, Smartphone } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { useEffect, useRef, useState } from "react";
import { Button, Card, ErrorNote, Field, Input, Notice } from "@/components/ui";
import { ApiError, api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { motion as tokens } from "@/lib/tokens";

type CasResult = { folios_added: number; transactions_added: number; duplicates: number; already_with_agent: number; skipped: string[]; warnings: string[] };
type Sync = { id: number; status: "otp_sent" | "done" | "failed" | "expired"; sent_to: string; expires_at: string; completed_at: string | null; result: CasResult | null; practice_otp?: string | null; simulated?: boolean };
type Info = { last_synced_at: string | null; simulated: boolean; practice: boolean; has_pan: boolean; suggested: string[]; syncs: Sync[] };

const LENGTH = 6;

/** Six boxes that take typing, backspace and a pasted code; the phone offers the SMS code itself. */
function OtpBoxes({ value, onChange, disabled }: { value: string; onChange: (v: string) => void; disabled?: boolean }) {
  const refs = useRef<(HTMLInputElement | null)[]>([]);
  const put = (i: number, raw: string) => {
    const digits = raw.replace(/\D/g, "");
    if (!digits) return;
    const next = (value.slice(0, i) + digits).slice(0, LENGTH);
    onChange(next);
    refs.current[Math.min(next.length, LENGTH - 1)]?.focus();
  };
  return (
    <div className="flex gap-2" role="group" aria-label="One-time password">
      {Array.from({ length: LENGTH }, (_, i) => (
        <input
          key={i}
          ref={(el) => { refs.current[i] = el; }}
          value={value[i] ?? ""}
          disabled={disabled}
          inputMode="numeric"
          autoComplete={i === 0 ? "one-time-code" : "off"}
          aria-label={`Digit ${i + 1}`}
          autoFocus={i === 0}
          onChange={(e) => put(i, e.target.value.slice(-LENGTH))}
          onPaste={(e) => { e.preventDefault(); onChange(""); put(0, e.clipboardData.getData("text")); }}
          onKeyDown={(e) => {
            if (e.key === "Backspace" && !value[i] && i > 0) {
              onChange(value.slice(0, i - 1));
              refs.current[i - 1]?.focus();
            } else if (e.key === "Backspace") onChange(value.slice(0, i));
          }}
          className="num h-12 w-11 rounded-xl border border-line bg-surface text-center text-lg font-semibold outline-none transition focus:border-brand focus:ring-4 focus:ring-brand/12 sm:w-12"
        />
      ))}
    </div>
  );
}

function useCountdown(until: string | undefined) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!until) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [until]);
  return until ? Math.max(0, Math.round((new Date(until).getTime() - now) / 1000)) : 0;
}

function ago(iso: string) {
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  if (mins < 60 * 24) return `${Math.round(mins / 60)} h ago`;
  return fmtDate(iso);
}

const notOffered = (e: unknown) => e instanceof ApiError && e.status === 404;

/** Fetch an investor's statement with the OTP their fund house sends, then import it.
 * Renders nothing where the fetch is not offered (the API answers 404: a practice provider in production). */
export function OtpFetch({ clientId, onDone }: { clientId: number; onDone: () => void }) {
  const qc = useQueryClient();
  const info = useQuery({
    queryKey: ["sync", clientId], queryFn: () => api.get<Info>("/wealth/sync", { client_id: clientId }), enabled: !!clientId,
    retry: (n, e) => !notOffered(e) && n < 1,
  });
  const [contact, setContact] = useState("");
  const [otp, setOtp] = useState("");
  const [sync, setSync] = useState<Sync | null>(null);
  const left = useCountdown(sync?.status === "otp_sent" ? sync.expires_at : undefined);

  const start = useMutation({
    mutationFn: () => api.post<Sync>("/wealth/sync", { client_id: clientId, contact }),
    onSuccess: (s) => { setSync(s); setOtp(""); },
  });
  const verify = useMutation({
    meta: { toast: "Portfolio fetched" },
    mutationFn: (code: string) => api.post<Sync>(`/wealth/sync/${sync!.id}/verify`, { otp: code }),
    onSuccess: (s) => {
      setSync(s);
      qc.invalidateQueries({ queryKey: ["sync", clientId] });
      onDone();
    },
    onError: () => setOtp(""),
  });

  // submit by itself once all six digits are in
  const submitted = useRef("");
  useEffect(() => {
    if (otp.length === LENGTH && submitted.current !== otp && sync?.status === "otp_sent" && !verify.isPending) {
      submitted.current = otp;
      verify.mutate(otp);
    }
    if (otp.length < LENGTH) submitted.current = "";
  }, [otp, sync, verify]);

  const i = info.data;
  if (notOffered(info.error)) return null;
  const step = sync?.status === "done" ? "done" : sync?.status === "otp_sent" ? "otp" : "contact";
  const r = sync?.result;
  const elapsed = sync ? 300 - left : 0;

  return (
    <Card
      title={i?.practice ? "Fetch automatically with an OTP (practice)" : "Fetch automatically with an OTP"}
      action={i?.last_synced_at ? <span className="flex items-center gap-1 text-xs text-muted"><RefreshCw size={12} /> Last fetched {ago(i.last_synced_at)}</span> : undefined}
    >
      {i && !i.has_pan ? (
        <Notice>Add the investor&apos;s PAN to their profile first. The statement is fetched by PAN.</Notice>
      ) : (
        <AnimatePresence mode="wait" initial={false}>
          <motion.div key={step} initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }} transition={{ duration: 0.18, ease: tokens.easeOut }}>
            {step === "contact" && (
              <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); start.mutate(); }}>
                <p className="text-sm text-muted">
                  Every mutual fund under the PAN, from every platform and distributor, with full purchase history. No PDF, no password.
                </p>
                {i?.practice && (
                  <Notice>
                    <span className="text-xs">
                      <span className="font-semibold">Practice mode.</span> No OTP is sent and nothing is fetched from the fund houses: sample funds made up
                      from the PAN are added instead. Try it on a demo client, not a real one.
                    </span>
                  </Notice>
                )}
                <ErrorNote error={start.error} />
                <Field label="Mobile or email registered with the funds" hint={i?.suggested.length ? `On file: ${i.suggested.join(" or ")}` : undefined}>
                  <span className="relative block">
                    <Smartphone size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
                    <Input value={contact} onChange={(e) => setContact(e.target.value)} placeholder="98765 43210 or you@example.com" className="pl-9" autoComplete="tel" required />
                  </span>
                </Field>
                <Button variant="primary" disabled={!i || start.isPending || contact.trim().length < 5}>
                  <KeyRound size={16} /> {start.isPending ? "Sending…" : i?.practice ? "Send practice OTP" : "Send OTP"}
                </Button>
              </form>
            )}

            {step === "otp" && sync && (
              <div className="space-y-3">
                <p className="text-sm">
                  Enter the 6-digit code sent to <span className="font-medium">{sync.sent_to}</span>.
                </p>
                <ErrorNote error={verify.error} />
                <OtpBoxes value={otp} onChange={setOtp} disabled={verify.isPending} />
                <div className="flex flex-wrap items-center gap-3 text-sm">
                  {verify.isPending ? (
                    <span className="text-muted">Fetching the statement…</span>
                  ) : left > 0 ? (
                    <span className="num text-muted">Code valid for {Math.floor(left / 60)}:{String(left % 60).padStart(2, "0")}</span>
                  ) : (
                    <span className="text-loss">The code has expired.</span>
                  )}
                  <button type="button" disabled={elapsed < 30 || start.isPending} onClick={() => start.mutate()}
                    className="font-medium text-brand disabled:text-muted disabled:opacity-60">
                    {elapsed < 30 ? `Send again in ${30 - elapsed}s` : "Send again"}
                  </button>
                  <button type="button" onClick={() => setSync(null)} className="text-muted hover:text-ink">Change number</button>
                </div>
                {sync.practice_otp && (
                  <Notice><span className="text-xs">Practice mode: no real OTP was sent. Use code {sync.practice_otp}; sample funds will be added.</span></Notice>
                )}
              </div>
            )}

            {step === "done" && r && (
              <div className="space-y-3">
                <div className="flex items-center gap-2 font-medium text-gain"><CheckCircle2 size={18} /> Portfolio fetched</div>
                <ul className="space-y-0.5 text-sm text-muted">
                  <li>{r.folios_added} new folios, {r.transactions_added} new entries</li>
                  {r.duplicates > 0 && <li>{r.duplicates} entries were already here, so nothing was counted twice</li>}
                  {r.already_with_agent > 0 && <li>{r.already_with_agent} funds already come from the firm&apos;s own records</li>}
                  {[...r.skipped, ...r.warnings].slice(0, 6).map((line) => <li key={line} className="text-amber-700 dark:text-amber-300">{line}</li>)}
                </ul>
                <Button onClick={() => { setSync(null); setContact(""); }}>Done</Button>
              </div>
            )}
          </motion.div>
        </AnimatePresence>
      )}
      <p className="mt-4 flex items-start gap-1.5 text-xs text-muted">
        <ShieldCheck size={14} className="mt-px shrink-0" />
        {i?.practice
          ? "In practice mode nothing leaves this system and no data provider is contacted."
          : "The code goes straight to the data provider and is never stored. Only mutual fund holdings and transactions are read."}
      </p>
    </Card>
  );
}
