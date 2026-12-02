"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ArrowLeft, Pencil, Plus, Printer, Trash2 } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Bars, Lines } from "@/components/charts";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { ClientPicker } from "@/components/pickers";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import * as calc from "@/lib/calc";
import { fmtDate, inr, inrShort, monthLabel, pct } from "@/lib/format";

/* ------------------------------------------------------------ types */

export type ProjectionPoint = { date: string; month: number; required: number; projected: number; target: number };

export type Analysis = {
  months_to_go: number; years_to_go: number; overdue: boolean;
  future_cost: number; current_value: number; corpus_projected: number;
  sip_monthly: number; sip_projected: number; projected: number;
  shortfall: number; surplus: number;
  /** projected ÷ future cost */
  funded_pct: number;
  /** today's value ÷ future cost */
  current_pct: number;
  required_monthly: number | null; additional_sip: number | null; lumpsum_needed: number;
  /** first instalment of a further SIP raised by stepup_pct % every year that closes the shortfall */
  additional_stepup_sip?: number | null; stepup_pct?: number;
  /** today's value split: funds and other assets (FD, PPF, gold …) */
  funds_value?: number; assets_value?: number; assets_projected?: number;
  status: "achieved" | "on_track" | "behind";
  projection?: ProjectionPoint[];
};

export type Mapping = {
  id: number; client_id: number | null; client: string | null; folio_id: number; folio_no: string | null;
  /** "agent": bought through the firm; "external": held elsewhere */
  held_via?: string | null; platform?: string | null;
  scheme_id: number; scheme: string | null; category: string | null; value: number | null;
  allocation_pct: number; allocated_value: number; sip_monthly: number;
};

/** Part of an asset outside mutual funds set aside for a goal. */
export type AssetMapping = {
  id: number; other_asset_id: number; client_id: number; client: string | null; category: string; name: string;
  platform: string | null; value: number; as_on: string; allocation_pct: number; allocated_value: number;
  /** % a year it is assumed to grow at; own_return false = the goal's expected return */
  expected_return: number; own_return: boolean;
};

export type Progress = "achieved" | "on_track" | "behind" | "dropped";

export type Goal = {
  id: number; client_id: number; client: string; family_id: number | null; family: string | null;
  kind: string; name: string; present_cost: number; target_date: string; target_year: number;
  inflation: number; expected_return: number; priority: string; status: "active" | "achieved" | "dropped";
  notes: string | null; progress: Progress; mappings: Mapping[]; asset_mappings?: AssetMapping[]; analysis: Analysis;
};

export type GoalBrief = {
  id: number; client_id: number; client: string; name: string; kind: string; target_date: string; months_to_go: number;
  future_cost: number; projected: number; funded_pct: number; shortfall: number; additional_sip: number | null;
  lumpsum_needed?: number; progress: Progress;
};

export type GoalTotals = {
  goals: number; present_cost: number; future_cost: number; funded_today: number; projected: number; shortfall: number;
  sip_monthly: number; additional_sip: number; lumpsum_needed?: number; avg_funded_pct: number | null;
};

export type GoalDashboard = GoalTotals & {
  as_on: string;
  by_status: Record<Progress, number>;
  by_kind: { kind: string; goals: number; future_cost: number; projected: number }[];
  behind: GoalBrief[];
  due_soon: GoalBrief[];
  clients_without_goal: { client_id: number; client: string; family: string | null; value: number; family_goals: number }[];
};

export type GoalReport = {
  as_on: string; scope: "client" | "family"; client_id: number | null; client: string | null;
  family_id: number | null; family: string | null; title: string; members: number; goals: Goal[]; totals: GoalTotals;
};

type Tracker = {
  required_monthly: number | null; running_monthly: number; monthly_gap: number | null; lumpsum_needed: number;
  months: { month: string; actual: number; required: number }[];
  total_actual: number; total_required: number; months_met: number;
};

type Mappable = {
  client_id: number; client: string | null; folio_id: number; folio_no: string; held_via?: string | null; platform?: string | null;
  scheme_id: number; scheme: string;
  category: string; value: number; used_elsewhere_pct: number; free_pct: number; mapping_id: number | null; allocation_pct: number | null;
};

type MappableAsset = {
  other_asset_id: number; client_id: number; client: string | null; category: string; name: string; platform: string | null;
  value: number; as_on: string; used_elsewhere_pct: number; free_pct: number; mapping_id: number | null;
  allocation_pct: number | null; expected_return: number | null;
};

/* ------------------------------------------------------------ kinds */

/** Starting assumptions for each kind of goal; the user can change every one of them.
 * `older` kinds stay readable for goals made with them but are no longer offered for new ones. */
