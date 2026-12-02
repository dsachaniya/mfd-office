"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, GitMerge, Lock, LockOpen, Pencil, Plus, Shuffle, Trash2, Undo2 } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker, type SchemeOption, SchemePicker } from "@/components/pickers";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr2, num, titleCase, today } from "@/lib/format";

// ---------------------------------------------------------------- types

type Txn = {
  id: number; date: string; type: string; raw_type: string | null; client_id: number; folio_id: number; folio_no: string | null;
  scheme_id: number; scheme: string | null; amount: number; units: number; nav: number; stamp_duty: number | null;
  source: string; status: string; counts: boolean; locked: boolean; from_upload: boolean;
};
type FolioRow = { id: number; folio_no: string; amc_id: number; amc: string | null; held_via: "agent" | "external"; platform: string | null; transactions: number };
type Ledger = { client: { id: number; name: string; pan: string | null; family_id: number | null }; folios: FolioRow[]; transactions: Txn[] };
type Entry = {
  id: number; kind: string; label: string; summary: string; client_id: number | null; other_client_id: number | null;
  detail: Record<string, unknown>; by: string | null; at: string | null; undone_at: string | null; can_undo: boolean;
  blocked_by: { id: number; summary: string } | null;
};
type Side = Txn & { client: string | null };
type Candidate = { kind: string; out: Side; in: Side };
type Plan = {
  out: { id: number; client: string | null; date: string; type: string; scheme: string; units: number; amount: number };
  in: { id: number; client: string | null; date: string; type: string; scheme: string; units: number; amount: number };
  lots: { date: string; units: number; cost: number; from_transaction_id: number | null }[];
  cost: number; gain_removed: number; warnings: string[];
};
type MergePreview = {
  keep: { id: number; name: string; pan: string | null }; merge: { id: number; name: string; pan: string | null };
  moves: Record<string, number>; combined_folios: string[]; duplicate_rows: number; fills: string[]; family: "joins" | "keeps own" | null; warnings: string[];
};

type Tab = "transactions" | "transfers" | "merge" | "folios" | "history";
const TABS: { value: Tab; label: string }[] = [
  { value: "transactions", label: "Transactions" },
  { value: "transfers", label: "Transfers" },
  { value: "merge", label: "Merge clients" },
  { value: "folios", label: "Folios" },
  { value: "history", label: "History" },
];
const TXN_TYPES = ["purchase", "sip", "switch_in", "stp_in", "dividend_reinvest", "bonus", "redemption", "switch_out", "stp_out", "swp", "dividend_payout"];
const STATUS_LABEL: Record<string, string> = { reversal: "Undoes another row", reversed: "Reversed", replaced: "Taken out" };
const FIELD_LABEL: Record<string, string> = {
  pan: "PAN", email: "email", mobile: "mobile", dob: "date of birth", anniversary: "anniversary", address: "address", city: "city",
  state: "state", pincode: "PIN code", country: "country", occupation: "occupation", risk_profile: "risk profile", arn_id: "ARN",
};

/** Corrections change holdings everywhere, so every cached answer is read again. */
function useRefresh() {
  const queryClient = useQueryClient();
  return () => queryClient.invalidateQueries();
}

// ---------------------------------------------------------------- page

