"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useState } from "react";
import { api } from "./api";

export type Me = {
  id: number;
  name: string;
  email: string;
  role: "partner" | "staff" | "client";
  client_id: number | null;
  firm: { id: number; name: string; tagline: string | null; brand_color: string; contact_email: string | null; phone: string | null };
};

export type Arn = { id: number; code: string; holder_name: string; euin: string | null; valid_till: string | null; is_primary: boolean };

export function useMe() {
  return useQuery({ queryKey: ["me"], queryFn: () => api.get<Me>("/auth/me"), staleTime: 5 * 60_000, retry: false });
}

export function useSignOut() {
  const client = useQueryClient();
  return async () => {
    await api.post("/auth/logout");
    client.clear();
    window.location.href = "/login";
  };
}

/** The ARN the whole office is filtered to; null means all ARNs together. */
const ArnContext = createContext<{ arnId: number | null; setArnId: (id: number | null) => void }>({
  arnId: null,
  setArnId: () => {},
});

export function ArnProvider({ children }: { children: React.ReactNode }) {
  const [arnId, setArn] = useState<number | null>(null);
  useEffect(() => {
    const saved = window.localStorage.getItem("arn_id");
    if (saved) setArn(Number(saved));
  }, []);
  const setArnId = (id: number | null) => {
    setArn(id);
    if (id) window.localStorage.setItem("arn_id", String(id));
    else window.localStorage.removeItem("arn_id");
  };
  return <ArnContext.Provider value={{ arnId, setArnId }}>{children}</ArnContext.Provider>;
}

/** Pass `arnId` as the `arn_id` query param (and in the query key) on firm-wide reads. */
export const useArn = () => useContext(ArnContext);
