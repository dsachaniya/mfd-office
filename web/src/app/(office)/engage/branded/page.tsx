"use client";

import { useQuery } from "@tanstack/react-query";
import { Printer } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { Button, Card, ErrorNote, Field, Input, Loading, PageHeader, Select, Textarea } from "@/components/ui";
import { api } from "@/lib/api";
import { useMe } from "@/lib/session";
import { type Article, Prose } from "../shared";

/** Short client-ready cards. Original text; general information only, no scheme names or promised returns. */
const CARDS: Record<string, { label: string; title: string; body: string }> = {
  sip: {
    label: "SIP benefit",
    title: "Small steps, every month",
    body:
      "A Systematic Investment Plan puts a fixed amount to work on the same day each month.\n\n" +
      "• You buy more units when prices are low and fewer when they are high.\n" +
      "• There is no need to time the market.\n" +
      "• Starting early gives your money more years to grow.\n\n" +
      "Talk to us to start, step up or review your SIP.",
  },
  tax: {
    label: "Tax-saving reminder",
    title: "Have you planned your tax-saving investments?",
    body:
      "The financial year ends on 31 March. Leaving tax planning to the last week often means a rushed choice.\n\n" +
      "• Equity Linked Savings Schemes (ELSS) carry a three-year lock-in.\n" +
      "• Whether a deduction applies depends on the tax regime you have chosen and the rules in force.\n" +
      "• A monthly SIP spreads the investment over the year.\n\n" +
      "Call us for a quick review before the deadline.",
  },
  festival: {
    label: "Festival greeting",
    title: "Warm wishes to you and your family",
    body: "May this festive season bring you good health, happiness and prosperity.\n\nThank you for your trust in us.",
  },
};
const SIZES: Record<string, { label: string; className: string }> = {
  a4: { label: "A4 page (portrait)", className: "w-full max-w-[720px] min-h-[1018px]" },
  square: { label: "Square post", className: "w-full max-w-[600px] aspect-square" },
  wide: { label: "Wide banner", className: "w-full max-w-[800px] aspect-video" },
};

function Branded() {
  const params = useSearchParams();
  const { data: me } = useMe();
  const fromLibrary = params.get("article");
  const [source, setSource] = useState(fromLibrary ? `article:${fromLibrary}` : "card:sip");
  const [size, setSize] = useState(fromLibrary ? "a4" : "square");
  const [edits, setEdits] = useState<Record<string, { title: string; body: string }>>({});

  const { data: library } = useQuery({ queryKey: ["engage", "articles", "", ""], queryFn: () => api.get<{ rows: Article[] }>("/engage/articles") });
  const articleId = source.startsWith("article:") ? Number(source.slice(8)) : null;
  const article = useQuery({
    queryKey: ["engage", "article", articleId],
    queryFn: () => api.get<Article>(`/engage/articles/${articleId}`),
    enabled: articleId !== null,
  });

  if (!me) return <Loading />;
  const firm = me.firm;
  const original = articleId !== null ? { title: article.data?.title ?? "", body: article.data?.body ?? "" } : CARDS[source.slice(5)];
  const shown = edits[source] ?? original;
  const edit = (key: "title" | "body") => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setEdits((all) => ({ ...all, [source]: { ...shown, [key]: e.target.value } }));

  return (
    <>
      <PageHeader title="Branded material" hint="An article or a short card in your firm's name and colour, ready to print or save as PDF.">
        <Button variant="primary" onClick={() => window.print()}>
          <Printer size={15} /> Print / save as PDF
        </Button>
      </PageHeader>
      <div className="grid gap-5 lg:grid-cols-[320px_1fr]">
        <Card title="What to show" className="no-print h-fit">
          <div className="space-y-3">
            <Field label="Content">
              <select
                aria-label="Content"
                value={source}
                onChange={(e) => {
                  setSource(e.target.value);
                  if (e.target.value.startsWith("article:")) setSize("a4");
                }}
                className="h-9 w-full rounded-lg border border-line bg-surface px-3 text-sm outline-none focus:border-brand"
              >
                <optgroup label="Short cards">
                  {Object.entries(CARDS).map(([key, c]) => (
                    <option key={key} value={`card:${key}`}>{c.label}</option>
                  ))}
                </optgroup>
                <optgroup label="Library articles">
                  {(library?.rows ?? []).map((a) => (
                    <option key={a.id} value={`article:${a.id}`}>{a.title}</option>
                  ))}
                </optgroup>
              </select>
            </Field>
            <Field label="Size">
              <Select value={size} onChange={(e) => setSize(e.target.value)} options={Object.entries(SIZES).map(([value, s]) => ({ value, label: s.label }))} />
            </Field>
            <Field label="Heading">
              <Input value={shown.title} onChange={edit("title")} maxLength={200} />
            </Field>
            <Field label="Text" hint="Changes here are for this print only; the library article is not changed.">
              <Textarea className="min-h-40" value={shown.body} onChange={edit("body")} />
            </Field>
            {edits[source] && (
              <Button small onClick={() => setEdits((all) => Object.fromEntries(Object.entries(all).filter(([key]) => key !== source)))}>Back to the original text</Button>
            )}
            <p className="text-xs text-muted">
              Name, tagline, colour, phone and email come from Settings. To save an image, print to PDF or take a screenshot of the frame.
            </p>
          </div>
        </Card>

        <div className="min-w-0">
          <ErrorNote error={article.error} />
          {articleId !== null && article.isLoading ? (
            <Loading />
          ) : (
            <div className={`mx-auto flex flex-col overflow-hidden rounded-xl border border-line bg-white shadow-sm print:rounded-none print:border-0 print:shadow-none ${SIZES[size].className}`}>
              <div className="px-8 py-6 text-white" style={{ background: firm.brand_color }}>
                <div className="text-2xl font-semibold tracking-tight">{firm.name}</div>
                {firm.tagline && <div className="mt-0.5 text-sm opacity-90">{firm.tagline}</div>}
              </div>
              <div className="flex-1 px-8 py-7">
                <h2 className="text-2xl font-semibold leading-snug" style={{ color: firm.brand_color }}>{shown.title}</h2>
                <Prose className={`mt-4 text-slate-800 ${size === "a4" ? "" : "!text-base"}`}>{shown.body}</Prose>
              </div>
              <div className="border-t-4 px-8 py-4" style={{ borderColor: firm.brand_color }}>
                <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-1 text-sm font-medium text-slate-800">
                  <span>{firm.name}</span>
                  <span className="flex flex-wrap gap-x-5">
                    {firm.phone && <span>{firm.phone}</span>}
                    {firm.contact_email && <span>{firm.contact_email}</span>}
                  </span>
                </div>
                <p className="mt-2 text-[11px] leading-snug text-slate-500">
                  Mutual fund investments are subject to market risks. Read all scheme related documents carefully. This is general information, not investment advice.
                </p>
              </div>
            </div>
          )}
        </div>
      </div>
    </>
  );
}

export default function BrandedPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Branded />
    </Suspense>
  );
}
