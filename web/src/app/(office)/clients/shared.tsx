"use client";

/**
 * Shared by the client pages (list, client, import, segments) and the Families page: row shapes,
 * tag chips and a tag input, a searchable client checklist and a file download that goes through
 * the API with the session cookie.
 */

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { Search, X } from "lucide-react";
import { useEffect, useId, useState } from "react";
import { Input } from "@/components/ui";
import { api, ApiError } from "@/lib/api";

export type ClientRow = {
  id: number; name: string; pan: string | null; email: string | null; mobile: string | null; city: string | null;
  family_id: number | null; family: string | null; arn: string | null; risk_profile: string | null; is_family_head: boolean;
  kyc_status: string; value: number | null; cost: number | null; tags?: string[];
};
export type FamilyRow = { id: number; name: string; members: number; head: { id: number; name: string } | null; aum?: number | null };
export type TagCount = { tag: string; clients: number };

export function useTags() {
  return useQuery({ queryKey: ["clients", "tags"], queryFn: () => api.get<TagCount[]>("/clients/tags"), staleTime: 30_000 });
}

export function useFamilies(values = false) {
  return useQuery({ queryKey: ["families", values], queryFn: () => api.get<FamilyRow[]>("/families", { values: values || undefined }) });
}

/** Fetch a file from the API (GET, or POST with a JSON or form body) and save it. */
export async function downloadFile(path: string, fallbackName: string, body?: unknown) {
  const isForm = typeof FormData !== "undefined" && body instanceof FormData;
  const res = await fetch(`/api${path}`, {
    method: body ? "POST" : "GET",
    credentials: "include",
    headers: body && !isForm ? { "Content-Type": "application/json" } : undefined,
    body: body ? (isForm ? (body as FormData) : JSON.stringify(body)) : undefined,
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {}
    throw new ApiError(res.status, message);
  }
  const name = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") ?? "")?.[1] ?? fallbackName;
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

export function TagChips({ tags, className }: { tags?: string[]; className?: string }) {
  if (!tags?.length) return null;
  return (
    <span className={clsx("inline-flex flex-wrap gap-1", className)}>
      {tags.map((t) => (
        <span key={t} className="rounded-full bg-brand/10 px-2 py-0.5 text-[11px] font-medium leading-5 text-brand">{t}</span>
      ))}
    </span>
  );
}

/** Chips with a remove button, and a box to type a new tag (Enter or comma adds it). Suggests the firm's tags. */
export function TagInput({ value, onChange, placeholder = "Add a tag" }: { value: string[]; onChange: (tags: string[]) => void; placeholder?: string }) {
  const [draft, setDraft] = useState("");
  const { data: known = [] } = useTags();
  const listId = useId();
  const add = (raw: string) => {
    const tag = raw.replace(/[,;]/g, " ").split(/\s+/).filter(Boolean).join(" ").slice(0, 40);
    if (!tag) return;
    const spelled = known.find((k) => k.tag.toLowerCase() === tag.toLowerCase())?.tag ?? tag;
    if (!value.some((v) => v.toLowerCase() === spelled.toLowerCase())) onChange([...value, spelled]);
    setDraft("");
  };
  return (
    <div>
      {value.length > 0 && (
        <div className="mb-2 flex flex-wrap gap-1.5">
          {value.map((t) => (
            <span key={t} className="inline-flex items-center gap-1 rounded-full bg-brand/10 py-0.5 pl-2.5 pr-1 text-xs font-medium text-brand">
              {t}
              <button type="button" aria-label={`Remove ${t}`} className="rounded-full p-0.5 hover:bg-brand/15" onClick={() => onChange(value.filter((v) => v !== t))}>
                <X size={12} />
              </button>
            </span>
          ))}
        </div>
      )}
      <Input
        list={listId}
        value={draft}
        maxLength={40}
        placeholder={placeholder}
        onChange={(e) => (/[,;]$/.test(e.target.value) ? add(e.target.value) : setDraft(e.target.value))}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            add(draft);
          }
        }}
        onBlur={() => add(draft)}
      />
      <datalist id={listId}>
        {known.filter((k) => !value.includes(k.tag)).map((k) => <option key={k.tag} value={k.tag} />)}
      </datalist>
    </div>
  );
}

type ClientOption = { id: number; name: string; pan: string | null };
const LOOKUP_LIMIT = 500; // GET /clients/lookup answers at most this many

/** A list of the firm's clients with a tick box each. Typing searches on the server (name, PAN,
 * email or mobile), so a client past the first few hundred can be found too. `onChange` also gets
 * the chosen clients' names, kept as they are ticked, for callers that show them. */
export function ClientChecklist({ value, onChange, exclude = [], note }: {
  value: number[]; onChange: (ids: number[], names: Record<number, string>) => void; exclude?: number[]; note?: (id: number) => string | null;
}) {
  const [q, setQ] = useState("");
  const [term, setTerm] = useState("");
  const [names, setNames] = useState<Record<number, string>>({});
  useEffect(() => {
    const t = setTimeout(() => setTerm(q.trim()), 250);
    return () => clearTimeout(t);
  }, [q]);
  const { data = [], isFetching } = useQuery({
    queryKey: ["clients", "lookup", term],
    queryFn: () => api.get<ClientOption[]>("/clients/lookup", { q: term || undefined }),
    staleTime: 60_000,
    placeholderData: (prev) => prev,
  });
  const found = data.filter((c) => !exclude.includes(c.id));
  // chosen clients the current search does not show stay listed (first), so they can be unticked
  const shownIds = new Set(found.map((c) => c.id));
  const chosenElsewhere = value.filter((id) => !shownIds.has(id)).map((id) => ({ id, name: names[id] ?? `Client ${id}`, pan: null }));
  const rows: ClientOption[] = [...chosenElsewhere, ...found];
  const toggle = (c: ClientOption) => {
    const next = { ...names, [c.id]: c.name };
    setNames(next);
    onChange(value.includes(c.id) ? value.filter((v) => v !== c.id) : [...value, c.id], next);
  };
  return (
    <div>
      <div className="relative mb-2">
        <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted" />
        <Input aria-label="Find a client" placeholder="Find a client by name, PAN, email or mobile" value={q} onChange={(e) => setQ(e.target.value)} className="pl-9" maxLength={100} />
      </div>
      <ul className={clsx("max-h-64 divide-y divide-line overflow-y-auto rounded-xl border border-line", isFetching && "opacity-70")}>
        {rows.slice(0, 200 + chosenElsewhere.length).map((c) => {
          const extra = note?.(c.id);
          return (
            <li key={c.id}>
              <label className="flex cursor-pointer items-center gap-3 px-3 py-2 text-sm hover:bg-surface-2">
                <input type="checkbox" className="size-4 accent-brand" checked={value.includes(c.id)} onChange={() => toggle(c)} />
                <span className="min-w-0 flex-1 truncate">{c.name}</span>
                {extra && <span className="shrink-0 text-xs text-muted">{extra}</span>}
                {c.pan && <span className="num shrink-0 text-xs text-muted">{c.pan}</span>}
              </label>
            </li>
          );
        })}
        {!rows.length && <li className="px-3 py-4 text-center text-sm text-muted">{isFetching ? "Searching…" : "No client matches."}</li>}
      </ul>
      {(found.length > 200 || data.length >= LOOKUP_LIMIT) && <p className="mt-1 text-xs text-muted">Showing the first 200. Type a name, PAN, email or mobile to find others.</p>}
      {value.length > 0 && <p className="mt-1 text-xs text-muted">{value.length} chosen</p>}
    </div>
  );
}
