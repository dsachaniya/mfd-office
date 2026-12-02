"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Star, Trash2 } from "lucide-react";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Field, Input, Loading, Modal, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort } from "@/lib/format";
import { useArn } from "@/lib/session";
import { PartnerOnly, useIsPartner } from "../shared";

type ArnRow = {
  id: number; code: string; holder_name: string; euin: string | null; valid_till: string | null; is_primary: boolean;
  days_left: number | null; expiry: "ok" | "expiring" | "expired" | null; clients: number; folios: number; investors: number;
  aum: number; cost: number;
};
type Report = {
  rows: ArnRow[];
  unassigned: { clients: number; folios: number; aum: number; cost: number };
  total: { arns: number; clients: number; folios: number; aum: number; cost: number };
};
const blank = { code: "ARN-", holder_name: "", euin: "", valid_till: "", is_primary: false };

export default function ArnsPage() {
  const partner = useIsPartner();
  const client = useQueryClient();
  const { arnId, setArnId } = useArn();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blank);
  const [removing, setRemoving] = useState<ArnRow | null>(null);
  const { data, error, isLoading } = useQuery({ queryKey: ["settings", "arns"], queryFn: () => api.get<Report>("/settings/arns") });
  const refresh = () => {
    client.invalidateQueries({ queryKey: ["settings", "arns"] });
    client.invalidateQueries({ queryKey: ["arns"] }); // the ARN switch in the top bar
  };

  const save = useMutation({
    mutationFn: () => {
      const body = { code: form.code.trim().toUpperCase(), holder_name: form.holder_name, euin: form.euin, valid_till: form.valid_till || null, ...(form.is_primary ? { is_primary: true } : {}) };
      return editing === "new" ? api.post("/settings/arns", body) : api.patch(`/settings/arns/${editing}`, body);
    },
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const makePrimary = useMutation({ mutationFn: (id: number) => api.patch(`/settings/arns/${id}`, { is_primary: true }), onSuccess: refresh });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/settings/arns/${id}`),
    onSuccess: (_, id) => {
      if (arnId === id) setArnId(null);
      refresh();
      client.invalidateQueries({ queryKey: ["clients"] });
      setRemoving(null);
    },
  });
  function open(a: ArnRow | null) {
    save.reset();
    setForm(a ? { code: a.code, holder_name: a.holder_name, euin: a.euin ?? "", valid_till: a.valid_till ?? "", is_primary: a.is_primary } : blank);
    setEditing(a ? a.id : "new");
  }
  const set = (key: "code" | "holder_name" | "euin" | "valid_till") => (e: React.ChangeEvent<HTMLInputElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const share = (aum: number) => (data.total.aum > 0 ? `${((aum / data.total.aum) * 100).toFixed(1)}%` : "–");
  const warn = data.rows.filter((a) => a.expiry === "expiring" || a.expiry === "expired");
  const editingRow = typeof editing === "number" ? data.rows.find((a) => a.id === editing) : null;

  const columns: Column<ArnRow>[] = [
    {
      key: "code", label: "ARN",
      render: (a) => (
        <span className="flex flex-wrap items-center gap-1.5">
          <span className="font-medium">{a.code}</span>
          {a.is_primary && <Badge tone="blue">Primary</Badge>}
        </span>
      ),
    },
    { key: "holder_name", label: "Holder" },
    { key: "euin", label: "EUIN" },
    {
      key: "valid_till", label: "Valid till",
      render: (a) => (
        <span className="flex flex-wrap items-center gap-1.5">
          {fmtDate(a.valid_till)}
          {a.expiry === "expired" && <Badge tone="red">Expired</Badge>}
          {a.expiry === "expiring" && <Badge tone="amber">{`Expires in ${a.days_left} days`}</Badge>}
        </span>
      ),
    },
    { key: "clients", label: "Clients", align: "right", total: true },
    { key: "folios", label: "Folios", align: "right", total: true },
    { key: "cost", label: "Invested", align: "right", render: (a) => inr(a.cost), total: true, format: inr },
    { key: "aum", label: "AUM", align: "right", render: (a) => inr(a.aum), total: true, format: inr },
    { key: "share", label: "Share of AUM", align: "right", value: (a) => a.aum, render: (a) => share(a.aum) },
    ...(partner
      ? ([
          {
            key: "actions", label: "", value: () => "",
            render: (a) => (
              <span className="flex justify-end gap-1.5">
                {!a.is_primary && (
                  <Button small onClick={() => makePrimary.mutate(a.id)} disabled={makePrimary.isPending} title="Make this the primary ARN">
                    <Star size={13} /> Make primary
                  </Button>
                )}
                <Button small aria-label={`Edit ${a.code}`} onClick={() => open(a)}>
                  <Pencil size={13} />
                </Button>
                <Button small variant="danger" aria-label={`Delete ${a.code}`} disabled={data.rows.length < 2} title={data.rows.length < 2 ? "The firm's only ARN cannot be deleted" : undefined} onClick={() => { remove.reset(); setRemoving(a); }}>
                  <Trash2 size={13} />
                </Button>
              </span>
            ),
          },
        ] as Column<ArnRow>[])
      : []),
  ];

  return (
    <>
      <PageHeader title="ARNs" hint="Every ARN the firm works under, with its clients and AUM, and the firm's total across all of them.">
        {partner && (
          <Button variant="primary" onClick={() => open(null)}>
            <Plus size={16} /> Add ARN
          </Button>
        )}
      </PageHeader>
      {!partner && <PartnerOnly />}
      {warn.length > 0 && (
        <div role="alert" className="mb-4 rounded-lg border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-sm text-amber-800 dark:text-amber-200">
          {warn.map((a) => (a.expiry === "expired" ? `${a.code} expired on ${fmtDate(a.valid_till)}.` : `${a.code} expires on ${fmtDate(a.valid_till)} (${a.days_left} days).`)).join(" ")} Renew with AMFI in good time: business cannot be placed under a lapsed ARN.
        </div>
      )}
      <ErrorNote error={makePrimary.error} />
      <StatGrid>
        <Stat label="ARNs" value={data.total.arns} />
        <Stat label="Clients, all ARNs" value={data.total.clients} sub={data.unassigned.clients ? `${data.unassigned.clients} without an ARN` : undefined} />
        <Stat label="Consolidated AUM" value={inrShort(data.total.aum)} sub={`${inrShort(data.total.cost)} invested`} />
        <Stat label="AUM without an ARN" value={inrShort(data.unassigned.aum)} sub={`${data.unassigned.folios} folios`} />
      </StatGrid>
      <DataTable rows={data.rows} columns={columns} rowKey={(a) => a.id} exportName="arn-consolidated" />
      <p className="mt-3 text-xs text-muted">
        AUM follows the ARN on each folio; the client count follows the ARN on the client. The totals row adds the ARNs listed; the consolidated figure above also includes folios with no ARN.
        To see any report for one ARN, use the ARN switch at the top of the page.
      </p>

      <Modal title={editing === "new" ? "Add ARN" : "Edit ARN"} open={editing !== null} onClose={() => setEditing(null)}>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <ErrorNote error={save.error} />
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="ARN code" hint="Like ARN-12345">
              <Input value={form.code} onChange={set("code")} required pattern="[Aa][Rr][Nn]-[0-9]{1,8}" maxLength={20} />
            </Field>
            <Field label="EUIN" hint="Like E123456. Optional.">
              <Input value={form.euin} onChange={set("euin")} maxLength={20} />
            </Field>
          </div>
          <Field label="Holder name">
            <Input value={form.holder_name} onChange={set("holder_name")} required maxLength={160} />
          </Field>
          <Field label="Valid till">
            <Input type="date" value={form.valid_till} onChange={set("valid_till")} />
          </Field>
          {!editingRow?.is_primary && (
            <label className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={form.is_primary} onChange={(e) => setForm((f) => ({ ...f, is_primary: e.target.checked }))} />
              Make this the primary ARN (new clients go under it)
            </label>
          )}
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending}>Save</Button>
          </div>
        </form>
      </Modal>

      <Modal title={removing ? `Delete ${removing.code}` : "Delete ARN"} open={!!removing} onClose={() => setRemoving(null)}>
        <ErrorNote error={remove.error} />
        {removing && (
          <div className="space-y-2 text-sm">
            {removing.clients + removing.folios > 0 ? (
              <p>
                <span className="font-semibold">{removing.clients} client{removing.clients === 1 ? "" : "s"}</span> and{" "}
                <span className="font-semibold">{removing.folios} folio{removing.folios === 1 ? "" : "s"}</span> ({inrShort(removing.aum)} AUM) are under {removing.code}.
                They are kept, but will be left with no ARN until you give them one.
              </p>
            ) : (
              <p>No client or folio is under {removing.code}.</p>
            )}
            {removing.is_primary && <p>It is the primary ARN; another ARN will become primary.</p>}
            <p className="text-muted">This cannot be undone.</p>
          </div>
        )}
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setRemoving(null)}>Keep</Button>
          <Button variant="danger" disabled={remove.isPending} onClick={() => removing && remove.mutate(removing.id)}>Delete ARN</Button>
        </div>
      </Modal>
    </>
  );
}
