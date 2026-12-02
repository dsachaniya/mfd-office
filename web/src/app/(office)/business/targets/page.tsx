"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Button, ErrorNote, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort, monthLabel, pct } from "@/lib/format";
import { useArn } from "@/lib/session";

type Metric = "aum" | "net_sales" | "sip_book";
type Values = Record<Metric, number | null>;
type Row = { month: string; current: boolean; future: boolean; target: Values; actual: Values; achieved_pct: Values };
type Targets = {
  fy: string; fy_start: string; fy_end: string; arn_id: number | null; metrics: Metric[]; can_edit: boolean; rows: Row[];
  year: { target: Values; actual: Values; achieved_pct: Values };
};

const METRICS: { key: Metric; label: string; hint: string }[] = [
  { key: "aum", label: "AUM", hint: "at the month's end" },
  { key: "net_sales", label: "Net sales", hint: "in the month" },
  { key: "sip_book", label: "SIP book", hint: "monthly, at the month's end" },
];

function fyOf(d: Date): string {
  const start = d.getMonth() >= 3 ? d.getFullYear() : d.getFullYear() - 1;
  return `${start}-${String(start + 1).slice(2)}`;
}

function shiftFy(fy: string, by: number): string {
  const start = Number(fy.slice(0, 4)) + by;
  return `${start}-${String(start + 1).slice(2)}`;
}

/** Percent achieved, coloured: met in green, under half in red. */
function Achieved({ value }: { value: number | null }) {
  if (value == null) return <span className="text-muted">–</span>;
  return <span className={clsx("num font-medium", value >= 100 ? "text-gain" : value < 50 ? "text-loss" : "")}>{pct(value, 1)}</span>;
}

function columns(): Column<Row>[] {
  const out: Column<Row>[] = [
    {
      key: "month", label: "Month", className: "whitespace-nowrap",
      render: (r) => <span className={clsx(r.current && "font-semibold")}>{monthLabel(r.month)}{r.current ? " · now" : ""}</span>,
    },
  ];
  for (const m of METRICS) {
    out.push(
      { key: `${m.key}_target`, label: `${m.label} target`, align: "right", value: (r) => r.target[m.key], render: (r) => inr(r.target[m.key]), mobile: "detail" },
      { key: `${m.key}_actual`, label: `${m.label} achieved`, align: "right", value: (r) => r.actual[m.key], render: (r) => inr(r.actual[m.key]), mobile: "detail" },
      { key: `${m.key}_pct`, label: `${m.label} %`, align: "right", value: (r) => r.achieved_pct[m.key], render: (r) => <Achieved value={r.achieved_pct[m.key]} />,
        mobile: m.key === "net_sales" ? "value" : "detail" },
    );
  }
  return out;
}

type Draft = Record<string, Record<Metric, string>>;

