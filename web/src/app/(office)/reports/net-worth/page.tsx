"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { Donut } from "@/components/charts";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { clientCol, dateCol, moneyCol, ScopeBar, useReportScope } from "@/components/report-scope";
import { Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, today, tone } from "@/lib/format";
import { HeldSelect } from "../tax-parts";
import type { Held } from "../types";

type Kind = "asset" | "liability";
type Item = { id: number; client_id: number; client: string | null; kind: Kind; category: string; name: string; value: number; as_on: string };
type Slice = { name: string; value: number };
type NetWorth = {
  as_on: string; members: { client_id: number; client: string | null }[];
  mutual_funds: Slice[]; mf_total: number; assets: Item[]; other_assets_total: number;
  liabilities: Item[]; liabilities_total: number; assets_total: number; net_worth: number; asset_mix: Slice[];
};

const CATEGORIES: Record<Kind, string[]> = {
  asset: ["Fixed deposit", "Savings account", "Equity shares", "Bonds", "Gold", "Property", "PPF / EPF", "NPS", "Insurance", "Other"],
  liability: ["Home loan", "Car loan", "Personal loan", "Education loan", "Credit card", "Other"],
};

function AddItem({ kind, members, onClose }: { kind: Kind; members: NetWorth["members"]; onClose: () => void }) {
  const client = useQueryClient();
  const [owner, setOwner] = useState(members[0]?.client_id ?? 0);
  const [category, setCategory] = useState(CATEGORIES[kind][0]);
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const [asOn, setAsOn] = useState(today());
  const save = useMutation({
    mutationFn: () => api.post(`/clients/${owner}/assets`, { kind, category, name: name.trim() || category, value: Number(value), as_on: asOn || null }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["reports", "net-worth"] });
      onClose();
    },
  });
  const ok = owner > 0 && Number(value) > 0;
  return (
    <form
      className="space-y-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (ok) save.mutate();
      }}
    >
      <ErrorNote error={save.error} />
      {members.length > 1 && (
        <Field label="Belongs to">
          <Select value={owner} onChange={(e) => setOwner(Number(e.target.value))} options={members.map((m) => ({ value: m.client_id, label: m.client ?? `Client ${m.client_id}` }))} />
        </Field>
      )}
      <Field label="Category">
        <Select value={category} onChange={(e) => setCategory(e.target.value)} options={CATEGORIES[kind]} />
      </Field>
      <Field label="Name" hint="For example the bank, the lender or the property">
        <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={160} />
      </Field>
      <div className="grid grid-cols-2 gap-3">
        <Field label={kind === "asset" ? "Value today (₹)" : "Amount outstanding (₹)"}>
          <Input type="number" min={1} step="any" required value={value} onChange={(e) => setValue(e.target.value)} />
        </Field>
        <Field label="As on">
          <Input type="date" max={today()} value={asOn} onChange={(e) => setAsOn(e.target.value)} />
        </Field>
      </div>
      <div className="flex justify-end gap-2 pt-2">
        <Button type="button" onClick={onClose}>Cancel</Button>
        <Button type="submit" variant="primary" disabled={!ok || save.isPending}>{save.isPending ? "Saving…" : "Add"}</Button>
      </div>
    </form>
  );
}

