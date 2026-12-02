"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useIsPartner } from "../shared";
import { Flash, InviteButton, InviteNote, type InvitedLogin, ResetButton, type Sent, StatusBadge, sentMessage, statusText } from "./invites";

const blank = { name: "", email: "", role: "staff" };
const PATH = "/settings/team";

export default function TeamPage() {
  const partner = useIsPartner();
  const client = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState(blank);
  const [note, setNote] = useState<{ text: string; error?: boolean } | null>(null);
  const { data, error, isLoading } = useQuery({ queryKey: ["settings", "team"], queryFn: () => api.get<InvitedLogin[]>(PATH), enabled: partner });
  const refresh = () => client.invalidateQueries({ queryKey: ["settings", "team"] });
  const flash = (text: string, isError?: boolean) => {
    setNote({ text, error: isError });
    refresh();
  };

  const add = useMutation({
    mutationFn: () => api.post<InvitedLogin & Sent>(PATH, form),
    onSuccess: (made) => {
      setAdding(false);
      setForm(blank);
      flash(sentMessage(made.name, made, "invite"), made.email_status === "failed" || made.email_status === "suppressed");
    },
  });
  const change = useMutation({
    mutationFn: ({ id, ...body }: { id: number; role?: string; is_active?: boolean }) => api.patch(`${PATH}/${id}`, body),
    onSuccess: refresh,
  });
  const set = (key: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));

  if (!partner) {
    return (
      <>
        <PageHeader title="Team" hint="Who can sign in to the office." />
        <Empty>Only a partner can see and manage the team.</Empty>
      </>
    );
  }
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  const columns: Column<InvitedLogin>[] = [
    {
      key: "name", label: "Name",
      render: (u) => (
        <span>
          <span className="font-medium">
            {u.name} {u.is_me && <span className="font-normal text-muted">(you)</span>}
          </span>
          <InviteNote u={u} />
        </span>
      ),
    },
    { key: "email", label: "Email" },
    {
      key: "role", label: "Role",
      render: (u) =>
        u.is_me ? (
          <Badge tone="blue">Partner</Badge>
        ) : (
          <div className="w-28">
            <Select aria-label={`Role of ${u.name}`} value={u.role} onChange={(e) => change.mutate({ id: u.id, role: e.target.value })}
              options={[{ value: "staff", label: "Staff" }, { value: "partner", label: "Partner" }]} />
          </div>
        ),
    },
    { key: "is_active", label: "Status", value: statusText, render: (u) => <StatusBadge u={u} /> },
    { key: "last_login", label: "Last sign-in", render: (u) => (u.last_login ? fmtDate(u.last_login) : "Never") },
    {
      key: "actions", label: "", value: () => "",
      render: (u) => (
        <span className="flex flex-wrap justify-end gap-1.5">
          <InviteButton u={u} path={PATH} onSent={flash} />
          <ResetButton u={u} path={PATH} onSent={flash} />
          {!u.is_me && (
            <Button small variant={u.is_active ? "danger" : "outline"} onClick={() => change.mutate({ id: u.id, is_active: !u.is_active })} disabled={change.isPending}>
              {u.is_active ? "Deactivate" : "Reactivate"}
            </Button>
          )}
        </span>
      ),
    },
  ];

  return (
    <>
      <PageHeader title="Team" hint="Partners can change settings; staff can do everything else in the office.">
        <Button variant="primary" onClick={() => { add.reset(); setAdding(true); }}>
          <Plus size={16} /> Invite team member
        </Button>
      </PageHeader>
      <Flash note={note} />
      <ErrorNote error={change.error} />
      <DataTable rows={data} columns={columns} rowKey={(u) => u.id} />
      <p className="mt-3 text-xs text-muted">
        New members get an email to choose their own password; the invite works for 7 days. Reset password signs the person out at once and emails them a
        link to choose a new one. A deactivated login is signed out at once and cannot sign in again until reactivated. The firm always keeps at least one
        active partner.
      </p>

      <Modal title="Invite team member" open={adding} onClose={() => setAdding(false)}>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            add.mutate();
          }}
        >
          <ErrorNote error={add.error} />
          <Field label="Name">
            <Input value={form.name} onChange={set("name")} required maxLength={160} />
          </Field>
          <Field label="Email" hint="The invite goes here, and they sign in with it.">
            <Input type="email" value={form.email} onChange={set("email")} required maxLength={160} autoComplete="off" />
          </Field>
          <Field label="Role">
            <Select value={form.role} onChange={set("role")} options={[{ value: "staff", label: "Staff: everything except Settings" }, { value: "partner", label: "Partner: everything, including Settings" }]} />
          </Field>
          <p className="text-xs text-muted">They choose their own password from the email, and can turn on two-step verification there.</p>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setAdding(false)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={add.isPending}>{add.isPending ? "Sending" : "Send invite"}</Button>
          </div>
        </form>
      </Modal>
    </>
  );
}
