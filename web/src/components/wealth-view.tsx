"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Mail, Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Donut } from "@/components/charts";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { OtpFetch } from "@/components/otp-fetch";
import { type SchemeOption, SchemePicker } from "@/components/pickers";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, num, pct, today, tone } from "@/lib/format";

type Slice = { name: string; value: number };
export type WealthHolding = {
  client_id: number; client: string | null; folio_id: number; folio_no: string; held_via: "agent" | "external"; platform: string | null;
  scheme_id: number; scheme: string; category: string; units: number; cost: number; value: number; gain: number;
  abs_return: number | null; xirr: number | null;
};
type Asset = { id: number; client_id: number; client: string | null; kind: string; category: string; name: string; platform: string | null; value: number; as_on: string };
export type Wealth = {
  firm: string; total_assets: number; liabilities: number; net_worth: number; other_assets: number;
  mutual_funds: { value: number; cost: number; gain: number; xirr: number | null; via_agent: number; via_agent_cost: number; elsewhere: number; elsewhere_cost: number };
  by_asset_class: Slice[]; by_platform: Slice[]; holdings: WealthHolding[]; assets: Asset[]; loans: Asset[]; platforms: string[];
  otp_fetch?: "off" | "practice" | "live";
};
export type Who = { client_id?: number; family_id?: number };
type Member = { id: number; name: string };

const ASSET_KINDS = ["Stocks", "Fixed deposit", "PPF / EPF", "NPS", "Bonds", "Gold", "Property", "Insurance", "Savings account", "Other"];
const LOAN_KINDS = ["Home loan", "Car loan", "Personal loan", "Education loan", "Credit card", "Other loan"];

export function useWealth(who: Who) {
  return useQuery({ queryKey: ["wealth", who.client_id ?? null, who.family_id ?? null], queryFn: () => api.get<Wealth>("/wealth", who) });
}

function useRefresh() {
  const client = useQueryClient();
  return () => {
    for (const key of ["wealth", "summary", "holdings", "history", "txns", "client"]) client.invalidateQueries({ queryKey: [key] });
  };
}

/** The whole picture: every asset class and every platform, with the firm's share marked. */
export function WealthView({ who, showClient }: { who: Who; showClient?: boolean }) {
  const { data: w, error, isLoading } = useWealth(who);
  if (isLoading) return <Loading />;
  if (error || !w) return <ErrorNote error={error ?? "No data"} />;
  const mf = w.mutual_funds;
  const share = mf.value ? (mf.via_agent / mf.value) * 100 : 0;

  const columns: Column<WealthHolding>[] = [
    ...(showClient ? [{ key: "client", label: "Holder" } as Column<WealthHolding>] : []),
    { key: "scheme", label: "Fund", render: (h) => <><div className="font-medium">{h.scheme}</div><div className="text-xs text-muted">{h.category} · Folio {h.folio_no}</div></> },
    {
      key: "held", label: "Held with", value: (h) => (h.held_via === "agent" ? w.firm : (h.platform ?? "Elsewhere")),
      render: (h) => (h.held_via === "agent" ? <Badge tone="green">{w.firm}</Badge> : <Badge tone="blue">{h.platform ?? "Elsewhere"}</Badge>),
    },
    { key: "units", label: "Units", align: "right", render: (h) => num(h.units, 3) },
    { key: "cost", label: "Invested", align: "right", render: (h) => inr(h.cost), total: true, format: inr },
    { key: "value", label: "Value", align: "right", render: (h) => inr(h.value), total: true, format: inr },
    { key: "gain", label: "Gain", align: "right", render: (h) => <span className={tone(h.gain)}>{inr(h.gain)}</span>, total: true, format: inr },
    { key: "xirr", label: "XIRR", align: "right", render: (h) => <span className={tone(h.xirr)}>{pct(h.xirr)}</span> },
  ];
  const assetCols: Column<Asset>[] = [
    ...(showClient ? [{ key: "client", label: "Holder" } as Column<Asset>] : []),
    { key: "category", label: "Type" },
    { key: "name", label: "Name" },
    { key: "platform", label: "Held with", render: (a) => a.platform ?? "–" },
    { key: "as_on", label: "As on", render: (a) => fmtDate(a.as_on) },
    { key: "value", label: "Value", align: "right", render: (a) => inr(a.value), total: true, format: inr },
  ];

  return (
    <>
      <StatGrid>
        <Stat label="Net worth" value={inrShort(w.net_worth)} sub={`Assets ${inrShort(w.total_assets)} · Loans ${inrShort(w.liabilities)}`} />
        <Stat label="Mutual funds" value={inrShort(mf.value)} sub={<span className={tone(mf.gain)}>Gain {inrShort(mf.gain)} · XIRR {pct(mf.xirr)}</span>} />
        <Stat label={`Through ${w.firm}`} value={inrShort(mf.via_agent)} sub={`${share.toFixed(0)}% of the mutual funds`} />
        <Stat label="Mutual funds held elsewhere" value={inrShort(mf.elsewhere)} sub={`Other assets ${inrShort(w.other_assets)}`} />
      </StatGrid>

      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="By kind of asset"><Donut data={w.by_asset_class} /></Card>
        <Card title="By where it is held"><Donut data={w.by_platform} /></Card>
      </div>

      <h2 className="mb-2 text-sm font-semibold">Mutual funds</h2>
      <div className="mb-6">
        <DataTable rows={w.holdings} columns={columns} rowKey={(h) => `${h.folio_id}-${h.scheme_id}`} exportName="all-mutual-funds" searchable initialSort={{ key: "value", desc: true }} empty="No mutual funds yet." />
      </div>
      <h2 className="mb-2 text-sm font-semibold">Other assets</h2>
      <div className="mb-6">
        <DataTable rows={w.assets} columns={assetCols} rowKey={(a) => a.id} empty="No other assets added." />
      </div>
      {w.loans.length > 0 && (
        <>
          <h2 className="mb-2 text-sm font-semibold">Loans</h2>
          <DataTable rows={w.loans} columns={assetCols.filter((c) => c.key !== "platform")} rowKey={(a) => a.id} />
        </>
      )}
      <p className="mt-4 text-xs text-muted">
        Funds bought through {w.firm} come from the registrars&apos; records. Everything marked as held elsewhere, and the other assets and loans, is what
        the investor has added; its accuracy depends on what was entered.
      </p>
    </>
  );
}

