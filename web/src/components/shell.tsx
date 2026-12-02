"use client";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import {
  ArrowLeftRight, BarChart3, BookOpen, Calculator, FileText, Goal, LayoutDashboard, LineChart, LogOut, Menu, Settings,
  Upload, Users, Wallet,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { type Arn, ArnProvider, useArn, useMe, useSignOut } from "@/lib/session";

type NavItem = { href: string; label: string; icon: React.ComponentType<{ size?: number }> };

export const OFFICE_NAV: NavItem[] = [
  { href: "/dashboard", label: "Dashboard", icon: LayoutDashboard },
  { href: "/clients", label: "Clients", icon: Users },
  { href: "/reports", label: "Reports", icon: FileText },
  { href: "/business", label: "Business", icon: BarChart3 },
  { href: "/transact", label: "Transact", icon: ArrowLeftRight },
  { href: "/goals", label: "Goals", icon: Goal },
  { href: "/rta", label: "RTA upload", icon: Upload },
  { href: "/calculators", label: "Calculators", icon: Calculator },
  { href: "/engage", label: "Engage", icon: BookOpen },
  { href: "/research", label: "Research", icon: LineChart },
  { href: "/settings", label: "Settings", icon: Settings },
];

export const CLIENT_NAV: NavItem[] = [
  { href: "/my", label: "Overview", icon: LayoutDashboard },
  { href: "/my/portfolio", label: "Portfolio", icon: Wallet },
  { href: "/my/transactions", label: "Transactions", icon: FileText },
  { href: "/my/invest", label: "Invest", icon: ArrowLeftRight },
  { href: "/my/goals", label: "Goals", icon: Goal },
  { href: "/my/calculators", label: "Calculators", icon: Calculator },
];

function ArnSwitch() {
  const { arnId, setArnId } = useArn();
  const { data: arns = [] } = useQuery({ queryKey: ["arns"], queryFn: () => api.get<Arn[]>("/arns") });
  if (arns.length < 2) return arns[0] ? <span className="text-xs text-muted">{arns[0].code}</span> : null;
  return (
    <select
      aria-label="ARN"
      value={arnId ?? ""}
      onChange={(e) => setArnId(e.target.value ? Number(e.target.value) : null)}
      className="h-8 rounded-lg border border-line bg-surface px-2 text-xs"
    >
      <option value="">All ARNs</option>
      {arns.map((a) => (
        <option key={a.id} value={a.id}>
          {a.code} · {a.holder_name}
        </option>
      ))}
    </select>
  );
}

/** Sidebar + top bar. `audience` decides the menu and who may be here. */
export function Shell({ audience, children }: { audience: "office" | "client"; children: React.ReactNode }) {
  const { data: me, isError } = useMe();
  const path = usePathname();
  const router = useRouter();
  const signOut = useSignOut();
  const [open, setOpen] = useState(false);
  const nav = audience === "office" ? OFFICE_NAV : CLIENT_NAV;

  useEffect(() => {
    if (isError) router.replace("/login");
    else if (me && audience === "office" && me.role === "client") router.replace("/my");
    else if (me && audience === "client" && me.role !== "client") router.replace("/dashboard");
  }, [me, isError, audience, router]);
  useEffect(() => setOpen(false), [path]);
  useEffect(() => {
    if (me) document.documentElement.style.setProperty("--brand", me.firm.brand_color);
  }, [me]);

  if (!me || (audience === "office") === (me.role === "client")) return null;

  return (
    <ArnProvider>
      <div className="flex min-h-screen">
        <aside
          className={clsx(
            "no-print fixed inset-y-0 left-0 z-40 w-56 shrink-0 border-r border-line bg-surface transition-transform lg:static lg:translate-x-0",
            open ? "translate-x-0" : "-translate-x-full",
          )}
        >
          <div className="border-b border-line px-4 py-4">
            <div className="truncate font-semibold text-brand">{me.firm.name}</div>
            {me.firm.tagline && <div className="truncate text-xs text-muted">{me.firm.tagline}</div>}
          </div>
          <nav className="space-y-0.5 p-2">
            {nav.map(({ href, label, icon: Icon }) => {
              const active = href === "/my" ? path === "/my" : path === href || path.startsWith(href + "/");
              return (
                <Link
                  key={href}
                  href={href}
                  className={clsx(
                    "flex items-center gap-2.5 rounded-lg px-3 py-2 text-sm",
                    active ? "bg-brand/10 font-medium text-brand" : "text-slate-600 hover:bg-canvas",
                  )}
                >
                  <Icon size={16} />
                  {label}
                </Link>
              );
            })}
          </nav>
        </aside>
        {open && <div className="fixed inset-0 z-30 bg-slate-900/30 lg:hidden" onClick={() => setOpen(false)} />}
        <div className="min-w-0 flex-1">
          <header className="no-print sticky top-0 z-20 flex h-13 items-center justify-between gap-3 border-b border-line bg-surface/90 px-4 py-2 backdrop-blur">
            <button className="rounded p-1.5 hover:bg-canvas lg:hidden" aria-label="Menu" onClick={() => setOpen(true)}>
              <Menu size={18} />
            </button>
            <div className="flex-1">{audience === "office" && <ArnSwitch />}</div>
            <div className="text-right text-xs leading-tight">
              <div className="font-medium">{me.name}</div>
              <div className="text-muted">{me.role === "client" ? "Investor" : me.role === "partner" ? "Partner" : "Team"}</div>
            </div>
            <button onClick={signOut} className="rounded p-1.5 text-muted hover:bg-canvas" aria-label="Sign out" title="Sign out">
              <LogOut size={16} />
            </button>
          </header>
          <main className="mx-auto max-w-7xl p-4 md:p-6">{children}</main>
        </div>
      </div>
    </ArnProvider>
  );
}
