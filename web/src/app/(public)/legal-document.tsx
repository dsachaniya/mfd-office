import clsx from "clsx";
import { FileWarning } from "lucide-react";
import Link from "next/link";
import { Fragment } from "react";
import { LEGAL_DRAFT, LEGAL_PAGES, LEGAL_UPDATED } from "@/lib/legal";

/**
 * One block of a legal page: a paragraph, a bullet list, a small table or a highlighted note.
 * In any text, [label](/path) is a link and other [bracketed text] is a placeholder still to fill in.
 * Text a firm controls (its name, address, ARN) must go through literal() first so it is never read as markup.
 */
export type Block = string | { list: string[] } | { table: { head?: string[]; rows: string[][] } } | { note: string };
export type Section = { id: string; heading: string; body: Block[] };

/**
 * A link is [label](target) where the target is a path on this site (one slash, never "//" or "/\\",
 * which browsers read as another site), a mailto: or an https:// address. Any other [text] is a placeholder.
 */
const TOKEN = /\[([^\]]+)\]\(((?:\/(?![/\\])|mailto:|https:\/\/)[^)\s]*)\)|\[[^\]]+\]/g;

/** Square brackets in text from outside the page (a firm's name or address), held as characters TOKEN cannot match. */
const OPEN = "\uE000";
const CLOSE = "\uE001";

/** A value to show exactly as it is inside legal-page text: its brackets never become a link or a placeholder. */
export const literal = (value: string) => value.replaceAll("[", OPEN).replaceAll("]", CLOSE);

const shown = (text: string) => text.replaceAll(OPEN, "[").replaceAll(CLOSE, "]");

/** Text with its links made clickable and its placeholders highlighted. */
export function Rich({ text }: { text: string }) {
  const out: React.ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(TOKEN)) {
    const at = m.index ?? 0;
    if (at > last) out.push(shown(text.slice(last, at)));
    if (m[2]) {
      out.push(
        m[2].startsWith("/") ? (
          <Link key={at} href={m[2]} className="font-medium text-brand underline-offset-2 hover:underline">{shown(m[1])}</Link>
        ) : (
          <a key={at} href={m[2]} className="font-medium text-brand underline-offset-2 hover:underline">{shown(m[1])}</a>
        ),
      );
    } else {
      out.push(
        <mark key={at} title="Placeholder: to be filled in before launch" className="rounded bg-amber-500/15 px-1 text-amber-800 dark:text-amber-200">
          {shown(m[0])}
        </mark>,
      );
    }
    last = at + m[0].length;
  }
  if (last < text.length) out.push(shown(text.slice(last)));
  return <>{out}</>;
}