/** Add what is held outside the firm: a CAS statement, a fund by hand, or another asset or loan. */
export function AddHoldings({ members, who }: { members: Member[]; who: Who }) {
  const { data: w } = useWealth(who);
  const refresh = useRefresh();
  const [owner, setOwner] = useState(members[0]?.id ?? 0);
  const ownerSelect = members.length > 1 && (
    <Field label="Whose is it">
      <Select value={owner} onChange={(e) => setOwner(Number(e.target.value))} options={members.map((m) => ({ value: m.id, label: m.name }))} />
    </Field>
  );
  const platforms = w?.platforms ?? [];
  const external = (w?.holdings ?? []).filter((h) => h.held_via === "external");
  const others = [...(w?.assets ?? []), ...(w?.loans ?? [])];

  const removeFolio = useMutation({ meta: { toast: "Holding removed" },
    mutationFn: (id: number) => api.del(`/wealth/external-folios/${id}`), onSuccess: refresh });
  const removeAsset = useMutation({ meta: { toast: "Removed" },
    mutationFn: (a: Asset) => api.del(`/clients/${a.client_id}/assets/${a.id}`), onSuccess: refresh });
  const { confirm, dialog } = useConfirm();

  return (
    <div className="space-y-5">
      {members.length > 1 && <div className="max-w-sm">{ownerSelect}</div>}
      {w && w.otp_fetch !== "off" && <div id="otp" className="scroll-mt-20"><OtpFetch clientId={owner} onDone={refresh} /></div>}
      <div className="grid gap-4 lg:grid-cols-2">
        <div id="cas" className="scroll-mt-20"><CasUpload owner={owner} ownerSelect={ownerSelect} onDone={refresh} /></div>
        <CasGuide />
      </div>
      <ManualFund owner={owner} ownerSelect={ownerSelect} platforms={platforms} onDone={refresh} />
      <OtherAsset owner={owner} ownerSelect={ownerSelect} onDone={refresh} />

      <Card title="Mutual funds you have added">
        <ErrorNote error={removeFolio.error} />
        {external.length ? (
          <ul className="divide-y divide-line text-sm">
            {external.map((h) => (
              <li key={`${h.folio_id}-${h.scheme_id}`} className="flex items-center justify-between gap-3 py-2">
                <div className="min-w-0">
                  <div className="truncate">{h.scheme}</div>
                  <div className="text-xs text-muted">{h.platform ?? "Elsewhere"} · Folio {h.folio_no}{members.length > 1 ? ` · ${h.client}` : ""}</div>
                </div>
                <div className="flex items-center gap-3">
                  <span className="num">{inr(h.value)}</span>
                  <button aria-label={`Remove ${h.scheme}`} className="rounded p-1 text-muted hover:bg-loss/10 hover:text-loss"
                    onClick={async () =>
                      (await confirm({ title: `Remove folio ${h.folio_no}?`, message: "All its entries go with it. This cannot be undone.", confirmLabel: "Remove", danger: true })) &&
                      removeFolio.mutate(h.folio_id)
                    }>
                    <Trash2 size={15} />
                  </button>
                </div>
              </li>
            ))}
          </ul>
        ) : <Empty>Nothing added yet.</Empty>}
      </Card>
      <Card title="Other assets and loans you have added">
        <ErrorNote error={removeAsset.error} />
        {others.length ? (
          <ul className="divide-y divide-line text-sm">
            {others.map((a) => (
              <li key={a.id} className="flex items-center justify-between gap-3 py-2">
                <div>
                  {a.name} <span className="text-xs text-muted">· {a.category}{a.platform ? ` · ${a.platform}` : ""}</span>
                </div>
                <div className="flex items-center gap-3">
                  <span className={`num ${a.kind === "liability" ? "text-loss" : ""}`}>{inr(a.kind === "liability" ? -a.value : a.value)}</span>
                  <button aria-label={`Remove ${a.name}`} className="rounded p-1 text-muted hover:bg-loss/10 hover:text-loss"
                    onClick={async () => (await confirm({ title: `Remove ${a.name}?`, confirmLabel: "Remove", danger: true })) && removeAsset.mutate(a)}>
                    <Trash2 size={15} />
                  </button>
                </div>
              </li>
            ))}
          </ul>
        ) : <Empty>Nothing added yet.</Empty>}
      </Card>
      {dialog}
    </div>
  );
}

