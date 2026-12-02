"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { Building2, MailCheck } from "lucide-react";
import Link from "next/link";
import { useCallback, useState } from "react";
import { AccountCard } from "@/app/forgot/account-card";
import { Button, ErrorNote, Field, Input, Select } from "@/components/ui";
import { TRIAL_DAYS } from "@/lib/legal";
import { BotCheck, MIN_PASSWORD, PasswordInput, type SignupConfig, signupFetch } from "./signup-kit";

const blank = {
  firm_name: "", name: "", email: "", mobile: "", state_code: "", gstin: "",
  arn: "ARN-", arn_valid_till: "", euin: "", password: "", accept_terms: false,
};

/** A mutual fund distributor signs up alone: firm, ARN and password, then a link to confirm the email. */
export default function SignupPage() {
  const [form, setForm] = useState(blank);
  const [again, setAgain] = useState("");
  const [botToken, setBotToken] = useState<string | null>(null);
  // a Turnstile answer works once: after a refused submit the check is drawn again for a fresh one
  const [botRound, setBotRound] = useState(0);
  const onToken = useCallback((t: string | null) => setBotToken(t), []);
  const { data: config, error: configError } = useQuery({
    queryKey: ["signup-config"],
    queryFn: () => signupFetch<SignupConfig>("/signup/config"),
    retry: false,
    staleTime: Infinity,
  });
  const send = useMutation({
    mutationFn: () =>
      signupFetch<{ status: string; email: string }>("/signup", {
        body: { ...form, gstin: form.gstin.trim() || null, euin: form.euin.trim() || null, turnstile_token: botToken },
      }),
    onError: () => {
      setBotToken(null);
      setBotRound((n) => n + 1);
    },
  });
  const resend = useMutation({ mutationFn: (email: string) => signupFetch<{ ok: boolean }>("/signup/resend", { body: { email } }) });
  const set = (k: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm((f) => ({ ...f, [k]: e.target.value }));

  const tooShort = form.password.length > 0 && form.password.length < MIN_PASSWORD;
  const mismatch = again.length > 0 && again !== form.password;
  const needsBot = config && config.turnstile.mode !== "off";
  const ready = form.accept_terms && form.password.length >= MIN_PASSWORD && again === form.password && (!needsBot || !!botToken);

  if (send.data)
    return (
      <AccountCard icon={<MailCheck size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">Check your email</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">
          We sent a link to <span className="font-medium text-ink">{send.data.email}</span>. Open it to confirm your email, then upload your ARN card.
          We check every ARN before an office opens, usually within one working day.
        </p>
        <p className="mt-2 text-sm leading-relaxed text-muted">Nothing after a few minutes? Look in the spam folder, or send the link again.</p>
        <ErrorNote error={resend.error} />
        <div className="mt-5 flex flex-wrap gap-2">
          <Button onClick={() => resend.mutate(send.data.email)} disabled={resend.isPending || resend.isSuccess}>
            {resend.isSuccess ? "Sent again" : resend.isPending ? "Sending" : "Send the link again"}
          </Button>
          <Link href="/signup/verify" className="inline-flex h-11 items-center rounded-xl px-4 text-sm font-medium text-brand hover:underline lg:h-9">
            Continue an application
          </Link>
        </div>
      </AccountCard>
    );

  if (config && !config.enabled)
    return (
      <AccountCard icon={<Building2 size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">Signing up is closed for now</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">Write to us and we will set up your office.</p>
        <Link href="/contact" className="mt-5 inline-flex h-11 items-center rounded-xl bg-brand px-4 text-sm font-medium text-white lg:h-9">Contact us</Link>
      </AccountCard>
    );

  return (
    <AccountCard icon={<Building2 size={16} />}>
      <form
        className="space-y-5"
        onSubmit={(e) => {
          e.preventDefault();
          if (ready) send.mutate();
        }}
      >
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Open your office</h1>
          <p className="mt-1 text-sm text-muted">
            For mutual fund distributors with an AMFI registration (ARN). {TRIAL_DAYS} days free once we have checked your ARN; no card needed.
          </p>
        </div>
        <ErrorNote error={configError ?? send.error} />

        <fieldset className="space-y-3">
          <legend className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted">Your firm</legend>
          <Field label="Firm name" hint="As your investors know it. You can change it later.">
            <Input required minLength={2} maxLength={160} value={form.firm_name} onChange={set("firm_name")} autoComplete="organization" autoFocus />
          </Field>
          <Field label="State">
            <Select required value={form.state_code} onChange={set("state_code")}
              options={[{ value: "", label: "Choose your state" }, ...(config?.states ?? []).map((s) => ({ value: s.code, label: s.name }))]} />
          </Field>
          <Field label="GSTIN (optional)" hint="Only if your firm is registered for GST; it goes on your invoices.">
            <Input maxLength={15} value={form.gstin} onChange={(e) => setForm((f) => ({ ...f, gstin: e.target.value.toUpperCase() }))} placeholder="27ABCDE1234F1Z5" />
          </Field>
        </fieldset>

        <fieldset className="space-y-3">
          <legend className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted">You</legend>
          <Field label="Your name">
            <Input required minLength={2} maxLength={160} value={form.name} onChange={set("name")} autoComplete="name" />
          </Field>
          <Field label="Email" hint="You will sign in with it; we send a link to confirm it.">
            <Input type="email" inputMode="email" required maxLength={160} value={form.email} onChange={set("email")} autoComplete="email" placeholder="you@example.com" />
          </Field>
          <Field label="Mobile">
            <Input type="tel" inputMode="tel" required maxLength={20} value={form.mobile} onChange={set("mobile")} autoComplete="tel" placeholder="98200 12345" />
          </Field>
        </fieldset>

        <fieldset className="space-y-3">
          <legend className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted">Your ARN</legend>
          <Field label="ARN" hint="As on your AMFI ARN card. One ARN can open only one office.">
            <Input required pattern="[Aa][Rr][Nn]-?[0-9]{1,7}" maxLength={11} value={form.arn}
              onChange={(e) => setForm((f) => ({ ...f, arn: e.target.value.toUpperCase() }))} placeholder="ARN-12345" />
          </Field>
          <div className="grid grid-cols-2 gap-3">
            <Field label="Valid till">
              <Input type="date" required value={form.arn_valid_till} onChange={set("arn_valid_till")} />
            </Field>
            <Field label="EUIN (optional)">
              <Input maxLength={7} value={form.euin} onChange={(e) => setForm((f) => ({ ...f, euin: e.target.value.toUpperCase() }))} placeholder="E123456" />
            </Field>
          </div>
        </fieldset>

        <fieldset className="space-y-3">
          <legend className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted">Password</legend>
          <Field label="Choose a password" hint={`At least ${MIN_PASSWORD} characters. A few unrelated words make a strong one.`} error={tooShort ? `Use at least ${MIN_PASSWORD} characters` : undefined}>
            <PasswordInput value={form.password} onChange={(v) => setForm((f) => ({ ...f, password: v }))} />
          </Field>
          <Field label="Type it again" error={mismatch ? "The two passwords are not the same" : undefined}>
            <PasswordInput value={again} onChange={setAgain} />
          </Field>
        </fieldset>

        <label className="flex items-start gap-2.5 text-sm">
          <input type="checkbox" className="mt-1" checked={form.accept_terms} onChange={(e) => setForm((f) => ({ ...f, accept_terms: e.target.checked }))} />
          <span className="text-muted">
            I accept the{" "}
            <Link href="/terms" target="_blank" className="font-medium text-brand hover:underline">Terms of Service</Link> and the{" "}
            <Link href="/dpa" target="_blank" className="font-medium text-brand hover:underline">Data Processing Agreement</Link> for my firm.
          </span>
        </label>

        {config && <BotCheck key={botRound} config={config.turnstile} onToken={onToken} />}

        <Button variant="primary" type="submit" className="w-full" disabled={send.isPending || !ready}>
          {send.isPending ? "Sending" : "Apply"}
        </Button>
        <p className="text-center text-sm text-muted">
          Already applied? <Link href="/signup/verify" className="font-medium text-brand hover:underline">Continue your application</Link>
          {" · "}
          <Link href="/login" className="font-medium text-brand hover:underline">Sign in</Link>
        </p>
      </form>
    </AccountCard>
  );
}
