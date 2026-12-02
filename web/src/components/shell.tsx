"use client";

import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import {
  Activity, BadgeCheck, BarChart3, Bell, ListChecks, BookOpen, Building2, Calculator, CreditCard, FileText, FolderLock, Gauge, Goal, Grid2x2, Handshake,
  Layers, LayoutDashboard, LineChart, LogOut, MessageSquare, Monitor, Moon, PiggyBank, PlusCircle, ReceiptText, Rocket, ScrollText, Search, Settings,
  Sun, Umbrella, Upload, Users, UsersRound, Wallet, Wrench, Repeat, Receipt, UserRound, FileDown,
} from "lucide-react";
import { motion } from "motion/react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { type Arn, ArnProvider, canSeeMenu, homeFor, type Me, menuForPath, useArn, useHierarchyMe, useMe, useSignOut } from "@/lib/session";
import { setBrand, type ThemeChoice, useTheme } from "@/lib/theme";
import { motion as tokens } from "@/lib/tokens";
import { ImpersonationBanner } from "@/app/admin/impersonation-banner";
import { BillingBanner } from "@/app/(office)/settings/billing/banner";
import { ConsentGate } from "@/components/consent-gate";
import { AlertsBell } from "./alerts-bell";
import { CommandPalette, openCommand } from "./command";
import { FreshnessBadge } from "./freshness";
import { Modal } from "./ui";

export type NavItem = {
  href: string;
  label: string;
  icon: React.ComponentType<{ size?: number; className?: string; strokeWidth?: number }>;
  /** Label under the icon in the phone tab bar; items with one are the tabs, the rest go under More. */
  tab?: string;
  group?: string;
  /** A count shown beside the label, such as sign-ups waiting for review. */
  badge?: number;
};

export const OFFICE_NAV: NavItem[] = [
  { href: "/dashboard", label: "Dashboard", icon: LayoutDashboard, tab: "Home" },
  { href: "/alerts", label: "Alerts", icon: Bell },
  { href: "/clients", label: "Clients", icon: Users, tab: "Clients", group: "Clients" },
  { href: "/families", label: "Families", icon: UsersRound, group: "Clients" },
  { href: "/holdings", label: "Policies and deposits", icon: Umbrella, group: "Clients" },
  { href: "/corrections", label: "Corrections", icon: Wrench, group: "Clients" },
  { href: "/crm", label: "CRM", icon: Handshake, group: "Clients" },
  { href: "/goals", label: "Goals", icon: Goal, tab: "Goals", group: "Clients" },
  { href: "/reports", label: "Reports", icon: FileText, tab: "Reports", group: "Insights" },
  { href: "/business", label: "Business", icon: BarChart3, group: "Insights" },
  { href: "/research", label: "Research", icon: LineChart, group: "Insights" },
  { href: "/rta", label: "RTA files", icon: Upload, group: "Tools" },
  { href: "/engage", label: "Engage", icon: BookOpen, group: "Tools" },
  { href: "/planning", label: "Planning", icon: PiggyBank, group: "Tools" },
  { href: "/risk", label: "Risk profiles", icon: Gauge, group: "Tools" },
  { href: "/calculators", label: "Calculators", icon: Calculator, group: "Tools" },
  { href: "/settings", label: "Settings", icon: Settings, group: "Firm" },
];

/** A new firm's set-up checklist; shown to its partner until every step is done or skipped. */
const SETUP_NAV: NavItem = { href: "/onboarding", label: "Set up", icon: Rocket };


export const CLIENT_NAV: NavItem[] = [
  { href: "/my", label: "Overview", icon: LayoutDashboard, tab: "Home" },
  { href: "/my/wealth", label: "All my money", icon: Layers, tab: "All money" },
  { href: "/my/assets", label: "Insurance and deposits", icon: Umbrella, group: "More" },
  { href: "/my/portfolio", label: "Mutual funds", icon: Wallet, tab: "Funds" },
  { href: "/my/analysis", label: "Analysis", icon: Activity, tab: "Analysis" },
  { href: "/my/alerts", label: "Alerts", icon: Bell, group: "More" },
  { href: "/my/goals", label: "Goals", icon: Goal, group: "More" },
  { href: "/my/risk-profile", label: "Risk profile", icon: Gauge, group: "More" },
  { href: "/my/transactions", label: "Transactions", icon: FileText, group: "More" },
  { href: "/my/sips", label: "SIPs", icon: Repeat, group: "More" },
  { href: "/my/tax", label: "Tax", icon: Receipt, group: "More" },
  { href: "/my/statements", label: "Statements", icon: FileDown, group: "More" },
  { href: "/my/documents", label: "Documents", icon: FolderLock, group: "More" },
  { href: "/my/profile", label: "Profile", icon: UserRound, group: "More" },
  { href: "/my/requests", label: "Requests", icon: MessageSquare, group: "More" },
  { href: "/my/import", label: "Add holdings", icon: PlusCircle, group: "More" },
  { href: "/my/calculators", label: "Calculators", icon: Calculator, group: "More" },
];