type CasResult = {
  folios_added: number; transactions_added: number; duplicates: number; already_with_agent: number; agent_rows_skipped: number;
  opening_lots: number; replaced_lots: number; adjusted_lots?: number; balances_updated: number; reversals?: number;
  skipped: string[]; warnings: string[];
  investor: string | null; period: string | null; statement: string | null; kind: string | null;
};
type CasJob = { id: number; status: string; done: boolean; retrying: boolean; result: CasResult | null; error: string | null };

// stop asking after this long (three tries with their waits fit well inside it) and say so
const CAS_POLL_LIMIT_MS = 8 * 60 * 1000;

const STATEMENT_NAMES: Record<string, string> = { CAMS: "CAMS", KFINTECH: "KFintech", MFCENTRAL: "MF Central", NSDL: "NSDL", CDSL: "CDSL" };

function CasUpload({ owner, ownerSelect, onDone }: { owner: number; ownerSelect: React.ReactNode; onDone: () => void }) {
  const [file, setFile] = useState<File | null>(null);
  const [password, setPassword] = useState("");
  const [jobId, setJobId] = useState<number | null>(null);
  const [gaveUp, setGaveUp] = useState<number | null>(null);
  const upload = useMutation({
    mutationFn: () => {
      const body = new FormData();
      body.set("client_id", String(owner));
      body.set("password", password);
      body.set("file", file!);
      return api.post<{ job_id: number }>("/wealth/cas", body);
    },
    onSuccess: (r) => {
      setPassword("");
      setJobId(r.job_id);
      setGaveUp(null);
    },
  });
  // the statement is read by a background job; ask how it is going until it has finished
  const job = useQuery({
    queryKey: ["cas-job", jobId],
    queryFn: () => api.get<CasJob>(`/wealth/cas/jobs/${jobId}`),
    enabled: jobId !== null && gaveUp !== jobId,
    refetchInterval: (q) => (q.state.data?.done ? false : 1500),
  });
  const j = job.data?.id === jobId ? job.data : undefined;
  const waiting = jobId !== null && !j?.done && !job.error;
  useEffect(() => {
    if (!waiting || jobId === null) return;
    const timer = window.setTimeout(() => setGaveUp(jobId), CAS_POLL_LIMIT_MS);
    return () => window.clearTimeout(timer);
  }, [waiting, jobId]);
  const slow = waiting && gaveUp === jobId;
  const reading = upload.isPending || (waiting && !slow);
  const told = useRef<number | null>(null);
  useEffect(() => {
    if (j?.status === "succeeded" && told.current !== j.id) {
      told.current = j.id;
      onDone();
    }
  }, [j, onDone]);
  const r = j?.status === "succeeded" ? j.result : null;
  const lines = r ? [...r.skipped, ...r.warnings] : [];
  return (
    <Card title="Upload a statement PDF (CAS)">
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); upload.mutate(); }}>
        <p className="text-sm text-muted">
          A CAS lists every mutual fund under your PAN, whoever you bought it through. Upload the detailed statement from CAMS, KFintech or
          MF Central, or a depository statement from NSDL or CDSL. Uploading a newer statement later is safe: entries already here are not
          counted twice.
        </p>
        <ErrorNote error={upload.error ?? job.error} />
        {j?.done && j.error && <ErrorNote error={j.error} />}
        {slow && (
          <ErrorNote error="Reading this statement is taking much longer than usual. It may still finish: check this page again in a few minutes before uploading it again." />
        )}
        {ownerSelect}
        <Field label="Statement PDF">
          <input type="file" accept="application/pdf" required onChange={(e) => setFile(e.target.files?.[0] ?? null)} className="block w-full text-sm" />
        </Field>
        <Field label="Statement password" hint="The one you chose when requesting it. Leave empty if the PDF has none. Used to open it, then wiped.">
          <Input type="password" autoComplete="off" value={password} onChange={(e) => setPassword(e.target.value)} />
        </Field>
        <Button variant="primary" disabled={!file || !owner || reading}>{reading ? "Reading the statement…" : "Upload statement"}</Button>
        {reading && j?.retrying && <p className="text-xs text-muted">That took longer than expected; trying again.</p>}
      </form>
      {r && (
        <div className="mt-4 rounded-xl bg-canvas p-3 text-sm">
          <div className="flex items-center gap-1.5 font-medium text-gain">
            <CheckCircle2 size={16} /> Statement read{r.investor ? ` for ${r.investor}` : ""}
          </div>
          <div className="text-xs text-muted">
            {[r.statement && STATEMENT_NAMES[r.statement], r.kind === "SUMMARY" ? "summary" : r.kind === "DETAILED" ? "detailed" : null, r.period]
              .filter(Boolean).join(" · ")}
          </div>
          <ul className="mt-2 space-y-0.5 text-muted">
            <li>{r.folios_added} new folios and {r.transactions_added} new entries</li>
            {r.duplicates > 0 && <li>{r.duplicates} entries were already here, so nothing was counted twice</li>}
            {r.replaced_lots > 0 && <li>{r.replaced_lots} estimated opening balances were replaced by the full history</li>}
            {(r.adjusted_lots ?? 0) > 0 && <li>{r.adjusted_lots} estimated balances now cover only the months no statement here shows</li>}
            {(r.reversals ?? 0) > 0 && <li>{r.reversals} bounced or rejected purchases were taken out</li>}
            {r.balances_updated > 0 && <li>{r.balances_updated} balances moved to this statement&apos;s date</li>}
            {r.already_with_agent > 0 && (
              <li>{r.already_with_agent} funds already come from your adviser&apos;s registrar records, so their {r.agent_rows_skipped} entries were left out</li>
            )}
            {lines.slice(0, 8).map((line) => <li key={line} className="text-amber-700 dark:text-amber-300">{line}</li>)}
          </ul>
        </div>
      )}
    </Card>
  );
}

