"use client";

import { Eye, EyeOff } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Input } from "@/components/ui";
import { ApiError } from "@/lib/api";

/** Shared by /signup and /signup/verify. Nobody has a session before approval: the browser keeps the
 * upload token the verify link (or the email and password) gave, for this tab only. */

export type Stage = "email_sent" | "verified" | "pending_review" | "approved" | "rejected";

export type Application = {
  status: Stage;
  reject_reason: string | null;
  submitted_at: string | null;
  has_card: boolean;
  firm_name: string | null;
  name: string | null;
  email: string | null;
  arn: string;
  card_name: string | null;
  max_card_mb: number;
  upload_token?: string | null;
};

export type SignupConfig = {
  enabled: boolean;
  turnstile: { mode: "off" | "mock" | "live"; site_key: string | null; simulated: boolean };
  states: { code: string; name: string }[];
  terms_version: string;
  dpa_version: string;
  max_card_mb: number;
};

const KEY = "signup-upload-token";
export const MIN_PASSWORD = 10;

export function readToken(): string | null {
  try {
    return window.sessionStorage.getItem(KEY);
  } catch {
    return null;
  }
}

export function keepToken(token: string | null) {
  try {
    if (token) window.sessionStorage.setItem(KEY, token);
    else window.sessionStorage.removeItem(KEY);
  } catch {}
}

/** fetch for these pages: a refusal stays on the page (the shared `api` would bounce a 401 to /login). */
export async function signupFetch<T>(path: string, init: { method?: string; body?: unknown; token?: string | null } = {}): Promise<T> {
  const isForm = typeof FormData !== "undefined" && init.body instanceof FormData;
  const headers: Record<string, string> = {};
  if (init.body !== undefined && !isForm) headers["Content-Type"] = "application/json";
  if (init.token) headers["X-Signup-Token"] = init.token;
  const res = await fetch(`/api${path}`, {
    method: init.method ?? (init.body !== undefined ? "POST" : "GET"),
    credentials: "include",
    headers,
    body: init.body === undefined ? undefined : isForm ? (init.body as FormData) : JSON.stringify(init.body),
  });
  if (!res.ok) {
    let message = res.status === 429 ? "Too many attempts from your network. Try again in an hour." : "Something went wrong. Try again.";
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
      else if (Array.isArray(data.detail)) message = "Check the form: something is missing or not in the right format.";
    } catch {}
    throw new ApiError(res.status, message);
  }
  return res.json();
}

/** A password box with a show/hide switch. */
export function PasswordInput({ value, onChange, autoComplete = "new-password" }: { value: string; onChange: (v: string) => void; autoComplete?: string }) {
  const [show, setShow] = useState(false);
  return (
    <span className="relative block">
      <Input type={show ? "text" : "password"} autoComplete={autoComplete} required maxLength={200} value={value}
        onChange={(e) => onChange(e.target.value)} className="pr-11" />
      <button type="button" onClick={() => setShow((s) => !s)} aria-label={show ? "Hide password" : "Show password"}
        className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded-lg p-2 text-muted hover:text-ink">
        {show ? <EyeOff size={16} /> : <Eye size={16} />}
      </button>
    </span>
  );
}

type TurnstileApi = {
  render: (el: HTMLElement, opts: { sitekey: string; callback: (t: string) => void; "expired-callback"?: () => void; "error-callback"?: () => void }) => string;
  remove: (id: string) => void;
};

/** Cloudflare Turnstile when the platform turns it on (live), a clearly simulated tick box in mock
 * mode, nothing when it is off. `onToken` gets the answer to send with the form (null when none).
 * An answer works once: the page gives this a new `key` after a refused submit, which removes the
 * widget and draws a fresh one (and unticks the simulated box). */
export function BotCheck({ config, onToken }: { config: SignupConfig["turnstile"]; onToken: (t: string | null) => void }) {
  const box = useRef<HTMLDivElement>(null);
  const [ticked, setTicked] = useState(false);
  const live = config.mode === "live" && !!config.site_key;
  useEffect(() => {
    if (!live || !box.current) return;
    const el = box.current;
    let id: string | null = null;
    let gone = false;
    const draw = () => {
      const ts = (window as unknown as { turnstile?: TurnstileApi }).turnstile;
      if (!ts || gone || id) return;
      id = ts.render(el, { sitekey: config.site_key!, callback: (t) => onToken(t), "expired-callback": () => onToken(null), "error-callback": () => onToken(null) });
    };
    const src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
    let script = document.querySelector<HTMLScriptElement>(`script[src="${src}"]`);
    if (!script) {
      script = document.createElement("script");
      script.src = src;
      script.async = true;
      document.head.appendChild(script);
    }
    script.addEventListener("load", draw);
    draw();
    return () => {
      gone = true;
      script?.removeEventListener("load", draw);
      const ts = (window as unknown as { turnstile?: TurnstileApi }).turnstile;
      if (id && ts) ts.remove(id);
    };
  }, [live, config.site_key, onToken]);

  if (config.mode === "mock")
    return (
      <label className="flex items-center gap-2 rounded-xl border border-dashed border-amber-500/40 bg-amber-500/10 px-3 py-2.5 text-sm text-amber-800 dark:text-amber-200">
        <input type="checkbox" checked={ticked} onChange={(e) => { setTicked(e.target.checked); onToken(e.target.checked ? "simulated-pass" : null); }} />
        I am a person <span className="text-xs opacity-80">(simulated check, practice only)</span>
      </label>
    );
  if (live) return <div ref={box} className="min-h-16" />;
  return null;
}
