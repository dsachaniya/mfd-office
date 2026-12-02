"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { MailCheck } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { AccountCard, accountPost, expiresIn, type FirmBrand, LinkProblem, signInHref, useLink } from "@/app/forgot/account-card";
import { Button, ErrorNote } from "@/components/ui";

type Done = { ok: boolean; purpose: "verify" | "change_email"; email: string; changed: boolean; firm: FirmBrand | null };

/** The page a verify link opens: confirm an email address, or move the login to a new one.
 * It waits for a click, so a mail scanner that opens links cannot confirm on someone's behalf. */
export default function VerifyPage() {
  const { token } = useParams<{ token: string }>();
  const client = useQueryClient();
  const { data: info, error, isLoading } = useLink(token);
  const confirm = useMutation({
    mutationFn: () => accountPost<Done>("/account/verify", { token }),
    // the signed-in pages show the email from ["me"]
    onSuccess: () => client.invalidateQueries({ queryKey: ["me"] }),
  });

  if (isLoading) return <AccountCard icon={<MailCheck size={16} />}><div className="h-40" /></AccountCard>;
  if (confirm.data)
    return (
      <AccountCard firm={confirm.data.firm} icon={<MailCheck size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">{confirm.data.changed ? "Your email is changed" : "Your email is confirmed"}</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">
          {confirm.data.changed
            ? `From now on, sign in with ${confirm.data.email}.`
            : `Thank you. ${confirm.data.email} is confirmed, so you can reset your password from it if you ever forget it.`}
        </p>
        <Link href={signInHref(confirm.data.firm)} className="mt-5 inline-flex h-11 items-center rounded-xl bg-brand px-4 text-sm font-medium text-white lg:h-9">
          {confirm.data.changed ? "Sign in" : "Continue"}
        </Link>
      </AccountCard>
    );
  if (error || !info || (info.purpose !== "verify" && info.purpose !== "change_email"))
    return <LinkProblem error={error ?? new Error("This is not an email confirmation link.")} />;

  const moving = info.purpose === "change_email";
  return (
    <AccountCard firm={info.firm} icon={<MailCheck size={16} />}>
      <h1 className="text-lg font-semibold tracking-tight">{moving ? "Confirm your new email address" : "Confirm your email address"}</h1>
      <p className="mt-2 text-sm leading-relaxed text-muted">
        {moving
          ? `${info.name}, you will sign in with ${info.email} from now on.`
          : `${info.name}, confirm that ${info.email} is your email address.`}{" "}
        This link works for {expiresIn(info.expires_at)} more.
      </p>
      <div className="mt-4">
        <ErrorNote error={confirm.error} />
      </div>
      <Button variant="primary" className="mt-1 w-full" disabled={confirm.isPending} onClick={() => confirm.mutate()}>
        {confirm.isPending ? "Confirming" : moving ? "Use this address" : "Confirm my email"}
      </Button>
    </AccountCard>
  );
}