/** How an investor gets a detailed CAS by email, and what its password is. */
function CasGuide() {
  const steps: { who: string; where: string; how: string }[] = [
    { who: "CAMS", where: "camsonline.com", how: "Investors → Statements → CAS - CAMS+KFintech" },
    { who: "KFintech", where: "mfs.kfintech.com", how: "Investor services → Consolidated Account Statement" },
  ];
  return (
    <Card title="Getting a detailed statement">
      <ol className="space-y-3 text-sm">
        <li className="flex gap-2">
          <Mail size={16} className="mt-0.5 shrink-0 text-muted" />
          <span>
            Ask either registrar; one statement covers funds from both.
            <ul className="mt-1 space-y-0.5 text-muted">
              {steps.map((s) => <li key={s.who}><span className="font-medium text-ink">{s.who}</span>: {s.where}, {s.how}</li>)}
            </ul>
          </span>
        </li>
        <li className="text-muted">
          Choose <span className="font-medium text-ink">Detailed</span> (with transactions), not Summary, and a period starting as far back as it
          allows, so costs and returns are exact.
        </li>
        <li className="text-muted">
          Give the email address registered with your funds and your PAN, and <span className="font-medium text-ink">choose a password</span>.
          The PDF arrives by email within minutes and opens with that password.
        </li>
        <li className="text-muted">
          MF Central&apos;s detailed statement has no password. An NSDL or CDSL statement&apos;s password is described in the email it came with.
        </li>
      </ol>
    </Card>
  );
}

