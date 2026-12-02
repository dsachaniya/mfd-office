"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, Plus } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Field, Input, Loading, Modal, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort } from "@/lib/format";
import { type Agent, BUCKET_LABEL, type Metrics, STATUS_LABEL, STATUS_TONE } from "./agents-shared";

const blank = { firm_name: "", slug: "", arn_code: "ARN-", partner_name: "", partner_email: "", brand_color: "#0f766e" };

export default function AgentsPage() {
  const client = useQueryClient();
  const router = useRouter();
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState(blank);
  const [copied, setCopied] = useState<number | null>(null);
  const { data: agents, error, isLoading } = useQuery({ queryKey: ["admin", "agents"], queryFn: () => api.get<Agent[]>("/admin/agents") });
  const { data: metrics } = useQuery({ queryKey: ["admin", "metrics"], queryFn: () => api.get<Metrics>("/admin/metrics") });
  const create = useMutation({
    meta: { toast: "Agent added. The partner has been emailed an invite." },
    mutationFn: () => api.post<Agent>("/admin/agents", { ...form, slug: form.slug.trim().toLowerCase() }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["admin"] });
      setAdding(false);
      setForm(blank);
    },
  });
  const set = (k: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement>) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const link = (slug: string) => `${window.location.origin}/p/${slug}`;

  if (isLoading) return <Loading />;
  if (error || !agents) return <ErrorNote error={error ?? "No data"} />;

  const columns: Column<Agent>[] = [
    {
      key: "name", label: "Agent", mobile: "title", value: (a) => a.name,
      render: (a) => (
        <div className="flex items-center gap-2">
          <span className="h-3 w-3 shrink-0 rounded-full" style={{ background: a.brand_color }} />
          <div className="min-w-0">
            <Link href={`/admin/agents/${a.id}`} className="font-medium hover:text-brand hover:underline" onClick={(e) => e.stopPropagation()}>
              {a.name}
            </Link>
            <div className="text-xs text-muted">{a.arns.join(", ") || "No ARN"}</div>
          </div>
        </div>
      ),
    },
    {
      key: "partner", label: "Partner", value: (a) => a.partner ?? "",
      render: (a) => (
        <>
          <div>{a.partner ?? "–"}</div>
          <div className="text-xs text-muted">{a.partner_email}</div>
          {a.partner_invite && <Badge tone={a.partner_invite === "expired" ? "red" : "amber"}>{a.partner_invite === "expired" ? "invite expired" : "invited"}</Badge>}
        </>
      ),
    },
    {
      key: "slug", label: "Clients' sign-in link", mobile: "hide",
      render: (a) =>
        a.slug ? (
          <button
            className="inline-flex items-center gap-1.5 text-brand hover:underline"
            onClick={(e) => {
              e.stopPropagation();
              navigator.clipboard.writeText(link(a.slug!)).then(() => setCopied(a.id));
            }}
          >
            /p/{a.slug} <Copy size={12} /> {copied === a.id && <span className="text-xs text-muted">copied</span>}
          </button>
        ) : "Not set",
    },
    { key: "plan", label: "Plan", value: (a) => a.plan ?? "", render: (a) => (<><div>{a.plan ?? "–"}</div><div className="text-xs text-muted">{BUCKET_LABEL[a.bucket] ?? a.bucket}</div></>) },
    { key: "clients", label: "Clients", align: "right", total: true },
    { key: "investor_logins", label: "Investor logins", align: "right", total: true, mobile: "hide" },
    { key: "aum", label: "AUM tracked", align: "right", render: (a) => inr(a.aum), total: true, format: inr, mobile: "value" },
    { key: "last_ingest_at", label: "Last registrar file", mobile: "hide", value: (a) => a.last_ingest_at ?? "", render: (a) => (a.last_ingest_at ? fmtDate(a.last_ingest_at) : "Never") },
    { key: "last_login", label: "Last sign-in", mobile: "hide", value: (a) => a.last_login ?? "", render: (a) => (a.last_login ? fmtDate(a.last_login) : "Never") },
    {
      key: "status", label: "Status", value: (a) => a.status,
      render: (a) => (
        <div className="flex flex-wrap gap-1">
          <Badge tone={STATUS_TONE[a.status]}>{STATUS_LABEL[a.status]}</Badge>
          {a.support_open && <Badge tone="blue">support open</Badge>}
        </div>
      ),
    },
  ];

  return (
    <>
      <PageHeader title="Agents" hint="Each agent gets their own branded portal to give to their clients.">
        <Link href="/admin/plans"><Button>Plans and prices</Button></Link>
        <Button variant="primary" onClick={() => setAdding(true)}>
          <Plus size={16} /> Add agent
        </Button>
      </PageHeader>
      <StatGrid>
        <Stat label="Agents" value={metrics?.firms ?? agents.length}
          sub={metrics ? `${metrics.active} active · ${metrics.suspended} suspended · ${metrics.closing} closing${metrics.pending_review ? ` · ${metrics.pending_review} awaiting approval` : ""}` : undefined} />
        <Stat label="On trial" value={metrics?.trials ?? "–"} sub={metrics ? `${metrics.trials_ending_7d} end within a week` : undefined} />
        <Stat label="Monthly revenue" value={metrics ? inrShort(metrics.mrr) : "–"} sub={metrics ? `${metrics.paying} paying · ${inrShort(metrics.arr)} a year` : undefined} />
        <Stat label="AUM tracked" value={inrShort(metrics?.aum ?? agents.reduce((n, a) => n + (a.aum ?? 0), 0))}
          sub={metrics ? `${metrics.clients.toLocaleString("en-IN")} clients · ${metrics.investor_logins.toLocaleString("en-IN")} investor logins` : undefined} />
      </StatGrid>
      <DataTable rows={agents} columns={columns} rowKey={(a) => a.id} searchable exportName="agents" onRowClick={(a) => router.push(`/admin/agents/${a.id}`)} />

      <Modal title="Add agent" open={adding} onClose={() => setAdding(false)}>
        <form className="grid grid-cols-1 gap-3 sm:grid-cols-2" onSubmit={(e) => { e.preventDefault(); create.mutate(); }}>
          <div className="sm:col-span-2"><ErrorNote error={create.error} /></div>
          <Field label="Firm name" className="sm:col-span-2"><Input required minLength={2} value={form.firm_name} onChange={set("firm_name")} /></Field>
          <Field label="Link name" hint={form.slug ? `Their clients sign in at /p/${form.slug.toLowerCase()}` : "Lowercase letters, digits, hyphens"}>
            <Input required pattern="[a-z0-9][a-z0-9\-]{1,38}[a-z0-9]" value={form.slug} onChange={set("slug")} placeholder="sharma-investments" />
          </Field>
          <Field label="ARN"><Input required pattern="ARN-[0-9]{1,7}" value={form.arn_code} onChange={set("arn_code")} /></Field>
          <Field label="Partner's name"><Input required value={form.partner_name} onChange={set("partner_name")} /></Field>
          <Field label="Partner's email" hint="We email them an invite to choose their own password.">
            <Input type="email" required value={form.partner_email} onChange={set("partner_email")} />
          </Field>
          <Field label="Brand colour"><Input type="color" value={form.brand_color} onChange={set("brand_color")} className="p-1" /></Field>
          <div className="flex justify-end gap-2 pt-2 sm:col-span-2">
            <Button type="button" onClick={() => setAdding(false)}>Cancel</Button>
            <Button variant="primary" disabled={create.isPending}>{create.isPending ? "Adding…" : "Add agent and send invite"}</Button>
          </div>
        </form>
      </Modal>
    </>
  );
}
