"use client";

/**
 * Insurance policies, deposits, small savings and other holdings: the pieces the investor's
 * /my/assets page and the office's /holdings book share (types, the add/edit form, the table and
 * the list of what falls due). Values come worked out from the API (/other-holdings).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CalendarCheck, CalendarClock, Pencil, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Field, Input, Modal, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inr2 } from "@/lib/format";

export type Kind =
  | "insurance" | "fd" | "rd" | "bond" | "small_savings" | "ppf" | "epf" | "nps" | "gold" | "real_estate" | "shares" | "other";

export type HoldingEvent = {
  what: "premium" | "maturity" | "money_back"; on: string; amount: number | null; overdue: boolean;
  /** A premium "Mark paid" can record (earlier unpaid ones count as paid with it). */
  payable: boolean;
};

export type Holding = {
  id: number; client_id: number; client: string | null;
  kind: Kind; kind_label: string; subtype: string | null; subtype_label: string | null; category: string;
  name: string; provider: string | null; reference: string | null; status: "active" | "closed";
  premium: number | null; premium_frequency: string | null; next_due_on: string | null; premium_until: string | null;
  sum_assured: number | null; maturity_amount: number | null; money_back: { on: string; amount: number }[];
  principal: number | null; instalment: number | null; rate: number | null; compounding: string | null; payout: string | null;
  start_on: string | null; maturity_on: string | null;
  current_value: number | null; quantity: number | null; price: number | null; value_as_on: string | null; notes: string | null;
  value: number | null; value_on: string; derived: boolean; invested: number | null; gain: number | null;
  maturity_value: number | null; days_to_maturity: number | null; next_premium_on: string | null; premium_overdue: boolean;
  upcoming_premium_on: string | null; last_paid_on: string | null;
  annual_premium: number | null; events: HoldingEvent[]; in_net_worth: boolean; snapshot_on: string | null;
};

export type Upcoming = HoldingEvent & {
  holding_id: number; name: string; kind: Kind; kind_label: string; client_id: number; client: string | null; provider: string | null;
};

export type Book = {
  today: string; days: number; items: Holding[]; upcoming: Upcoming[];
  totals: {
    count: number; value: number; policies: number; annual_premium: number; life_cover: number; health_cover: number;
    premiums_due: number; premiums_overdue: number; maturing: number; maturing_value: number;
  };
  by_kind: { kind: Kind; label: string; count: number; value: number }[];
};

type Option = { value: string; label: string };
type Kinds = {
  kinds: Option[]; subtypes: Record<string, Option[]>; premium_grace_days: number;
  small_savings_defaults: Record<string, { compounding: string; payout: string }>;
};
type PreviewResult = { problems: string[]; value: number | null; maturity_value: number | null; invested: number | null; derived: boolean };

export const KEY = "other-holdings";

export function useBook(params: Record<string, string | number | null | undefined>) {
  return useQuery({ queryKey: [KEY, params], queryFn: () => api.get<Book>("/other-holdings", params) });
}

function useKinds() {
  return useQuery({ queryKey: [KEY, "kinds"], queryFn: () => api.get<Kinds>("/other-holdings/kinds"), staleTime: 60 * 60_000 });
}

/** After a save: the holdings, and everything that shows net worth. */
export function useRefresh() {
  const qc = useQueryClient();
  return () => {
    for (const key of [KEY, "wealth", "client", "reports"]) qc.invalidateQueries({ queryKey: [key] });
  };
}

/** "Mark paid": record a premium as paid, so it stops showing as due and the next one comes up. */
export function useMarkPaid() {
  const refresh = useRefresh();
  return useMutation({
    meta: { toast: "Premium marked paid" },
    mutationFn: ({ id, on }: { id: number; on: string }) => api.post<Holding>(`/other-holdings/${id}/paid`, { due_on: on }),
    onSuccess: refresh,
  });
}

export function MarkPaid({ id, on, label }: { id: number; on: string; label: string }) {
  const pay = useMarkPaid();
  return (
    <Button
      small
      variant="ghost"
      aria-label={`Mark the premium due ${fmtDate(on)} on ${label} as paid`}
      title="Mark this premium paid"
      disabled={pay.isPending}
      onClick={() => pay.mutate({ id, on })}
    >
      <CalendarCheck size={14} /> Mark paid
    </Button>
  );
}

