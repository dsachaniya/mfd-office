"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { usePathname } from "next/navigation";
import { createContext, useContext, useState } from "react";
import { api } from "./api";
import { clearBrand } from "./theme";

export type Firm = {
  id: number; name: string; slug: string | null; logo: string | null; tagline: string | null; brand_color: string;
  contact_email: string | null; phone: string | null;
};

export type Me = {
  id: number;
  name: string;
  email: string;
  /** owner = the platform owner (no firm); partner/staff/rm/subbroker = an agent's office; client = an investor */
  role: "owner" | "partner" | "staff" | "rm" | "subbroker" | "client";
  client_id: number | null;
  firm: Firm;
  /** Two-step sign-in: whether it is on for this user, and whether the firm requires it. */
  two_step?: { on: boolean; required: boolean };
};

/** Whether this login works in an agent's office (partner, staff, relationship manager or sub-broker). */
export const isOffice = (me: Pick<Me, "role"> | null | undefined) => !!me && me.role !== "client" && me.role !== "owner";

/** Where each role lands after signing in. */
export const homeFor = (role: Me["role"]) => (role === "owner" ? "/admin" : role === "client" ? "/my" : "/dashboard");

export type Arn = { id: number; code: string; holder_name: string; euin: string | null; valid_till: string | null; is_primary: boolean };

export function useMe() {
  return useQuery({ queryKey: ["me"], queryFn: () => api.get<Me>("/auth/me"), staleTime: 5 * 60_000, retry: false });
}

/** What the signed-in office login may open (GET /hierarchy/me): menus with view rights and the rights per menu.
 *  `menus` null = nothing is limited (also what non-office logins get). */
export type HierarchyMe = { menus: string[] | null; scope: string | null; perms?: Record<string, string[]> | null };

export function useHierarchyMe(enabled = true) {
  return useQuery({
    queryKey: ["hierarchy", "me"],
    queryFn: () => api.get<HierarchyMe>("/hierarchy/me"),
    staleTime: 5 * 60_000,
    enabled,
  });
}

/** Whether a login may open an office menu (access.py MENUS key). Lenient: true while the rights are loading. */
export const canSeeMenu = (h: HierarchyMe | undefined, menu: string) => !h?.menus || h.menus.includes(menu);
/** Strict: only once the rights have loaded, so a limited login never fires a request it would be refused. */
export const allowsMenu = (h: HierarchyMe | undefined, menu: string) => !!h && (!h.menus || h.menus.includes(menu));
/** Whether a login may download files (CSV and the like) from a menu; true while loading or unlimited. */
export const canExport = (h: HierarchyMe | undefined, menu: string) => !h?.perms || !!h.perms[menu]?.includes("export");

/** The office menu (access.py MENUS key) each office section belongs to, by first path segment. */
const SECTION_MENU: Record<string, string> = {
  dashboard: "dashboard", alerts: "alerts", clients: "clients", families: "clients", holdings: "clients",
  corrections: "rta", crm: "crm", goals: "goals", reports: "reports", business: "business",
  research: "research", rta: "rta", engage: "engage", planning: "planning", risk: "planning",
  settings: "settings", onboarding: "settings",
};

/** The office menu a page path belongs to, or null (calculators, /my, /admin and the like). */
export const menuForPath = (path: string): string | null =>
  path === "/business/brokerage" || path.startsWith("/business/brokerage/") ||
  path === "/business/payouts" || path.startsWith("/business/payouts/") ? "brokerage" : (SECTION_MENU[path.split("/")[1] ?? ""] ?? null);

/** Whether the signed-in login may download a CSV on the current page: false only for an office login
 *  whose role lacks export on this page's menu. */
export function useCanExportHere() {
  const { data: me } = useMe();
  const path = usePathname();
  const { data: rights } = useHierarchyMe(isOffice(me));
  const menu = menuForPath(path ?? "");
  return !isOffice(me) || !menu || canExport(rights, menu);
}

export function useSignOut() {
  const client = useQueryClient();
  return async () => {
    await api.post("/auth/logout");
    clearBrand();
    client.clear();
    window.location.href = "/login";
  };
}

/** The ARN the whole office is filtered to; null means all ARNs together. */
const ArnContext = createContext<{ arnId: number | null; setArnId: (id: number | null) => void }>({
  arnId: null,
  setArnId: () => {},
});

export function ArnProvider({ children, office }: { children: React.ReactNode; office: boolean }) {
  // a saved choice that is no longer one of the firm's ARNs (deleted, or another firm signed in) is ignored
  const { data: arns } = useQuery({ queryKey: ["arns"], queryFn: () => api.get<Arn[]>("/arns"), enabled: office });
  // rendered only after sign-in, in the browser, so reading localStorage here is safe
  const [arnId, setArn] = useState<number | null>(() => {
    const saved = typeof window === "undefined" ? null : window.localStorage.getItem("arn_id");
    return saved ? Number(saved) : null;
  });
  const setArnId = (id: number | null) => {
    setArn(id);
    if (id) window.localStorage.setItem("arn_id", String(id));
    else window.localStorage.removeItem("arn_id");
  };
  const valid = office && arns && arnId !== null && arns.some((a) => a.id === arnId) ? arnId : null;
  return <ArnContext.Provider value={{ arnId: valid, setArnId }}>{children}</ArnContext.Provider>;
}

/** Pass `arnId` as the `arn_id` query param (and in the query key) on firm-wide reads. */
export const useArn = () => useContext(ArnContext);
