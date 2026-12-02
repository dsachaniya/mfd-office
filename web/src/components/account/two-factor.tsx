"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, Download, ShieldCheck, ShieldOff } from "lucide-react";
import { useState } from "react";
import { Badge, Button, Card, ErrorNote, Field, Input, Modal, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

export type TwoStepStatus = { on: boolean; required: boolean; enabled_at: string | null; recovery_codes_left: number };
export type TotpSetup = { secret: string; otpauth_uri: string; qr_svg: string };

const codeInput = "font-mono tracking-[0.3em] text-center text-lg lg:text-base";

/** The QR code to scan, with the key spelled out for typing in by hand. */
export function TotpQr({ setup }: { setup: TotpSetup }) {
  return (
    <div className="flex flex-col items-center gap-3 sm:flex-row sm:items-start">
      {/* the API makes this SVG itself from the otpauth link; it holds nothing from the user */}
      <div className="h-40 w-40 shrink-0 rounded-xl bg-white p-2 [&_svg]:h-full [&_svg]:w-full" dangerouslySetInnerHTML={{ __html: setup.qr_svg }} />
      <div className="text-sm">
        <p>Scan this with an authenticator app (Google Authenticator, Microsoft Authenticator, Authy or similar).</p>
        <p className="mt-2 text-xs text-muted">Can&apos;t scan? Type this key into the app instead:</p>
        <p className="mt-1 break-all font-mono text-sm font-medium">{setup.secret}</p>
      </div>
    </div>
  );
}

/** Recovery codes, shown once, with copy and download. */
export function RecoveryCodes({ codes }: { codes: string[] }) {
  const [copied, setCopied] = useState(false);
  const text = codes.join("\n");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {}
  };
  const download = () => {
    const url = URL.createObjectURL(new Blob([`Recovery codes\nEach code works once.\n\n${text}\n`], { type: "text/plain" }));
    const a = Object.assign(document.createElement("a"), { href: url, download: "recovery-codes.txt" });
    a.click();
    URL.revokeObjectURL(url);
  };
  return (
    <div className="space-y-3">
      <p className="text-sm">
        Keep these somewhere safe, away from your phone. If you lose your phone, each code lets you sign in once.
        <strong className="font-medium"> They will not be shown again.</strong>
      </p>
      <ul className="grid grid-cols-2 gap-2 rounded-xl bg-surface-2 p-3 font-mono text-sm">
        {codes.map((c) => <li key={c}>{c}</li>)}
      </ul>
      <div className="flex flex-wrap gap-2">
        <Button type="button" small onClick={copy}>{copied ? <Check size={14} /> : <Copy size={14} />}{copied ? "Copied" : "Copy"}</Button>
        <Button type="button" small onClick={download}><Download size={14} />Download</Button>
      </div>
    </div>
  );
}

function useStatus() {
  return useQuery({ queryKey: ["auth", "mfa"], queryFn: () => api.get<TwoStepStatus>("/auth/mfa") });
}

/** Turn on in three steps: password, scan and confirm a code, save the recovery codes. */
function SetUp({ open, onClose }: { open: boolean; onClose: () => void }) {
  const client = useQueryClient();
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const start = useMutation({ mutationFn: () => api.post<TotpSetup>("/auth/mfa/setup", { password }) });
  const enable = useMutation({
    mutationFn: () => api.post<{ recovery_codes: string[] }>("/auth/mfa/enable", { otp: code }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["auth"] });
      client.invalidateQueries({ queryKey: ["me"] });
    },
  });
  const close = () => {
    setPassword("");
    setCode("");
    start.reset();
    enable.reset();
    onClose();
  };
  return (
    <Modal title="Turn on two-step verification" open={open} onClose={close}>
      {enable.data ? (
        <>
          <RecoveryCodes codes={enable.data.recovery_codes} />
          <div className="mt-4 flex justify-end">
            <Button variant="primary" onClick={close}>I have saved them</Button>
          </div>
        </>
      ) : start.data ? (
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            enable.mutate();
          }}
        >
          <TotpQr setup={start.data} />
          <ErrorNote error={enable.error} />
          <Field label="The 6-digit code the app shows">
            <Input inputMode="numeric" autoComplete="one-time-code" maxLength={7} value={code} onChange={(e) => { enable.reset(); setCode(e.target.value); }} className={codeInput} autoFocus required />
          </Field>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={close}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={code.replace(/\D/g, "").length !== 6 || enable.isPending}>Turn on</Button>
          </div>
        </form>
      ) : (
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            start.mutate();
          }}
        >
          <p className="text-sm text-muted">Each time you sign in you will also enter a code from an app on your phone, so a stolen password is not enough to get in.</p>
          <ErrorNote error={start.error} />
          <Field label="Your password">
            <Input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} autoFocus required />
          </Field>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={close}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={!password || start.isPending}>Continue</Button>
          </div>
        </form>
      )}
    </Modal>
  );
}

/** Ten new recovery codes (the old ones stop working), confirmed with a code. */
function NewCodes({ open, onClose }: { open: boolean; onClose: () => void }) {
  const client = useQueryClient();
  const [code, setCode] = useState("");
  const renew = useMutation({
    mutationFn: () => api.post<{ recovery_codes: string[] }>("/auth/mfa/recovery-codes", { otp: code }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["auth", "mfa"] }),
  });
  const close = () => {
    setCode("");
    renew.reset();
    onClose();
  };
  return (
    <Modal title="New recovery codes" open={open} onClose={close}>
      {renew.data ? (
        <>
          <RecoveryCodes codes={renew.data.recovery_codes} />
          <div className="mt-4 flex justify-end"><Button variant="primary" onClick={close}>I have saved them</Button></div>
        </>
      ) : (
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); renew.mutate(); }}>
          <p className="text-sm text-muted">Your current recovery codes will stop working.</p>
          <ErrorNote error={renew.error} />
          <Field label="A code from your authenticator app">
            <Input inputMode="numeric" autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value)} className={codeInput} autoFocus required />
          </Field>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={close}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={!code || renew.isPending}>Make new codes</Button>
          </div>
        </form>
      )}
    </Modal>
  );
}