export const KINDS = [
  { value: "retirement", label: "Retirement", name: "Retirement", inflation: 6, expected_return: 12, years: 20, older: false },
  { value: "education", label: "Education", name: "Child's higher education", inflation: 9, expected_return: 12, years: 12, older: false },
  { value: "marriage", label: "Marriage", name: "Child's wedding", inflation: 7, expected_return: 12, years: 15, older: false },
  { value: "house", label: "House", name: "Own house", inflation: 6, expected_return: 10, years: 7, older: false },
  { value: "vehicle", label: "Vehicle", name: "New car", inflation: 5, expected_return: 8, years: 4, older: false },
  { value: "vacation", label: "Vacation", name: "Holiday", inflation: 6, expected_return: 7, years: 2, older: false },
  { value: "general", label: "General", name: "Wealth for the future", inflation: 6, expected_return: 12, years: 10, older: false },
  { value: "other", label: "Other", name: "", inflation: 6, expected_return: 10, years: 5, older: false },
  { value: "car", label: "Car", name: "New car", inflation: 5, expected_return: 8, years: 4, older: true },
  { value: "travel", label: "Travel", name: "Holiday", inflation: 6, expected_return: 7, years: 2, older: true },
] as const;

export const kindLabel = (kind: string) => KINDS.find((k) => k.value === kind)?.label ?? kind;

/** A starting return for an asset outside mutual funds, by its category; the user can change it. */
export function assetReturn(category: string): number {
  const c = category.toLowerCase();
  if (c.includes("fixed") || c.includes("fd") || c.includes("bond")) return 7;
  if (c.includes("ppf") || c.includes("epf") || c.includes("nps")) return 7.1;
  if (c.includes("gold") || c.includes("silver")) return 8;
  if (c.includes("stock") || c.includes("equity") || c.includes("share")) return 12;
  if (c.includes("property") || c.includes("real")) return 5;
  if (c.includes("saving") || c.includes("cash")) return 3.5;
  return 6;
}

export const ASSUMPTIONS =
  "How this is worked out: the cost rises with inflation once a year; fund holdings and SIPs grow monthly at one twelfth of the expected return, assumed constant, " +
  "and other assets set aside (a fixed deposit, PPF, gold …) at their own return; funds held elsewhere count as well as those bought through us. " +
  "SIP instalments are counted at the start of each month and a SIP with an end date stops then; a step-up SIP rises once a year. " +
  "Funded % is the projected value as a share of the future cost. " +
  "A projection is not a promise: mutual fund returns are not guaranteed.";

/* ------------------------------------------------------------ small pieces */

export function ProgressBadge({ progress }: { progress: Progress }) {
  return <Badge>{progress}</Badge>;
}

/** Thin bar: how much of the future cost is covered. Over 100% just fills it. */
export function FundedBar({ pct: value, className }: { pct: number; className?: string }) {
  const width = Math.max(0, Math.min(value, 100));
  return (
    <div className={clsx("h-1.5 overflow-hidden rounded-full bg-canvas", className)} role="img" aria-label={`${value.toFixed(0)}% funded`}>
      <div className={clsx("h-full rounded-full", value >= 100 ? "bg-gain" : "bg-brand")} style={{ width: `${width}%` }} />
    </div>
  );
}

export const timeToGo = (a: Analysis) =>
  a.overdue ? "Date has passed" : a.months_to_go < 12 ? `${a.months_to_go} months` : `${Math.floor(a.months_to_go / 12)} yr ${a.months_to_go % 12 ? `${a.months_to_go % 12} mo` : ""}`.trim();

/** One line saying where the goal stands. */
export function verdict(g: Goal): string {
  const a = g.analysis;
  if (g.status === "dropped") return "This goal has been dropped; its holdings are free for other goals.";
  if (a.status === "achieved") return `The holdings set aside are already worth more than the goal will cost (${inrShort(a.future_cost)}).`;
  if (a.status === "on_track")
    return `On track: what is in place is projected to reach ${inrShort(a.projected)} against a cost of ${inrShort(a.future_cost)}.`;
  if (a.additional_sip == null)
    return `The target date has passed and the holdings set aside are ${inrShort(a.shortfall)} short. Only a lump sum, or a later date, closes the gap.`;
  const stepped = a.additional_stepup_sip ? `, or one of ${inr(a.additional_stepup_sip)} rising ${a.stepup_pct ?? 10}% a year` : "";
  return `Behind by ${inrShort(a.shortfall)}: start a further SIP of ${inr(a.additional_sip)} a month${stepped}, or invest ${inrShort(a.lumpsum_needed)} today, to close the gap.`;
}

/** Compact card for lists and the investor's overview. */
export function GoalCard({ goal, href }: { goal: Goal; href: string }) {
  const a = goal.analysis;
  return (
    <Link href={href} className="block rounded-xl border border-line bg-surface p-4 transition hover:border-brand">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate font-medium">{goal.name}</div>
          <div className="text-xs text-muted">
            {kindLabel(goal.kind)} · {goal.target_year} · {goal.client}
          </div>
        </div>
        <ProgressBadge progress={goal.progress} />
      </div>
      <div className="mt-3 flex items-baseline justify-between text-sm">
        <span className="num font-semibold">{pct(a.funded_pct, 0)} funded</span>
        <span className="num text-xs text-muted">
          {inrShort(a.projected)} of {inrShort(a.future_cost)}
        </span>
      </div>
      <FundedBar pct={a.funded_pct} className="mt-1.5" />
      <div className="num mt-2 text-xs text-muted">
        {a.shortfall > 0
          ? a.additional_sip != null
            ? `Short by ${inrShort(a.shortfall)} · ${inr(a.additional_sip)} a month more closes it`
            : `Short by ${inrShort(a.shortfall)}`
          : `Ahead by ${inrShort(a.surplus)}`}
      </div>
    </Link>
  );
}

