"use client";

import { useQueryClient } from "@tanstack/react-query";
import { KeyRound, ShieldCheck, UserPlus } from "lucide-react";
import { useParams, useRouter } from "next/navigation";
import { useState } from "react";
import { AccountCard, accountPost, expiresIn, LinkProblem, useLink, useNewPassword } from "@/app/forgot/account-card";
import { RecoveryCodes, TotpQr, type TotpSetup } from "@/components/account/two-factor";
import { Button, ErrorNote, Field, Input } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { homeFor, type Me } from "@/lib/session";

/** What POST /auth/login answers: the user, or a second step. */
type Challenge = { mfa: "verify" | "enrol"; challenge: string; name: string } & Partial<TotpSetup>;
type Done = Me & { recovery_codes?: string[] };
type Step =
  | { kind: "password" }
  | { kind: "offer"; me: Me } // signed in; two-step verification is offered, not required
  | { kind: "setup"; me: Me; setup: TotpSetup } // turning it on by choice
  | { kind: "enrol"; challenge: string; setup: TotpSetup } // the role must have it: sign-in finishes with a code
  | { kind: "verify"; challenge: string } // already had it (an invite sent again after a reset)
  | { kind: "codes"; me: Me; codes: string[] };

const ROLE: Record<string, string> = { partner: "a partner", staff: "a member of the team", rm: "a relationship manager", subbroker: "a sub-broker", client: "an investor", owner: "the platform owner" };
const codeInput = "font-mono tracking-[0.3em] text-center text-lg lg:text-base";

