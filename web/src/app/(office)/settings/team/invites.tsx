"use client";

import { useMutation } from "@tanstack/react-query";
import { CheckCircle2, KeyRound, Send } from "lucide-react";
import { Badge, Button, ErrorNote } from "@/components/ui";
import { useConfirm } from "@/components/confirm";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import type { Login } from "../shared";

/** Shared by the Team and Investor logins pages: invite state, Send invite / Resend, Reset password. */

export type InvitedLogin = Login & {
  email_verified: boolean;
  /** "invited" while the emailed link is open, "expired" once it ran out, null when they have a password */
  invite: "invited" | "expired" | null;
  invite_sent_at: string | null;
  invite_expires_at: string | null;
  /** how the latest invite email fared: queued, sent, delivered, bounced … */
  invite_email_status: string | null;
  /** who switched the login off, while it is off */
  switched_off_by: "partner" | "staff" | "owner" | null;
  can_invite: boolean;
};

/** What an invite or reset answers: whether the email could go. */
export type Sent = { ok: boolean; email_status: string; email_note: string | null };

const PROBLEM = new Set(["bounced", "complained", "failed", "suppressed"]);

export function StatusBadge({ u }: { u: InvitedLogin }) {
  if (!u.is_active) return <Badge tone="grey">{u.switched_off_by === "partner" ? "Switched off by a partner" : "Deactivated"}</Badge>;
  if (u.invite === "invited")
    return PROBLEM.has(u.invite_email_status ?? "") ? <Badge tone="red">Invite not delivered</Badge> : <Badge tone="amber">Invited</Badge>;
  if (u.invite === "expired") return <Badge tone="amber">Invite expired</Badge>;
  return <Badge tone="green">Active</Badge>;
}

export function statusText(u: InvitedLogin) {
  if (!u.is_active) return "inactive";
  return u.invite ?? "active";
}

/** The small line under an invited login: when it was sent and until when it works. */
export function InviteNote({ u }: { u: InvitedLogin }) {
  if (!u.is_active || !u.invite) return null;
  return (
    <span className="block text-xs text-muted">
      {u.invite === "invited"
        ? `Sent ${u.invite_sent_at ? fmtDate(u.invite_sent_at) : ""}, works until ${u.invite_expires_at ? fmtDate(u.invite_expires_at) : ""}`
        : "The link ran out before it was used"}
    </span>
  );
}

/** "Invite sent" or why it could not go, for a toast-free note beside the table. */
export function sentMessage(name: string, sent: Sent, what: "invite" | "reset") {
  if (PROBLEM.has(sent.email_status))
    return `The ${what === "invite" ? "invite" : "reset link"} to ${name} could not be emailed${sent.email_note ? `: ${sent.email_note}` : "."}`;
  return what === "invite" ? `Invite sent to ${name}.` : `${name} has been signed out and emailed a link to choose a new password.`;
}

/** Send invite (or Resend, when one went before). */
export function InviteButton({ u, path, onSent }: { u: InvitedLogin; path: string; onSent: (message: string, error?: boolean) => void }) {
  const send = useMutation({
    mutationFn: () => api.post<Sent>(`${path}/${u.id}/invite`),
    onSuccess: (sent) => onSent(sentMessage(u.name, sent, "invite"), PROBLEM.has(sent.email_status)),
    onError: (err) => onSent(err instanceof Error ? err.message : String(err), true),
  });
  if (!u.can_invite) return null;
  return (
    <Button small onClick={() => send.mutate()} disabled={send.isPending}>
      <Send size={13} /> {u.invite ? "Resend invite" : "Send invite"}
    </Button>
  );
}

/** Reset password (partner only): signs the person out, stops the old password and emails them a link. */
export function ResetButton({ u, path, onSent }: { u: InvitedLogin; path: string; onSent: (message: string, error?: boolean) => void }) {
  const { confirm, dialog } = useConfirm();
  const reset = useMutation({
    mutationFn: () => api.post<Sent>(`${path}/${u.id}/password`),
    onSuccess: (sent) => onSent(sentMessage(u.name, sent, "reset"), PROBLEM.has(sent.email_status)),
    onError: (err) => onSent(err instanceof Error ? err.message : String(err), true),
  });
  if (!u.is_active || u.is_me || u.can_invite) return null;
  const ask = async () => {
    const ok = await confirm({
      title: `Reset ${u.name}'s password?`,
      message: `${u.name} will be signed out everywhere and the current password will stop working. We will email ${u.email} a link to choose a new one; it works for 30 minutes.`,
      confirmLabel: "Reset and email a link",
      danger: true,
    });
    if (ok) reset.mutate();
  };
  return (
    <>
      <Button small onClick={ask} disabled={reset.isPending}>
        <KeyRound size={13} /> Reset password
      </Button>
      {dialog}
    </>
  );
}

/** Shown under the table after an invite or reset: what happened, or why the email could not go. */
export function Flash({ note }: { note: { text: string; error?: boolean } | null }) {
  if (!note) return null;
  if (note.error) return <ErrorNote error={note.text} />;
  return (
    <p role="status" className="mb-3 flex items-center gap-2 rounded-xl border border-gain/25 bg-gain/8 px-3 py-2.5 text-sm text-gain">
      <CheckCircle2 size={16} className="shrink-0" /> {note.text}
    </p>
  );
}