export default function CorrectionsPage() {
  // "/corrections?client=7" (from a client's page) opens that client straight away
  const [clientId, setClientId] = useState<number | null>(() => {
    if (typeof window === "undefined") return null;
    const id = Number(new URLSearchParams(window.location.search).get("client"));
    return Number.isFinite(id) && id > 0 ? id : null;
  });
  const [tab, setTab] = useState<Tab>("transactions");
  const { data, error, isLoading } = useQuery({
    queryKey: ["corrections", "ledger", clientId],
    queryFn: () => api.get<Ledger>(`/corrections/clients/${clientId}`),
    enabled: clientId !== null,
  });

  return (
    <>
      <PageHeader
        title="Corrections"
        hint="Fix what the registrar feeds got wrong: add or change a transaction, re-map a transmission or gift, merge duplicate clients, move a folio. Every change is kept in History and can be undone."
      >
        <ClientPicker value={clientId} onChange={setClientId} />
      </PageHeader>
      {clientId === null ? (
        <Empty>Pick a client to see their folios and every transaction on file.</Empty>
      ) : isLoading ? (
        <Loading />
      ) : error || !data ? (
        <ErrorNote error={error ?? "Client not found"} />
      ) : (
        <>
          <Tabs tabs={TABS} value={tab} onChange={setTab} />
          {tab === "transactions" && <TransactionsTab ledger={data} />}
          {tab === "transfers" && <TransfersTab clientId={data.client.id} />}
          {tab === "merge" && <MergeTab ledger={data} onMerged={() => setTab("history")} />}
          {tab === "folios" && <FoliosTab ledger={data} />}
          {tab === "history" && <HistoryTab clientId={data.client.id} />}
        </>
      )}
    </>
  );
}

// ---------------------------------------------------------------- transactions

function TransactionsTab({ ledger }: { ledger: Ledger }) {
  const refresh = useRefresh();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<Txn | "new" | null>(null);
  const lock = useMutation({
    meta: { toast: "Saved" },
    mutationFn: (t: Txn) => api.patch(`/corrections/transactions/${t.id}`, { locked: !t.locked }),
    onSuccess: refresh,
  });
  const remove = useMutation({
    meta: { toast: "Taken out" },
    mutationFn: (t: Txn) => api.del(`/corrections/transactions/${t.id}`),
    onSuccess: refresh,
  });

  const columns: Column<Txn>[] = [
    { key: "date", label: "Date", render: (t) => fmtDate(t.date), value: (t) => t.date },
    {
      key: "scheme", label: "Scheme", className: "min-w-56", mobile: "title",
      render: (t) => (
        <span>
          {t.scheme}
          <span className="block text-xs text-muted">Folio {t.folio_no} · row #{t.id}</span>
        </span>
      ),
    },
    {
      key: "type", label: "Type", value: (t) => (t.counts ? titleCase(t.type) : STATUS_LABEL[t.status] ?? t.status),
      render: (t) => (t.counts ? <Badge tone="blue">{titleCase(t.type)}</Badge> : <Badge tone="grey">{STATUS_LABEL[t.status] ?? t.status}</Badge>),
    },
    { key: "units", label: "Units", align: "right", render: (t) => num(t.units, 4) },
    { key: "amount", label: "Amount", align: "right", render: (t) => inr2(t.amount), mobile: "value" },
    { key: "nav", label: "NAV", align: "right", render: (t) => num(t.nav, 4) },
    {
      key: "source", label: "Source", value: (t) => `${t.source}${t.locked ? " locked" : ""}`,
      render: (t) => (
        <span className="inline-flex items-center gap-1.5">
          <span className="text-xs uppercase text-muted">{t.raw_type === "TRANSFER" ? "transfer" : t.source}</span>
          {t.locked && <Badge tone="amber">Locked</Badge>}
        </span>
      ),
    },
    {
      key: "actions", label: "", mobile: "detail",
      render: (t) => (
        <span className="flex justify-end gap-1" onClick={(e) => e.stopPropagation()}>
          {t.counts && (
            <Button small variant="ghost" aria-label="Change" onClick={() => setEditing(t)}>
              <Pencil size={14} />
            </Button>
          )}
          <Button small variant="ghost" aria-label={t.locked ? "Unlock" : "Lock"} disabled={lock.isPending} onClick={() => lock.mutate(t)}>
            {t.locked ? <LockOpen size={14} /> : <Lock size={14} />}
          </Button>
          {t.counts && (
            <Button
              small
              variant="ghost"
              aria-label="Take out"
              disabled={remove.isPending}
              onClick={async () =>
                (await confirm({
                  title: "Take this transaction out?",
                  message:
                    t.source === "manual" && !t.from_upload
                      ? "It was entered by hand, so it is deleted. You can undo this from History."
                      : "It stops counting and is locked, so reading the registrar file again does not bring it back. You can undo this from History.",
                  confirmLabel: "Take out",
                  danger: true,
                })) && remove.mutate(t)
              }
            >
              <Trash2 size={14} />
            </Button>
          )}
        </span>
      ),
    },
  ];

  return (
    <>
      <ErrorNote error={lock.error ?? remove.error} />
      <p className="mb-3 text-sm text-muted">
        A locked row is a correction: reading the same registrar file again skips it, and deleting its upload leaves it. A later statement can still adjust an opening balance (a row standing for units held before the statements begin), even when locked, so check those after each new statement. Rows that do not count (reversed or taken out) are shown in grey.
      </p>
      <DataTable
        rows={ledger.transactions}
        columns={columns}
        rowKey={(t) => t.id}
        searchable
        exportName={`transactions-${ledger.client.name}`}
        toolbar={<Button variant="primary" onClick={() => setEditing("new")}><Plus size={16} /> Add transaction</Button>}
        empty="No transaction on file for this client."
      />
      {editing && <TxnForm ledger={ledger} txn={editing === "new" ? null : editing} onClose={() => setEditing(null)} />}
      {dialog}
    </>
  );
}

