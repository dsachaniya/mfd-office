"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Landmark, MessageCircle, PenLine, ShieldCheck, Users } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { RequestBadge, type ServiceRequest, fmtWhen } from "@/components/crm-kit";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type Profile = {
  members: { id: number; name: string; me: boolean }[];
  client: {
    id: number; name: string; me: boolean; pan: string | null; dob: string | null; tax_status: string; occupation: string | null;
    kyc_status: string; kyc_label: string; risk_profile: string | null; family: string | null; is_family_head: boolean; guardian: string | null;
  };
  contact: { email: string | null; mobile: string | null; address: string | null; city: string | null; state: string | null; pincode: string | null; country: string | null };
  banks: { id: number; bank_name: string; account: string | null; ifsc: string; account_type: string; is_default: boolean }[];
  folios: {
    folio_no: string; amc: string | null; holding_mode: string | null;
    nominees: { position: number; name: string; relation: string | null; share_pct: number | null; minor: boolean; guardian_name: string | null }[];
    joint_holders: { position: number; name: string }[];
  }[];
  folios_without_nominee: { folio_no: string; amc: string | null }[];
  pending_changes: ServiceRequest[];
  topics: { value: string; label: string }[];
};
type LoginEmail = { email: string; verified: boolean; verified_at: string | null; pending_email: string | null; pending_expires_at: string | null };
type WhatsApp = { opted_in: boolean; number_masked: string | null; valid_number: boolean; given_at: string | null };

/** The investor's own record as the fund houses have it: KYC, contact, banks and nominees. Nothing is
 *  edited here: "Request a change" asks the office, which makes the change with the fund houses. */