/* ------------------------------------------------------------ analysis */

export function GoalAnalysisCards({ goal }: { goal: Goal }) {
  const a = goal.analysis;
  return (
    <>
      <StatGrid>
        <Stat label="Cost at the target date" value={inrShort(a.future_cost)} sub={`${inrShort(goal.present_cost)} today · inflation ${pct(goal.inflation, 1)}`} />
        <Stat
          label="Set aside today"
          value={inrShort(a.current_value)}
          sub={`${pct(a.current_pct, 1)} of the cost · ${goal.mappings.length} fund${goal.mappings.length === 1 ? "" : "s"}${
            goal.asset_mappings?.length ? ` · ${goal.asset_mappings.length} other asset${goal.asset_mappings.length === 1 ? "" : "s"}` : ""
          }`}
        />
        <Stat
          label="Projected at the target date"
          value={inrShort(a.projected)}
          sub={`${pct(a.funded_pct, 1)} funded · at ${pct(goal.expected_return, 1)} a year`}
        />
        {a.shortfall > 0 ? (
          <Stat label="Shortfall" value={inrShort(a.shortfall)} tone="text-loss" sub="Projected value less the cost" />
        ) : (
          <Stat label="Surplus" value={inrShort(a.surplus)} tone="text-gain" sub="Projected value over the cost" />
        )}
      </StatGrid>
      <StatGrid>
        <Stat label="Time to go" value={timeToGo(a)} sub={`Target ${fmtDate(goal.target_date)}`} />
        <Stat label="SIP running into it" value={`${inr(a.sip_monthly)} / mo`} sub={`Grows to ${inrShort(a.sip_projected)} · holdings to ${inrShort(a.corpus_projected)}`} />
        <Stat
          label="Further SIP needed"
          value={a.additional_sip == null ? "–" : `${inr(a.additional_sip)} / mo`}
          tone={a.additional_sip ? "text-loss" : undefined}
          sub={
            a.additional_sip == null
              ? "No time left for a SIP"
              : a.additional_sip
                ? a.additional_stepup_sip
                  ? `On top of what is running; or ${inr(a.additional_stepup_sip)} / mo rising ${a.stepup_pct ?? 10}% a year`
                  : "On top of what is running"
                : "Nothing more needed"
          }
        />
        <Stat label="Or a lump sum today" value={inrShort(a.lumpsum_needed)} sub={a.lumpsum_needed ? "Instead of the further SIP" : "Nothing more needed"} />
      </StatGrid>
    </>
  );
}

export function GoalProjection({ goal, height = 280 }: { goal: Goal; height?: number }) {
  const points = goal.analysis.projection ?? [];
  if (points.length < 2) return <Empty>The target date has passed, so there is nothing left to project.</Empty>;
  return (
    <Lines
      data={points.map((p) => ({ ...p, label: monthLabel(p.date) }))}
      x="label"
      money
      height={height}
      series={[
        { key: "projected", label: "Projected (holdings + running SIPs)" },
        { key: "required", label: "Required path", color: "#d97706" },
        { key: "target", label: "Cost at target date", color: "#94a3b8" },
      ]}
    />
  );
}

export function GoalTracker({ goalId }: { goalId: number }) {
  const { data: t, error, isLoading } = useQuery({ queryKey: ["goals", goalId, "tracker"], queryFn: () => api.get<Tracker>(`/goals/${goalId}/tracker`) });
  if (isLoading) return <Loading />;
  if (error || !t) return <ErrorNote error={error ?? "No data"} />;
  const short = t.monthly_gap ?? 0;
  return (
    <>
      <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-4">
        <Mini label="Needed every month" value={t.required_monthly == null ? "–" : inr(t.required_monthly)} sub={t.required_monthly == null ? "Date has passed: lump sum only" : "From today, given what is held"} />
        <Mini label="SIPs running" value={inr(t.running_monthly)} sub={short > 0 ? `${inr(short)} a month short` : "Covers what is needed"} tone={short > 0 ? "text-loss" : "text-gain"} />
        <Mini label="Invested, last 12 months" value={inrShort(t.total_actual)} sub={`Against ${inrShort(t.total_required)} needed at today's rate`} />
        <Mini label="Months on plan" value={`${t.months_met} of ${t.months.length}`} sub="Months that met the amount needed" />
      </div>
      <Bars
        data={t.months.map((m) => ({ ...m, label: monthLabel(m.month) }))}
        x="label"
        series={[{ key: "required", label: "Required", color: "#94a3b8" }, { key: "actual", label: "Actually invested" }]}
      />
      <p className="mt-2 text-xs text-muted">
        Actual = purchases and SIP instalments into the mapped holdings, scaled by each holding&apos;s allocation %. Required is today&apos;s
        monthly requirement, shown against every month for comparison.
      </p>
    </>
  );
}