const FREQ: Option[] = [
  { value: "monthly", label: "Monthly" }, { value: "quarterly", label: "Quarterly" },
  { value: "half_yearly", label: "Half-yearly" }, { value: "yearly", label: "Yearly" }, { value: "single", label: "Single premium" },
];
const COMPOUNDING: Option[] = [
  { value: "quarterly", label: "Quarterly" }, { value: "monthly", label: "Monthly" }, { value: "half_yearly", label: "Half-yearly" },
  { value: "yearly", label: "Yearly" }, { value: "simple", label: "Simple interest" },
];
const PAYOUT: Option[] = [
  { value: "cumulative", label: "Added to the deposit (cumulative)" }, { value: "payout", label: "Paid out to me" },
];
const FREQ_WORD: Record<string, string> = { monthly: "a month", quarterly: "a quarter", half_yearly: "a half-year", yearly: "a year" };

const DEPOSITS: Kind[] = ["fd", "rd", "bond", "small_savings"];
const HAND_VALUE: Kind[] = ["ppf", "epf", "nps", "gold", "real_estate", "other"];

/** What the provider field is called for each kind. */
function providerLabel(kind: Kind) {
  if (kind === "insurance") return "Insurer";
  if (kind === "fd" || kind === "rd") return "Bank";
  if (kind === "bond") return "Issuer";
  if (kind === "small_savings") return "Post office or bank";
  if (kind === "shares") return "Broker";
  if (kind === "nps" || kind === "epf") return "Account with";
  return "Held with";
}

function referenceLabel(kind: Kind) {
  if (kind === "insurance") return "Policy number";
  if (kind === "small_savings" || kind === "bond") return "Certificate or account number";
  return "Account number";
}

// ---------------------------------------------------------------- the form

type Draft = Record<string, string>;
const NUM_FIELDS = ["premium", "sum_assured", "maturity_amount", "principal", "instalment", "rate", "current_value", "quantity", "price"];
const DATE_FIELDS = ["next_due_on", "premium_until", "start_on", "maturity_on", "value_as_on"];
const TEXT_FIELDS = ["subtype", "name", "provider", "reference", "premium_frequency", "compounding", "payout", "notes"];

function toDraft(h: Holding | null, kind: Kind): Draft {
  const d: Draft = { kind };
  for (const k of [...NUM_FIELDS, ...DATE_FIELDS, ...TEXT_FIELDS]) {
    const v = h ? (h as unknown as Record<string, unknown>)[k] : null;
    d[k] = v == null ? "" : String(v);
  }
  d.money_back = h?.money_back.map((m) => `${m.on} ${m.amount}`).join("\n") ?? "";
  if (!h && kind === "insurance") d.premium_frequency = "yearly";
  return d;
}

/**
 * Money-back lines, one a line: a date, then an amount written any usual way ("50000", "50,000",
 * "1,00,000", "₹ 50,000"). Only the first gap or comma splits the date from the amount.
 */
function parseMoneyBack(text: string): { rows: { on: string; amount: number }[]; error: string | null } {
  const rows: { on: string; amount: number }[] = [];
  for (const line of text.split("\n").map((l) => l.trim()).filter(Boolean)) {
    const m = line.match(/^(\S+?)[\s,]+(.+)$/);
    const amount = m ? Number(m[2].replace(/[,\s₹]/g, "")) : NaN;
    if (!m || !/^\d{4}-\d{2}-\d{2}$/.test(m[1]) || Number.isNaN(Date.parse(m[1]))) {
      return { rows, error: `“${line}”: start the line with the date, like 2030-04-01` };
    }
    if (!Number.isFinite(amount) || amount <= 0) return { rows, error: `“${line}”: the amount must be more than zero` };
    rows.push({ on: m[1], amount });
  }
  return { rows, error: null };
}