function TxnForm({ ledger, txn, onClose }: { ledger: Ledger; txn: Txn | null; onClose: () => void }) {
  const refresh = useRefresh();
  const [folio, setFolio] = useState<string>(txn ? String(txn.folio_id) : ledger.folios[0] ? String(ledger.folios[0].id) : "new");
  const [folioNo, setFolioNo] = useState("");
  const [heldVia, setHeldVia] = useState<"agent" | "external">("agent");
  const [scheme, setScheme] = useState<SchemeOption | null>(null);
  const [form, setForm] = useState({
    date: txn?.date ?? today(), type: txn?.type ?? "purchase", units: txn ? String(txn.units) : "", amount: txn ? String(txn.amount) : "",
    nav: txn ? String(txn.nav) : "", stamp: txn?.stamp_duty != null ? String(txn.stamp_duty) : "", locked: true,
  });
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
    setForm((f) => ({ ...f, [k]: e.target instanceof HTMLInputElement && e.target.type === "checkbox" ? e.target.checked : e.target.value }));
  const save = useMutation({
    meta: { toast: txn ? "Transaction changed" : "Transaction added" },
    mutationFn: () => {
      const numbers = {
        date: form.date, type: form.type, units: Number(form.units || 0), amount: Number(form.amount || 0),
        nav: form.nav ? Number(form.nav) : null, stamp_duty: form.stamp ? Number(form.stamp) : null, locked: form.locked,
      };
      if (txn) return api.patch(`/corrections/transactions/${txn.id}`, { ...numbers, ...(scheme ? { scheme_id: scheme.id } : {}) });
      return api.post(`/corrections/clients/${ledger.client.id}/transactions`, {
        ...numbers, scheme_id: scheme?.id,
        ...(folio === "new" ? { folio_no: folioNo.trim(), held_via: heldVia } : { folio_id: Number(folio) }),
      });
    },
    onSuccess: () => {
      refresh();
      onClose();
    },
  });
  const ready = (txn || scheme) && form.date && Number(form.units) >= 0 && (folio !== "new" || folioNo.trim());

  return (
    <Modal title={txn ? `Change row #${txn.id}` : "Add a transaction"} open onClose={onClose} wide>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <ErrorNote error={save.error} />
        {txn?.from_upload && <p className="text-sm text-muted">This row came from an import. Once changed it is locked and kept apart from that upload, so reading the same file again or deleting it does not undo your change. If it is an opening balance, a later statement can still adjust it.</p>}
        {!txn && (
          <div className="grid gap-3 lg:grid-cols-2">
            <Field label="Folio">
              <Select value={folio} onChange={(e) => setFolio(e.target.value)}
                options={[...ledger.folios.map((f) => ({ value: String(f.id), label: `${f.folio_no} · ${f.amc ?? ""}` })), { value: "new", label: "A new folio…" }]} />
            </Field>
            {folio === "new" && (
              <>
                <Field label="New folio number"><Input required maxLength={30} value={folioNo} onChange={(e) => setFolioNo(e.target.value)} /></Field>
                <Field label="Held">
                  <Select value={heldVia} onChange={(e) => setHeldVia(e.target.value as "agent" | "external")}
                    options={[{ value: "agent", label: "Through the firm" }, { value: "external", label: "Elsewhere" }]} />
                </Field>
              </>
            )}
          </div>
        )}
        <Field label="Scheme" hint={txn ? `Now: ${txn.scheme}. Pick another only to move the row to a different fund of the same fund house.` : "Must be from the folio's fund house."}>
          <SchemePicker value={scheme} onChange={setScheme} plan={null} placeholder={txn?.scheme ?? undefined} />
        </Field>
        <div className="grid gap-3 lg:grid-cols-3">
          <Field label="Date"><Input type="date" required max={today()} value={form.date} onChange={set("date")} /></Field>
          <Field label="Type"><Select value={form.type} onChange={set("type")} options={TXN_TYPES.map((t) => ({ value: t, label: titleCase(t) }))} /></Field>
          <Field label="Units"><Input type="number" step="0.0001" min="0" required value={form.units} onChange={set("units")} /></Field>
          <Field label="Amount (₹)"><Input type="number" step="0.01" min="0" required value={form.amount} onChange={set("amount")} /></Field>
          <Field label="NAV" hint="Left blank: amount ÷ units."><Input type="number" step="0.0001" min="0" value={form.nav} onChange={set("nav")} /></Field>
          <Field label="Stamp duty (₹)"><Input type="number" step="0.01" min="0" value={form.stamp} onChange={set("stamp")} /></Field>
        </div>
        <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-1" checked={form.locked} onChange={set("locked")} />
          <span>Lock it, so imports never change it</span>
        </label>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={!ready || save.isPending}>{save.isPending ? "Saving…" : txn ? "Save change" : "Add"}</Button>
        </div>
      </form>
    </Modal>
  );
}

