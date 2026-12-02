"use client";

import { useQuery } from "@tanstack/react-query";
import { Eye, EyeOff, LinkIcon } from "lucide-react";
import { motion } from "motion/react";
import Link from "next/link";
import { useEffect, useState } from "react";
import { Field, Input } from "@/components/ui";
import { ApiError } from "@/lib/api";
import { setBrand } from "@/lib/theme";
import { motion as tokens } from "@/lib/tokens";

/** Shared by the pages an emailed account link opens: /forgot, /reset, /verify and /invite. */

export type FirmBrand = { name: string; slug: string | null; brand_color: string; logo: string | null; tagline: string | null };

/** What POST /account/token says about a link before it is used. */
export type LinkInfo = {
  purpose: "invite" | "reset" | "verify" | "change_email";
  name: string;
  email: string;
  role: "owner" | "partner" | "staff" | "rm" | "subbroker" | "client";
  expires_at: string;
  firm: FirmBrand | null;
  two_step: { required: boolean; on: boolean };
};

export const MIN_PASSWORD = 10;
const HEX = /^#[0-9a-f]{6}$/i;

/** These pages have no session: a refusal must stay on the page, not bounce to /login like `api` does. */
export async function accountPost<T>(path: string, body: unknown): Promise<T> {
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

/** The link's details; an unknown, used or expired link is an error with the reason. */
export function useLink(token: string) {
  return useQuery({
    queryKey: ["account-link", token],
    queryFn: () => accountPost<LinkInfo>("/account/token", { token }),
    retry: false,
    staleTime: Infinity,
    placeholderData: undefined,
  });
}

/** Where this person signs in: their firm's own page when it has one. */
export function signInHref(firm: FirmBrand | null | undefined) {
  return firm?.slug ? `/p/${encodeURIComponent(firm.slug)}` : "/login";
}

/** A centred card in the firm's colour, the frame of every account-link page. */
export function AccountCard({ firm, icon, children }: { firm?: FirmBrand | null; icon?: React.ReactNode; children: React.ReactNode }) {
  const colour = firm?.brand_color && HEX.test(firm.brand_color) ? firm.brand_color : undefined;
  useEffect(() => {
    if (colour) setBrand(colour);
  }, [colour]);
  const name = firm?.name ?? "MFD Office";
  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-start px-4 pb-[calc(2rem+env(safe-area-inset-bottom))] pt-[calc(3rem+env(safe-area-inset-top))] sm:items-center">
      <motion.section
        initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.35, ease: tokens.easeOut }}
        className="w-full overflow-hidden rounded-2xl border border-line bg-surface shadow-card"
      >
        <div className="flex items-center gap-3 bg-brand-deep px-6 py-4 text-white">
          {firm?.logo ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={firm.logo} alt="" className="h-9 w-9 rounded-xl bg-white object-contain p-0.5" />
          ) : (
            <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-white/20 text-sm font-semibold ring-1 ring-white/30">
              {icon ?? name.split(/\s+/).map((w) => w[0]).slice(0, 2).join("").toUpperCase()}
            </span>
          )}
          <div className="min-w-0">
            <div className="truncate font-semibold tracking-tight">{name}</div>
            {firm?.tagline && <div className="truncate text-xs text-white/75">{firm.tagline}</div>}
          </div>
        </div>
        <div className="p-6">{children}</div>
      </motion.section>
    </main>
  );
}

/** Shown when a link cannot be used: why, and what to do next. */
export function LinkProblem({ error, children }: { error: unknown; children?: React.ReactNode }) {
  const message = error instanceof Error ? error.message : "This link is not valid.";
  return (
    <AccountCard icon={<LinkIcon size={16} />}>
      <h1 className="text-lg font-semibold tracking-tight">This link cannot be used</h1>
      <p className="mt-2 text-sm leading-relaxed text-muted">{message}</p>
      {children}
      <p className="mt-5 text-sm">
        <Link href="/login" className="font-medium text-brand hover:underline">Go to sign in</Link>
      </p>
    </AccountCard>
  );
}

/** A new password typed twice, with a show/hide switch. `ok` says whether it can be sent. */
export function useNewPassword() {
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  const [show, setShow] = useState(false);
  const tooShort = password.length > 0 && password.length < MIN_PASSWORD;
  const mismatch = again.length > 0 && again !== password;
  const ok = password.length >= MIN_PASSWORD && password === again;
  const fields = (
    <div className="space-y-3">
      <Field label="New password" hint={`At least ${MIN_PASSWORD} characters. A few unrelated words make a strong one.`} error={tooShort ? `Use at least ${MIN_PASSWORD} characters` : undefined}>
        <span className="relative block">
          <Input type={show ? "text" : "password"} autoComplete="new-password" required minLength={MIN_PASSWORD} maxLength={200} value={password}
            onChange={(e) => setPassword(e.target.value)} className="pr-11" autoFocus />
          <button type="button" onClick={() => setShow((s) => !s)} aria-label={show ? "Hide password" : "Show password"}
            className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded-lg p-2 text-muted hover:text-ink">
            {show ? <EyeOff size={16} /> : <Eye size={16} />}
          </button>
        </span>
      </Field>
      <Field label="Type it again" error={mismatch ? "The two passwords are not the same" : undefined}>
        <Input type={show ? "text" : "password"} autoComplete="new-password" required maxLength={200} value={again} onChange={(e) => setAgain(e.target.value)} />
      </Field>
    </div>
  );
  return { password, ok, fields, clear: () => { setPassword(""); setAgain(""); } };
}

export function expiresIn(iso: string): string {
  const minutes = Math.max(0, Math.round((new Date(iso).getTime() - Date.now()) / 60_000));
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"}`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} hour${hours === 1 ? "" : "s"}`;
  const days = Math.round(hours / 24);
  return `${days} day${days === 1 ? "" : "s"}`;
}
