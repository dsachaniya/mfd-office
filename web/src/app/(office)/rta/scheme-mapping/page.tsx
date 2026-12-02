"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Check, Search, Trash2 } from "lucide-react";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { type SchemeOption, SchemePicker } from "@/components/pickers";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid, Tabs } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, num } from "@/lib/format";

type SchemeBrief = { id: number; name: string; amfi_code: number; isin: string | null; plan: string; option: string };
type Candidate = {
  scheme_id: number; name: string; score: number; amfi_code: number | null; isin: string | null; plan: string | null; option: string | null; amc: string | null;
};
type Item = {
  id: number; rta: string; amc_code: string | null; product_code: string | null; plan: string | null; option: string | null; name: string | null;
  isin: string | null; amfi_code: string | null; reason: "ambiguous" | "weak" | "no_candidate"; seen_count: number; first_seen: string; last_seen: string;
  resolved_at: string | null; resolved_scheme: SchemeBrief | null; candidates: Candidate[] | null;
};
type Queue = { items: Item[]; counts: { open: number; resolved: number }; codes: { learned: number; manual: number } };
type Code = {
  id: number; rta: string; amc_code: string | null; product_code: string | null; plan: string | null; option: string | null;
  by: "code" | "name" | "isin" | "amfi"; by_name: boolean; name_key: string | null; scheme: SchemeBrief; source: "learned" | "manual"; confidence: number; seen_count: number; first_seen: string;
  last_seen: string; mine: boolean;
};
type CheckResult =
  | { matched: true; via: string; confidence: number; source: string | null; scheme: SchemeBrief }
  | { matched: false; reason: string; message: string; candidates: Candidate[] };

type View = "open" | "resolved" | "codes" | "check";
const RTA_NAME: Record<string, string> = { CAMS: "CAMS", KFINTECH: "KFintech" };
const REASON: Record<Item["reason"], { label: string; tone: "amber" | "red" | "grey" }> = {
  ambiguous: { label: "more than one fits", tone: "amber" },
  weak: { label: "no close name", tone: "grey" },
  no_candidate: { label: "nothing similar", tone: "red" },
};
const VIA: Record<string, string> = {
  isin: "by ISIN", amfi_code: "by AMFI code", isin_manual: "by an ISIN confirmed by hand", amfi_manual: "by an AMFI code confirmed by hand",
  code: "by registrar code", name_manual: "by a name confirmed by hand", name: "by name",
};
// plan and option arrive as canonical tokens (REGULAR, IDCW-REINVEST, …)
const TOKEN: Record<string, string> = {
  REGULAR: "Regular", DIRECT: "Direct", GROWTH: "Growth", IDCW: "IDCW", "IDCW-PAYOUT": "IDCW payout", "IDCW-REINVEST": "IDCW reinvest",
  "IDCW-BONUS": "IDCW bonus",
};
const token = (t: string | null) => (t ? (TOKEN[t] ?? t) : null);

const codeText = (r: { amc_code: string | null; product_code: string | null; plan: string | null; option: string | null }) =>
  [r.amc_code, r.product_code, token(r.plan), token(r.option)].filter(Boolean).join(" · ") || "No code";
const BY_LABEL: Record<Code["by"], string> = { code: "", name: "Name", isin: "ISIN", amfi: "AMFI code" };
const pctMatch = (score: number) => `${Math.round(score * 100)}% match`;

function Candidates({ list, chosen, onChoose }: { list: Candidate[]; chosen: number | null; onChoose: (c: Candidate) => void }) {
  if (!list.length) return <p className="text-sm text-muted">No AMFI scheme has a similar name. Search for it below.</p>;
  return (
    <ul className="space-y-2">
      {list.map((c) => (
        <li key={c.scheme_id}>
          <button
            type="button"
            onClick={() => onChoose(c)}
            aria-pressed={chosen === c.scheme_id}
            className={clsx(
              "flex w-full items-start gap-3 rounded-xl border px-3 py-2.5 text-left text-sm transition-colors",
              chosen === c.scheme_id ? "border-brand bg-brand/8" : "border-line hover:border-brand/40 hover:bg-surface-2",
            )}
          >
            <span className={clsx("mt-0.5 flex size-4 shrink-0 items-center justify-center rounded-full border", chosen === c.scheme_id ? "border-brand bg-brand text-white" : "border-line")}>
              {chosen === c.scheme_id && <Check size={11} />}
            </span>
            <span className="min-w-0 flex-1">
              <span className="block font-medium">{c.name}</span>
              <span className="block text-xs text-muted">
                {[c.amc, c.plan, c.option, c.amfi_code ? `AMFI ${c.amfi_code}` : null, c.isin].filter(Boolean).join(" · ")}
              </span>
            </span>
            <span className="num shrink-0 text-xs text-muted">{pctMatch(c.score)}</span>
          </button>
        </li>
      ))}
    </ul>
  );
}