/** The page an invite opens: the person chooses their own password, then may turn on two-step verification. */
export default function InvitePage() {
  const { token } = useParams<{ token: string }>();
  const router = useRouter();
  const client = useQueryClient();
  const { data: info, error: linkError, isLoading } = useLink(token);
  const pw = useNewPassword();
  const [step, setStep] = useState<Step>({ kind: "password" });
  const [code, setCode] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  // kept only until this page is left: turning on two-step verification asks for it again
  const [chosen, setChosen] = useState("");

  function enter(me: Me) {
    client.setQueryData(["me"], me);
    router.replace(homeFor(me.role));
  }

  async function run(work: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await work();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  const accept = (e: React.FormEvent) => {
    e.preventDefault();
    if (!pw.ok || !info) return;
    const password = pw.password;
    run(async () => {
      const done = await accountPost<{ email: string }>("/account/invite/accept", { token, password });
      setChosen(password);
      pw.clear();
      const res = await accountPost<Done | Challenge>("/auth/login", { email: done.email, password });
      setCode("");
      if ("mfa" in res) {
        if (res.mfa === "enrol" && res.secret && res.qr_svg && res.otpauth_uri)
          setStep({ kind: "enrol", challenge: res.challenge, setup: { secret: res.secret, qr_svg: res.qr_svg, otpauth_uri: res.otpauth_uri } });
        else setStep({ kind: "verify", challenge: res.challenge });
      } else if (res.two_step?.on) enter(res);
      else setStep({ kind: "offer", me: res });
    });
  };

  const finishSignIn = (e: React.FormEvent) => {
    e.preventDefault();
    if (step.kind !== "enrol" && step.kind !== "verify") return;
    run(async () => {
      try {
        const res = await accountPost<Done>("/auth/login/mfa", { challenge_token: step.challenge, otp: code });
        if (res.recovery_codes) setStep({ kind: "codes", me: res, codes: res.recovery_codes });
        else enter(res);
      } catch (err) {
        // the second step ran out: the password is set, so signing in normally is the way on
        if (err instanceof ApiError && err.status === 401) router.replace("/login");
        throw err;
      }
    });
  };

  const startSetup = () => {
    if (step.kind !== "offer") return;
    const me = step.me;
    run(async () => {
      const setup = await accountPost<TotpSetup>("/auth/mfa/setup", { password: chosen });
      setCode("");
      setStep({ kind: "setup", me, setup });
    });
  };

  const finishSetup = (e: React.FormEvent) => {
    e.preventDefault();
    if (step.kind !== "setup") return;
    const me = step.me;
    run(async () => {
      const res = await accountPost<{ recovery_codes: string[] }>("/auth/mfa/enable", { otp: code });
      setChosen("");
      setStep({ kind: "codes", me: { ...me, two_step: { on: true, required: me.two_step?.required ?? false } }, codes: res.recovery_codes });
    });
  };

  if (isLoading) return <AccountCard icon={<UserPlus size={16} />}><div className="h-56" /></AccountCard>;
  if (step.kind === "password" && (linkError || !info || info.purpose !== "invite"))
    return (
      <LinkProblem error={linkError ?? new Error("This is not an invite link.")}>
        <p className="mt-3 text-sm text-muted">An invite works once, for 7 days. Ask whoever invited you to send it again. If you already chose a password, sign in with it, or use Forgot password on the sign-in page.</p>
      </LinkProblem>
    );

  const firm = info?.firm ?? null;
  const org = firm?.name ?? "MFD Office";
  return (
    <AccountCard firm={firm} icon={<UserPlus size={16} />}>
      {step.kind === "password" && info && (
        <form className="space-y-4" onSubmit={accept}>
          <div>
            <h1 className="text-lg font-semibold tracking-tight">Welcome, {info.name}</h1>
            <p className="mt-1 text-sm text-muted">
              {info.role === "client"
                ? `${org} has made you a login to see all your investments in one place.`
                : `You are invited to ${org} as ${ROLE[info.role] ?? "a user"}.`}{" "}
              Choose a password to start. You will sign in with {info.email}.
            </p>
          </div>
          <ErrorNote error={error} />
          {pw.fields}
          {info.two_step.required && <p className="text-xs text-muted">Your account also needs two-step verification: next you will scan a code with an authenticator app on your phone.</p>}
          <Button variant="primary" type="submit" className="w-full" disabled={!pw.ok || busy}>
            {busy ? "Saving" : "Save password and sign in"}
          </Button>
          <p className="text-center text-xs text-muted">This invite works for {expiresIn(info.expires_at)} more.</p>
        </form>
      )}

      {(step.kind === "enrol" || step.kind === "verify") && (
        <form className="space-y-4" onSubmit={finishSignIn}>
          <div>
            <h1 className="text-lg font-semibold tracking-tight">{step.kind === "enrol" ? "Set up two-step verification" : "Two-step verification"}</h1>
            <p className="mt-1 text-sm text-muted">
              {step.kind === "enrol"
                ? "Your password is saved. Your account also needs a code from your phone at each sign-in. Set it up once now."
                : "Your password is saved. Enter the 6-digit code from your authenticator app to sign in."}
            </p>
          </div>
          {step.kind === "enrol" && <TotpQr setup={step.setup} />}
          <ErrorNote error={error} />
          <Field label="The 6-digit code the app shows">
            <Input inputMode="numeric" autoComplete="one-time-code" maxLength={14} value={code} onChange={(e) => setCode(e.target.value)} className={codeInput} autoFocus required />
          </Field>
          <Button variant="primary" type="submit" className="w-full" disabled={busy || !code.trim()}>
            {busy ? "Checking" : step.kind === "enrol" ? "Turn on and sign in" : "Sign in"}
          </Button>
        </form>
      )}

      {step.kind === "offer" && (
        <div className="space-y-4">
          <div>
            <h1 className="flex items-center gap-2 text-lg font-semibold tracking-tight"><ShieldCheck size={20} className="text-gain" /> You are signed in</h1>
            <p className="mt-1 text-sm text-muted">
              One more, optional step: add a code from your phone to every sign-in, so a stolen password alone cannot open your account. It takes a minute,
              with an app such as Google Authenticator or Microsoft Authenticator.
            </p>
          </div>
          <ErrorNote error={error} />
          <div className="flex flex-col gap-2 sm:flex-row">
            <Button variant="primary" className="sm:flex-1" disabled={busy} onClick={startSetup}>
              <KeyRound size={16} /> Turn on two-step verification
            </Button>
            <Button className="sm:flex-1" disabled={busy} onClick={() => enter(step.me)}>Not now</Button>
          </div>
          <p className="text-xs text-muted">You can turn it on later from your account&apos;s security page.</p>
        </div>
      )}

      {step.kind === "setup" && (
        <form className="space-y-4" onSubmit={finishSetup}>
          <h1 className="text-lg font-semibold tracking-tight">Turn on two-step verification</h1>
          <TotpQr setup={step.setup} />
          <ErrorNote error={error} />
          <Field label="The 6-digit code the app shows">
            <Input inputMode="numeric" autoComplete="one-time-code" maxLength={7} value={code} onChange={(e) => setCode(e.target.value)} className={codeInput} autoFocus required />
          </Field>
          <div className="flex flex-col gap-2 sm:flex-row">
            <Button variant="primary" type="submit" className="sm:flex-1" disabled={busy || code.replace(/\D/g, "").length !== 6}>Turn on</Button>
            <Button type="button" className="sm:flex-1" onClick={() => enter(step.me)}>Skip for now</Button>
          </div>
        </form>
      )}

      {step.kind === "codes" && (
        <div className="space-y-4">
          <div>
            <h1 className="text-lg font-semibold tracking-tight">Save your recovery codes</h1>
            <p className="mt-1 text-sm text-muted">Two-step verification is on.</p>
          </div>
          <RecoveryCodes codes={step.codes} />
          <Button variant="primary" className="w-full" onClick={() => enter(step.me)}>I have saved them, continue</Button>
        </div>
      )}
    </AccountCard>
  );
}