// ---------------------------------------------------------------- transfers

function TransfersTab({ clientId }: { clientId: number }) {
  const [pair, setPair] = useState<{ out_id: number; in_id: number } | null>(null);
  const [outId, setOutId] = useState("");
  const [inId, setInId] = useState("");
  const { data = [], error, isLoading } = useQuery({
    queryKey: ["corrections", "candidates", clientId],
    queryFn: () => api.get<Candidate[]>("/corrections/transfers/candidates", { client_id: clientId }),
  });
  const side = (s: Side) => (
    <span className="min-w-0">
      <span className="block font-medium">{s.client}</span>
      <span className="block text-xs text-muted">
        {titleCase(s.type)} · {fmtDate(s.date)} · {num(s.units, 4)} units · {inr2(s.amount)}
      </span>
      <span className="block truncate text-xs text-muted">{s.scheme} · folio {s.folio_no} · row #{s.id}</span>
    </span>
  );

  return (
    <div className="space-y-4">
      <p className="text-sm text-muted">
        When units pass to someone else (a transmission after a death, a gift), the registrar may show a sale in one holding and a purchase in another. Re-mapping the pair as a transfer gives the receiver the original cost and purchase dates, first in first out, and removes the sale from the giver&apos;s gains. A switch from one scheme to another is a sale for tax and is not re-mapped; only a scheme merger the registrar reported as a sale and a purchase is. A transfer cannot be re-mapped when the receiver sold units of the same holding between the oldest transferred purchase and the transfer.
      </p>
      <Card title="Pairs that look like a transfer">
        {isLoading ? <Loading /> : error ? <ErrorNote error={error} /> : !data.length ? (
          <p className="text-sm text-muted">No sale and purchase of the same units close together. Enter the row numbers below instead.</p>
        ) : (
          <ul className="divide-y divide-line text-sm">
            {data.map((c) => (
              <li key={`${c.out.id}-${c.in.id}`} className="flex flex-wrap items-center gap-3 py-3">
                <Badge tone="grey">{c.kind}</Badge>
                {side(c.out)}
                <ArrowRight size={16} className="shrink-0 text-muted" />
                {side(c.in)}
                <Button small className="ml-auto" onClick={() => setPair({ out_id: c.out.id, in_id: c.in.id })}>
                  <Shuffle size={14} /> Preview
                </Button>
              </li>
            ))}
          </ul>
        )}
      </Card>
      <Card title="Pick the rows yourself">
        <form className="flex flex-wrap items-end gap-3" onSubmit={(e) => { e.preventDefault(); setPair({ out_id: Number(outId), in_id: Number(inId) }); }}>
          <Field label="Row the units left by (#)"><Input type="number" min="1" required value={outId} onChange={(e) => setOutId(e.target.value)} className="w-40" /></Field>
          <Field label="Row they arrived by (#)"><Input type="number" min="1" required value={inId} onChange={(e) => setInId(e.target.value)} className="w-40" /></Field>
          <Button>Preview</Button>
        </form>
        <p className="mt-2 text-xs text-muted">Row numbers are shown under each scheme on the Transactions tab. The other row may belong to another client.</p>
      </Card>
      {pair && <TransferPreview pair={pair} onClose={() => setPair(null)} />}
    </div>
  );
}