export const ADMIN_NAV: NavItem[] = [
  { href: "/admin", label: "Agents", icon: Building2 },
  { href: "/admin/approvals", label: "Approvals", icon: BadgeCheck },
  { href: "/admin/jobs", label: "Jobs", icon: ListChecks },
  { href: "/admin/system", label: "System", icon: Activity },
  { href: "/admin/audit", label: "Audit log", icon: ScrollText },
  { href: "/admin/plans", label: "Plans", icon: CreditCard },
  { href: "/admin/invoices", label: "Invoices", icon: ReceiptText },
];

const ROLE_LABEL: Record<Me["role"], string> = {
  client: "Investor", partner: "Partner", staff: "Team", rm: "Relationship manager", subbroker: "Sub-broker", owner: "Platform owner",
};

type Audience = "office" | "client" | "admin";
const audienceOf = (role: Me["role"]): Audience => (role === "owner" ? "admin" : role === "client" ? "client" : "office");

/** The signed-in person's own pages: password, two-step sign-in and the like. */
function accountLinks(audience: Audience) {
  if (audience === "client")
    return [{ href: "/my/profile", label: "Profile" }, { href: "/my/account", label: "Account" }, { href: "/my/privacy", label: "Privacy" }, { href: "/my/data", label: "My data" }];
  if (audience === "admin") return [{ href: "/admin/account", label: "Account" }];
  return [{ href: "/settings/password", label: "Password" }, { href: "/settings/security", label: "Security" }];
}

/** Notices: an investor reads their adviser's privacy notice; an office reads the platform's terms. */
function legalLinks(me: Me, audience: Audience) {
  if (audience === "client") return me.firm?.slug ? [{ href: `/p/${encodeURIComponent(me.firm.slug)}/privacy`, label: "Privacy notice" }] : [];
  if (audience === "office")
    return [{ href: "/terms", label: "Terms" }, { href: "/privacy", label: "Privacy" }, { href: "/grievance", label: "Grievance" }];
  return [];
}

function LinkRow({ links, className }: { links: { href: string; label: string }[]; className?: string }) {
  if (!links.length) return null;
  return (
    <div className={clsx("flex flex-wrap gap-x-3 gap-y-1", className)}>
      {links.map((l) => (
        <Link key={l.href} href={l.href} className="hover:text-ink hover:underline">
          {l.label}
        </Link>
      ))}
    </div>
  );
}

const isActive = (href: string, path: string) =>
  href === "/my" ? path === href
  : href === "/admin" ? path === href || path.startsWith("/admin/agents/")
  : path === href || path.startsWith(href + "/");

function initials(name: string) {
  return name.split(/\s+/).map((w) => w[0]).slice(0, 2).join("").toUpperCase();
}

function FirmMark({ me, size = 36 }: { me: Me; size?: number }) {
  if (me.firm?.logo)
    // eslint-disable-next-line @next/next/no-img-element
    return <img src={me.firm.logo} alt="" style={{ width: size, height: size }} className="shrink-0 rounded-xl bg-white object-contain p-0.5 ring-1 ring-line" />;
  return (
    <span style={{ width: size, height: size }} className="flex shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-brand to-brand/70 text-sm font-semibold text-white shadow-sm shadow-brand/30">
      {initials(me.firm?.name ?? "MFD Office")}
    </span>
  );
}