function Mini({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: string }) {
  return (
    <div>
      <div className="text-xs text-muted">{label}</div>
      <div className={clsx("num text-lg font-semibold", tone)}>{value}</div>
      {sub && <div className="text-xs text-muted">{sub}</div>}
    </div>
  );
}

/* ------------------------------------------------------------ mapped holdings */

export function GoalMappings({ goal, editable = true }: { goal: Goal; editable?: boolean }) {
  const qc = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<Mapping | null>(null);
  const { confirm, dialog } = useConfirm();
  const remove = useMutation({
    mutationFn: (m: Mapping) => api.del(`/goals/${goal.id}/mappings/${m.id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["goals"] }),
  });
  const columns: Column<Mapping>[] = [
    {
      key: "scheme", label: "Scheme",
      render: (m) => (
        <span className="font-medium">
          {m.scheme ?? "–"}
          {m.held_via === "external" && (
            <span className="ml-1.5 align-middle">
              <Badge tone="blue">{m.platform ? `Held at ${m.platform}` : "Held elsewhere"}</Badge>
            </span>
          )}
        </span>
      ),
    },
    { key: "folio_no", label: "Folio" },
    { key: "client", label: "Holder" },
    { key: "value", label: "Holding value", align: "right", render: (m) => inr(m.value) },
    { key: "allocation_pct", label: "Allocated", align: "right", render: (m) => pct(m.allocation_pct, 0) },
    { key: "allocated_value", label: "Counts for this goal", align: "right", render: (m) => inr(m.allocated_value), total: true, format: inr },
    { key: "sip_monthly", label: "SIP / month", align: "right", render: (m) => inr(m.sip_monthly), total: true, format: inr },
  ];
  if (editable)
    columns.push({
      key: "actions", label: "", value: () => "", className: "no-print",
      render: (m) => (
        <span className="flex justify-end gap-1">
          <Button small variant="ghost" aria-label={`Change allocation of ${m.scheme}`} onClick={() => setEditing(m)}>
            <Pencil size={14} />
          </Button>
          <Button small variant="ghost" aria-label={`Remove ${m.scheme}`} disabled={remove.isPending} onClick={async () =>
              (await confirm({ title: `Stop counting ${m.scheme} towards this goal?`, message: "The holding itself stays; only its share in this goal goes.", confirmLabel: "Remove", danger: true })) &&
              remove.mutate(m)
            }>
            <Trash2 size={14} />
          </Button>
        </span>
      ),
    });
  return (
    <Card
      title="Holdings set aside for this goal"
      action={
        editable && (
          <Button small className="no-print" onClick={() => setAdding(true)}>
            <Plus size={14} /> Map a holding
          </Button>
        )
      }
    >
      <ErrorNote error={remove.error} />
      <DataTable
        rows={goal.mappings}
        columns={columns}
        rowKey={(m) => m.id}
        empty="No holding is set aside for this goal yet, so it counts as unfunded. Map one to start tracking."
      />
      {(adding || editing) && <MappingModal goal={goal} mapping={editing} onClose={() => (setAdding(false), setEditing(null))} />}
      {dialog}
    </Card>
  );
}

function MappingModal({ goal, mapping, onClose }: { goal: Goal; mapping: Mapping | null; onClose: () => void }) {
  const qc = useQueryClient();
  const { data: options = [], isLoading, error } = useQuery({
    queryKey: ["goals", goal.id, "mappable"],
    queryFn: () => api.get<Mappable[]>(`/goals/${goal.id}/mappable`),
  });
  const keyOf = (o: { folio_id: number; scheme_id: number }) => `${o.folio_id}:${o.scheme_id}`;
  const choices = options.filter((o) => (mapping ? o.mapping_id === mapping.id : o.mapping_id == null && o.free_pct > 0));
  const [picked, setPicked] = useState(mapping ? keyOf(mapping) : "");
  const [share, setShare] = useState(mapping ? String(mapping.allocation_pct) : "");
  const chosen = choices.find((o) => keyOf(o) === picked) ?? (mapping ? choices[0] : undefined);
  const free = chosen?.free_pct ?? 100;
  const value = share === "" ? free : Number(share);
  const save = useMutation({
    mutationFn: () =>
      mapping
        ? api.patch(`/goals/${goal.id}/mappings/${mapping.id}`, { allocation_pct: value })
        : api.post(`/goals/${goal.id}/mappings`, { folio_id: chosen!.folio_id, scheme_id: chosen!.scheme_id, allocation_pct: value }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["goals"] });
      onClose();
    },
  });
  const valid = !!chosen && value > 0 && value <= free;
  return (
    <Modal open title={mapping ? "Change allocation" : "Map a holding to this goal"} onClose={onClose}>
      {isLoading ? (
        <Loading />
      ) : (
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            if (valid) save.mutate();
          }}
        >
          <ErrorNote error={error ?? save.error} />
          {mapping ? (
            <p className="text-sm">
              {mapping.scheme} <span className="text-muted">· folio {mapping.folio_no} · {mapping.client}</span>
            </p>
          ) : choices.length === 0 ? (
            <Empty>Every holding of this client and family is already fully set aside for goals.</Empty>
          ) : (
            <Field label="Holding" hint="Funds of the client and their family, bought through us or held elsewhere, that still have a share free">
              <Select
                value={picked}
                onChange={(e) => (setPicked(e.target.value), setShare(""))}
                options={[
                  { value: "", label: "Choose a holding" },
                  ...choices.map((o) => ({
                    value: keyOf(o),
                    label: `${o.scheme} · ${o.folio_no} · ${o.client ?? ""}${o.held_via === "external" ? ` · held ${o.platform ? `at ${o.platform}` : "elsewhere"}` : ""} · ${inrShort(o.value)} · ${o.free_pct}% free`,
                  })),
                ]}
              />
            </Field>
          )}
          {chosen && (
            <Field
              label="Share of the holding for this goal (%)"
              hint={`Worth ${inr((chosen.value * value) / 100)} today. ${chosen.used_elsewhere_pct ? `Other goals use ${chosen.used_elsewhere_pct}%; ` : ""}up to ${free}% is free.`}
              error={value > free ? `At most ${free}% is free` : value <= 0 ? "Enter a share above 0" : undefined}
            >
              <Input type="number" min={1} max={free} step="any" value={share === "" ? String(free) : share} onChange={(e) => setShare(e.target.value)} />
            </Field>
          )}
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={onClose}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={!valid || save.isPending}>
              {mapping ? "Save" : "Map holding"}
            </Button>
          </div>
        </form>
      )}
    </Modal>
  );
}

/* ------------------------------------------------------------ other assets set aside */

export function GoalAssets({ goal, editable = true }: { goal: Goal; editable?: boolean }) {
  const qc = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<AssetMapping | null>(null);
  const { confirm, dialog } = useConfirm();
  const rows = goal.asset_mappings ?? [];
  const remove = useMutation({
    mutationFn: (m: AssetMapping) => api.del(`/goals/${goal.id}/assets/${m.id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["goals"] }),
  });
  const columns: Column<AssetMapping>[] = [
    { key: "name", label: "Asset", render: (m) => <span className="font-medium">{m.name}</span> },
    { key: "category", label: "Kind" },
    { key: "client", label: "Holder" },
    { key: "value", label: "Value", align: "right", render: (m) => inr(m.value) },
    { key: "allocation_pct", label: "Allocated", align: "right", render: (m) => pct(m.allocation_pct, 0) },
    { key: "allocated_value", label: "Counts for this goal", align: "right", render: (m) => inr(m.allocated_value), total: true, format: inr },
    {
      key: "expected_return", label: "Grows at", align: "right",
      render: (m) => <span title={m.own_return ? "Its own return" : "The goal's expected return"}>{pct(m.expected_return, 1)}{m.own_return ? "" : " (goal's)"}</span>,
    },
  ];
  if (editable)
    columns.push({
      key: "actions", label: "", value: () => "", className: "no-print",
      render: (m) => (
        <span className="flex justify-end gap-1">
          <Button small variant="ghost" aria-label={`Change ${m.name}`} onClick={() => setEditing(m)}>
            <Pencil size={14} />
          </Button>
          <Button small variant="ghost" aria-label={`Remove ${m.name}`} disabled={remove.isPending} onClick={async () =>
              (await confirm({ title: `Stop counting ${m.name} towards this goal?`, message: "The asset itself stays; only its share in this goal goes.", confirmLabel: "Remove", danger: true })) &&
              remove.mutate(m)
            }>
            <Trash2 size={14} />
          </Button>
        </span>
      ),
    });
  return (
    <Card
      title="Other assets set aside"
      className="mt-4"
      action={
        editable && (
          <Button small className="no-print" onClick={() => setAdding(true)}>
            <Plus size={14} /> Map an asset
          </Button>
        )
      }
    >
      <ErrorNote error={remove.error} />
      <DataTable
        rows={rows}
        columns={columns}
        rowKey={(m) => m.id}
        empty="No fixed deposit, PPF, gold or other asset is set aside for this goal. Map part of one to count it."
      />
      {(adding || editing) && <AssetModal goal={goal} mapping={editing} onClose={() => (setAdding(false), setEditing(null))} />}
      {dialog}
    </Card>
  );
}