function MapItem({ item, onDone }: { item: Item; onDone: () => void }) {
  const queryClient = useQueryClient();
  const [chosen, setChosen] = useState<{ id: number; name: string } | null>(null);
  const [picked, setPicked] = useState<SchemeOption | null>(null);
  const save = useMutation({
    mutationFn: (scheme_id: number) => api.post("/scheme-mapping", { item_id: item.id, scheme_id }),
    meta: { toast: "Mapping saved" },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["scheme-mapping"] });
      onDone();
    },
  });
  const facts: [string, string | number | null][] = [
    ["Registrar", RTA_NAME[item.rta] ?? item.rta],
    ["Code", codeText(item)],
    ["ISIN", item.isin],
    ["AMFI code", item.amfi_code],
    ["Seen", `${item.seen_count} time${item.seen_count === 1 ? "" : "s"}, last ${fmtDate(item.last_seen)}`],
  ];
  return (
    <div className="space-y-4 text-sm">
      <div>
        <div className="text-xs text-muted">Name in the file</div>
        <div className="font-medium">{item.name || "No name on the row"}</div>
      </div>
      <dl className="grid grid-cols-2 gap-x-6 gap-y-2 sm:grid-cols-3">
        {facts.map(([label, value]) => (
          <div key={label}>
            <dt className="text-xs text-muted">{label}</dt>
            <dd>{value ?? "–"}</dd>
          </div>
        ))}
      </dl>
      <div>
        <h3 className="mb-2 text-sm font-semibold">Closest AMFI schemes</h3>
        <Candidates
          list={item.candidates ?? []}
          chosen={chosen?.id ?? null}
          onChoose={(c) => {
            setPicked(null);
            setChosen({ id: c.scheme_id, name: c.name });
          }}
        />
      </div>
      <Field label="Or find the scheme" hint="Searches every plan and option.">
        <SchemePicker
          value={picked}
          plan="any"
          placeholder="Type part of the scheme name"
          onChange={(s) => {
            setPicked(s);
            setChosen(s ? { id: s.id, name: s.name } : null);
          }}
        />
      </Field>
      <p className="text-xs text-muted">
        The mapping is shared: files from any agent with this{" "}
        {item.product_code ? "registrar code" : item.name ? "scheme name" : item.isin ? "ISIN" : "AMFI code"} will use it, and it stays until your firm
        removes it under Known codes.
      </p>
      <ErrorNote error={save.error} />
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="primary" disabled={!chosen || save.isPending} onClick={() => chosen && save.mutate(chosen.id)}>
          <Check size={15} /> {save.isPending ? "Saving…" : "Use this scheme"}
        </Button>
        {chosen && <span className="min-w-0 truncate text-muted">{chosen.name}</span>}
      </div>
    </div>
  );
}