function ArnSwitch({ className }: { className?: string }) {
  const { arnId, setArnId } = useArn();
  const { data: arns = [] } = useQuery({ queryKey: ["arns"], queryFn: () => api.get<Arn[]>("/arns") });
  if (arns.length < 2) return arns[0] ? <span className="text-xs text-muted">{arns[0].code}</span> : null;
  return (
    <select
      aria-label="ARN"
      value={arnId ?? ""}
      onChange={(e) => setArnId(e.target.value ? Number(e.target.value) : null)}
      className={clsx("h-9 rounded-xl border border-line bg-surface px-3 text-sm", className)}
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

function ThemeSwitch() {
  const { choice, setTheme } = useTheme();
  const options: { value: ThemeChoice; icon: typeof Sun; label: string }[] = [
    { value: "light", icon: Sun, label: "Light" },
    { value: "dark", icon: Moon, label: "Dark" },
    { value: "system", icon: Monitor, label: "Auto" },
  ];
  return (
    <div role="radiogroup" aria-label="Theme" className="flex rounded-xl bg-surface-2 p-1">
      {options.map(({ value, icon: Icon, label }) => (
        <button
          key={value}
          role="radio"
          aria-checked={choice === value}
          onClick={() => setTheme(value)}
          className={clsx("relative flex flex-1 items-center justify-center gap-1.5 rounded-lg px-2 py-1.5 text-xs", choice === value ? "text-ink" : "text-muted")}
        >
          {choice === value && <motion.span layoutId="theme-pill" className="absolute inset-0 rounded-lg bg-surface shadow-card" transition={tokens.spring} />}
          <Icon size={14} className="relative" />
          <span className="relative">{label}</span>
        </button>
      ))}
    </div>
  );
}

function Sidebar({ me, nav, path, office }: { me: Me; nav: NavItem[]; path: string; office: boolean }) {
  const signOut = useSignOut();
  const groups = nav.reduce<Record<string, NavItem[]>>((acc, item) => {
    const g = item.group && item.group !== "More" ? item.group : "";
    (acc[g] ??= []).push(item);
    return acc;
  }, {});
  return (
    <aside className="no-print sticky top-0 z-30 hidden h-dvh w-64 shrink-0 flex-col border-r border-line bg-surface lg:flex">
      <div className="flex items-center gap-3 px-5 pb-4 pt-5">
        <FirmMark me={me} />
        <div className="min-w-0">
          <div className="truncate text-[15px] font-semibold tracking-tight">{me.firm?.name ?? "MFD Office"}</div>
          <div className="truncate text-xs text-muted">{me.firm ? me.firm.tagline : "Platform admin"}</div>
        </div>
      </div>
      <div className="flex items-center gap-1.5 px-3 pb-2">
        <button
          onClick={openCommand}
          className="flex min-w-0 flex-1 items-center gap-2 rounded-xl border border-line bg-surface-2 px-3 py-2 text-sm text-muted transition hover:border-brand/40"
        >
          <Search size={15} /> <span className="flex-1 text-left">Search</span>
          <kbd className="rounded-md border border-line bg-surface px-1.5 text-[10px]">⌘K</kbd>
        </button>
        <AlertsBell align="left" />
      </div>
      <nav className="flex-1 overflow-y-auto px-3 pb-4">
        {Object.entries(groups).map(([group, items]) => (
          <div key={group || "main"} className="mt-3">
            {group && <div className="px-3 pb-1 text-[11px] font-medium uppercase tracking-wider text-muted/80">{group}</div>}
            {items.map(({ href, label, icon: Icon, badge }) => {
              const active = isActive(href, path);
              return (
                <Link
                  key={href}
                  href={href}
                  className={clsx("relative flex items-center gap-3 rounded-xl px-3 py-2 text-sm transition-colors", active ? "font-medium text-brand" : "text-ink/75 hover:bg-surface-2 hover:text-ink")}
                >
                  {active && <motion.span layoutId="side-active" className="absolute inset-0 rounded-xl bg-brand/10" transition={tokens.spring} />}
                  <Icon size={17} className="relative" strokeWidth={active ? 2.2 : 1.8} />
                  <span className="relative flex-1">{label}</span>
                  {!!badge && <span className="relative rounded-full bg-brand px-1.5 text-[11px] font-semibold leading-5 text-white">{badge}</span>}
                </Link>
              );
            })}
          </div>
        ))}
      </nav>
      <div className="space-y-3 border-t border-line p-3">
        {office && <FreshnessBadge className="w-full justify-center" />}
        {office && <ArnSwitch className="w-full" />}
        <ThemeSwitch />
        <div className="flex items-center gap-3 rounded-xl px-2 py-1">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-surface-2 text-xs font-semibold">{initials(me.name)}</span>
          <div className="min-w-0 flex-1 leading-tight">
            <div className="truncate text-sm font-medium">{me.name}</div>
            <div className="text-xs text-muted">{ROLE_LABEL[me.role]}</div>
          </div>
          <button onClick={signOut} className="rounded-lg p-2 text-muted hover:bg-surface-2 hover:text-loss" aria-label="Sign out" title="Sign out">
            <LogOut size={16} />
          </button>
        </div>
        <LinkRow links={accountLinks(audienceOf(me.role))} className="px-2 text-xs text-muted" />
        <LinkRow links={legalLinks(me, audienceOf(me.role))} className="px-2 text-[11px] text-muted/80" />
      </div>
    </aside>
  );
}

function TabBar({ nav, path, onMore }: { nav: NavItem[]; path: string; onMore: () => void }) {
  const tabs = nav.filter((n) => n.tab);
  const rest = nav.filter((n) => !n.tab);
  const moreActive = rest.some((n) => isActive(n.href, path));
  const cell = "relative flex flex-1 flex-col items-center justify-center gap-0.5 pt-2 pb-1.5 text-[11px] transition-colors";
  return (
    <nav className="no-print fixed inset-x-0 bottom-0 z-30 border-t border-line bg-surface/85 pb-[var(--safe-bottom)] backdrop-blur-xl lg:hidden">
      <div className="mx-auto flex max-w-lg">
        {tabs.map(({ href, tab, icon: Icon }) => {
          const active = isActive(href, path);
          return (
            <Link key={href} href={href} className={clsx(cell, active ? "font-medium text-brand" : "text-muted")}>
              {active && <motion.span layoutId="tab-active" className="absolute top-0 h-[3px] w-8 rounded-full bg-brand" transition={tokens.spring} />}
              <Icon size={22} strokeWidth={active ? 2.2 : 1.8} />
              {tab}
            </Link>
          );
        })}
        {rest.length > 0 && (
          <button onClick={onMore} className={clsx(cell, moreActive ? "font-medium text-brand" : "text-muted")}>
            {moreActive && <motion.span layoutId="tab-active" className="absolute top-0 h-[3px] w-8 rounded-full bg-brand" transition={tokens.spring} />}
            <Grid2x2 size={22} strokeWidth={moreActive ? 2.2 : 1.8} />
            More
          </button>
        )}
      </div>
    </nav>
  );
}

/** Sidebar on a computer; top bar, bottom tabs and sheets on a phone.
 *  `audience`: office = an agent's team, client = an investor, admin = the platform owner. */
export function Shell({ audience, children }: { audience: Audience; children: React.ReactNode }) {
  const { data: me, isError } = useMe();
  const path = usePathname();
  const router = useRouter();
  const signOut = useSignOut();
  const [sheet, setSheet] = useState<null | "more" | "account">(null);
  const mine = me ? audienceOf(me.role) : null;
  const signedIn = !!me && mine === audience;
  const { data: rights } = useHierarchyMe(signedIn && audience === "office");
  const { data: setup } = useQuery({
    queryKey: ["onboarding"],
    queryFn: () => api.get<{ complete: number; total: number }>("/onboarding"),
    enabled: signedIn && audience === "office" && me?.role === "partner",
    staleTime: 5 * 60_000,
  });
  const { data: approvals } = useQuery({
    queryKey: ["admin", "approvals", "pending_review"],
    queryFn: () => api.get<{ counts: Record<string, number> }>("/admin/approvals"),
    enabled: signedIn && audience === "admin",
    staleTime: 60_000,
  });
  const nav =
    audience === "office"
      ? [...(setup && setup.complete < setup.total ? [SETUP_NAV] : []), ...OFFICE_NAV].filter((n) => {
          const menu = menuForPath(n.href);
          return !menu || canSeeMenu(rights, menu);
        })
      : audience === "client"
        ? CLIENT_NAV
        : ADMIN_NAV.map((n) => (n.href === "/admin/approvals" ? { ...n, badge: approvals?.counts.pending_review ?? 0 } : n));
  const current = nav.find((n) => isActive(n.href, path));

  useEffect(() => {
    if (isError) router.replace("/login");
    else if (me && mine !== audience) router.replace(homeFor(me.role));
  }, [me, mine, isError, audience, router]);
  useEffect(() => {
    if (me?.firm) setBrand(me.firm.brand_color);
  }, [me]);
  useEffect(() => setSheet(null), [path]); // eslint-disable-line react-hooks/set-state-in-effect -- close sheets after navigating

  if (!me || mine !== audience) return null;
  const rest = nav.filter((n) => !n.tab);
  const showTabs = nav.length > 1;

  return (
    <ArnProvider office={audience === "office"}>
      <div className="flex min-h-dvh">
        <Sidebar me={me} nav={nav} path={path} office={audience === "office"} />
        <div className="min-w-0 flex-1">
          {audience === "office" && <ImpersonationBanner />}
          {/* phone top bar */}
          <header className="no-print sticky top-0 z-20 flex h-14 items-center gap-3 border-b border-line/70 bg-canvas/80 px-4 pt-[env(safe-area-inset-top)] backdrop-blur-xl lg:hidden">
            <FirmMark me={me} size={30} />
            <div className="min-w-0 flex-1 leading-tight">
              <div className="truncate text-[13px] font-semibold">{me.firm?.name ?? "MFD Office"}</div>
              <div className="truncate text-[11px] text-muted">{current?.label ?? ""}</div>
            </div>
            <div className="-mr-1 flex shrink-0 items-center gap-1">
              <button onClick={openCommand} aria-label="Search" className="rounded-full p-2 text-ink/80 active:bg-surface-2">
                <Search size={20} />
              </button>
              <AlertsBell />
            </div>
            <button onClick={() => setSheet("account")} aria-label="Account" className="flex h-9 w-9 items-center justify-center rounded-full bg-surface text-xs font-semibold ring-1 ring-line">
              {initials(me.name)}
            </button>
          </header>
          <motion.main
            key={path.split("/")[1]}
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.22, ease: tokens.easeOut }}
            className={clsx("mx-auto max-w-7xl px-4 pt-5 lg:px-8 lg:pb-10 lg:pt-8", showTabs ? "pb-[calc(6rem+var(--safe-bottom))]" : "pb-10")}
          >
            {audience !== "admin" && <BillingBanner office={audience === "office"} />}
            <ConsentGate audience={audience}>{children}</ConsentGate>
          </motion.main>
        </div>
      </div>
      {showTabs && <TabBar nav={nav} path={path} onMore={() => setSheet("more")} />}

      <Modal title="More" open={sheet === "more"} onClose={() => setSheet(null)}>
        <div className="grid grid-cols-3 gap-2">
          {rest.map(({ href, label, icon: Icon, badge }) => (
            <Link
              key={href}
              href={href}
              className={clsx(
                "flex flex-col items-center gap-2 rounded-2xl border px-2 py-4 text-center text-xs transition active:scale-[0.97]",
                isActive(href, path) ? "border-brand/40 bg-brand/10 font-medium text-brand" : "border-line bg-surface-2",
              )}
            >
              <Icon size={22} />
              <span>
                {label}
                {!!badge && <span className="ml-1 rounded-full bg-brand px-1.5 text-[10px] font-semibold text-white">{badge}</span>}
              </span>
            </Link>
          ))}
        </div>
      </Modal>
      <Modal title="Account" open={sheet === "account"} onClose={() => setSheet(null)}>
        <div className="space-y-4">
          <div className="flex items-center gap-3">
            <span className="flex h-12 w-12 items-center justify-center rounded-full bg-brand/10 text-sm font-semibold text-brand">{initials(me.name)}</span>
            <div>
              <div className="font-medium">{me.name}</div>
              <div className="text-sm text-muted">{ROLE_LABEL[me.role]} · {me.email}</div>
            </div>
          </div>
          {audience === "office" && <FreshnessBadge compact />}
          {audience === "office" && (
            <div>
              <div className="mb-1.5 text-xs font-medium text-muted">Show business for</div>
              <ArnSwitch className="h-11 w-full" />
            </div>
          )}
          <div>
            <div className="mb-1.5 text-xs font-medium text-muted">Appearance</div>
            <ThemeSwitch />
          </div>
          {me.firm && (me.firm.phone || me.firm.contact_email) && me.role === "client" && (
            <div className="rounded-2xl bg-surface-2 p-3 text-sm">
              <div className="text-xs text-muted">Your adviser</div>
              <div className="font-medium">{me.firm.name}</div>
              <div className="mt-1 flex flex-wrap gap-3 text-brand">
                {me.firm.phone && <a href={`tel:${me.firm.phone.replace(/\s/g, "")}`}>Call {me.firm.phone}</a>}
                {me.firm.contact_email && <a href={`mailto:${me.firm.contact_email}`}>Email</a>}
              </div>
            </div>
          )}
          <div className="flex gap-2">
            {accountLinks(audience).map((l) => (
              <Link key={l.href} href={l.href} className="flex h-11 flex-1 items-center justify-center rounded-xl border border-line bg-surface-2 text-sm font-medium active:scale-[0.99]">
                {l.label}
              </Link>
            ))}
          </div>
          <button onClick={signOut} className="flex h-12 w-full items-center justify-center gap-2 rounded-xl border border-loss/25 bg-loss/8 font-medium text-loss active:scale-[0.99]">
            <LogOut size={16} /> Sign out
          </button>
          <LinkRow links={legalLinks(me, audience)} className="justify-center text-xs text-muted" />
        </div>
      </Modal>
      <CommandPalette me={me} nav={nav} />
    </ArnProvider>
  );
}