export default function NetWorthPage() {
  const scope = useReportScope();
  const client = useQueryClient();
  const [adding, setAdding] = useState<Kind | null>(null);
  const { confirm, dialog } = useConfirm();
  // Net worth is everything a person or a family owns (as their own Wealth page shows it), so funds held
  // elsewhere count by default and the ARN switch does not apply here.
  const [held, setHeld] = useState<Held>("all");
  const params = { client_id: scope.clientId, family_id: scope.familyId, held };
  const { data, error, isLoading } = useQuery({
    queryKey: ["reports", "net-worth", scope.clientId, scope.familyId, held],
    queryFn: () => api.get<NetWorth>("/reports/net-worth", params),
    enabled: !scope.all,
  });
  const remove = useMutation({
    mutationFn: (item: Item) => api.del(`/clients/${item.client_id}/assets/${item.id}`),
    onSuccess: () => client.invalidateQueries({ queryKey: ["reports", "net-worth"] }),
  });

  const family = (data?.members.length ?? 0) > 1;
  const itemColumns = (kind: Kind): Column<Item>[] => [
    ...(family ? [clientCol<Item>()] : []),
    { key: "category", label: "Category" },
    { key: "name", label: "Name" },
    dateCol<Item>("as_on", "As on"),
    moneyCol<Item>("value", kind === "asset" ? "Value" : "Outstanding"),
    {
      key: "delete", label: "", value: () => "", className: "no-print w-10",
      render: (r) => (
        <button
          aria-label={`Delete ${r.name}`}
          title="Delete"
          className="rounded p-1 text-muted hover:bg-loss/10 hover:text-loss disabled:opacity-40"
          disabled={remove.isPending}
          onClick={async () =>
            (await confirm({ title: `Delete “${r.name}”?`, message: `${inr(r.value)}. This cannot be undone.`, confirmLabel: "Delete", danger: true })) &&
            remove.mutate(r)
          }
        >
          <Trash2 size={15} />
        </button>
      ),
    },
  ];
  const addButton = (kind: Kind) => (
    <Button small onClick={() => setAdding(kind)}>
      <Plus size={14} /> Add {kind}
    </Button>
  );

  return (
    <>
      <PageHeader title="Net worth" hint="Mutual funds from the book, plus the other assets and loans the client has declared" />
      <ScopeBar>
        <HeldSelect value={held} onChange={setHeld} />
      </ScopeBar>
      <ErrorNote error={error ?? remove.error} />
      {scope.all ? (
        <Empty>Choose a client or a family to see their net worth.</Empty>
      ) : isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            <Stat label="Net worth" value={inrShort(data.net_worth)} sub={inr(data.net_worth)} tone={tone(data.net_worth)} />
            <Stat label="Mutual funds" value={inrShort(data.mf_total)} sub={`Valued on ${fmtDate(data.as_on)}`} />
            <Stat label="Other assets" value={inrShort(data.other_assets_total)} sub={`${data.assets.length} declared`} />
            <Stat label="Liabilities" value={inrShort(data.liabilities_total)} sub={`${data.liabilities.length} declared`} tone={data.liabilities_total ? "text-loss" : ""} />
          </StatGrid>
          <div className="mb-5 grid gap-4 lg:grid-cols-2">
            <Card title={`Asset mix · ${inrShort(data.assets_total)}`}>
              <Donut data={data.asset_mix} />
            </Card>
            <Card title="Mutual funds by category">
              <DataTable
                rows={data.mutual_funds}
                columns={[{ key: "name", label: "Category" }, moneyCol<Slice>("value", "Value")]}
                rowKey={(r) => r.name}
                empty="No mutual fund holdings."
              />
              {family && <p className="mt-3 text-xs text-muted">Members: {data.members.map((m) => m.client).join(", ")}</p>}
            </Card>
          </div>
          <Card title="Other assets" action={addButton("asset")} className="mb-5">
            <DataTable rows={data.assets} columns={itemColumns("asset")} rowKey={(r) => r.id} exportName="other-assets" empty="No other assets declared yet." />
          </Card>
          <Card title="Liabilities" action={addButton("liability")}>
            <DataTable rows={data.liabilities} columns={itemColumns("liability")} rowKey={(r) => r.id} exportName="liabilities" empty="No loans declared." />
          </Card>
          <p className="mt-3 text-xs text-muted">
            Other assets and liabilities are as declared, at the value entered on the date shown; only mutual funds are revalued every day.
          </p>
          <Modal title={adding === "liability" ? "Add a liability" : "Add an asset"} open={adding !== null} onClose={() => setAdding(null)}>
            {adding && <AddItem key={adding} kind={adding} members={data.members} onClose={() => setAdding(null)} />}
          </Modal>
        </>
      )}
      {dialog}
    </>
  );
}
