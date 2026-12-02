"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { UserPlus } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Button, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useIsPartner } from "../shared";
import { Flash, InviteButton, InviteNote, type InvitedLogin, ResetButton, type Sent, StatusBadge, sentMessage, statusText } from "../team/invites";

type InvestorLogin = InvitedLogin & { client_id: number; client: string; can_reactivate: boolean };
type Candidate = { client_id: number; name: string; email: string | null };

const PATH = "/settings/investor-logins";
const KEY = ["settings", "investor-logins"];

/** Pick a client with no login and email them an invite. Partners and staff can both do this. */
function InviteInvestor({ open, onClose, onSent }: { open: boolean; onClose: () => void; onSent: (text: string, error?: boolean) => void }) {
  const [clientId, setClientId] = useState<number | null>(null);
  const [email, setEmail] = useState("");
  const { data: candidates, isLoading, error } = useQuery({
    queryKey: [...KEY, "candidates"],
    queryFn: () => api.get<Candidate[]>(`${PATH}/candidates`),
    enabled: open,
  });
  const invite = useMutation({
    mutationFn: () => api.post<InvestorLogin & Sent>(PATH, { client_id: clientId, email: email.trim() }),
    onSuccess: (made) => {
      close();
      onSent(sentMessage(made.client, made, "invite"), made.email_status === "failed" || made.email_status === "suppressed");
    },
  });
  function close() {
    setClientId(null);
    setEmail("");
    invite.reset();
    onClose();
  }
  const pick = (id: number | null) => {
    setClientId(id);
    setEmail(candidates?.find((c) => c.client_id === id)?.email ?? "");
  };
  return (
    <Modal title="Invite an investor" open={open} onClose={close}>
      {isLoading ? (
        <Loading />
      ) : error ? (
        <ErrorNote error={error} />
      ) : !candidates?.length ? (
        <Empty>Every client already has a login.</Empty>
      ) : (
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            invite.mutate();
          }}
        >
          <ErrorNote error={invite.error} />
          <Field label="Client">
            <Select value={clientId ?? ""} onChange={(e) => pick(e.target.value ? Number(e.target.value) : null)} required
              options={[{ value: "", label: "Choose a client" }, ...candidates.map((c) => ({ value: c.client_id, label: c.name }))]} />
          </Field>
          <Field label="Email" hint="The invite goes here, and they sign in with it. A family head also sees the family's holdings.">
            <Input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required maxLength={160} autoComplete="off" />
          </Field>
          <p className="text-xs text-muted">They choose their own password from the email. The invite works for 7 days; you can send it again from this page.</p>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={close}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={!clientId || !email.trim() || invite.isPending}>{invite.isPending ? "Sending" : "Send invite"}</Button>
          </div>
        </form>
      )}
    </Modal>
  );
}

export default function InvestorLoginsPage() {
  const partner = useIsPartner();
  const client = useQueryClient();
  const [inviting, setInviting] = useState(false);
  const [note, setNote] = useState<{ text: string; error?: boolean } | null>(null);
  const { data, error, isLoading } = useQuery({ queryKey: KEY, queryFn: () => api.get<InvestorLogin[]>(PATH) });
  const refresh = () => client.invalidateQueries({ queryKey: KEY });
  const flash = (text: string, isError?: boolean) => {
    setNote({ text, error: isError });
    refresh();
  };
  const change = useMutation({
    mutationFn: (u: InvestorLogin) => api.patch(`${PATH}/${u.id}`, { is_active: !u.is_active }),
    onSuccess: refresh,
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  const columns: Column<InvestorLogin>[] = [
    {
      key: "client", label: "Client",
      render: (u) => (
        <span>
          <Link href={`/clients/${u.client_id}`} className="font-medium hover:text-brand">{u.client}</Link>
          <InviteNote u={u} />
        </span>
      ),
    },
    { key: "email", label: "Signs in with" },
    { key: "is_active", label: "Status", value: statusText, render: (u) => <StatusBadge u={u} /> },
    { key: "last_login", label: "Last sign-in", render: (u) => (u.last_login ? fmtDate(u.last_login) : "Never") },
    {
      key: "actions", label: "", value: () => "",
      render: (u) => (
        <span className="flex flex-wrap justify-end gap-1.5">
          <InviteButton u={u} path={PATH} onSent={flash} />
          {partner && <ResetButton u={u} path={PATH} onSent={flash} />}
          {u.is_active ? (
            <Button small variant="danger" onClick={() => change.mutate(u)} disabled={change.isPending}>Deactivate</Button>
          ) : u.can_reactivate ? (
            <Button small onClick={() => change.mutate(u)} disabled={change.isPending}>Reactivate</Button>
          ) : (
            <span className="self-center text-xs text-muted">Only a partner can switch this back on</span>
          )}
        </span>
      ),
    },
  ];

  return (
    <>
      <PageHeader title="Investor logins" hint="Clients who can sign in to their own portal. A family head also sees the family's holdings.">
        <Button variant="primary" onClick={() => setInviting(true)}>
          <UserPlus size={16} /> Invite investor
        </Button>
      </PageHeader>
      <Flash note={note} />
      <ErrorNote error={change.error} />
      <DataTable rows={data} columns={columns} rowKey={(u) => u.id} searchable empty="No client has a login yet." />
      <p className="mt-3 text-xs text-muted">
        An investor chooses their own password from the invite email. {partner
          ? "Reset password signs them out at once and emails them a link to choose a new one."
          : "Only a partner can reset a password, or switch back on a login a partner switched off."}
      </p>
      <InviteInvestor open={inviting} onClose={() => setInviting(false)} onSent={flash} />
    </>
  );
}