export default function MyProfilePage() {
  const [member, setMember] = useState<number | null>(null);
  const [asking, setAsking] = useState<string | null>(null); // the topic the change form opens on
  const { data, error, isLoading } = useQuery({
    queryKey: ["my", "profile", member],
    queryFn: () => api.get<Profile>("/me/profile", { client_id: member }),
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const c = data.client;
  const k = data.contact;
  const address = [k.address, k.city, k.state, k.pincode, k.country].filter(Boolean).join(", ");

  return (
    <>
      <PageHeader title="Profile" hint={c.me ? "Your details as the fund houses have them" : `${c.name}'s details as the fund houses have them`}>
        {data.members.length > 1 && (
          <Select
            aria-label="Family member"
            className="w-56"
            value={c.id}
            onChange={(e) => setMember(Number(e.target.value))}
            options={data.members.map((m) => ({ value: m.id, label: m.me ? `${m.name} (you)` : m.name }))}
          />
        )}
        <Button variant="primary" onClick={() => setAsking("other")}>
          <PenLine size={15} /> Request a change
        </Button>
      </PageHeader>

      {data.pending_changes.length > 0 && (
        <Card title="Changes you asked for" className="mb-4" action={<Link href="/my/requests" className="text-brand">All requests</Link>}>
          <ul className="divide-y divide-line">
            {data.pending_changes.map((r) => (
              <li key={r.id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
                <span className="min-w-0">
                  <span className="font-medium">{r.topic ?? "Details"}</span>
                  <span className="text-xs text-muted"> · asked {fmtWhen(r.created_at)}</span>
                </span>
                <RequestBadge r={r} />
              </li>
            ))}
          </ul>
        </Card>
      )}

      <div className="grid items-start gap-4 lg:grid-cols-2">
        <Card title="About you" action={<ChangeLink onClick={() => setAsking("personal")} />}>
          <dl className="grid grid-cols-1 gap-x-6 gap-y-3 text-sm sm:grid-cols-2">
            <Item label="Name">{c.name}</Item>
            <Item label="PAN">{c.pan ?? "–"}</Item>
            <Item label="KYC">
              <span className="inline-flex items-center gap-1.5">
                <Badge tone={c.kyc_status === "verified" ? "green" : "amber"}>{c.kyc_label}</Badge>
                {c.kyc_status !== "verified" && (
                  <button type="button" onClick={() => setAsking("kyc")} className="text-xs text-brand">Ask for help</button>
                )}
              </span>
            </Item>
            <Item label="Date of birth">{c.dob ? fmtDate(c.dob) : "–"}</Item>
            <Item label="Tax status">{c.tax_status}</Item>
            <Item label="Occupation">{c.occupation ?? "–"}</Item>
            <Item label="Risk profile">
              <Link href="/my/risk-profile" className="text-brand">{c.risk_profile ?? "Not set yet"}</Link>
            </Item>
            {c.family && <Item label="Family">{c.family}{c.is_family_head ? " (head)" : ""}</Item>}
            {c.guardian && <Item label="Guardian">{c.guardian}</Item>}
          </dl>
        </Card>

        <div id="contact" className="scroll-mt-20">
          <Card title="Contact details on file" action={<ChangeLink onClick={() => setAsking("address")} />}>
            <dl className="grid grid-cols-1 gap-x-6 gap-y-3 text-sm sm:grid-cols-2">
              <Item label="Email">{k.email ?? "–"}</Item>
              <Item label="Mobile">{k.mobile ?? "–"}</Item>
              <Item label="Address" wide>{address || "–"}</Item>
            </dl>
            <p className="mt-3 text-xs text-muted">
              Fund houses send statements and messages here. To change them, ask the office: they update the fund houses and the registrars.
            </p>
          </Card>
        </div>

        {c.me && <SignIn />}
        {c.me && <WhatsAppCard />}

        <Card title="Bank accounts" action={<ChangeLink onClick={() => setAsking("bank")} />}>
          {data.banks.length === 0 ? (
            <Empty>No bank account on file.</Empty>
          ) : (
            <ul className="divide-y divide-line">
              {data.banks.map((b) => (
                <li key={b.id} className="flex items-center gap-3 py-2.5 text-sm">
                  <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-brand/10 text-brand"><Landmark size={16} /></span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-medium">{b.bank_name}</span>
                    <span className="num text-xs text-muted">{b.account ?? "–"} · {b.account_type} · {b.ifsc}</span>
                  </span>
                  {b.is_default && <Badge tone="blue">Main</Badge>}
                </li>
              ))}
            </ul>
          )}
          <p className="mt-3 text-xs text-muted">Only the last four digits are shown.</p>
        </Card>

        <div id="nominees" className="scroll-mt-20 lg:col-span-2">
          <Card title="Nominees and joint holders" action={<ChangeLink onClick={() => setAsking("nominee")} />}>
            {data.folios.length === 0 && data.folios_without_nominee.length === 0 ? (
              <Empty>No folio on file yet.</Empty>
            ) : (
              <div className="space-y-4">
                {data.folios.length > 0 && (
                  <ul className="grid gap-3 md:grid-cols-2">
                    {data.folios.map((f) => (
                      <li key={f.folio_no} className="rounded-xl border border-line px-3 py-2.5 text-sm">
                        <div className="flex flex-wrap items-baseline justify-between gap-2">
                          <span className="min-w-0 truncate font-medium">{f.amc ?? "Fund house"}</span>
                          <span className="num text-xs text-muted">Folio {f.folio_no}{f.holding_mode ? ` · ${f.holding_mode}` : ""}</span>
                        </div>
                        {f.nominees.length > 0 && (
                          <ul className="mt-2 space-y-1">
                            {f.nominees.map((n) => (
                              <li key={n.position} className="flex items-center gap-2">
                                <ShieldCheck size={14} className="shrink-0 text-gain" />
                                <span className="min-w-0 flex-1 truncate">
                                  {n.name}
                                  <span className="text-xs text-muted">
                                    {n.relation ? ` · ${n.relation}` : ""}
                                    {n.minor ? ` · minor${n.guardian_name ? `, guardian ${n.guardian_name}` : ""}` : ""}
                                  </span>
                                </span>
                                {n.share_pct != null && <span className="num text-xs text-muted">{n.share_pct}%</span>}
                              </li>
                            ))}
                          </ul>
                        )}
                        {f.joint_holders.length > 0 && (
                          <div className="mt-2 flex items-center gap-2 text-xs text-muted">
                            <Users size={13} className="shrink-0" /> Held jointly with {f.joint_holders.map((j) => j.name).join(" and ")}
                          </div>
                        )}
                        {f.nominees.length === 0 && <div className="mt-2 text-xs text-muted">No nominee on file.</div>}
                      </li>
                    ))}
                  </ul>
                )}
                {data.folios_without_nominee.length > 0 && (
                  <div className="rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2.5 text-sm text-amber-800 dark:text-amber-200">
                    <div className="font-medium">No nominee on file for {data.folios_without_nominee.length} folio{data.folios_without_nominee.length === 1 ? "" : "s"}</div>
                    <div className="mt-1 text-xs">
                      {data.folios_without_nominee.map((f) => `${f.amc ?? "Fund house"} ${f.folio_no}`).join(" · ")}
                    </div>
                    <div className="mt-2 text-xs">
                      The fund house may still have one that has not reached us.{" "}
                      <button type="button" onClick={() => setAsking("nominee")} className="font-medium underline">Ask the office to check</button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </Card>
        </div>
      </div>

      <ChangeForm
        open={asking != null}
        topic={asking ?? "other"}
        topics={data.topics}
        clientId={c.id}
        name={c.me ? null : c.name}
        onClose={() => setAsking(null)}
      />
    </>
  );
}

function Item({ label, children, wide }: { label: string; children: React.ReactNode; wide?: boolean }) {
  return (
    <div className={wide ? "sm:col-span-2" : undefined}>
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="mt-0.5 break-words">{children}</dd>
    </div>
  );
}

function ChangeLink({ onClick }: { onClick: () => void }) {
  return (
    <button type="button" onClick={onClick} className="text-brand">
      Request a change
    </button>
  );
}

/** "Request a change": a service request to the office (POST /me/profile/change-request). */
function ChangeForm({ open, topic, topics, clientId, name, onClose }: {
  open: boolean; topic: string; topics: { value: string; label: string }[]; clientId: number; name: string | null; onClose: () => void;
}) {
  const client = useQueryClient();
  const [chosen, setChosen] = useState<string | null>(null);
  const [details, setDetails] = useState("");
  const value = chosen ?? topic;
  const close = () => {
    setChosen(null);
    setDetails("");
    onClose();
  };
  const send = useMutation({
    meta: { toast: "Sent to the office" },
    mutationFn: () => api.post<ServiceRequest>("/me/profile/change-request", { topic: value, details: details.trim(), client_id: clientId }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["my", "profile"] });
      client.invalidateQueries({ queryKey: ["my", "home"] });
      client.invalidateQueries({ queryKey: ["crm", "my-requests"] });
      close();
    },
  });
  return (
    <Modal title={name ? `Request a change for ${name}` : "Request a change"} open={open} onClose={close}>
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          send.mutate();
        }}
      >
        <p className="text-sm text-muted">
          The office makes the change with the fund houses and the registrars, and may ask you for a signed form or a proof. You can follow it under Requests.
        </p>
        <Field label="What should change">
          <Select value={value} onChange={(e) => setChosen(e.target.value)} options={topics} />
        </Field>
        <Field label="Details" hint="The new address, number or nominee, as it should read. Do not type passwords or full account numbers.">
          <Textarea required minLength={3} maxLength={2000} value={details} onChange={(e) => setDetails(e.target.value)} />
        </Field>
        <ErrorNote error={send.error} />
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={close}>Cancel</Button>
          <Button type="submit" variant="primary" disabled={send.isPending || details.trim().length < 3}>
            {send.isPending ? "Sending…" : "Send to the office"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

/** The sign-in email (GET /account/email): confirm it, or move the login to a new address. */
function SignIn() {
  const client = useQueryClient();
  const [changing, setChanging] = useState(false);
  const [form, setForm] = useState({ new_email: "", password: "" });
  const { data, error } = useQuery({ queryKey: ["account", "email"], queryFn: () => api.get<LoginEmail>("/account/email") });
  const verify = useMutation({
    meta: { toast: "Link sent" },
    mutationFn: () => api.post("/account/email/verify"),
  });
  const change = useMutation({
    meta: { toast: "Check the new inbox for a link" },
    mutationFn: () => api.post("/account/email", { new_email: form.new_email.trim(), password: form.password }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["account", "email"] });
      setForm({ new_email: "", password: "" });
      setChanging(false);
    },
  });
  return (
    <Card title="Sign-in email" action={<Link href="/my/account" className="text-brand">Password and sign-in</Link>}>
      <ErrorNote error={error ?? verify.error} />
      {!data ? (
        !error && <Loading />
      ) : (
        <div className="space-y-3 text-sm">
          <div className="flex flex-wrap items-center gap-2">
            <span className="min-w-0 break-all font-medium">{data.email}</span>
            <Badge tone={data.verified ? "green" : "amber"}>{data.verified ? "Confirmed" : "Not confirmed"}</Badge>
          </div>
          {data.pending_email && (
            <p className="text-xs text-muted">
              A link to move your sign-in to {data.pending_email} was sent{data.pending_expires_at ? `; it works until ${fmtWhen(data.pending_expires_at)}` : ""}.
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            {!data.verified && (
              <Button small onClick={() => verify.mutate()} disabled={verify.isPending}>
                {verify.isPending ? "Sending…" : "Send a confirmation link"}
              </Button>
            )}
            <Button small onClick={() => setChanging(true)}>Use a different email</Button>
          </div>
          <p className="text-xs text-muted">This is the address you sign in with. The email the fund houses use is under contact details.</p>
        </div>
      )}
      <Modal title="Use a different email" open={changing} onClose={() => setChanging(false)}>
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            change.mutate();
          }}
        >
          <p className="text-sm text-muted">We send a link to the new address. Your sign-in moves there once you open it.</p>
          <Field label="New email">
            <Input type="email" required autoComplete="email" value={form.new_email} onChange={(e) => setForm((f) => ({ ...f, new_email: e.target.value }))} />
          </Field>
          <Field label="Your current password">
            <Input type="password" required autoComplete="current-password" value={form.password} onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))} />
          </Field>
          <ErrorNote error={change.error} />
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setChanging(false)}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={change.isPending}>{change.isPending ? "Sending…" : "Send the link"}</Button>
          </div>
        </form>
      </Modal>
    </Card>
  );
}

