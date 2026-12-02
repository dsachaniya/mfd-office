"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useMe } from "@/lib/session";

export type Firm = {
  id: number; name: string; tagline: string | null; brand_color: string; contact_email: string | null; phone: string | null; address: string | null;
};
export type Login = { id: number; name: string; email: string; role: string; is_active: boolean; last_login: string | null; is_me: boolean };

export function useFirm() {
  return useQuery({ queryKey: ["settings", "firm"], queryFn: () => api.get<Firm>("/settings/firm") });
}

/** Saves firm fields, then refreshes the shell (name, tagline and colour live in ["me"]). */
export function useSaveFirm() {
  const client = useQueryClient();
  return useMutation({
    meta: { toast: "Saved" },
    mutationFn: (body: Partial<Firm>) => api.patch<Firm>("/settings/firm", body),
    onSuccess: (firm) => {
      client.setQueryData(["settings", "firm"], firm);
      client.invalidateQueries({ queryKey: ["me"] });
    },
  });
}

export function useIsPartner() {
  const { data: me } = useMe();
  return me?.role === "partner";
}

/** Shown to staff on pages only a partner can change. */
export function PartnerOnly() {
  return <p className="mb-4 rounded-lg border border-line bg-surface px-3 py-2 text-sm text-muted">Only a partner can change these settings. You can see them but not edit them.</p>;
}

export function Saved({ show }: { show: boolean }) {
  return show ? <span className="text-sm text-gain">Saved</span> : null;
}
