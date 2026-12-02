"use client";

import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, BarChart3, Eye, EyeOff, KeyRound, Layers, Loader2, Lock, Mail, PieChart, ShieldCheck } from "lucide-react";
import { motion } from "motion/react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { RecoveryCodes, TotpQr, type TotpSetup } from "@/components/account/two-factor";
import { ErrorNote } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { homeFor, type Me } from "@/lib/session";
import { setBrand } from "@/lib/theme";
import { motion as tokens } from "@/lib/tokens";

export type Brand = {
  name: string; tagline: string | null; brand_color: string; logo: string | null; contact_email: string | null; phone: string | null;
  /** the firm's primary ARN, for the distributor disclosure (when the API sends it) */
  arn?: string | null;
};

/** What POST /auth/login answers: the user, or a second step to take. */
type Challenge = { mfa: "verify" | "enrol"; challenge: string; expires_in: number; name: string } & Partial<TotpSetup>;
type Done = Me & { recovery_codes?: string[]; recovery_codes_left?: number };
type Step =
  | { kind: "password" }
  | { kind: "verify"; challenge: string; name: string }
  | { kind: "enrol"; challenge: string; name: string; setup: TotpSetup }
  | { kind: "codes"; me: Me; codes: string[] }
  | { kind: "recovery-used"; me: Me; left: number };

/** Sign-in calls go straight to fetch: a wrong password must stay on this page, not bounce to /login. */
async function authPost<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`/api${path}`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let message = res.status === 429 ? "Too many attempts. Wait a few minutes and try again." : "Something went wrong. Try again.";
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {}
    throw new ApiError(res.status, message);
  }
  return res.json();
}

const POINTS = [
  { icon: Layers, text: "Every investment in one place, whichever platform holds it" },
  { icon: PieChart, text: "How your money is spread across funds, stocks, deposits and more" },
  { icon: BarChart3, text: "Value, gains and returns, updated with each day's NAV" },
  { icon: ShieldCheck, text: "Your own private sign-in; nobody else sees your portfolio" },
];

function Mark({ brand, size }: { brand?: Brand; size: number }) {
  const name = brand?.name ?? "MFD Office";
  if (brand?.logo)
    // eslint-disable-next-line @next/next/no-img-element
    return <img src={brand.logo} alt="" style={{ width: size, height: size }} className="rounded-2xl bg-white object-contain p-1 shadow-lg" />;
  return (
    <span style={{ width: size, height: size }} className="flex items-center justify-center rounded-2xl bg-white/20 text-base font-semibold text-white ring-1 ring-white/30 backdrop-blur">
      {name.split(/\s+/).map((w) => w[0]).slice(0, 2).join("").toUpperCase()}
    </span>
  );
}

/** Slow-moving light shapes over the brand colour. Pure CSS transforms, so it costs nothing. */
function Glow() {
  return (
    <div aria-hidden className="pointer-events-none absolute inset-0 overflow-hidden">
      <motion.div className="absolute -left-24 -top-24 h-96 w-96 rounded-full bg-white/20 blur-3xl"
        animate={{ x: [0, 60, 0], y: [0, 40, 0] }} transition={{ duration: 18, repeat: Infinity, ease: "easeInOut" }} />
      <motion.div className="absolute -bottom-32 right-0 h-[28rem] w-[28rem] rounded-full bg-black/20 blur-3xl"
        animate={{ x: [0, -50, 0], y: [0, -30, 0] }} transition={{ duration: 22, repeat: Infinity, ease: "easeInOut" }} />
      <div className="absolute inset-0 bg-[radial-gradient(circle_at_1px_1px,rgba(255,255,255,0.12)_1px,transparent_0)] [background-size:22px_22px]" />
    </div>
  );
}

