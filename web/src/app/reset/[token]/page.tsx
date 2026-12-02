"use client";

import { useMutation } from "@tanstack/react-query";
import { CheckCircle2, KeyRound } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { AccountCard, accountPost, expiresIn, type FirmBrand, LinkProblem, signInHref, useLink, useNewPassword } from "@/app/forgot/account-card";
import { Button, ErrorNote } from "@/components/ui";

type Done = { ok: boolean; email: string; signed_out: number; firm: FirmBrand | null };

/** The page a reset link opens: choose a new password. Every device signed in is signed out. */
export default function ResetPage() {
  const { token } = useParams<{ token: string }>();
  const { data: info, error, isLoading } = useLink(token);
  const pw = useNewPassword();
  const save = useMutation({
    mutationFn: () => accountPost<Done>("/account/reset", { token, password: pw.password }),
    onSuccess: () => pw.clear(),
  });

  if (isLoading) return <AccountCard icon={<KeyRound size={16} />}><div className="h-48" /></AccountCard>;
  if (save.data)
    return (
      <AccountCard firm={save.data.firm} icon={<CheckCircle2 size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">Your password is changed</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">
          Sign in with {save.data.email} and your new password.
          {save.data.signed_out > 0 && " Every device that was signed in has been signed out."}
        </p>
        <Link href={signInHref(save.data.firm)} className="mt-5 inline-flex h-11 items-center rounded-xl bg-brand px-4 text-sm font-medium text-white lg:h-9">
          Sign in
        </Link>
      </AccountCard>
    );
  if (error || !info || info.purpose !== "reset")
    return (
      <LinkProblem error={error ?? new Error("This is not a password reset link.")}>
        <p className="mt-3 text-sm">
          <Link href="/forgot" className="font-medium text-brand hover:underline">Send me a new link</Link>
        </p>
      </LinkProblem>
    );

  return (
    <AccountCard firm={info.firm} icon={<KeyRound size={16} />}>
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          if (pw.ok) save.mutate();
        }}
      >
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Choose a new password</h1>
          <p className="mt-1 text-sm text-muted">
            For {info.name} ({info.email}). This link works for {expiresIn(info.expires_at)} more.
          </p>
        </div>
        <ErrorNote error={save.error} />
        {pw.fields}
        <p className="text-xs text-muted">Saving signs you out on every device, so anyone who knew the old password is shut out.</p>
        <Button variant="primary" type="submit" className="w-full" disabled={!pw.ok || save.isPending}>
          {save.isPending ? "Saving" : "Save new password"}
        </Button>
      </form>
    </AccountCard>
  );
}
