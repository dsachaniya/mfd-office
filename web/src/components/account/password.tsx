"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button, Card, ErrorNote, Field, Input } from "@/components/ui";
import { api } from "@/lib/api";

const blank = { current: "", next: "", again: "" };

/** Change the signed-in user's password. Every other signed-in device is signed out. */
export function PasswordForm({ className }: { className?: string }) {
  const client = useQueryClient();
  const [form, setForm] = useState(blank);
  const change = useMutation({
    meta: { toast: "Password changed" },
    mutationFn: () => api.post<{ ok: boolean; signed_out: number }>("/auth/password", { current_password: form.current, new_password: form.next }),
    onSuccess: () => {
      setForm(blank);
      client.invalidateQueries({ queryKey: ["auth", "sessions"] });
    },
  });
  const set = (key: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement>) => {
    change.reset();
    setForm((f) => ({ ...f, [key]: e.target.value }));
  };
  const mismatch = form.again.length > 0 && form.next !== form.again;
  const tooLong = form.next.length > 200;
  const ready = form.current.length > 0 && form.next.length >= 10 && !tooLong && form.next === form.again;
  const signedOut = change.data?.signed_out ?? 0;

  return (
    <Card title="Password" className={className ?? "max-w-md"}>
      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          if (ready) change.mutate();
        }}
      >
        <ErrorNote error={change.error} />
        {change.isSuccess && (
          <div className="rounded-lg border border-emerald-500/25 bg-emerald-500/10 px-3 py-2 text-sm text-emerald-800 dark:text-emerald-200">
            Your password has been changed.
            {signedOut > 0 && ` ${signedOut} other ${signedOut === 1 ? "device was" : "devices were"} signed out.`}
          </div>
        )}
        <Field label="Current password">
          <Input type="password" autoComplete="current-password" value={form.current} onChange={set("current")} required />
        </Field>
        <Field label="New password" hint="At least 10 characters. Other devices signed in to your account will be signed out." error={tooLong ? "Use at most 200 characters" : undefined}>
          <Input type="password" autoComplete="new-password" value={form.next} onChange={set("next")} required minLength={10} maxLength={200} />
        </Field>
        <Field label="New password again" error={mismatch ? "The two passwords do not match" : undefined}>
          <Input type="password" autoComplete="new-password" value={form.again} onChange={set("again")} required />
        </Field>
        <div className="flex justify-end">
          <Button variant="primary" type="submit" disabled={!ready || change.isPending}>Change password</Button>
        </div>
      </form>
    </Card>
  );
}
