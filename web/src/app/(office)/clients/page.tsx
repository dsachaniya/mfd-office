"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileUp, Filter, Plus } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort, tone } from "@/lib/format";
import { type Arn, useArn } from "@/lib/session";
import { type ClientRow, TagChips, TagInput, useFamilies, useTags } from "./shared";

const columns: Column<ClientRow>[] = [
  { key: "name", label: "Client", render: (c) => <span className="font-medium">{c.name}</span> },
  { key: "family", label: "Family", render: (c) => (c.family ? `${c.family}${c.is_family_head ? " (head)" : ""}` : "–"), value: (c) => c.family ?? "" },
  { key: "pan", label: "PAN" },
  { key: "mobile", label: "Mobile" },
  { key: "city", label: "City" },
  { key: "arn", label: "ARN", mobile: "hide" },
  { key: "tags", label: "Tags", value: (c) => (c.tags ?? []).join("; "), render: (c) => (c.tags?.length ? <TagChips tags={c.tags} /> : "–") },
  { key: "kyc_status", label: "KYC", render: (c) => <Badge>{c.kyc_status}</Badge> },
  { key: "cost", label: "Invested", align: "right", render: (c) => inr(c.cost), total: true, format: inr },
  { key: "value", label: "Value", align: "right", render: (c) => inr(c.value), total: true, format: inr },
  {
    key: "gain", label: "Gain", align: "right", value: (c) => Math.round(((c.value ?? 0) - (c.cost ?? 0)) * 100) / 100,
    render: (c) => <span className={tone((c.value ?? 0) - (c.cost ?? 0))}>{inr((c.value ?? 0) - (c.cost ?? 0))}</span>,
    total: true, format: inr,
  },
];

const blank = { name: "", pan: "", email: "", mobile: "", dob: "", city: "", risk_profile: "", family: "", new_family_name: "", arn_id: "" };