/** The body for the API: empty fields become null (on an edit, that clears them). */
function toBody(d: Draft, editing: boolean): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  for (const k of NUM_FIELDS) if (d[k] !== "" || editing) body[k] = d[k] === "" ? null : Number(d[k]);
  for (const k of [...DATE_FIELDS, ...TEXT_FIELDS]) if (d[k] !== "" || editing) body[k] = d[k] === "" ? null : d[k];
  if (d.kind === "insurance") body.money_back = parseMoneyBack(d.money_back).rows;
  return body;
}

type FormProps = {
  open: boolean;
  onClose: () => void;
  /** The holding to change; null to add one. */
  holding: Holding | null;
  /** Whose holding a new one is; null lets the API use the signed-in investor. */
  clientId: number | null;
  /** The office's client picker, shown when adding. */
  clientPicker?: React.ReactNode;
};

/** Add or change a holding, in a dialog. The form starts afresh each time it opens. */
export function HoldingForm(props: FormProps) {
  const { open, onClose, holding } = props;
  return (
    <Modal title={holding ? `Change ${holding.name}` : "Add a holding"} open={open} onClose={onClose} wide>
      {open && <FormBody key={holding?.id ?? "new"} {...props} />}
    </Modal>
  );
}

function FormBody({ onClose, holding, clientId, clientPicker }: FormProps) {
  const { data: kinds } = useKinds();
  const refresh = useRefresh();
  const [draft, setDraft] = useState<Draft>(() => toDraft(holding, holding?.kind ?? "fd"));
  const kind = draft.kind as Kind;
  const set = (k: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) =>
    setDraft((d) => ({ ...d, [k]: e.target.value }));

  // the worked-out value, asked for once typing pauses
  const [settled, setSettled] = useState(draft);
  useEffect(() => {
    const t = setTimeout(() => setSettled(draft), 400);
    return () => clearTimeout(t);
  }, [draft]);
  const preview = useQuery({
    queryKey: [KEY, "preview", settled],
    queryFn: () => api.post<PreviewResult>("/other-holdings/preview", { kind: settled.kind, ...toBody(settled, false) }),
    enabled: DEPOSITS.includes(settled.kind as Kind),
    staleTime: 30_000,
  });

  const save = useMutation({
    meta: { toast: holding ? "Saved" : "Holding added" },
    mutationFn: () => {
      const body = toBody(draft, !!holding);
      if (holding) return api.patch<Holding>(`/other-holdings/${holding.id}`, body);
      return api.post<Holding>("/other-holdings", { ...body, kind, client_id: clientId ?? undefined });
    },
    onSuccess: () => {
      refresh();
      onClose();
    },
  });

  const moneyBackError = kind === "insurance" ? parseMoneyBack(draft.money_back).error : null;
  const subtypes = kinds?.subtypes[kind];
  const pickSubtype = (e: React.ChangeEvent<HTMLSelectElement>) => {
    const v = e.target.value;
    const preset = kind === "small_savings" ? kinds?.small_savings_defaults[v] : undefined;
    setDraft((d) => ({ ...d, subtype: v, ...(preset && !holding ? { compounding: preset.compounding, payout: preset.payout } : {}) }));
  };

  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        if (!moneyBackError) save.mutate();
      }}
      className="space-y-4"
    >
      <ErrorNote error={save.error} />
      <div className="grid gap-3 sm:grid-cols-2">
        {!holding && clientPicker && <Field label="Client" className="sm:col-span-2">{clientPicker}</Field>}
        <Field label="What it is">
          <Select
            value={kind}
            disabled={!!holding}
            onChange={(e) => setDraft(toDraft(null, e.target.value as Kind))}
            options={kinds?.kinds ?? [{ value: kind, label: kind }]}
          />
        </Field>
        {subtypes && (
          <Field label="Type">
            <Select value={draft.subtype} onChange={pickSubtype} options={[{ value: "", label: "Choose" }, ...subtypes]} />
          </Field>
        )}
        <Field label="Name" hint="As you would call it: “SBI tax saver FD”, “Term plan”.">
          <Input required maxLength={160} value={draft.name} onChange={set("name")} />
        </Field>
        <Field label={providerLabel(kind)}>
          <Input maxLength={120} value={draft.provider} onChange={set("provider")} />
        </Field>
        {kind !== "real_estate" && kind !== "gold" && (
          <Field label={referenceLabel(kind)} hint="Kept encrypted. Alerts show only its last four characters.">
            <Input maxLength={60} value={draft.reference} onChange={set("reference")} autoComplete="off" />
          </Field>
        )}
      </div>

      {kind === "insurance" && (
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Premium (₹)"><Input type="number" min={0} step="0.01" value={draft.premium} onChange={set("premium")} /></Field>
          <Field label="Paid"><Select value={draft.premium_frequency} onChange={set("premium_frequency")} options={FREQ} /></Field>
          {draft.premium_frequency !== "single" && (
            <>
              <Field label="Next premium due"><Input type="date" value={draft.next_due_on} onChange={set("next_due_on")} /></Field>
              <Field label="Last premium on" hint="When the premium paying term ends, if before maturity.">
                <Input type="date" value={draft.premium_until} onChange={set("premium_until")} />
              </Field>
            </>
          )}
          <Field label="Sum assured or cover (₹)"><Input type="number" min={0} step="1" value={draft.sum_assured} onChange={set("sum_assured")} /></Field>
          <Field label="Maturity date"><Input type="date" value={draft.maturity_on} onChange={set("maturity_on")} /></Field>
          <Field label="Amount at maturity (₹)"><Input type="number" min={0} step="1" value={draft.maturity_amount} onChange={set("maturity_amount")} /></Field>
          <Field label="Surrender or fund value today (₹)" hint="Counted in net worth. Leave empty for term, health and motor cover.">
            <Input type="number" min={0} step="0.01" value={draft.current_value} onChange={set("current_value")} />
          </Field>
          <Field
            label="Money-back payouts"
            hint="One a line: date and amount, like 2030-04-01 50,000."
            error={moneyBackError ?? undefined}
            className="sm:col-span-2"
          >
            <Textarea rows={3} value={draft.money_back} onChange={set("money_back")} />
          </Field>
        </div>
      )}

      {DEPOSITS.includes(kind) && (
        <div className="grid gap-3 sm:grid-cols-2">
          {kind === "rd" ? (
            <Field label="Monthly instalment (₹)"><Input type="number" min={0} step="1" required value={draft.instalment} onChange={set("instalment")} /></Field>
          ) : (
            <Field label={kind === "bond" ? "Amount invested or face value (₹)" : "Amount deposited (₹)"}>
              <Input type="number" min={0} step="0.01" value={draft.principal} onChange={set("principal")} />
            </Field>
          )}
          <Field label="Interest rate (% a year)"><Input type="number" min={0} max={30} step="0.01" value={draft.rate} onChange={set("rate")} /></Field>
          <Field label="Compounding"><Select value={draft.compounding || "quarterly"} onChange={set("compounding")} options={COMPOUNDING} /></Field>
          {kind !== "rd" && (
            <Field label="Interest">
              <Select value={draft.payout || (kind === "bond" ? "payout" : "cumulative")} onChange={set("payout")} options={PAYOUT} />
            </Field>
          )}
          <Field label="Start date"><Input type="date" value={draft.start_on} onChange={set("start_on")} /></Field>
          <Field label="Maturity date"><Input type="date" value={draft.maturity_on} onChange={set("maturity_on")} /></Field>
          {(kind === "bond" || kind === "small_savings") && (
            <Field label="Value today, if you know it (₹)" hint="Used in place of the worked-out value, for a balance such as Sukanya Samriddhi or a bond's market price.">
              <Input type="number" min={0} step="0.01" value={draft.current_value} onChange={set("current_value")} />
            </Field>
          )}
          {preview.data && (preview.data.value != null || preview.data.maturity_value != null) && (
            <div className="rounded-xl border border-line bg-surface-2 px-3 py-2.5 text-sm sm:col-span-2">
              <span className="text-muted">Worth today </span>
              <span className="num font-medium">{inr2(preview.data.value)}</span>
              {preview.data.maturity_value != null && (
                <>
                  <span className="text-muted"> · at maturity </span>
                  <span className="num font-medium">{inr2(preview.data.maturity_value)}</span>
                </>
              )}
            </div>
          )}
        </div>
      )}

      {HAND_VALUE.includes(kind) && (
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label={["ppf", "epf", "nps"].includes(kind) ? "Balance (₹)" : "Value today (₹)"}>
            <Input type="number" min={0} step="0.01" required value={draft.current_value} onChange={set("current_value")} />
          </Field>
          <Field label="As on"><Input type="date" value={draft.value_as_on} onChange={set("value_as_on")} /></Field>
        </div>
      )}

      {kind === "shares" && (
        <div className="grid gap-3 sm:grid-cols-3">
          <Field label="Quantity"><Input type="number" min={0} step="any" required value={draft.quantity} onChange={set("quantity")} /></Field>
          <Field label="Price (₹)" hint="Entered by you; not a live price."><Input type="number" min={0} step="any" required value={draft.price} onChange={set("price")} /></Field>
          <Field label="Price as on"><Input type="date" value={draft.value_as_on} onChange={set("value_as_on")} /></Field>
        </div>
      )}

      <Field label="Notes"><Textarea rows={2} maxLength={2000} value={draft.notes} onChange={set("notes")} /></Field>
      <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
        <Button type="button" onClick={onClose}>Cancel</Button>
        <Button type="submit" variant="primary" disabled={save.isPending || !!moneyBackError}>{save.isPending ? "Saving…" : holding ? "Save" : "Add"}</Button>
      </div>
    </form>
  );
}