function AssetModal({ goal, mapping, onClose }: { goal: Goal; mapping: AssetMapping | null; onClose: () => void }) {
  const qc = useQueryClient();
  const { data: options = [], isLoading, error } = useQuery({
    queryKey: ["goals", goal.id, "mappable-assets"],
    queryFn: () => api.get<MappableAsset[]>(`/goals/${goal.id}/mappable-assets`),
  });
  const choices = options.filter((o) => (mapping ? o.mapping_id === mapping.id : o.mapping_id == null && o.free_pct > 0));
  const [picked, setPicked] = useState<number | null>(mapping?.other_asset_id ?? null);
  const [share, setShare] = useState(mapping ? String(mapping.allocation_pct) : "");
  const [rate, setRate] = useState(mapping?.own_return ? String(mapping.expected_return) : "");
  const chosen = choices.find((o) => o.other_asset_id === picked) ?? (mapping ? choices[0] : undefined);
  const free = chosen?.free_pct ?? 100;
  const value = share === "" ? free : Number(share);
  const suggested = chosen ? assetReturn(chosen.category) : goal.expected_return;
  const growth = rate === "" ? null : Number(rate);
  const save = useMutation({
    mutationFn: () =>
      mapping
        ? api.patch(`/goals/${goal.id}/assets/${mapping.id}`, { allocation_pct: value, expected_return: growth })
        : api.post(`/goals/${goal.id}/assets`, { other_asset_id: chosen!.other_asset_id, allocation_pct: value, expected_return: growth }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["goals"] });
      onClose();
    },
  });
  const rateOk = growth == null || (growth >= 0 && growth <= 40);
  const valid = !!chosen && value > 0 && value <= free && rateOk;
  return (
    <Modal open title={mapping ? "Change the asset's share" : "Set an asset aside for this goal"} onClose={onClose}>
      {isLoading ? (
        <Loading />
      ) : (
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            if (valid) save.mutate();
          }}
        >
          <ErrorNote error={error ?? save.error} />
          {mapping ? (
            <p className="text-sm">
              {mapping.name} <span className="text-muted">· {mapping.category} · {mapping.client}</span>
            </p>
          ) : choices.length === 0 ? (
            <Empty>
              No asset of this client or family has a share free. Add fixed deposits, PPF, gold and the like on the client&apos;s page (Other assets) first.
            </Empty>
          ) : (
            <Field label="Asset" hint="Assets outside mutual funds of the client and their family; loans cannot be set aside">
              <Select
                value={picked ?? ""}
                onChange={(e) => {
                  const o = choices.find((x) => x.other_asset_id === Number(e.target.value));
                  setPicked(o ? o.other_asset_id : null);
                  setShare("");
                  setRate(o ? String(assetReturn(o.category)) : "");
                }}
                options={[
                  { value: "", label: "Choose an asset" },
                  ...choices.map((o) => ({ value: o.other_asset_id, label: `${o.name} · ${o.category} · ${o.client ?? ""} · ${inrShort(o.value)} · ${o.free_pct}% free` })),
                ]}
              />
            </Field>
          )}
          {chosen && (
            <div className="grid grid-cols-2 gap-3">
              <Field
                label="Share for this goal (%)"
                hint={`Worth ${inr((chosen.value * value) / 100)}. Up to ${free}% is free.`}
                error={value > free ? `At most ${free}% is free` : value <= 0 ? "Enter a share above 0" : undefined}
              >
                <Input type="number" min={1} max={free} step="any" value={share === "" ? String(free) : share} onChange={(e) => setShare(e.target.value)} />
              </Field>
              <Field
                label="It grows at (% a year)"
                hint={rate === "" ? `Blank: the goal's own ${pct(goal.expected_return, 1)}` : `About ${suggested}% is usual for ${chosen.category.toLowerCase()}; blank uses the goal's`}
                error={rateOk ? undefined : "Between 0 and 40"}
              >
                <Input type="number" min={0} max={40} step="any" value={rate} onChange={(e) => setRate(e.target.value)} />
              </Field>
            </div>
          )}
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={onClose}>Cancel</Button>
            <Button type="submit" variant="primary" disabled={!valid || save.isPending}>
              {mapping ? "Save" : "Set aside"}
            </Button>
          </div>
        </form>
      )}
    </Modal>
  );
}