function BlockView({ block }: { block: Block }) {
  if (typeof block === "string") return <p><Rich text={block} /></p>;
  if ("list" in block)
    return (
      <ul className="list-disc space-y-1.5 pl-5 marker:text-muted">
        {block.list.map((item, i) => (
          <li key={i}><Rich text={item} /></li>
        ))}
      </ul>
    );
  if ("note" in block)
    return (
      <p className="rounded-xl border border-line bg-surface-2 px-4 py-3 text-ink/90"><Rich text={block.note} /></p>
    );
  return (
    <div className="overflow-x-auto rounded-xl border border-line">
      <table className="w-full min-w-[480px] text-left text-sm">
        {block.table.head && (
          <thead className="bg-surface-2 text-xs uppercase tracking-wide text-muted">
            <tr>
              {block.table.head.map((h) => (
                <th key={h} className="px-3 py-2.5 font-medium">{shown(h)}</th>
              ))}
            </tr>
          </thead>
        )}
        <tbody>
          {block.table.rows.map((row, i) => (
            <tr key={i} className={clsx("align-top", (i > 0 || block.table.head) && "border-t border-line")}>
              {row.map((cell, j) =>
                j === 0 && !block.table.head ? (
                  <th key={j} scope="row" className="w-1/3 bg-surface-2 px-3 py-2.5 font-medium">{shown(cell)}</th>
                ) : (
                  <td key={j} className="px-3 py-2.5"><Rich text={cell} /></td>
                ),
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** The DRAFT warning every legal page carries until LEGAL_DRAFT is turned off. */
export function DraftNotice() {
  if (!LEGAL_DRAFT) return null;
  return (
    <div role="note" className="flex items-start gap-2.5 rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-sm text-amber-800 dark:text-amber-200">
      <FileWarning size={17} className="mt-0.5 shrink-0" />
      <p>
        <strong className="font-semibold">DRAFT.</strong> This page has not been reviewed by a lawyer yet, and text in{" "}
        <mark className="rounded bg-amber-500/20 px-1 text-inherit">[brackets]</mark> is still to be filled in. It is published to show how the service will work and binds nobody until a final version replaces it.
      </p>
    </div>
  );
}

/** A legal page: draft notice, title, contents and numbered sections. */
export function LegalDocument({
  title,
  summary,
  appliesTo,
  sections,
  updated = LEGAL_UPDATED,
  related = true,
}: {
  title: string;
  summary: string;
  appliesTo?: string;
  sections: Section[];
  updated?: string;
  related?: boolean;
}) {
  return (
    <div className="mx-auto max-w-6xl px-4 pt-8 sm:px-6 sm:pt-12">
      <div className="grid gap-10 lg:grid-cols-[220px_minmax(0,1fr)]">
        <aside className="max-lg:hidden">
          <nav aria-label="On this page" className="sticky top-24 space-y-2 text-sm">
            <p className="text-xs font-semibold uppercase tracking-wider text-muted">On this page</p>
            <ol className="space-y-1.5">
              {sections.map((s, i) => (
                <li key={s.id}>
                  <a href={`#${s.id}`} className="flex gap-2 text-muted transition-colors hover:text-ink">
                    <span className="num w-5 shrink-0 text-right">{i + 1}.</span>
                    <span>{s.heading}</span>
                  </a>
                </li>
              ))}
            </ol>
          </nav>
        </aside>

        <article className="min-w-0 max-w-3xl animate-rise">
          <DraftNotice />
          <p className="mt-6 text-xs font-semibold uppercase tracking-wider text-brand">Legal</p>
          <h1 className="mt-1 text-[28px] font-semibold leading-tight tracking-tight sm:text-4xl">{title}</h1>
          <p className="mt-3 text-[15px] leading-relaxed text-muted">{summary}</p>
          <dl className="mt-4 flex flex-wrap gap-x-6 gap-y-1 text-sm">
            <div className="flex gap-1.5">
              <dt className="text-muted">Last updated</dt>
              <dd className="font-medium">{updated}{LEGAL_DRAFT ? " (draft)" : ""}</dd>
            </div>
            {appliesTo && (
              <div className="flex gap-1.5">
                <dt className="text-muted">Applies to</dt>
                <dd className="font-medium">{appliesTo}</dd>
              </div>
            )}
          </dl>

          <details className="mt-6 rounded-xl border border-line bg-surface lg:hidden">
            <summary className="cursor-pointer select-none px-4 py-3 text-sm font-medium">On this page</summary>
            <ol className="space-y-2 px-4 pb-4 text-sm">
              {sections.map((s, i) => (
                <li key={s.id}>
                  <a href={`#${s.id}`} className="flex gap-2 text-muted hover:text-ink">
                    <span className="num w-5 shrink-0 text-right">{i + 1}.</span>
                    <span>{s.heading}</span>
                  </a>
                </li>
              ))}
            </ol>
          </details>

          <div className="mt-8 space-y-9">
            {sections.map((s, i) => (
              <section key={s.id} id={s.id} className="scroll-mt-24">
                <h2 className="text-lg font-semibold tracking-tight">
                  <span className="num mr-2 text-muted">{i + 1}.</span>
                  {s.heading}
                </h2>
                <div className="mt-3 space-y-3 text-[15px] leading-relaxed text-ink/90">
                  {s.body.map((b, j) => (
                    <Fragment key={j}>
                      <BlockView block={b} />
                    </Fragment>
                  ))}
                </div>
              </section>
            ))}
          </div>

          {related && (
            <nav aria-label="Other legal pages" className="mt-14 border-t border-line pt-8">
              <p className="text-xs font-semibold uppercase tracking-wider text-muted">Other pages</p>
              <ul className="mt-3 grid gap-3 sm:grid-cols-2">
                {LEGAL_PAGES.filter((p) => p.title !== title).map((p) => (
                  <li key={p.href}>
                    <Link href={p.href} className="block h-full rounded-xl border border-line bg-surface px-4 py-3 transition-colors hover:border-brand/40">
                      <span className="block text-sm font-medium">{p.title}</span>
                      <span className="mt-0.5 block text-xs text-muted">{p.blurb}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            </nav>
          )}
        </article>
      </div>
    </div>
  );
}