/** The sign-in screen. With `brand` it carries an agent's name, logo and colour (their white-label link). */
export function SignIn({ brand }: { brand?: Brand }) {
  const router = useRouter();
  const client = useQueryClient();
  // on an agent's own page (/p/<slug>) only that firm's logins may sign in
  const { slug } = useParams<{ slug?: string }>();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [show, setShow] = useState(false);
  const [code, setCode] = useState("");
  const [useRecovery, setUseRecovery] = useState(false);
  const [step, setStep] = useState<Step>({ kind: "password" });
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (brand) setBrand(brand.brand_color);
  }, [brand]);

  function enter(me: Me) {
    client.setQueryData(["me"], me);
    router.replace(homeFor(me.role));
  }

  function restart(err?: unknown) {
    setStep({ kind: "password" });
    setCode("");
    setUseRecovery(false);
    setError(err ?? null);
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await authPost<Done | Challenge>("/auth/login", { email, password, firm_slug: brand && slug ? slug : undefined });
      if ("mfa" in res) {
        setCode("");
        if (res.mfa === "enrol" && res.secret && res.qr_svg && res.otpauth_uri)
          setStep({ kind: "enrol", challenge: res.challenge, name: res.name, setup: { secret: res.secret, qr_svg: res.qr_svg, otpauth_uri: res.otpauth_uri } });
        else setStep({ kind: "verify", challenge: res.challenge, name: res.name });
        setBusy(false);
        return;
      }
      enter(res);
    } catch (err) {
      setError(err);
      setBusy(false);
    }
  }

  async function submitCode(e: React.FormEvent) {
    e.preventDefault();
    if (step.kind !== "verify" && step.kind !== "enrol") return;
    setBusy(true);
    setError(null);
    try {
      const res = await authPost<Done>("/auth/login/mfa", { challenge_token: step.challenge, otp: code });
      setPassword("");
      setBusy(false);
      if (res.recovery_codes) setStep({ kind: "codes", me: res, codes: res.recovery_codes });
      else if (res.recovery_codes_left !== undefined) setStep({ kind: "recovery-used", me: res, left: res.recovery_codes_left });
      else enter(res);
    } catch (err) {
      setBusy(false);
      // an expired or spent second step starts over from the password
      if (err instanceof ApiError && err.status === 401) restart(err);
      else setError(err);
    }
  }

  const name = brand?.name ?? "MFD Office";
  const headline = brand?.tagline ?? "See where all your money is invested.";
  const input =
    "h-12 w-full rounded-xl border border-line bg-surface pl-10 pr-3 text-[16px] outline-none transition placeholder:text-muted/70 focus:border-brand focus:ring-4 focus:ring-brand/12 lg:text-sm";

  return (
    <div className="flex min-h-dvh flex-col bg-canvas lg:grid lg:grid-cols-[1.1fr_1fr]">
      {/* brand panel: a header on a phone, the left half on a computer */}
      <div className="relative flex shrink-0 flex-col justify-between overflow-hidden bg-brand-deep px-6 pb-14 pt-[calc(1.5rem+env(safe-area-inset-top))] text-white lg:px-14 lg:py-12">
        <Glow />
        <div className="relative flex items-center gap-3">
          <Mark brand={brand} size={44} />
          <div className="text-lg font-semibold tracking-tight">{name}</div>
        </div>
        <div className="relative mt-8 lg:mt-0">
          <motion.h1
            initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.5, ease: tokens.easeOut }}
            className="max-w-lg text-[28px] font-semibold leading-tight tracking-tight lg:text-[44px]"
          >
            {headline}
          </motion.h1>
          <ul className="mt-8 hidden space-y-4 lg:block">
            {POINTS.map(({ icon: Icon, text }, i) => (
              <motion.li key={text} className="flex items-center gap-3 text-white/90"
                initial={{ opacity: 0, x: -10 }} animate={{ opacity: 1, x: 0 }} transition={{ duration: 0.45, delay: 0.15 + i * 0.08, ease: tokens.easeOut }}>
                <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-white/15 backdrop-blur"><Icon size={18} /></span>
                {text}
              </motion.li>
            ))}
          </ul>
        </div>
        <p className="relative mt-6 hidden text-xs text-white/70 lg:block">Mutual fund investments are subject to market risks. Read all scheme related documents carefully.</p>
      </div>

      {/* form: a sheet over the brand colour on a phone */}
      <div className="relative -mt-8 flex flex-1 items-start justify-center rounded-t-[28px] bg-canvas px-6 pb-[calc(2rem+env(safe-area-inset-bottom))] pt-8 lg:mt-0 lg:items-center lg:rounded-none lg:p-12">
        <motion.div
          key={step.kind}
          className="w-full max-w-sm"
          initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4, delay: step.kind === "password" ? 0.1 : 0, ease: tokens.easeOut }}
        >
          {step.kind === "password" && (
            <form onSubmit={submit} className="space-y-4">
              <div className="mb-2">
                <h2 className="text-2xl font-semibold tracking-tight">Welcome back</h2>
                <p className="mt-1 text-sm text-muted">{brand ? `Sign in to ${brand.name} with the details your adviser gave you.` : "Agents, their teams and investors all sign in here."}</p>
              </div>
              <ErrorNote error={error} />
              <label className="block">
                <span className="mb-1.5 block text-xs font-medium text-muted">Email</span>
                <span className="relative block">
                  <Mail size={16} className="pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 text-muted" />
                  <input type="email" inputMode="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@example.com" className={input} />
                </span>
              </label>
              <label className="block">
                <span className="mb-1.5 flex items-center justify-between text-xs font-medium text-muted">
                  Password
                  <Link href={slug && brand ? `/forgot?firm=${encodeURIComponent(slug)}` : "/forgot"} className="font-medium text-brand hover:underline">Forgot password?</Link>
                </span>
                <span className="relative block">
                  <Lock size={16} className="pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 text-muted" />
                  <input type={show ? "text" : "password"} autoComplete="current-password" required maxLength={200} value={password} onChange={(e) => setPassword(e.target.value)} className={`${input} pr-11`} />
                  <button type="button" onClick={() => setShow((s) => !s)} aria-label={show ? "Hide password" : "Show password"} className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded-lg p-2 text-muted hover:text-ink">
                    {show ? <EyeOff size={16} /> : <Eye size={16} />}
                  </button>
                </span>
              </label>
              <button
                disabled={busy}
                className="flex h-12 w-full items-center justify-center gap-2 rounded-xl bg-brand font-medium text-white shadow-lg shadow-brand/25 transition active:scale-[0.98] disabled:opacity-70"
              >
                {busy && <Loader2 size={18} className="animate-spin" />}
                {busy ? "Signing in" : "Sign in"}
              </button>
              {brand ? (
                <>
                  <p className="text-center text-[11px] leading-relaxed text-muted">
                    {brand.name} is an AMFI-registered mutual fund distributor{brand.arn ? ` (${brand.arn})` : ""} and receives commission from fund houses on investments made through it.
                  </p>
                  {slug && (
                    <p className="text-center text-[11px] text-muted">
                      <Link href={`/p/${encodeURIComponent(slug)}/privacy`} className="font-medium text-brand hover:underline">Privacy notice</Link>
                    </p>
                  )}
                </>
              ) : (
                <>
                  <p className="text-center text-sm text-muted">
                    New distributor? <Link href="/signup" className="font-medium text-brand hover:underline">Open your office</Link>
                  </p>
                  <p className="flex justify-center gap-3 text-[11px] text-muted">
                    <Link href="/terms" className="hover:text-ink hover:underline">Terms</Link>
                    <Link href="/privacy" className="hover:text-ink hover:underline">Privacy</Link>
                  </p>
                </>
              )}
              <p className="pt-4 text-center text-[11px] text-muted/80 lg:hidden">Mutual fund investments are subject to market risks. Read all scheme related documents carefully.</p>
            </form>
          )}

          {(step.kind === "verify" || step.kind === "enrol") && (
            <form onSubmit={submitCode} className="space-y-4">
              <button type="button" onClick={() => restart()} className="-ml-1 flex items-center gap-1 rounded-lg px-1 py-1 text-sm text-muted hover:text-ink">
                <ArrowLeft size={16} /> Back
              </button>
              <div>
                <h2 className="text-2xl font-semibold tracking-tight">{step.kind === "enrol" ? "Set up two-step verification" : "Two-step verification"}</h2>
                <p className="mt-1 text-sm text-muted">
                  {step.kind === "enrol"
                    ? "Your account needs a code from your phone as well as your password. Set it up once now."
                    : useRecovery
                      ? "Enter one of the recovery codes you saved when you set this up. Each works once."
                      : "Enter the 6-digit code from your authenticator app."}
                </p>
              </div>
              {step.kind === "enrol" && <TotpQr setup={step.setup} />}
              <ErrorNote error={error} />
              <label className="block">
                <span className="mb-1.5 block text-xs font-medium text-muted">{useRecovery ? "Recovery code" : "Code"}</span>
                <span className="relative block">
                  <KeyRound size={16} className="pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 text-muted" />
                  <input
                    key={useRecovery ? "recovery" : "totp"}
                    autoFocus
                    required
                    value={code}
                    onChange={(e) => setCode(e.target.value)}
                    inputMode={useRecovery ? "text" : "numeric"}
                    autoComplete="one-time-code"
                    maxLength={useRecovery ? 14 : 7}
                    placeholder={useRecovery ? "xxxxx-xxxxx" : "123456"}
                    className={`${input} font-mono tracking-[0.2em]`}
                  />
                </span>
              </label>
              <button
                disabled={busy || !code.trim()}
                className="flex h-12 w-full items-center justify-center gap-2 rounded-xl bg-brand font-medium text-white shadow-lg shadow-brand/25 transition active:scale-[0.98] disabled:opacity-70"
              >
                {busy && <Loader2 size={18} className="animate-spin" />}
                {busy ? "Checking" : step.kind === "enrol" ? "Turn on and sign in" : "Sign in"}
              </button>
              {step.kind === "verify" && (
                <button type="button" onClick={() => { setUseRecovery((r) => !r); setCode(""); setError(null); }} className="w-full text-center text-sm font-medium text-brand hover:underline">
                  {useRecovery ? "Use the authenticator app instead" : "Lost your phone? Use a recovery code"}
                </button>
              )}
            </form>
          )}

          {step.kind === "codes" && (
            <div className="space-y-4">
              <div>
                <h2 className="text-2xl font-semibold tracking-tight">Save your recovery codes</h2>
                <p className="mt-1 text-sm text-muted">Two-step verification is on.</p>
              </div>
              <RecoveryCodes codes={step.codes} />
              <button onClick={() => enter(step.me)} className="flex h-12 w-full items-center justify-center rounded-xl bg-brand font-medium text-white shadow-lg shadow-brand/25 transition active:scale-[0.98]">
                I have saved them, continue
              </button>
            </div>
          )}

          {step.kind === "recovery-used" && (
            <div className="space-y-4">
              <h2 className="text-2xl font-semibold tracking-tight">You are signed in</h2>
              <p className="text-sm">
                That recovery code has now been used. You have {step.left} left.
                {step.left <= 3 && " Make new ones from your account's security page."}
              </p>
              <button onClick={() => enter(step.me)} className="flex h-12 w-full items-center justify-center rounded-xl bg-brand font-medium text-white shadow-lg shadow-brand/25 transition active:scale-[0.98]">
                Continue
              </button>
            </div>
          )}
        </motion.div>
      </div>
    </div>
  );
}