function TransferPreview({ pair, onClose }: { pair: { out_id: number; in_id: number }; onClose: () => void }) {
  const refresh = useRefresh();
  const { data, error, isLoading } = useQuery({
    queryKey: ["corrections", "transfer-preview", pair.out_id, pair.in_id],
    queryFn: () => api.post<Plan>("/corrections/transfers/preview", pair),
  });
  const apply = useMutation({
    meta: { toast: "Re-mapped as a transfer" },
    mutationFn: () => api.post("/corrections/transfers", pair),
    onSuccess: () => {
      refresh();
      onClose();
    },
  });
  return (
    <Modal title="Re-map as a transfer" open onClose={onClose} wide>
      {isLoading ? <Loading /> : error || !data ? <ErrorNote error={error ?? "Not found"} /> : (
        <div className="space-y-4 text-sm">
          <ErrorNote error={apply.error} />
          <div className="grid gap-3 lg:grid-cols-2">
            <div className="rounded-xl border border-line p-3">
              <span className="text-xs text-muted">From</span>
              <span className="block font-medium">{data.out.client}</span>
              <span className="block text-muted">{titleCase(data.out.type)} of {num(data.out.units, 4)} units on {fmtDate(data.out.date)}</span>
              <span className="block text-muted">{data.out.scheme}</span>
            </div>
            <div className="rounded-xl border border-line p-3">
              <span className="text-xs text-muted">To</span>
              <span className="block font-medium">{data.in.client}</span>
              <span className="block text-muted">{titleCase(data.in.type)} of {num(data.in.units, 4)} units on {fmtDate(data.in.date)}</span>
              <span className="block text-muted">{data.in.scheme}</span>
            </div>
          </div>
          <div>
            <span className="mb-1 block text-xs font-medium text-muted">The receiver gets these lots</span>
            <ul className="divide-y divide-line rounded-xl border border-line">
              {data.lots.map((l, i) => (
                <li key={i} className="flex flex-wrap gap-3 px-3 py-2">
                  <span className="w-28">{fmtDate(l.date)}</span>
                  <span className="num flex-1 text-right">{num(l.units, 4)} units</span>
                  <span className="num w-32 text-right">{inr2(l.cost)}</span>
                </li>
              ))}
              <li className="flex gap-3 px-3 py-2 font-medium">
                <span className="flex-1">Cost carried over</span>
                <span className="num">{inr2(data.cost)}</span>
              </li>
            </ul>
          </div>
          <p className="text-muted">
            The giver&apos;s gain of {inr2(data.gain_removed)} on this sale is removed. The two rows stop counting and are locked. You can undo this from History.
          </p>
          {data.warnings.map((w) => (
            <p key={w} className="rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-amber-800 dark:text-amber-200">{w}</p>
          ))}
          <div className="flex justify-end gap-2">
            <Button onClick={onClose}>Cancel</Button>
            <Button variant="primary" disabled={apply.isPending} onClick={() => apply.mutate()}>{apply.isPending ? "Working…" : "Re-map as transfer"}</Button>
          </div>
        </div>
      )}
    </Modal>
  );
}

