"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { useMe } from "@/lib/session";
import { Select } from "./ui";

export type ClientOption = { id: number; name: string; pan: string | null; bse_status: string; nse_status: string };
export type SchemeOption = {
  id: number; amfi_code: number; name: string; amc: string; amc_id: number; category: string; sub_category: string | null;
  plan: string; option: string; nav: number | null; nav_date: string | null; is_elss: boolean;
};

export function useClientOptions() {
  const { data: me } = useMe();
  return useQuery({
    queryKey: ["clients", "lookup"],
    queryFn: () => api.get<ClientOption[]>("/clients/lookup"),
    enabled: !!me && me.role !== "client",
    staleTime: 60_000,
  });
}

/** Client dropdown for the office. `allLabel` adds a first "everyone" option whose value is null. */
export function ClientPicker({ value, onChange, allLabel, className }: { value: number | null; onChange: (id: number | null) => void; allLabel?: string; className?: string }) {
  const { data = [] } = useClientOptions();
  return (
    <Select
      aria-label="Client"
      className={className ?? "w-64"}
      value={value ?? ""}
      onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)}
      options={[
        { value: "", label: allLabel ?? "Select a client" },
        ...data.map((c) => ({ value: c.id, label: c.pan ? `${c.name} (${c.pan})` : c.name })),
      ]}
    />
  );
}

/** Type-ahead over all ~14,000 schemes. Regular plans unless `plan` says otherwise. */
export function SchemePicker({ value, onChange, category, plan = "Regular", option, placeholder }: {
  value: SchemeOption | null;
  onChange: (s: SchemeOption | null) => void;
  category?: string;
  plan?: string | null;
  option?: string;
  placeholder?: string;
}) {
  const [text, setText] = useState("");
  const [open, setOpen] = useState(false);
  const [debounced, setDebounced] = useState("");
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const t = setTimeout(() => setDebounced(text.trim()), 250);
    return () => clearTimeout(t);
  }, [text]);
  useEffect(() => {
    const close = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, []);
  const { data = [], isFetching } = useQuery({
    queryKey: ["schemes", "search", debounced, category, plan, option],
    queryFn: () => api.get<SchemeOption[]>("/schemes/search", { q: debounced, category, plan: plan ?? "", option }),
    enabled: open && debounced.length >= 2,
  });
  return (
    <div ref={box} className="relative">
      <input
        aria-label="Scheme"
        value={open ? text : (value?.name ?? "")}
        placeholder={placeholder ?? "Type a scheme name"}
        onFocus={() => {
          setOpen(true);
          setText("");
        }}
        onChange={(e) => setText(e.target.value)}
        className="h-9 w-full rounded-lg border border-line bg-surface px-3 text-sm outline-none focus:border-brand focus:ring-2 focus:ring-brand/15"
      />
      {open && debounced.length >= 2 && (
        <ul className="absolute z-30 mt-1 max-h-72 w-full overflow-y-auto rounded-lg border border-line bg-surface shadow-lg">
          {data.map((s) => (
            <li key={s.id}>
              <button
                type="button"
                className="block w-full px-3 py-2 text-left text-sm hover:bg-canvas"
                onClick={() => {
                  onChange(s);
                  setOpen(false);
                }}
              >
                {s.name}
                <span className="block text-xs text-muted">
                  {s.category} · {s.sub_category} · NAV {s.nav ?? "–"}
                </span>
              </button>
            </li>
          ))}
          {!data.length && <li className="px-3 py-2 text-sm text-muted">{isFetching ? "Searching…" : "No scheme matches"}</li>}
        </ul>
      )}
    </div>
  );
}
