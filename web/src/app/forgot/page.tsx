"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { KeyRound, MailCheck } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { Button, ErrorNote, Field, Input } from "@/components/ui";
import type { Brand } from "@/components/sign-in";
import { api } from "@/lib/api";
import { AccountCard, accountPost, type FirmBrand } from "./account-card";

/** Forgot password: a link to choose a new one goes to the email, if it has a login. */
export default function ForgotPage() {
  return (
    <Suspense fallback={<AccountCard icon={<KeyRound size={16} />}><div className="h-40" /></AccountCard>}>
      <Forgot />
    </Suspense>
  );
}

function Forgot() {
  // from a firm's own sign-in page (/p/<slug>), the way back leads there
  const firm = useSearchParams().get("firm");
  const slug = firm && /^[a-z0-9-]{1,60}$/i.test(firm) ? firm : null;
  const back = slug ? `/p/${encodeURIComponent(slug)}` : "/login";
  const { data: brand } = useQuery({
    queryKey: ["brand", slug],
    queryFn: () => api.get<Brand>(`/public/brand/${encodeURIComponent(slug ?? "")}`),
    enabled: !!slug,
    retry: false,
  });
  const look: FirmBrand | null = brand && slug ? { name: brand.name, slug, brand_color: brand.brand_color, logo: brand.logo, tagline: brand.tagline } : null;
  const [email, setEmail] = useState("");
  const send = useMutation({ mutationFn: () => accountPost<{ ok: boolean }>("/account/forgot", { email: email.trim() }) });

  return (
    <AccountCard firm={look} icon={send.isSuccess ? <MailCheck size={16} /> : <KeyRound size={16} />}>
      {send.isSuccess ? (
        <>
          <h1 className="text-lg font-semibold tracking-tight">Check your email</h1>
          <p className="mt-2 text-sm leading-relaxed text-muted">
            If <span className="font-medium text-ink">{email.trim()}</span> has a login, a link to choose a new password is on its way. It works
            once, for 30 minutes.
          </p>
          <p className="mt-2 text-sm leading-relaxed text-muted">Nothing arrived after a few minutes? Look in the spam folder, check the address, or ask your adviser or your firm.</p>
          <div className="mt-5 flex flex-wrap gap-2">
            <Link href={back} className="inline-flex h-11 items-center rounded-xl bg-brand px-4 text-sm font-medium text-white lg:h-9">Back to sign in</Link>
            <Button onClick={() => send.reset()}>Use another email</Button>
          </div>
        </>
      ) : (
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            send.mutate();
          }}
        >
          <div>
            <h1 className="text-lg font-semibold tracking-tight">Forgot your password?</h1>
            <p className="mt-1 text-sm text-muted">Enter the email you sign in with. We will send you a link to choose a new password.</p>
          </div>
          <ErrorNote error={send.error} />
          <Field label="Email">
            <Input type="email" inputMode="email" autoComplete="username" required maxLength={200} value={email} onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com" autoFocus />
          </Field>
          <Button variant="primary" type="submit" className="w-full" disabled={send.isPending || !email.trim()}>
            {send.isPending ? "Sending" : "Send me a link"}
          </Button>
          <p className="text-center text-sm">
            <Link href={back} className="font-medium text-brand hover:underline">Back to sign in</Link>
          </p>
        </form>
      )}
    </AccountCard>
  );
}