// ---------------------------------------------------------------- merge

function MergeTab({ ledger, onMerged }: { ledger: Ledger; onMerged: () => void }) {
  const refresh = useRefresh();
  const { confirm, dialog } = useConfirm();
  const [dupId, setDupId] = useState<number | null>(null);
  const [fill, setFill] = useState(true);
  const keep = ledger.client;
  const { data, error, isLoading } = useQuery({
    queryKey: ["corrections", "merge-preview", keep.id, dupId],
    queryFn: () => api.post<MergePreview>("/corrections/merge/preview", { keep_id: keep.id, merge_id: dupId }),
    enabled: dupId !== null && dupId !== keep.id,
  });
  const merge = useMutation({
    meta: { toast: "Clients merged" },
    mutationFn: () => api.post("/corrections/merge", { keep_id: keep.id, merge_id: dupId, fill_blanks: fill }),
    onSuccess: () => {
      setDupId(null);
      refresh();
      onMerged();
    },
  });
  const moves = data ? Object.entries(data.moves) : [];

  return (
    <div className="space-y-4">
      <p className="text-sm text-muted">
        Fold a duplicate record into <span className="font-medium text-ink">{keep.name}</span>. Its folios, transactions, SIPs, goals, documents, notes and investor login move across; a folio both have is combined. Undoing the merge in History splits them again, as long as nothing has been imported into a combined folio since.
      </p>
      <Field label="Duplicate to merge in"><ClientPicker value={dupId} onChange={setDupId} /></Field>
      {dupId === keep.id && <ErrorNote error="Pick a different client from the one kept." />}
      {dupId !== null && dupId !== keep.id && (isLoading ? <Loading /> : error || !data ? <ErrorNote error={error ?? "Not found"} /> : (
        <Card title={`${data.merge.name} into ${data.keep.name}`}>
          <div className="space-y-3 text-sm">
            <ErrorNote error={merge.error} />
            {data.warnings.map((w) => (
              <p key={w} className="rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-amber-800 dark:text-amber-200">{w}</p>
            ))}
            {moves.length ? (
              <ul className="grid gap-x-6 gap-y-1 lg:grid-cols-2">
                {moves.map(([what, n]) => (
                  <li key={what} className="flex justify-between gap-3"><span className="text-muted">{titleCase(what)}</span><span className="num">{n}</span></li>
                ))}
              </ul>
            ) : <p className="text-muted">The duplicate has nothing attached to it.</p>}
            {data.combined_folios.length > 0 && <p>Folios both have, combined into one: {data.combined_folios.join(", ")}.</p>}
            {data.duplicate_rows > 0 && (
              <p>
                {data.duplicate_rows} transaction{data.duplicate_rows === 1 ? "" : "s"} on file in both folios (the registrar&apos;s copy and a statement&apos;s, say) {data.duplicate_rows === 1 ? "is" : "are"} kept once; the other {data.duplicate_rows === 1 ? "copy stops" : "copies stop"} counting. The registrar&apos;s copy is kept.
              </p>
            )}
            {data.family === "joins" && <p>{data.keep.name} joins {data.merge.name}&apos;s family.</p>}
            {data.family === "keeps own" && <p>{data.keep.name} stays in their own family; the duplicate&apos;s family loses a member.</p>}
            {data.fills.length > 0 && (
              <label className="flex items-start gap-2">
                <input type="checkbox" className="mt-1" checked={fill} onChange={(e) => setFill(e.target.checked)} />
                <span>Fill {data.keep.name}&apos;s blank {data.fills.map((f) => FIELD_LABEL[f] ?? f).join(", ")} from the duplicate</span>
              </label>
            )}
            <div className="flex justify-end">
              <Button
                variant="danger"
                disabled={merge.isPending}
                onClick={async () =>
                  (await confirm({
                    title: `Merge ${data.merge.name} into ${data.keep.name}?`,
                    message: `${data.merge.name} stops being a separate client and everything above moves to ${data.keep.name}. You can split them again from History.`,
                    confirmLabel: "Merge",
                    danger: true,
                  })) && merge.mutate()
                }
              >
                <GitMerge size={16} /> Merge
              </Button>
            </div>
          </div>
        </Card>
      ))}
      {dialog}
    </div>
  );
}

