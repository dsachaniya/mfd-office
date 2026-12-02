"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Clock, FileUp, MailCheck, XCircle } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { AccountCard } from "@/app/forgot/account-card";
import { Button, ErrorNote, Field, Input } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { type Application, keepToken, PasswordInput, readToken, signupFetch } from "../signup-kit";

/** After the signup form: confirm the email from the link, upload the ARN card, and see where the
 * application stands. Without a link or a kept token, the applicant continues with email and password. */
export default function SignupVerifyPage() {
  return (
    <Suspense fallback={<AccountCard icon={<MailCheck size={16} />}><div className="h-40" /></AccountCard>}>
      <Verify />
    </Suspense>
  );
}

function Verify() {
  const link = useSearchParams().get("token");
  const router = useRouter();
  const client = useQueryClient();
  const [token, setToken] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [resumed, setResumed] = useState<Application | null>(null);

  useEffect(() => {
    // sessionStorage is only there in the browser; read it once after the first render
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setToken(readToken());
    setLoaded(true);
  }, []);

  const adopt = (t: string | null) => {
    keepToken(t);
    setToken(t);
    client.removeQueries({ queryKey: ["signup-application"] });
  };

  const confirm = useMutation({
    mutationFn: () => signupFetch<Application>("/signup/verify", { body: { token: link } }),
    onSuccess: (data) => {
      adopt(data.upload_token ?? null);
      router.replace("/signup/verify");
    },
  });

  const app = useQuery({
    queryKey: ["signup-application", token],
    queryFn: async () => {
      try {
        return await signupFetch<Application>("/signup/application", { token });
      } catch (e) {
        if (e instanceof ApiError && e.status === 403) keepToken(null); // timed out: continue with email and password
        throw e;
      }
    },
    enabled: !!token,
    retry: false,
  });
  const expired = app.error instanceof ApiError && app.error.status === 403;

  if (!loaded) return <AccountCard icon={<MailCheck size={16} />}><div className="h-40" /></AccountCard>;

  if (link && !confirm.isSuccess)
    return (
      <AccountCard icon={<MailCheck size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">Confirm your email address</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">One click to confirm it, then you upload your ARN card.</p>
        <div className="mt-4">
          <ErrorNote error={confirm.error} />
        </div>
        <Button variant="primary" className="mt-1 w-full" disabled={confirm.isPending} onClick={() => confirm.mutate()}>
          {confirm.isPending ? "Confirming" : "Confirm my email"}
        </Button>
        {confirm.error != null && (
          <p className="mt-4 text-center text-sm">
            <Link href="/signup/verify" className="font-medium text-brand hover:underline">Continue with your email and password</Link>
          </p>
        )}
      </AccountCard>
    );

  if (token && !expired && app.data) return <Where app={app.data} token={token} onChange={(a) => client.setQueryData(["signup-application", token], a)} />;
  if (token && !expired && app.isLoading) return <AccountCard icon={<FileUp size={16} />}><div className="h-40" /></AccountCard>;
  if (resumed) return <Where app={resumed} token={null} onChange={setResumed} />;
  return (
    <Resume
      onDone={(a) => {
        if (a.upload_token) adopt(a.upload_token);
        else setResumed(a);
      }}
      note={expired ? "This page timed out. Continue with your email and password." : null}
    />
  );
}

/** Where the application stands, with the upload while the card can still be sent. */
function Where({ app, token, onChange }: { app: Application; token: string | null; onChange: (a: Application) => void }) {
  const [file, setFile] = useState<File | null>(null);
  const upload = useMutation({
    mutationFn: () => {
      const body = new FormData();
      body.append("file", file!);
      return signupFetch<Application>("/signup/arn-card", { body, token });
    },
    onSuccess: (data) => {
      setFile(null);
      onChange(data);
    },
  });
  const tooBig = !!file && file.size > app.max_card_mb * 1024 * 1024;

  if (app.status === "approved")
    return (
      <AccountCard icon={<CheckCircle2 size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">Your office is open</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">We approved {app.firm_name}. Sign in with your email and password; a short checklist will help you set up.</p>
        <Link href="/login" onClick={() => keepToken(null)} className="mt-5 inline-flex h-11 items-center rounded-xl bg-brand px-4 text-sm font-medium text-white lg:h-9">Sign in</Link>
      </AccountCard>
    );
  if (app.status === "rejected")
    return (
      <AccountCard icon={<XCircle size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">Your application was not approved</h1>
        {app.reject_reason && <p className="mt-2 rounded-xl border border-line bg-surface-2 px-3 py-2.5 text-sm">{app.reject_reason}</p>}
        <p className="mt-3 text-sm leading-relaxed text-muted">If something can be put right, write to us and we will look again.</p>
        <Link href="/contact" className="mt-5 inline-flex h-11 items-center rounded-xl border border-line px-4 text-sm font-medium lg:h-9">Contact us</Link>
      </AccountCard>
    );
  if (app.status === "email_sent")
    return (
      <AccountCard icon={<MailCheck size={16} />}>
        <h1 className="text-lg font-semibold tracking-tight">Confirm your email first</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">
          We sent a link to <span className="font-medium text-ink">{app.email}</span>. Open it to continue. Nothing there? Look in the spam folder; a new link
          goes out at most once a minute.
        </p>
      </AccountCard>
    );

  const waiting = app.status === "pending_review";
  return (
    <AccountCard icon={waiting ? <Clock size={16} /> : <FileUp size={16} />}>
      {waiting ? (
        <>
          <h1 className="text-lg font-semibold tracking-tight">We are checking your ARN</h1>
          <p className="mt-2 text-sm leading-relaxed text-muted">
            {app.firm_name} with {app.arn} is in our queue{app.submitted_at ? ` since ${fmtDate(app.submitted_at)}` : ""}. We check it against AMFI&apos;s
            register, usually within one working day, and email {app.email} when your office opens.
          </p>
          {app.card_name && <p className="mt-2 text-sm text-muted">ARN card: <span className="font-medium text-ink">{app.card_name}</span></p>}
        </>
      ) : (
        <>
          <h1 className="text-lg font-semibold tracking-tight">Upload your ARN card</h1>
          <p className="mt-2 text-sm leading-relaxed text-muted">
            Your email is confirmed. Upload the ARN card AMFI issued for {app.arn}, as a PDF or a clear photo (JPEG or PNG, up to {app.max_card_mb} MB).
          </p>
        </>
      )}
      {token && (
        <form
          className="mt-4 space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (file && !tooBig) upload.mutate();
          }}
        >
          <ErrorNote error={upload.error} />
          <Field label={waiting ? "Send a clearer copy" : "ARN card"} error={tooBig ? `The file is larger than ${app.max_card_mb} MB` : undefined}>
            <Input type="file" accept="application/pdf,image/jpeg,image/png,.pdf,.jpg,.jpeg,.png" onChange={(e) => setFile(e.target.files?.[0] ?? null)}
              className="py-2 lg:py-1.5" />
          </Field>
          <Button variant={waiting ? "outline" : "primary"} type="submit" className="w-full" disabled={!file || tooBig || upload.isPending}>
            {upload.isPending ? "Uploading" : waiting ? "Replace the card" : "Upload and send for review"}
          </Button>
        </form>
      )}
    </AccountCard>
  );
}

function Resume({ onDone, note }: { onDone: (a: Application) => void; note: string | null }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const go = useMutation({
    mutationFn: () => signupFetch<Application>("/signup/resume", { body: { email: email.trim(), password } }),
    onSuccess: onDone,
  });
  return (
    <AccountCard icon={<FileUp size={16} />}>
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          go.mutate();
        }}
      >
        <div>
          <h1 className="text-lg font-semibold tracking-tight">Continue your application</h1>
          <p className="mt-1 text-sm text-muted">{note ?? "Use the email and password you applied with."}</p>
        </div>
        <ErrorNote error={go.error} />
        <Field label="Email">
          <Input type="email" inputMode="email" autoComplete="username" required maxLength={160} value={email} onChange={(e) => setEmail(e.target.value)} autoFocus />
        </Field>
        <Field label="Password">
          <PasswordInput value={password} onChange={setPassword} autoComplete="current-password" />
        </Field>
        <Button variant="primary" type="submit" className="w-full" disabled={go.isPending || !email.trim() || !password}>
          {go.isPending ? "Checking" : "Continue"}
        </Button>
        <p className="text-center text-sm text-muted">
          Not applied yet? <Link href="/signup" className="font-medium text-brand hover:underline">Open your office</Link>
        </p>
      </form>
    </AccountCard>
  );
}