// ---------------------------------------------------------------- showing them

/** "In 5 days", "Overdue since …", or the date. */
export function DueText({ on, overdue, today }: { on: string; overdue?: boolean; today: string }) {
  const days = Math.round((new Date(on).getTime() - new Date(today).getTime()) / 86_400_000);
  // a missed premium may be paid and not yet marked: a warning, not an alarm
  if (overdue || days < 0) return <Badge tone="amber">{`Overdue since ${fmtDate(on)}`}</Badge>;
  if (days === 0) return <Badge tone="amber">Due today</Badge>;
  if (days <= 7) return <Badge tone="amber">{`In ${days} day${days === 1 ? "" : "s"}`}</Badge>;
  return <span className="num">{fmtDate(on)}</span>;
}

const WHAT: Record<HoldingEvent["what"], string> = { premium: "Premium", maturity: "Matures", money_back: "Money back" };

export function UpcomingList({ items, today, showClient }: { items: Upcoming[]; today: string; showClient?: boolean }) {
  if (!items.length) return <p className="text-sm text-muted">Nothing falls due in this period.</p>;
  return (
    <ul className="divide-y divide-line text-sm">
      {items.map((e) => (
        <li key={`${e.holding_id}-${e.what}-${e.on}`} className="flex items-start gap-3 py-2">
          <CalendarClock size={16} className="mt-0.5 shrink-0 text-muted" />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center justify-between gap-x-3">
              <span className="font-medium">{WHAT[e.what]}: {e.name}</span>
              <DueText on={e.on} overdue={e.overdue} today={today} />
            </div>
            <div className="flex items-center justify-between gap-2">
              <div className="truncate text-xs text-muted">
                {[showClient ? e.client : null, e.kind_label, e.provider, e.amount != null ? inr(e.amount) : null].filter(Boolean).join(" · ")}
              </div>
              {e.payable && <MarkPaid id={e.holding_id} on={e.on} label={e.name} />}
            </div>
          </div>
        </li>
      ))}
    </ul>
  );
}