// ---------------------------------------------------------------- folios

function FoliosTab({ ledger }: { ledger: Ledger }) {
  const refresh = useRefresh();
  const { confirm, dialog } = useConfirm();
  const [moving, setMoving] = useState<FolioRow | null>(null);
  const [external, setExternal] = useState<FolioRow | null>(null);
  const held = useMutation({
    meta: { toast: "Folio updated" },
    mutationFn: ({ folio, held_via, platform }: { folio: FolioRow; held_via: "agent" | "external"; platform?: string }) =>
      api.patch(`/corrections/folios/${folio.id}`, { held_via, platform: platform ?? null }),
    onSuccess: () => {
      setExternal(null);
      refresh();
    },
  });

  if (!ledger.folios.length) return <Empty>This client has no folio yet.</Empty>;
  return (
    <>
      <ErrorNote error={held.error} />
      <ul className="divide-y divide-line rounded-2xl border border-line bg-surface text-sm">
        {ledger.folios.map((f) => (
          <li key={f.id} className="flex flex-wrap items-center gap-2 px-3 py-3">
            <span className="min-w-0 flex-1">
              <span className="font-medium">{f.folio_no}</span>
              <span className="block text-xs text-muted">{[f.amc, `${f.transactions} transaction${f.transactions === 1 ? "" : "s"}`, f.platform].filter(Boolean).join(" · ")}</span>
            </span>
            <Badge tone={f.held_via === "agent" ? "green" : "grey"}>{f.held_via === "agent" ? "Through the firm" : "Held elsewhere"}</Badge>
            {f.held_via === "agent" ? (
              <Button small onClick={() => setExternal(f)}>Mark held elsewhere</Button>
            ) : (
              <Button
                small
                disabled={held.isPending}
                onClick={async () =>
                  (await confirm({
                    title: `Count folio ${f.folio_no} as the firm's business?`,
                    message: "Its holdings join the firm's AUM, brokerage and business reports.",
                    confirmLabel: "Mark through the firm",
                  })) && held.mutate({ folio: f, held_via: "agent" })
                }
              >
                Mark through the firm
              </Button>
            )}
            <Button small onClick={() => setMoving(f)}>Move to client…</Button>
          </li>
        ))}
      </ul>
      {external && <ExternalForm folio={external} busy={held.isPending} onClose={() => setExternal(null)} onSave={(platform) => held.mutate({ folio: external, held_via: "external", platform })} />}
      {moving && <MoveFolio folio={moving} from={ledger.client.id} onClose={() => setMoving(null)} />}
      {dialog}
    </>
  );
}

function ExternalForm({ folio, busy, onClose, onSave }: { folio: FolioRow; busy: boolean; onClose: () => void; onSave: (platform: string) => void }) {
  const [platform, setPlatform] = useState(folio.platform ?? "");
  return (
    <Modal title={`Folio ${folio.folio_no} is held elsewhere`} open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); onSave(platform.trim()); }}>
        <p className="text-sm text-muted">The investor still sees it, but it leaves the firm&apos;s AUM, brokerage and business reports.</p>
        <Field label="Where it is held" hint="Direct with the fund house, an app, another distributor"><Input maxLength={80} value={platform} onChange={(e) => setPlatform(e.target.value)} /></Field>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={busy}>{busy ? "Saving…" : "Save"}</Button>
        </div>
      </form>
    </Modal>
  );
}