/** WhatsApp updates from the distributor (GET/POST /whatsapp/me). */
function WhatsAppCard() {
  const client = useQueryClient();
  const { data, error } = useQuery({ queryKey: ["whatsapp", "me"], queryFn: () => api.get<WhatsApp>("/whatsapp/me") });
  const set = useMutation({
    meta: { toast: "Saved" },
    mutationFn: (opt_in: boolean) => api.post<WhatsApp>("/whatsapp/me", { opt_in }),
    onSuccess: (next) => client.setQueryData(["whatsapp", "me"], next),
  });
  return (
    <Card title="WhatsApp updates">
      <ErrorNote error={error ?? set.error} />
      {!data ? (
        !error && <Loading />
      ) : (
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-brand/10 text-brand"><MessageCircle size={16} /></span>
          <span className="min-w-0 flex-1">
            <span className="block font-medium">{data.opted_in ? "On" : "Off"}{data.number_masked ? ` · ${data.number_masked}` : ""}</span>
            <span className="text-xs text-muted">
              {data.valid_number
                ? data.opted_in && data.given_at
                  ? `Statements and reminders on WhatsApp since ${fmtDate(data.given_at)}.`
                  : "Get statements and reminders on WhatsApp as well as email."
                : "There is no valid mobile number on file. Ask the office to update it first."}
            </span>
          </span>
          <Button small variant={data.opted_in ? "outline" : "primary"} disabled={set.isPending || (!data.opted_in && !data.valid_number)} onClick={() => set.mutate(!data.opted_in)}>
            {data.opted_in ? "Turn off" : "Turn on"}
          </Button>
        </div>
      )}
    </Card>
  );
}