function detailLine(h: Holding): string {
  if (h.kind === "insurance") {
    const prem = h.premium ? `${inr(h.premium)} ${h.premium_frequency === "single" ? "single premium" : FREQ_WORD[h.premium_frequency ?? ""] ?? ""}` : null;
    return [h.subtype_label, prem, h.sum_assured ? `cover ${inr(h.sum_assured)}` : null].filter(Boolean).join(" · ");
  }
  if (h.kind === "rd") return [h.instalment ? `${inr(h.instalment)} a month` : null, h.rate != null ? `${h.rate}%` : null].filter(Boolean).join(" · ");
  if (DEPOSITS.includes(h.kind)) {
    return [h.subtype_label, h.principal ? inr(h.principal) : null, h.rate != null ? `${h.rate}%` : null,
      h.payout === "payout" ? "interest paid out" : null].filter(Boolean).join(" · ");
  }
  if (h.kind === "shares") return [h.subtype_label, h.quantity != null ? `${h.quantity} at ${inr2(h.price)}` : null].filter(Boolean).join(" · ");
  return h.subtype_label ?? "";
}

export function HoldingsTable({ rows, today, showClient, exportName, empty }: {
  rows: Holding[]; today: string; showClient?: boolean; exportName?: string; empty?: string;
}) {
  const [editing, setEditing] = useState<Holding | null>(null);
  const { confirm, dialog } = useConfirm();
  const refresh = useRefresh();
  const remove = useMutation({
    meta: { toast: "Removed" },
    mutationFn: (h: Holding) => api.del(`/other-holdings/${h.id}`),
    onSuccess: refresh,
  });

  const columns: Column<Holding>[] = [
    {
      key: "name", label: "Holding", mobile: "title",
      render: (h) => (
        <div className="min-w-0">
          <div className="font-medium">{h.name}{h.status === "closed" && <span className="ml-2"><Badge tone="grey">closed</Badge></span>}</div>
          <div className="truncate text-xs text-muted">{[h.kind_label, h.provider].filter(Boolean).join(" · ")}</div>
        </div>
      ),
      value: (h) => h.name,
    },
    ...(showClient ? [{ key: "client", label: "Client" } as Column<Holding>] : []),
    { key: "detail", label: "Details", render: (h) => <span className="text-muted">{detailLine(h) || "–"}</span>, value: detailLine },
    {
      key: "due", label: "Next date",
      render: (h) =>
        h.next_premium_on ? (
          <div className="space-y-0.5">
            <span className="inline-flex items-center gap-1.5">
              <span className="text-xs text-muted">Premium</span>
              <DueText on={h.next_premium_on} overdue={h.premium_overdue} today={today} />
            </span>
            {h.upcoming_premium_on && (
              <div className="text-xs text-muted">Next {fmtDate(h.upcoming_premium_on)}</div>
            )}
          </div>
        ) : h.maturity_on ? (
          <span className="inline-flex items-center gap-1.5">
            <span className="text-xs text-muted">Matures</span>
            <DueText on={h.maturity_on} today={today} />
          </span>
        ) : (
          "–"
        ),
      value: (h) => h.next_premium_on ?? h.maturity_on ?? "",
    },
    {
      key: "maturity_value", label: "At maturity", align: "right",
      render: (h) => <span className="num">{h.maturity_value != null ? inr(h.maturity_value) : "–"}</span>,
      value: (h) => h.maturity_value,
    },
    {
      key: "value", label: "Worth today", align: "right", total: true, format: inr, mobile: "value",
      render: (h) => (
        <div className="num">
          <div>{h.value != null ? inr(h.value) : "–"}</div>
          {h.gain != null && h.gain !== 0 && <div className="text-xs text-gain">+{inr(h.gain)} interest</div>}
        </div>
      ),
      value: (h) => h.value,
    },
    {
      key: "actions", label: "",
      render: (h) => (
        <div className="flex justify-end gap-1">
          {h.next_premium_on && <MarkPaid id={h.id} on={h.next_premium_on} label={h.name} />}
          <Button small variant="ghost" aria-label={`Change ${h.name}`} onClick={() => setEditing(h)}><Pencil size={14} /></Button>
          <Button
            small variant="ghost" aria-label={`Remove ${h.name}`}
            onClick={async () =>
              (await confirm({ title: `Remove ${h.name}?`, message: "It leaves this list and net worth. This cannot be undone.", confirmLabel: "Remove", danger: true })) &&
              remove.mutate(h)
            }
          >
            <Trash2 size={14} />
          </Button>
        </div>
      ),
    },
  ];
  return (
    <>
      <ErrorNote error={remove.error} />
      <DataTable rows={rows} columns={columns} rowKey={(h) => h.id} exportName={exportName} searchable={rows.length > 8} empty={empty} />
      <HoldingForm open={!!editing} onClose={() => setEditing(null)} holding={editing} clientId={editing?.client_id ?? null} />
      {dialog}
    </>
  );
}
