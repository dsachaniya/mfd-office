"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLink, Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

type Item = { id: number; title: string; summary: string | null; source: string | null; url: string | null; category: "market" | "insight"; published_at: string; own: boolean };
type News = { feed_connected: boolean; rows: Item[] };
const blank = { title: "", summary: "", source: "", url: "", category: "market" };
const isWebLink = (url: string | null): url is string => !!url && /^https?:\/\//i.test(url);

export default function NewsPage() {
  const client = useQueryClient();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blank);
  const { confirm, dialog } = useConfirm();
  const { data, error, isLoading } = useQuery({ queryKey: ["research", "news"], queryFn: () => api.get<News>("/research/news") });
  const refresh = () => client.invalidateQueries({ queryKey: ["research", "news"] });

  const save = useMutation({
    mutationFn: () => (editing === "new" ? api.post("/research/news", form) : api.patch(`/research/news/${editing}`, form)),
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/research/news/${id}`),
    onSuccess: refresh,
    meta: { toast: "Deleted" },
  });
  function open(item: Item | null) {
    save.reset();
    setForm(item ? { title: item.title, summary: item.summary ?? "", source: item.source ?? "", url: item.url ?? "", category: item.category } : blank);
    setEditing(item ? item.id : "new");
  }
  const set = (key: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  const column = (category: Item["category"], title: string, empty: string) => {
    const rows = data.rows.filter((r) => r.category === category);
    return (
      <Card title={title}>
        {rows.length === 0 ? (
          <Empty>{empty}</Empty>
        ) : (
          <ul className="divide-y divide-line">
            {rows.map((item) => (
              <li key={item.id} className="py-3 first:pt-0 last:pb-0">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="font-medium">{item.title}</div>
                    {item.summary && <p className="mt-1 whitespace-pre-wrap break-words text-sm text-muted">{item.summary}</p>}
                    <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs text-muted">
                      <span>{fmtDate(item.published_at)}</span>
                      {item.source && <span>{item.source}</span>}
                      {isWebLink(item.url) && (
                        <a href={item.url} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 text-brand hover:underline">
                          Read at source <ExternalLink size={11} />
                        </a>
                      )}
                    </div>
                  </div>
                  {item.own && (
                    <span className="no-print flex shrink-0 gap-1.5">
                      <Button small aria-label={`Edit ${item.title}`} onClick={() => open(item)}>
                        <Pencil size={13} />
                      </Button>
                      <Button small variant="danger" aria-label={`Delete ${item.title}`} disabled={remove.isPending} onClick={async () => (await confirm({ title: `Delete “${item.title}”?`, confirmLabel: "Delete", danger: true })) && remove.mutate(item.id)}>
                        <Trash2 size={13} />
                      </Button>
                    </span>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>
    );
  };

  return (
    <>
      <PageHeader title="News & insights" hint="Market notes and insights for the team.">
        <Button variant="primary" onClick={() => open(null)}>
          <Plus size={16} /> Add item
        </Button>
      </PageHeader>
      <ErrorNote error={remove.error} />
      {!data.feed_connected && <p className="mb-4 text-sm text-muted">No news feed is connected. Add your own market notes and links here for the team.</p>}
      <div className="grid gap-5 lg:grid-cols-2">
        {column("market", "Market news", "No market news yet. Add an item.")}
        {column("insight", "Insights", "No insights yet. Add your own note for the team.")}
      </div>

      <Modal title={editing === "new" ? "Add item" : "Edit item"} open={editing !== null} onClose={() => setEditing(null)}>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <ErrorNote error={save.error} />
          <Field label="Title">
            <Input value={form.title} onChange={set("title")} required minLength={3} maxLength={300} />
          </Field>
          <Field label="Summary">
            <Textarea value={form.summary} onChange={set("summary")} />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Section">
              <Select value={form.category} onChange={set("category")} options={[{ value: "market", label: "Market news" }, { value: "insight", label: "Insights" }]} />
            </Field>
            <Field label="Source">
              <Input value={form.source} onChange={set("source")} maxLength={120} placeholder="Where it is from" />
            </Field>
          </div>
          <Field label="Link" hint="Optional. Must start with http:// or https://">
            <Input type="url" value={form.url} onChange={set("url")} maxLength={500} placeholder="https://" />
          </Field>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending}>Save</Button>
          </div>
        </form>
      </Modal>

      {dialog}
    </>
  );
}