function KnownCodes() {
  const queryClient = useQueryClient();
  const [q, setQ] = useState("");
  const [source, setSource] = useState("");
  const { data, error, isLoading } = useQuery({
    queryKey: ["scheme-mapping", "codes", q, source],
    queryFn: () => api.get<Code[]>("/scheme-mapping/codes", { q, source }),
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/scheme-mapping/codes/${id}`),
    meta: { toast: "Mapping removed" },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["scheme-mapping"] }),
  });
  const columns: Column<Code>[] = [
    { key: "scheme", label: "Scheme", value: (c) => c.scheme.name, render: (c) => <span className="font-medium">{c.scheme.name}</span>, mobile: "title" },
    { key: "rta", label: "Registrar", render: (c) => RTA_NAME[c.rta] ?? c.rta },
    {
      key: "code", label: "Code or name", value: (c) => (c.by === "code" ? codeText(c) : c.name_key),
      render: (c) => (c.by === "code" ? codeText(c) : <span className="text-muted">{BY_LABEL[c.by]}: {c.name_key}</span>),
    },
    { key: "source", label: "How", render: (c) => <Badge tone={c.source === "manual" ? "blue" : "green"}>{c.source === "manual" ? "confirmed by hand" : "learned from files"}</Badge> },
    { key: "confidence", label: "Confidence", align: "right", render: (c) => `${num(c.confidence * 100, 0)}%` },
    { key: "seen_count", label: "Seen", align: "right" },
    { key: "last_seen", label: "Last seen", render: (c) => fmtDate(c.last_seen) },
    {
      key: "remove", label: "", mobile: "detail",
      render: (c) => c.mine && (
        <Button small variant="ghost" aria-label={`Remove mapping for ${c.scheme.name}`} disabled={remove.isPending}
          onClick={(e) => {
            e.stopPropagation();
            remove.mutate(c.id);
          }}>
          <Trash2 size={14} /> Remove
        </Button>
      ),
    },
  ];
  return (
    <>
      <div className="mb-3 flex flex-col gap-2 sm:flex-row">
        <Input aria-label="Search codes" placeholder="Scheme, code or AMC code" value={q} onChange={(e) => setQ(e.target.value)} className="w-72" />
        <Select aria-label="How it was mapped" value={source} onChange={(e) => setSource(e.target.value)} className="w-56"
          options={[{ value: "", label: "Learned and confirmed" }, { value: "learned", label: "Learned from files" }, { value: "manual", label: "Confirmed by hand" }]} />
      </div>
      <ErrorNote error={error ?? remove.error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <DataTable rows={data} columns={columns} rowKey={(c) => c.id} exportName="scheme-codes"
          empty="No registrar code is known yet. Codes are learned from rows that carry both a product code and an ISIN." />
      )}
    </>
  );
}

function CheckRow() {
  const [form, setForm] = useState({ rta: "CAMS", amc_code: "", product_code: "", isin: "", amfi_code: "", name: "" });
  const check = useMutation({ mutationFn: () => api.post<CheckResult>("/scheme-mapping/check", form) });
  const set = (key: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    check.reset();
    setForm({ ...form, [key]: e.target.value });
  };
  const result = check.data;
  return (
    <Card title="What would a row match?">
      <p className="mb-4 text-sm text-muted">Fill in what a registrar row carries. Nothing is saved and nothing is learned.</p>
      <form
        className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3"
        onSubmit={(e) => {
          e.preventDefault();
          check.mutate();
        }}
      >
        <Field label="Registrar">
          <Select aria-label="Registrar" value={form.rta} onChange={set("rta")} options={[{ value: "CAMS", label: "CAMS" }, { value: "KFINTECH", label: "KFintech" }]} />
        </Field>
        <Field label="AMC code">
          <Input value={form.amc_code} onChange={set("amc_code")} maxLength={20} />
        </Field>
        <Field label="Product code">
          <Input value={form.product_code} onChange={set("product_code")} maxLength={30} />
        </Field>
        <Field label="ISIN">
          <Input value={form.isin} onChange={set("isin")} maxLength={12} />
        </Field>
        <Field label="AMFI code">
          <Input value={form.amfi_code} onChange={set("amfi_code")} inputMode="numeric" maxLength={12} />
        </Field>
        <Field label="Scheme name">
          <Input value={form.name} onChange={set("name")} maxLength={300} />
        </Field>
        <div className="sm:col-span-2 lg:col-span-3">
          <Button variant="primary" type="submit" disabled={check.isPending}>
            <Search size={15} /> {check.isPending ? "Checking…" : "Check"}
          </Button>
        </div>
      </form>
      <ErrorNote error={check.error} />
      {result && (
        <div className="mt-4 rounded-xl border border-line bg-canvas p-3 text-sm">
          {result.matched ? (
            <>
              <div className="mb-1 flex flex-wrap items-center gap-2">
                <Badge tone="green">matched</Badge>
                <span className="text-muted">
                  {VIA[result.via] ?? result.via}
                  {result.source ? ` (${result.source === "manual" ? "confirmed by hand" : "learned from files"})` : ""} · {pctMatch(result.confidence)}
                </span>
              </div>
              <div className="font-medium">{result.scheme.name}</div>
              <div className="text-xs text-muted">AMFI {result.scheme.amfi_code}{result.scheme.isin ? ` · ${result.scheme.isin}` : ""}</div>
            </>
          ) : (
            <>
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <Badge tone="amber">not matched</Badge>
                <span className="text-muted">{result.message}</span>
              </div>
              {result.candidates.length > 0 && <Candidates list={result.candidates} chosen={null} onChoose={() => {}} />}
            </>
          )}
        </div>
      )}
    </Card>
  );
}

export default function SchemeMappingPage() {
  const [view, setView] = useState<View>("open");
  const [openId, setOpenId] = useState<number | null>(null);
  const status = view === "resolved" ? "resolved" : "open";
  const { data, error, isLoading } = useQuery({
    queryKey: ["scheme-mapping", "queue", status],
    queryFn: () => api.get<Queue>("/scheme-mapping", { status }),
  });
  const open = data?.items.find((i) => i.id === openId) ?? null;

  const openColumns: Column<Item>[] = [
    { key: "name", label: "Name in the file", render: (i) => <span className="font-medium">{i.name || "No name"}</span>, mobile: "title" },
    { key: "rta", label: "Registrar", render: (i) => RTA_NAME[i.rta] ?? i.rta },
    { key: "code", label: "Code", value: codeText },
    { key: "reason", label: "Why", value: (i) => REASON[i.reason]?.label, render: (i) => <Badge tone={REASON[i.reason]?.tone}>{REASON[i.reason]?.label ?? i.reason}</Badge> },
    {
      key: "best", label: "Closest scheme", value: (i) => i.candidates?.[0]?.name,
      render: (i) => (i.candidates?.length ? <span>{i.candidates[0].name} <span className="num text-xs text-muted">{pctMatch(i.candidates[0].score)}</span></span> : <span className="text-muted">–</span>),
    },
    { key: "seen_count", label: "Seen", align: "right", mobile: "value" },
    { key: "last_seen", label: "Last seen", render: (i) => fmtDate(i.last_seen) },
  ];
  const doneColumns: Column<Item>[] = [
    { key: "name", label: "Name in the file", render: (i) => <span className="font-medium">{i.name || "No name"}</span>, mobile: "title" },
    { key: "rta", label: "Registrar", render: (i) => RTA_NAME[i.rta] ?? i.rta },
    { key: "code", label: "Code", value: codeText },
    { key: "resolved_scheme", label: "Mapped to", value: (i) => i.resolved_scheme?.name },
    { key: "resolved_at", label: "When", render: (i) => fmtDate(i.resolved_at) },
  ];

  return (
    <>
      <PageHeader
        title="Scheme mapping"
        hint="Registrar scheme codes and names that did not match an AMFI scheme. Pick the right scheme once and later files use it."
      />
      <StatGrid>
        <Stat label="To map" value={data?.counts.open ?? "–"} tone={data?.counts.open ? "text-loss" : undefined} sub="rows waiting in your files" />
        <Stat label="Mapped" value={data?.counts.resolved ?? "–"} sub="by your team or a later file" />
        <Stat label="Codes learned" value={data ? num(data.codes.learned, 0) : "–"} sub="from rows with a code and an ISIN" />
        <Stat label="Confirmed by hand" value={data ? num(data.codes.manual, 0) : "–"} sub="by any agent" />
      </StatGrid>

      <Tabs<View>
        tabs={[
          { value: "open", label: "To map" },
          { value: "resolved", label: "Mapped" },
          { value: "codes", label: "Known codes" },
          { value: "check", label: "Check a row" },
        ]}
        value={view}
        onChange={setView}
      />

      {view === "codes" && <KnownCodes />}
      {view === "check" && <CheckRow />}
      {(view === "open" || view === "resolved") && (
        <>
          <ErrorNote error={error} />
          {isLoading || !data ? (
            !error && <Loading />
          ) : view === "open" ? (
            data.items.length ? (
              <DataTable rows={data.items} columns={openColumns} rowKey={(i) => i.id} onRowClick={(i) => setOpenId(i.id)} searchable exportName="schemes-to-map" />
            ) : (
              <Empty>Every scheme in your files is matched.</Empty>
            )
          ) : (
            <DataTable rows={data.items} columns={doneColumns} rowKey={(i) => i.id} searchable exportName="schemes-mapped" empty="Nothing has been mapped yet." />
          )}
        </>
      )}

      <Modal title="Map a scheme" open={open != null} onClose={() => setOpenId(null)} wide>
        {open && <MapItem key={open.id} item={open} onDone={() => setOpenId(null)} />}
      </Modal>
    </>
  );
}