function ManualFund({ owner, ownerSelect, platforms, onDone }: { owner: number; ownerSelect: React.ReactNode; platforms: string[]; onDone: () => void }) {
  const [scheme, setScheme] = useState<SchemeOption | null>(null);
  const [f, setF] = useState({ platform: "", folio_no: "", units: "", invested: "", purchase_date: today() });
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setF((x) => ({ ...x, [k]: e.target.value }));
  const add = useMutation({
    meta: { toast: "Fund added" },
    mutationFn: () => api.post("/wealth/external-holdings", {
      client_id: owner, scheme_id: scheme!.id, platform: f.platform || platforms[0], folio_no: f.folio_no || null,
      units: Number(f.units), invested: Number(f.invested), purchase_date: f.purchase_date,
    }),
    onSuccess: () => {
      setScheme(null);
      setF((x) => ({ ...x, folio_no: "", units: "", invested: "" }));
      onDone();
    },
  });
  return (
    <Card title="Add a mutual fund held elsewhere">
      <form className="grid grid-cols-2 gap-3" onSubmit={(e) => { e.preventDefault(); add.mutate(); }}>
        <div className="col-span-2"><ErrorNote error={add.error} /></div>
        {ownerSelect && <div className="col-span-2">{ownerSelect}</div>}
        <Field label="Fund" className="col-span-2"><SchemePicker value={scheme} onChange={setScheme} plan="any" /></Field>
        <Field label="Held with">
          <Select value={f.platform || platforms[0] || ""} onChange={set("platform")} options={platforms.length ? platforms : ["Direct with fund house"]} />
        </Field>
        <Field label="Folio number" hint="Optional"><Input value={f.folio_no} onChange={set("folio_no")} maxLength={30} /></Field>
        <Field label="Units held"><Input type="number" required min="0.001" step="0.001" value={f.units} onChange={set("units")} /></Field>
        <Field label="Amount invested (₹)"><Input type="number" required min="1" step="1" value={f.invested} onChange={set("invested")} /></Field>
        <Field label="Bought on" hint="Roughly is fine; it drives the yearly return"><Input type="date" required max={today()} value={f.purchase_date} onChange={set("purchase_date")} /></Field>
        <div className="flex items-end justify-end"><Button variant="primary" disabled={!scheme || !owner || add.isPending}>Add fund</Button></div>
      </form>
    </Card>
  );
}

function OtherAsset({ owner, ownerSelect, onDone }: { owner: number; ownerSelect: React.ReactNode; onDone: () => void }) {
  const [f, setF] = useState({ kind: "asset", category: ASSET_KINDS[0], name: "", platform: "", value: "" });
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setF((x) => ({ ...x, [k]: e.target.value }));
  const add = useMutation({
    meta: { toast: "Added" },
    mutationFn: () => api.post(`/clients/${owner}/assets`, { ...f, platform: f.platform.trim() || null, value: Number(f.value) }),
    onSuccess: () => {
      setF((x) => ({ ...x, name: "", platform: "", value: "" }));
      onDone();
    },
  });
  const kinds = f.kind === "asset" ? ASSET_KINDS : LOAN_KINDS;
  return (
    <Card title="Add another asset or a loan">
      <form className="grid grid-cols-2 gap-3 md:grid-cols-6" onSubmit={(e) => { e.preventDefault(); add.mutate(); }}>
        <div className="col-span-full"><ErrorNote error={add.error} /></div>
        {ownerSelect}
        <Field label="Asset or loan">
          <Select value={f.kind} onChange={(e) => setF((x) => ({ ...x, kind: e.target.value, category: (e.target.value === "asset" ? ASSET_KINDS : LOAN_KINDS)[0] }))}
            options={[{ value: "asset", label: "Asset" }, { value: "liability", label: "Loan" }]} />
        </Field>
        <Field label="Type"><Select value={f.category} onChange={set("category")} options={kinds} /></Field>
        <Field label="Name"><Input required value={f.name} onChange={set("name")} placeholder="e.g. Demat account" /></Field>
        <Field label="Held with"><Input value={f.platform} onChange={set("platform")} placeholder="Bank, broker or app" /></Field>
        <Field label={f.kind === "asset" ? "Value today (₹)" : "Amount owed (₹)"}><Input type="number" required min="1" value={f.value} onChange={set("value")} /></Field>
        <div className="flex items-end"><Button variant="primary" disabled={!owner || add.isPending}>Add</Button></div>
      </form>
    </Card>
  );
}