function MoveFolio({ folio, from, onClose }: { folio: FolioRow; from: number; onClose: () => void }) {
  const refresh = useRefresh();
  const [to, setTo] = useState<number | null>(null);
  const move = useMutation({
    meta: { toast: "Folio moved" },
    mutationFn: () => api.post(`/corrections/folios/${folio.id}/move`, { client_id: to }),
    onSuccess: () => {
      refresh();
      onClose();
    },
  });
  return (
    <Modal title={`Move folio ${folio.folio_no}`} open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); move.mutate(); }}>
        <ErrorNote error={move.error} />
        <p className="text-sm text-muted">Its transactions, SIPs, nominees and joint holders go with it. Links to the old client&apos;s goals are removed.</p>
        <Field label="New client"><ClientPicker value={to} onChange={setTo} className="w-full" /></Field>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={!to || to === from || move.isPending}>{move.isPending ? "Moving…" : "Move"}</Button>
        </div>
      </form>
    </Modal>
  );
}

// ---------------------------------------------------------------- history

function HistoryTab({ clientId }: { clientId: number }) {
  const refresh = useRefresh();
  const { confirm, dialog } = useConfirm();
  const { data = [], error, isLoading } = useQuery({
    queryKey: ["corrections", "history", clientId],
    queryFn: () => api.get<Entry[]>("/corrections", { client_id: clientId }),
  });
  const undo = useMutation({
    meta: { toast: "Undone" },
    mutationFn: (e: Entry) => api.post<{ kept_later_changes: string[] }>(`/corrections/${e.id}/undo`),
    onSuccess: refresh,
  });

  if (isLoading) return <Loading />;
  if (error) return <ErrorNote error={error} />;
  if (!data.length) return <Empty>No correction for this client yet.</Empty>;
  return (
    <>
      <ErrorNote error={undo.error} />
      {undo.data && undo.data.kept_later_changes.length > 0 && (
        <p className="mb-3 text-sm text-muted">Some values were changed after the correction and were kept as they are now: {undo.data.kept_later_changes.join(", ")}.</p>
      )}
      <ul className="divide-y divide-line rounded-2xl border border-line bg-surface text-sm">
        {data.map((e) => (
          <li key={e.id} className="flex flex-wrap items-center gap-2 px-3 py-3">
            <span className="min-w-0 flex-1">
              <span className="flex flex-wrap items-center gap-2">
                <Badge tone={e.undone_at ? "grey" : "blue"}>{e.label}</Badge>
                <span className={e.undone_at ? "text-muted line-through" : ""}>{e.summary}</span>
              </span>
              <span className="mt-0.5 block text-xs text-muted">
                {[e.at ? fmtDate(e.at) : null, e.by, e.undone_at ? `undone ${fmtDate(e.undone_at)}` : null].filter(Boolean).join(" · ")}
                {e.blocked_by && ` · undo the later change first: ${e.blocked_by.summary}`}
              </span>
            </span>
            {!e.undone_at && (
              <Button
                small
                disabled={!e.can_undo || undo.isPending}
                onClick={async () =>
                  (await confirm({
                    title: e.kind === "merge" ? "Split these clients again?" : "Undo this change?",
                    message: e.kind === "merge"
                      ? "The merged client comes back with its own record, and everything that moved with the merge returns to it. Rows added to the kept client since stay with it."
                      : "Everything this change did is put back as it was. Values changed since by something else are kept.",
                    confirmLabel: e.kind === "merge" ? "Demerge" : "Undo",
                  })) && undo.mutate(e)
                }
              >
                <Undo2 size={14} /> {e.kind === "merge" ? "Demerge" : "Undo"}
              </Button>
            )}
          </li>
        ))}
      </ul>
      {dialog}
    </>
  );
}
