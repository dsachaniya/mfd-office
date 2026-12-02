"use client";

import { useQueryClient } from "@tanstack/react-query";
import { BarChart3, FileText, Goal, ShieldCheck } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Button, ErrorNote, Field, Input } from "@/components/ui";
import { api } from "@/lib/api";
import type { Me } from "@/lib/session";

const POINTS = [
  { icon: BarChart3, text: "AUM, SIP book and brokerage on one dashboard" },
  { icon: FileText, text: "Valuation, capital gains and SIP reports for every client and family" },
  { icon: Goal, text: "Goals tracked against the investments mapped to them" },
  { icon: ShieldCheck, text: "A separate sign-in for each investor to see their own portfolio" },
];

export default function Login() {
  const router = useRouter();
  const client = useQueryClient();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const me = await api.post<Me>("/auth/login", { email, password });
      client.setQueryData(["me"], me);
      router.replace(me.role === "client" ? "/my" : "/dashboard");
    } catch (err) {
      setError(err);
      setBusy(false);
    }
  }

  return (
    <div className="grid min-h-screen lg:grid-cols-2">
      <div className="hidden flex-col justify-between bg-brand p-12 text-white lg:flex">
        <div className="text-lg font-semibold">MFD Office</div>
        <div>
          <h1 className="max-w-md text-3xl font-semibold leading-tight">The whole practice of a mutual fund distributor, in one place.</h1>
          <ul className="mt-8 space-y-4">
            {POINTS.map(({ icon: Icon, text }) => (
              <li key={text} className="flex items-center gap-3 text-white/90">
                <Icon size={18} /> {text}
              </li>
            ))}
          </ul>
        </div>
        <p className="text-xs text-white/70">Mutual fund investments are subject to market risks. Read all scheme related documents carefully.</p>
      </div>
      <div className="flex items-center justify-center p-6">
        <form onSubmit={submit} className="w-full max-w-sm space-y-4">
          <div>
            <h2 className="text-xl font-semibold">Sign in</h2>
            <p className="text-sm text-muted">Partners, team members and investors use the same page.</p>
          </div>
          <ErrorNote error={error} />
          <Field label="Email">
            <Input type="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.target.value)} />
          </Field>
          <Field label="Password">
            <Input type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} />
          </Field>
          <Button variant="primary" className="w-full" disabled={busy}>
            {busy ? "Signing in…" : "Sign in"}
          </Button>
          <p className="text-xs text-muted">Forgot your password? Ask your firm&apos;s partner to reset it from Settings.</p>
        </form>
      </div>
    </div>
  );
}