export default function ClientsPage() {
  const router = useRouter();
  const client = useQueryClient();
  const { arnId } = useArn();
  // "/clients?new=1" (search box, dashboard shortcut) opens the form straight away
  const [adding, setAdding] = useState(() => typeof window !== "undefined" && new URLSearchParams(window.location.search).has("new"));
  useEffect(() => {
    if (window.location.search.includes("new=")) router.replace("/clients");
  }, [router]);
  const [form, setForm] = useState(blank);
  const [tags, setTags] = useState<string[]>([]);
  const [tag, setTag] = useState("");
  const { data: rows, error, isLoading } = useQuery({
    queryKey: ["clients", arnId, tag],
    queryFn: () => api.get<ClientRow[]>("/clients", { arn_id: arnId, tag: tag || undefined }),
  });
  const { data: families = [] } = useFamilies();
  const { data: firmTags = [] } = useTags();
  const { data: arns = [] } = useQuery({ queryKey: ["arns"], queryFn: () => api.get<Arn[]>("/arns") });

  const create = useMutation({
    meta: { toast: "Client added" },
    mutationFn: async () => {
      const made = await api.post<ClientRow>("/clients", {
        name: form.name.trim(),
        pan: form.pan.trim().toUpperCase() || null,
        email: form.email.trim() || null,
        mobile: form.mobile.trim() || null,
        dob: form.dob || null,
        city: form.city.trim() || null,
        risk_profile: form.risk_profile || null,
        family_id: form.family && form.family !== "new" ? Number(form.family) : null,
        new_family_name: form.family === "new" ? form.new_family_name.trim() || `${form.name.trim()} family` : null,
        arn_id: form.arn_id ? Number(form.arn_id) : (arns.find((a) => a.is_primary)?.id ?? null),
      });
      if (tags.length) await api.put(`/clients/${made.id}/tags`, { tags });
      return made;
    },
    onSuccess: (c) => {
      client.invalidateQueries({ queryKey: ["clients"] });
      client.invalidateQueries({ queryKey: ["families"] });
      setAdding(false);
      setForm(blank);
      setTags([]);
      router.push(`/clients/${c.id}`);
    },
  });
  const set = (key: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));

  if (isLoading) return <Loading />;
  if (error || !rows) return <ErrorNote error={error ?? "No data"} />;
  const aum = rows.reduce((a, c) => a + (c.value ?? 0), 0);

  return (
    <>
      <PageHeader title="Clients" hint="Everyone the firm looks after, with what they hold today.">
        <Link href="/clients/segments"><Button><Filter size={16} /> Segments</Button></Link>
        <Link href="/clients/import"><Button><FileUp size={16} /> Import</Button></Link>
        <Button variant="primary" onClick={() => setAdding(true)}>
          <Plus size={16} /> Add client
        </Button>
      </PageHeader>
      <StatGrid>
        <Stat label={tag ? `Clients tagged ${tag}` : "Clients"} value={rows.length} />
        <Stat label="Families" value={new Set(rows.map((c) => c.family_id).filter(Boolean)).size} />
        <Stat label="AUM" value={inrShort(aum)} />
        <Stat label="KYC pending" value={rows.filter((c) => c.kyc_status !== "verified").length} />
      </StatGrid>
      <DataTable
        rows={rows}
        columns={columns}
        rowKey={(c) => c.id}
        searchable
        exportName="clients"
        initialSort={{ key: "value", desc: true }}
        onRowClick={(c) => router.push(`/clients/${c.id}`)}
        toolbar={
          firmTags.length > 0 ? (
            <Select
              aria-label="Tag"
              className="w-48"
              value={tag}
              onChange={(e) => setTag(e.target.value)}
              options={[{ value: "", label: "Any tag" }, ...firmTags.map((t) => ({ value: t.tag, label: `${t.tag} (${t.clients})` }))]}
            />
          ) : undefined
        }
      />

      <Modal title="Add client" open={adding} onClose={() => setAdding(false)}>
        <form
          className="grid grid-cols-2 gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            create.mutate();
          }}
        >
          <div className="col-span-2">
            <ErrorNote error={create.error} />
          </div>
          <Field label="Full name" className="col-span-2">
            <Input required minLength={2} maxLength={160} value={form.name} onChange={set("name")} />
          </Field>
          <Field label="PAN" hint="10 characters, e.g. ABCDE1234F">
            <Input value={form.pan} onChange={set("pan")} maxLength={10} pattern="[A-Za-z]{5}[0-9]{4}[A-Za-z]" />
          </Field>
          <Field label="Date of birth">
            <Input type="date" value={form.dob} onChange={set("dob")} />
          </Field>
          <Field label="Email">
            <Input type="email" maxLength={200} value={form.email} onChange={set("email")} />
          </Field>
          <Field label="Mobile">
            <Input type="tel" maxLength={20} value={form.mobile} onChange={set("mobile")} />
          </Field>
          <Field label="City">
            <Input maxLength={80} value={form.city} onChange={set("city")} />
          </Field>
          <Field label="Risk profile">
            <Select value={form.risk_profile} onChange={set("risk_profile")} options={[{ value: "", label: "Not assessed" }, "Conservative", "Moderate", "Growth", "Aggressive"]} />
          </Field>
          <Field label="Family">
            <Select
              value={form.family}
              onChange={set("family")}
              options={[{ value: "", label: "No family" }, { value: "new", label: "Start a new family" }, ...families.map((f) => ({ value: f.id, label: f.name }))]}
            />
          </Field>
          {form.family === "new" ? (
            <Field label="New family name">
              <Input maxLength={160} value={form.new_family_name} onChange={set("new_family_name")} placeholder={`${form.name || "Name"} family`} />
            </Field>
          ) : (
            <Field label="ARN">
              <Select value={form.arn_id} onChange={set("arn_id")} options={[{ value: "", label: "Primary ARN" }, ...arns.map((a) => ({ value: a.id, label: a.code }))]} />
            </Field>
          )}
          <Field label="Tags" hint="Only your team sees tags." className="col-span-2">
            <TagInput value={tags} onChange={setTags} />
          </Field>
          <div className="col-span-2 flex justify-end gap-2 pt-2">
            <Button type="button" onClick={() => setAdding(false)}>Cancel</Button>
            <Button variant="primary" disabled={create.isPending}>{create.isPending ? "Saving…" : "Add client"}</Button>
          </div>
        </form>
      </Modal>
    </>
  );
}
