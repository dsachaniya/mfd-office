"use client";

import { useState } from "react";
import { Button, Card, ErrorNote, Field, Input, Loading, PageHeader, Textarea } from "@/components/ui";
import { type Firm, PartnerOnly, Saved, useFirm, useIsPartner, useSaveFirm } from "../shared";

type Form = { name: string; tagline: string; contact_email: string; phone: string; address: string };
const formOf = (f: Firm): Form => ({ name: f.name, tagline: f.tagline ?? "", contact_email: f.contact_email ?? "", phone: f.phone ?? "", address: f.address ?? "" });

function ProfileForm({ firm }: { firm: Firm }) {
  const partner = useIsPartner();
  const save = useSaveFirm();
  const [form, setForm] = useState<Form>(formOf(firm));
  const set = (key: keyof Form) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
    save.reset();
    setForm((f) => ({ ...f, [key]: e.target.value }));
  };
  const changed = JSON.stringify(form) !== JSON.stringify(formOf(firm));
  return (
    <Card className="max-w-2xl">
      <form
        className="space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          save.mutate(form);
        }}
      >
        <ErrorNote error={save.error} />
        <fieldset disabled={!partner} className="space-y-3">
          <Field label="Firm name" hint="Shown at the top of the menu, on reports and on everything sent to clients.">
            <Input value={form.name} onChange={set("name")} required maxLength={160} />
          </Field>
          <Field label="Tagline">
            <Input value={form.tagline} onChange={set("tagline")} maxLength={200} />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Contact email">
              <Input type="email" value={form.contact_email} onChange={set("contact_email")} maxLength={160} />
            </Field>
            <Field label="Phone">
              <Input value={form.phone} onChange={set("phone")} maxLength={30} />
            </Field>
          </div>
          <Field label="Address">
            <Textarea value={form.address} onChange={set("address")} maxLength={1000} />
          </Field>
        </fieldset>
        {partner && (
          <div className="flex items-center justify-end gap-3">
            <Saved show={save.isSuccess && !changed} />
            <Button variant="primary" type="submit" disabled={save.isPending || !changed}>Save</Button>
          </div>
        )}
      </form>
    </Card>
  );
}

export default function ProfilePage() {
  const partner = useIsPartner();
  const { data, error, isLoading } = useFirm();
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  return (
    <>
      <PageHeader title="Firm profile" hint="Who you are and how clients reach you." />
      {!partner && <PartnerOnly />}
      <ProfileForm firm={data} />
    </>
  );
}
