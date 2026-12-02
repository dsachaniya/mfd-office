"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { type Column, DataTable } from "@/components/data-table";
import { Card, ErrorNote, Loading, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, num } from "@/lib/format";
import { type HistoryRequest, Quartile, Ret, type ReturnsRow, SchemeFinder, pollWhilePending } from "../shared";

type Tracked = (ReturnsRow & { queued: false }) | { id: number; name: string; queued: true; request: HistoryRequest };
type HistoryState = { id: number; held: boolean; request: HistoryRequest | null };

const ret = (key: "1m" | "3m" | "6m" | "1y" | "3y" | "5y" | "since", label: string): Column<ReturnsRow> => ({
  key, label, align: "right", render: (r) => <Ret value={r[key]} />,
});
const quart = (key: "quartile_1y" | "quartile_3y" | "quartile_5y", label: string): Column<ReturnsRow> => ({
  key, label, align: "right", mobile: "hide", render: (r) => <Quartile value={r[key]} />,
});
const columns: Column<ReturnsRow>[] = [
  { key: "name", label: "Scheme", render: (r) => <span className="font-medium">{r.name}</span> },
  { key: "category", label: "Category", mobile: "hide" },
  { key: "sub_category", label: "Sub-category" },
  { key: "nav", label: "NAV", align: "right", render: (r) => num(r.nav, 4) },
  ret("1m", "1M %"), ret("3m", "3M %"), ret("6m", "6M %"), ret("1y", "1Y %"), ret("3y", "3Y % p.a."), ret("5y", "5Y % p.a."),
  quart("quartile_1y", "1Y quartile"), quart("quartile_3y", "3Y quartile"), quart("quartile_5y", "5Y quartile"),
  ret("since", "Since held %"),
  { key: "first_date", label: "Held from", mobile: "hide", render: (r) => fmtDate(r.first_date) },
];

export default function ReturnsPage() {
  const router = useRouter();
  const client = useQueryClient();
  const [category, setCategory] = useState("");
  const [added, setAdded] = useState<string | null>(null);
  const [waiting, setWaiting] = useState<{ id: number; name: string }[]>([]);
  const { data, error, isLoading } = useQuery({
    queryKey: ["research", "returns", category],
    queryFn: () => api.get<ReturnsRow[]>("/research/returns", { category }),
    placeholderData: (prev) => prev,
  });
  // schemes picked whose history is still downloading: the table holds the rest
  const pending = waiting.filter((w) => !data?.some((r) => r.id === w.id));
  const arrived = waiting.filter((w) => data?.some((r) => r.id === w.id));
  const pendingIds = pending.map((w) => w.id).join(",");
  const states = useQuery({
    queryKey: ["research", "history", pendingIds],
    queryFn: async () => {
      const rows = await api.get<HistoryState[]>("/research/history", { ids: pendingIds });
      if (rows.some((s) => s.held)) client.invalidateQueries({ queryKey: ["research", "returns"] });
      return rows;
    },
    enabled: pending.length > 0,
    refetchInterval: (q) => pollWhilePending(pending.length > 0 && !(q.state.data ?? []).every((s) => s.held || s.request?.status === "failed")),
  });
  const failed = (states.data ?? []).filter((s) => !s.held && s.request?.status === "failed").map((s) => pending.find((w) => w.id === s.id)?.name).filter(Boolean);

  const track = useMutation({
    mutationFn: (id: number) => api.post<Tracked>(`/research/schemes/${id}/track`),
    onSuccess: (row) => {
      if (row.queued) {
        setWaiting((old) => (old.some((w) => w.id === row.id) ? old : [...old, { id: row.id, name: row.name }]));
        setAdded(null);
      } else {
        setAdded(`${row.name} is already in the table.`);
      }
    },
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  return (
    <>
      <PageHeader
        title="Returns"
        hint="Trailing returns and category quartiles for the schemes whose NAV history is held here. 1 year and under are absolute; 3 and 5 years are a year (CAGR)."
      />
      <Card title="Track another scheme" className="mb-5">
        <ErrorNote error={track.error} />
        <div className="max-w-xl">
          <SchemeFinder
            exclude={[...data.map((r) => r.id), ...pending.map((w) => w.id)]}
            placeholder="Type a scheme name to add it to the table"
            onPick={(s) => {
              setAdded(null);
              track.mutate(s.id);
            }}
          />
        </div>
        <p className="mt-2 text-xs text-muted">
          {pending.length
            ? `Downloading NAV history for ${pending.map((w) => w.name).join(", ")}. The table fills in when it arrives, usually within a minute or two.`
            : arrived.length && !added
              ? `${arrived.map((w) => w.name).join(", ")} added to the table.`
              : (added ?? "Adding a scheme queues a one-time download of its published NAV history (up to ten years). Only the scheme's AMFI code is sent.")}
        </p>
        {failed.length > 0 && <p className="mt-1 text-xs text-loss">The download failed for {failed.join(", ")}. Pick the scheme again in a few minutes to retry.</p>}
      </Card>
      <DataTable
        rows={data}
        columns={columns}
        rowKey={(r) => r.id}
        searchable
        exportName="scheme-returns"
        initialSort={{ key: "1y", desc: true }}
        onRowClick={(r) => router.push(`/research/schemes/${r.id}`)}
        empty="No tracked scheme in this category."
        toolbar={
          <div className="w-44">
            <Select aria-label="Category" value={category} onChange={(e) => setCategory(e.target.value)} options={[{ value: "", label: "All categories" }, "Equity", "Debt", "Hybrid", "Other"]} />
          </div>
        }
      />
      <p className="mt-3 text-xs text-muted">
        A quartile ranks the scheme among growth options of its sub-category and plan whose NAV history is held here; Q1 is the best quarter, and it needs four peers or more.
        Worked out from NAVs, so IDCW options understate what an investor earned. A dash means the history held does not go back that far. Past performance does not guarantee future returns.
      </p>
    </>
  );
}
