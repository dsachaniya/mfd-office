"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy, Pencil, Plus, Printer, Send, Trash2 } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { type Article, type Campaign, Prose } from "../shared";

const blank = { category: "", title: "", summary: "", body: "" };

export default function LibraryPage() {
  const router = useRouter();
  const client = useQueryClient();
  const [category, setCategory] = useState("");
  const [text, setText] = useState("");
  const [q, setQ] = useState("");
  const [reading, setReading] = useState<number | null>(null);
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [removing, setRemoving] = useState<Article | null>(null);
  const [form, setForm] = useState(blank);

  useEffect(() => {
    const t = setTimeout(() => setQ(text.trim()), 250);
    return () => clearTimeout(t);
  }, [text]);

  const { data, error, isLoading } = useQuery({
    queryKey: ["engage", "articles", category, q],
    queryFn: () => api.get<{ categories: string[]; rows: Article[] }>("/engage/articles", { category, q }),
    placeholderData: (prev) => prev,
  });
  const { data: open } = useQuery({
    queryKey: ["engage", "article", reading],
    queryFn: () => api.get<Article>(`/engage/articles/${reading}`),
    enabled: reading !== null,
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["engage", "articles"] });

  const save = useMutation({
    mutationFn: () => (editing === "new" ? api.post<Article>("/engage/articles", form) : api.patch<Article>(`/engage/articles/${editing}`, form)),
    onSuccess: (a) => {
      refresh();
      client.invalidateQueries({ queryKey: ["engage", "article", a.id] });
      setEditing(null);
    },
  });
  const customise = useMutation({
    mutationFn: (id: number) => api.post<Article>(`/engage/articles/${id}/customise`),
    onSuccess: (a) => {
      refresh();
      setReading(null);
      startEdit(a);
    },
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/engage/articles/${id}`),
    onSuccess: () => {
      refresh();
      setRemoving(null);
    },
  });
  const toCampaign = useMutation({
    mutationFn: (id: number) => api.post<Campaign>(`/engage/articles/${id}/campaign`),
    onSuccess: (c) => {
      client.invalidateQueries({ queryKey: ["engage", "campaigns"] });
      router.push(`/engage/campaigns?edit=${c.id}`);
    },
  });

  function startEdit(a: Article) {
    save.reset();
    setForm({ category: a.category, title: a.title, summary: a.summary ?? "", body: a.body ?? "" });
    setEditing(a.id);
  }
  async function editExisting(a: Article) {
    startEdit(await client.fetchQuery({ queryKey: ["engage", "article", a.id], queryFn: () => api.get<Article>(`/engage/articles/${a.id}`) }));
  }
  const set = (key: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setForm((f) => ({ ...f, [key]: e.target.value }));

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  return (
    <>
      <PageHeader title="Library" hint="Ready-to-share articles for clients. The ones that come with the product can be copied and made your own.">
        <Button
          variant="primary"
          onClick={() => {
            save.reset();
            setForm(blank);
            setEditing("new");
          }}
        >
          <Plus size={16} /> New article
        </Button>
      </PageHeader>
      <div className="mb-4 flex flex-wrap gap-2">
        <div className="w-48"><Select aria-label="Category" value={category} onChange={(e) => setCategory(e.target.value)} options={[{ value: "", label: "All categories" }, ...data.categories]} /></div>
        <div className="w-64"><Input aria-label="Search articles" placeholder="Search title or text" value={text} onChange={(e) => setText(e.target.value)} /></div>
      </div>
      <ErrorNote error={customise.error ?? toCampaign.error} />
      {data.rows.length === 0 ? (
        <Empty>No article matches.</Empty>
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {data.rows.map((a) => (
            <Card key={a.id} className="flex flex-col">
              <div className="mb-2 flex items-center gap-2">
                <Badge tone="blue">{a.category}</Badge>
                <Badge tone={a.shipped ? "grey" : "green"}>{a.shipped ? "Included" : "Yours"}</Badge>
              </div>
              <button className="text-left font-semibold hover:text-brand" onClick={() => setReading(a.id)}>
                {a.title}
              </button>
              {a.summary && <p className="mt-1 text-sm text-muted">{a.summary}</p>}
              <div className="mt-3 flex flex-wrap gap-1.5">
                <Button small onClick={() => setReading(a.id)}>Read</Button>
                {a.shipped ? (
                  <Button small onClick={() => customise.mutate(a.id)} disabled={customise.isPending}>
                    <Copy size={13} /> Customise
                  </Button>
                ) : (
                  <>
                    <Button small onClick={() => editExisting(a)}>
                      <Pencil size={13} /> Edit
                    </Button>
                    <Button small variant="danger" aria-label={`Delete ${a.title}`} onClick={() => setRemoving(a)}>
                      <Trash2 size={13} />
                    </Button>
                  </>
                )}
                <Button small onClick={() => toCampaign.mutate(a.id)} disabled={toCampaign.isPending}>
                  <Send size={13} /> Send as campaign
                </Button>
                <Link href={`/engage/branded?article=${a.id}`} className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-line bg-surface px-2.5 text-xs font-medium hover:bg-canvas">
                  <Printer size={13} /> Branded
                </Link>
              </div>
            </Card>
          ))}
        </div>
      )}

      <Modal title={open?.title ?? "Article"} open={reading !== null} onClose={() => setReading(null)} wide>
        {!open || open.id !== reading ? (
          <Loading />
        ) : (
          <>
            <div className="mb-3 flex items-center gap-2">
              <Badge tone="blue">{open.category}</Badge>
              <Badge tone={open.shipped ? "grey" : "green"}>{open.shipped ? "Included, read-only" : "Yours"}</Badge>
            </div>
            <Prose>{open.body ?? ""}</Prose>
            <div className="mt-5 flex flex-wrap justify-end gap-2">
              {open.shipped ? (
                <Button onClick={() => customise.mutate(open.id)} disabled={customise.isPending}>
                  <Copy size={14} /> Customise a copy
                </Button>
              ) : (
                <Button onClick={() => { setReading(null); startEdit(open); }}>
                  <Pencil size={14} /> Edit
                </Button>
              )}
              <Button variant="primary" onClick={() => toCampaign.mutate(open.id)} disabled={toCampaign.isPending}>
                <Send size={14} /> Send as campaign
              </Button>
            </div>
          </>
        )}
      </Modal>

      <Modal title={editing === "new" ? "New article" : "Edit article"} open={editing !== null} onClose={() => setEditing(null)} wide>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <ErrorNote error={save.error} />
          <div className="grid gap-3 sm:grid-cols-3">
            <Field label="Category">
              <Input list="article-categories" value={form.category} onChange={set("category")} required maxLength={60} />
              <datalist id="article-categories">
                {data.categories.map((c) => (
                  <option key={c} value={c} />
                ))}
              </datalist>
            </Field>
            <Field label="Title" className="sm:col-span-2">
              <Input value={form.title} onChange={set("title")} required maxLength={200} />
            </Field>
          </div>
          <Field label="Summary" hint="One or two lines shown on the card.">
            <Input value={form.summary} onChange={set("summary")} maxLength={400} />
          </Field>
          <Field label="Article text">
            <Textarea className="min-h-64" value={form.body} onChange={set("body")} required />
          </Field>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending}>Save</Button>
          </div>
        </form>
      </Modal>

      <Modal title="Delete article" open={!!removing} onClose={() => setRemoving(null)}>
        <ErrorNote error={remove.error} />
        <p className="text-sm">Delete “{removing?.title}” from your library? This cannot be undone.</p>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setRemoving(null)}>Keep</Button>
          <Button variant="danger" disabled={remove.isPending} onClick={() => removing && remove.mutate(removing.id)}>Delete</Button>
        </div>
      </Modal>
    </>
  );
}