function EditTargets({ data, arnId, onClose }: { data: Targets; arnId: number | null; onClose: () => void }) {
  const client = useQueryClient();
  const [draft, setDraft] = useState<Draft>(() =>
    Object.fromEntries(data.rows.map((r) => [r.month, {
      aum: r.target.aum?.toString() ?? "", net_sales: r.target.net_sales?.toString() ?? "", sip_book: r.target.sip_book?.toString() ?? "",
    }])),
  );
  const save = useMutation({
    mutationFn: () => api.put("/business/targets", {
      arn_id: arnId,
      targets: data.rows.flatMap((r) => METRICS.map((m) => {
        const text = draft[r.month][m.key].replace(/[,\s₹]/g, "");
        return { month: r.month, metric: m.key, amount: text === "" ? null : Number(text) };
      })),
    }),
    meta: { toast: "Targets saved" },
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["business", "targets"] });
      onClose();
    },
  });
  const set = (month: string, key: Metric, value: string) => setDraft((d) => ({ ...d, [month]: { ...d[month], [key]: value } }));
  const fillDown = (key: Metric) => {
    const first = data.rows.map((r) => draft[r.month][key]).find((v) => v !== "");
    if (first == null) return;
    setDraft((d) => Object.fromEntries(Object.entries(d).map(([m, v]) => [m, { ...v, [key]: v[key] === "" ? first : v[key] }])));
  };
  const bad = Object.values(draft).some((v) => METRICS.some((m) => v[m.key] !== "" && !(Number(v[m.key].replace(/[,\s₹]/g, "")) >= 0)));

  return (
    <Modal title={`Targets for FY ${data.fy}`} open onClose={onClose} wide>
      <p className="mb-3 text-sm text-muted">In rupees. Leave a box empty for no target. &ldquo;Fill empty&rdquo; copies the first amount into the empty months.</p>
      <ErrorNote error={save.error} />
      <div className="grid grid-cols-[auto_1fr_1fr_1fr] items-center gap-2 text-sm">
        <span />
        {METRICS.map((m) => (
          <div key={m.key} className="flex items-center justify-between gap-1 text-xs font-medium text-muted">
            <span>{m.label}</span>
            <button type="button" className="text-brand hover:underline" onClick={() => fillDown(m.key)}>Fill empty</button>
          </div>
        ))}
        {data.rows.map((r) => (
          <div key={r.month} className="contents">
            <span className="whitespace-nowrap pr-2 text-muted">{monthLabel(r.month)}</span>
            {METRICS.map((m) => (
              <Input key={m.key} inputMode="decimal" aria-label={`${m.label} target for ${monthLabel(r.month)}`} value={draft[r.month][m.key]}
                onChange={(e) => set(r.month, m.key, e.target.value)} />
            ))}
          </div>
        ))}
      </div>
      <div className="mt-4 flex justify-end gap-2">
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="primary" disabled={bad || save.isPending} onClick={() => save.mutate()}>{save.isPending ? "Saving…" : "Save targets"}</Button>
      </div>
    </Modal>
  );
}

export default function TargetsPage() {
  const { arnId } = useArn();
  const [fy, setFy] = useState(() => fyOf(new Date()));
  const [editing, setEditing] = useState(false);
  const { data, error, isLoading } = useQuery({
    queryKey: ["business", "targets", arnId, fy],
    queryFn: () => api.get<Targets>("/business/targets", { arn_id: arnId, fy }),
  });
  const thisFy = fyOf(new Date());
  const years = [shiftFy(thisFy, 1), thisFy, shiftFy(thisFy, -1), shiftFy(thisFy, -2)];

  return (
    <>
      <PageHeader title="Targets" hint={`Monthly targets against what was achieved · ${arnId ? "this ARN's own targets" : "the whole firm"}`}>
        <Select value={fy} onChange={(e) => setFy(e.target.value)} options={years.map((y) => ({ value: y, label: `FY ${y}` }))} className="w-36"
          aria-label="Financial year" />
        {data?.can_edit && <Button variant="primary" onClick={() => setEditing(true)}>Set targets</Button>}
      </PageHeader>
      <ErrorNote error={error} />
      {isLoading || !data ? (
        !error && <Loading />
      ) : (
        <>
          <StatGrid>
            {METRICS.map((m) => (
              <Stat key={m.key} label={`${m.label}, FY ${data.fy}`} value={<Achieved value={data.year.achieved_pct[m.key]} />}
                sub={`${inrShort(data.year.actual[m.key])} of ${inrShort(data.year.target[m.key])}`} />
            ))}
            <Stat label="Months with a target" value={data.rows.filter((r) => METRICS.some((m) => r.target[m.key] != null)).length} sub="of 12" />
          </StatGrid>
          <DataTable rows={data.rows} columns={columns()} rowKey={(r) => r.month} exportName={`targets-${data.fy}`} />
          <p className="mt-3 text-xs text-muted">
            AUM and the SIP book are levels: each month is compared at its end (today for the current month) and the year at its latest month.
            Net sales are purchases and SIP instalments less redemptions and SWP, added up over the year. Only funds bought through you
            count. {arnId ? "Targets set for one ARN are separate from the firm's." : "Pick an ARN at the top to set that ARN's own targets."}
            {!data.can_edit && " Only a partner can change targets."}
          </p>
          {editing && <EditTargets data={data} arnId={arnId} onClose={() => setEditing(false)} />}
        </>
      )}
    </>
  );
}