/* ------------------------------------------------------------ add / edit form */

type FormProps = {
  open: boolean;
  onClose: () => void;
  /** Edit this goal; leave out to add one. */
  goal?: Goal;
  /** The investor's family, for the "whose goal" choice. Leave out in the office, where the client picker is used. */
  members?: { id: number; name: string }[];
  /** Client chosen before the form opens. */
  clientId?: number | null;
  onSaved?: (goal: Goal) => void;
};

export function GoalForm(props: FormProps) {
  if (!props.open) return null;
  return <GoalFormBody {...props} />;
}

function GoalFormBody({ onClose, goal, members, clientId, onSaved }: FormProps) {
  const qc = useQueryClient();
  const thisYear = new Date().getFullYear();
  const first = KINDS.find((k) => k.value === goal?.kind) ?? KINDS[0];
  const [client, setClient] = useState<number | null>(goal?.client_id ?? clientId ?? (members?.length === 1 ? members[0].id : null));
  const [kind, setKind] = useState<string>(first.value);
  const [name, setName] = useState(goal?.name ?? first.name);
  const [cost, setCost] = useState(goal ? String(goal.present_cost) : "");
  const [year, setYear] = useState(String(goal?.target_year ?? thisYear + first.years));
  const [targetDate, setTargetDate] = useState(goal?.target_date ?? "");
  const [inflation, setInflation] = useState(String(goal?.inflation ?? first.inflation));
  const [ret, setRet] = useState(String(goal?.expected_return ?? first.expected_return));
  const [priority, setPriority] = useState(goal?.priority ?? "Medium");
  const [status, setStatus] = useState<string>(goal?.status ?? "active");
  const [notes, setNotes] = useState(goal?.notes ?? "");

  const pickKind = (value: string) => {
    const k = KINDS.find((x) => x.value === value)!;
    const wasPreset = !name.trim() || KINDS.some((x) => x.name === name);
    setKind(value);
    if (wasPreset) setName(k.name);
    setInflation(String(k.inflation));
    setRet(String(k.expected_return));
    if (!goal) setYear(String(thisYear + k.years));
  };

  // a new goal falls due on today's day and month of the target year, so the years to go are whole
  const now = new Date();
  const dueDate = goal ? targetDate : `${year}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(Math.min(now.getDate(), 28)).padStart(2, "0")}`;
  const yearsAway = goal ? Math.max((new Date(targetDate).getTime() - now.getTime()) / (365.25 * 864e5), 0) : Number(year) - thisYear;
  const preview = calc.plan(Number(cost), yearsAway, Number(inflation), Number(ret));
  const yearOk = goal ? !!targetDate : Number(year) >= thisYear && Number(year) <= thisYear + 60;
  const valid = !!client && name.trim().length >= 2 && Number(cost) > 0 && yearOk && inflation !== "" && ret !== "";

  const save = useMutation({
    mutationFn: () => {
      const body = {
        kind, name: name.trim(), present_cost: Number(cost), target_date: dueDate, inflation: Number(inflation),
        expected_return: Number(ret), priority, notes: notes.trim() || null,
      };
      return goal ? api.patch<Goal>(`/goals/${goal.id}`, { ...body, status }) : api.post<Goal>("/goals", { ...body, client_id: client });
    },
    onSuccess: (saved) => {
      qc.invalidateQueries({ queryKey: ["goals"] });
      onSaved?.(saved);
      onClose();
    },
  });

  return (
    <Modal open wide title={goal ? "Edit goal" : "New goal"} onClose={onClose}>
      <form
        className="space-y-5"
        onSubmit={(e) => {
          e.preventDefault();
          if (valid) save.mutate();
        }}
      >
        <ErrorNote error={save.error} />
        {!goal && (
          <Step n={1} title="Whose goal is it?">
            {members ? (
              <Select
                aria-label="Family member"
                className="w-64"
                value={client ?? ""}
                onChange={(e) => setClient(e.target.value ? Number(e.target.value) : null)}
                options={[{ value: "", label: "Choose a family member" }, ...members.map((m) => ({ value: m.id, label: m.name }))]}
              />
            ) : (
              <ClientPicker value={client} onChange={setClient} />
            )}
          </Step>
        )}
        <Step n={goal ? 1 : 2} title="What is it for?">
          <div className="flex flex-wrap gap-1.5">
            {KINDS.filter((k) => !k.older || k.value === kind).map((k) => (
              <button
                type="button"
                key={k.value}
                aria-pressed={k.value === kind}
                onClick={() => pickKind(k.value)}
                className={clsx("rounded-lg border px-3 py-1.5 text-sm", k.value === kind ? "border-brand bg-brand text-white" : "border-line text-muted hover:text-ink")}
              >
                {k.label}
              </button>
            ))}
          </div>
          <Field label="Name of the goal" className="mt-3">
            <Input value={name} onChange={(e) => setName(e.target.value)} maxLength={160} placeholder="e.g. Riya's college" />
          </Field>
        </Step>
        <Step n={goal ? 2 : 3} title="How much, and by when?">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-3">
            <Field label="What it costs today (₹)" hint={Number(cost) > 0 ? inrShort(Number(cost)) : "At today's prices"}>
              <Input type="number" min={1} step="any" inputMode="decimal" value={cost} onChange={(e) => setCost(e.target.value)} />
            </Field>
            {goal ? (
              <Field label="Target date">
                <Input type="date" value={targetDate} onChange={(e) => setTargetDate(e.target.value)} />
              </Field>
            ) : (
              <Field label="Target year" error={year !== "" && !yearOk ? `Between ${thisYear} and ${thisYear + 60}` : undefined} hint={yearOk ? `${Number(year) - thisYear} years away` : undefined}>
                <Input type="number" min={thisYear} max={thisYear + 60} step={1} value={year} onChange={(e) => setYear(e.target.value)} />
              </Field>
            )}
            <Field label="Priority">
              <Select value={priority} onChange={(e) => setPriority(e.target.value)} options={["High", "Medium", "Low"]} />
            </Field>
            <Field label="Inflation (% a year)" hint="How fast this cost rises">
              <Input type="number" min={0} max={30} step="any" value={inflation} onChange={(e) => setInflation(e.target.value)} />
            </Field>
            <Field label="Expected return (% a year)" hint="On the money invested for it">
              <Input type="number" min={0} max={40} step="any" value={ret} onChange={(e) => setRet(e.target.value)} />
            </Field>
            {goal && (
              <Field label="Status">
                <Select
                  value={status}
                  onChange={(e) => setStatus(e.target.value)}
                  options={[{ value: "active", label: "Active" }, { value: "achieved", label: "Achieved" }, { value: "dropped", label: "Dropped" }]}
                />
              </Field>
            )}
          </div>
          <Field label="Notes (optional)" className="mt-3">
            <Textarea className="min-h-16" value={notes} onChange={(e) => setNotes(e.target.value)} />
          </Field>
        </Step>
        {Number(cost) > 0 && yearOk && (
          <div className="rounded-lg bg-canvas px-3 py-2 text-sm">
            It will cost about <strong className="num">{inrShort(preview.futureCost)}</strong> then. Starting from nothing, that takes a SIP of{" "}
            <strong className="num">{preview.sip == null ? "–" : inr(Math.round(preview.sip))}</strong> a month, or{" "}
            <strong className="num">{inrShort(preview.lumpsum)}</strong> invested today. Map holdings to the goal afterwards to count what is already saved.
          </div>
        )}
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" disabled={!valid || save.isPending}>
            {goal ? "Save changes" : "Add goal"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}

function Step({ n, title, children }: { n: number; title: string; children: React.ReactNode }) {
  return (
    <fieldset>
      <legend className="mb-2 flex items-center gap-2 text-sm font-semibold">
        <span className="flex h-5 w-5 items-center justify-center rounded-full bg-brand/10 text-xs text-brand">{n}</span>
        {title}
      </legend>
      {children}
    </fieldset>
  );
}

/* ------------------------------------------------------------ the whole goal page */

/** One goal in full. The office gets delete and the report link; the investor gets the same analysis and may edit. */
export function GoalDetail({ id, backHref, office }: { id: number; backHref: string; office?: boolean }) {
  const router = useRouter();
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const { confirm, dialog } = useConfirm();
  const { data: goal, error, isLoading } = useQuery({ queryKey: ["goals", id], queryFn: () => api.get<Goal>(`/goals/${id}`), enabled: Number.isFinite(id) });
  const remove = useMutation({
    mutationFn: () => api.del(`/goals/${id}`),
    onSuccess: () => {
      qc.removeQueries({ queryKey: ["goals", id] });
      qc.invalidateQueries({ queryKey: ["goals"] });
      router.push(backHref);
    },
  });
  if (isLoading) return <Loading />;
  if (error || !goal)
    return (
      <>
        <ErrorNote error={error ?? "Goal not found"} />
        <Link href={backHref} className="text-sm text-brand">Back to goals</Link>
      </>
    );
  return (
    <>
      <Link href={backHref} className="no-print mb-3 inline-flex items-center gap-1 text-sm text-muted hover:text-ink">
        <ArrowLeft size={14} /> All goals
      </Link>
      <PageHeader title={goal.name} hint={`${goal.client}${goal.family ? ` · ${goal.family}` : ""} · ${kindLabel(goal.kind)} · ${goal.priority} priority · due ${fmtDate(goal.target_date)}`}>
        <ProgressBadge progress={goal.progress} />
        {office && (
          <Link href={`/goals/report?client_id=${goal.client_id}`}>
            <Button small>
              <Printer size={14} /> Analysis report
            </Button>
          </Link>
        )}
        <Button small onClick={() => setEditing(true)}>
          <Pencil size={14} /> Edit
        </Button>
        {office && (
          <Button small variant="danger" disabled={remove.isPending} onClick={async () =>
              (await confirm({ title: `Delete the goal “${goal.name}”?`, message: "Its holdings stay; only the goal goes.", confirmLabel: "Delete", danger: true })) && remove.mutate()
            }>
            <Trash2 size={14} /> Delete
          </Button>
        )}
      </PageHeader>
      <ErrorNote error={remove.error} />
      <p className={clsx("mb-4 rounded-xl border px-3 py-2.5 text-sm", goal.progress === "behind" ? "border-amber-500/25 bg-amber-500/10 text-amber-800 dark:text-amber-200" : "border-line bg-surface")}>
        {verdict(goal)}
      </p>
      <GoalAnalysisCards goal={goal} />
      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="Path to the goal">
          <GoalProjection goal={goal} />
        </Card>
        <Card title="Is the plan being followed?">
          <GoalTracker goalId={goal.id} />
        </Card>
      </div>
      <GoalMappings goal={goal} />
      <GoalAssets goal={goal} />
      {goal.notes && (
        <Card title="Notes" className="mt-4">
          <p className="whitespace-pre-wrap text-sm">{goal.notes}</p>
        </Card>
      )}
      <p className="mt-4 text-xs text-muted">{ASSUMPTIONS}</p>
      <GoalForm open={editing} goal={goal} onClose={() => setEditing(false)} />
      {dialog}
    </>
  );
}