function TurnOff({ open, onClose }: { open: boolean; onClose: () => void }) {
  const client = useQueryClient();
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const off = useMutation({
    meta: { toast: "Two-step verification is off" },
    mutationFn: () => api.post("/auth/mfa/disable", { password, otp: code }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["auth"] });
      client.invalidateQueries({ queryKey: ["me"] });
      close();
    },
  });
  function close() {
    setPassword("");
    setCode("");
    off.reset();
    onClose();
  }
  return (
    <Modal title="Turn off two-step verification" open={open} onClose={close}>
      <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); off.mutate(); }}>
        <p className="text-sm text-muted">Signing in will need only your password again.</p>
        <ErrorNote error={off.error} />
        <Field label="Your password">
          <Input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required />
        </Field>
        <Field label="A code from your app, or a recovery code">
          <Input autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value)} required />
        </Field>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={close}>Cancel</Button>
          <Button variant="danger" type="submit" disabled={!password || !code || off.isPending}>Turn off</Button>
        </div>
      </form>
    </Modal>
  );
}

/** The account page's two-step verification card. */
export function TwoFactor({ className }: { className?: string }) {
  const { data, isLoading, error } = useStatus();
  const [dialog, setDialog] = useState<"setup" | "codes" | "off" | null>(null);
  return (
    <Card title="Two-step verification" className={className ?? "max-w-xl"} action={data && <Badge tone={data.on ? "green" : "grey"}>{data.on ? "On" : "Off"}</Badge>}>
      <ErrorNote error={error} />
      {isLoading || !data ? (
        <Skeleton className="h-16" />
      ) : data.on ? (
        <div className="space-y-3">
          <p className="flex items-start gap-2 text-sm">
            <ShieldCheck size={18} className="mt-0.5 shrink-0 text-gain" />
            <span>Signing in needs your password and a code from your authenticator app{data.enabled_at ? `, since ${fmtDate(data.enabled_at)}` : ""}.</span>
          </p>
          <p className={data.recovery_codes_left <= 3 ? "text-sm text-loss" : "text-sm text-muted"}>
            {data.recovery_codes_left} of 10 recovery codes left.{data.recovery_codes_left <= 3 && " Make new ones soon."}
          </p>
          <div className="flex flex-wrap gap-2">
            <Button small onClick={() => setDialog("codes")}>New recovery codes</Button>
            {!data.required && <Button small variant="danger" onClick={() => setDialog("off")}>Turn off</Button>}
          </div>
          {data.required && <p className="text-xs text-muted">Your account must keep two-step verification on. If you lose your phone, use a recovery code, or ask a partner of your firm, or the platform owner, to reset it.</p>}
        </div>
      ) : (
        <div className="space-y-3">
          <p className="flex items-start gap-2 text-sm">
            <ShieldOff size={18} className="mt-0.5 shrink-0 text-muted" />
            <span>Add a code from your phone to every sign-in, so a stolen password alone cannot open your account.</span>
          </p>
          {data.required && <p className="text-sm text-loss">Your account needs this turned on.</p>}
          <Button variant="primary" small onClick={() => setDialog("setup")}>Turn on</Button>
        </div>
      )}
      <SetUp open={dialog === "setup"} onClose={() => setDialog(null)} />
      <NewCodes open={dialog === "codes"} onClose={() => setDialog(null)} />
      <TurnOff open={dialog === "off"} onClose={() => setDialog(null)} />
    </Card>
  );
}

/** For the team and admin pages: clear someone's two-step set-up after they lose their phone. */
export function ResetTwoFactor({ user, small = true }: { user: { id: number; name: string }; small?: boolean }) {
  const [open, setOpen] = useState(false);
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const reset = useMutation({
    meta: { toast: "Two-step verification reset" },
    mutationFn: async () => {
      if (needCode) await api.post("/auth/mfa/confirm", { otp: code });
      return api.post(`/auth/users/${user.id}/mfa/reset`);
    },
    onSuccess: () => close(),
    onError: (err) => {
      if (err instanceof Error && /authenticator/i.test(err.message)) setNeedCode(true);
    },
  });
  function close() {
    setOpen(false);
    setCode("");
    setNeedCode(false);
    reset.reset();
  }
  return (
    <>
      <Button small={small} onClick={() => setOpen(true)}>Reset two-step</Button>
      <Modal title={`Reset two-step verification for ${user.name}`} open={open} onClose={close}>
        <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); reset.mutate(); }}>
          <p className="text-sm">
            Do this only after checking it is really them, in person or on a call. They will be signed out everywhere and will set up two-step verification again at their next sign-in.
          </p>
          <ErrorNote error={reset.error} />
          {needCode && (
            <Field label="Your own authenticator code, to confirm it is you">
              <Input inputMode="numeric" autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value)} className={codeInput} autoFocus required />
            </Field>
          )}
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={close}>Cancel</Button>
            <Button variant="danger" type="submit" disabled={reset.isPending || (needCode && !code)}>Reset</Button>
          </div>
        </form>
      </Modal>
    </>
  );
}
