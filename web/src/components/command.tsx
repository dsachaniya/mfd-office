"use client";

import { Command } from "cmdk";
import { CornerDownLeft, LogOut, Moon, Search, Sun, User } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useClientOptions } from "@/components/pickers";
import { canSeeMenu, menuForPath, useHierarchyMe, useSignOut, type Me } from "@/lib/session";
import { useTheme } from "@/lib/theme";
import { motion as tokens } from "@/lib/tokens";
import type { NavItem } from "./shell";

/** A page search can jump to: label, path and, optionally, other words it answers to. */
type Page = readonly [label: string, href: string, keywords?: readonly string[]];

/** Pages under a section, so search can jump straight to "Capital gains". */
const OFFICE_PAGES: readonly Page[] = [
  ["Valuation report", "/reports/valuation"], ["SIP / STP / SWP report", "/reports/sips"], ["Maturity report", "/reports/maturity"],
  ["Capital gains", "/reports/capital-gains"], ["Tax package", "/reports/tax-package", ["ITR", "tax statement", "CA pack"]],
  ["Notional gains", "/reports/notional-gains"], ["Profit and loss", "/reports/profit-loss"],
  ["Transactions report", "/reports/transactions"], ["Net worth report", "/reports/net-worth"], ["Opportunities", "/business/opportunities"],
  ["Business summary", "/business/summary"], ["AUM growth", "/business/aum-growth"], ["AUM breakup", "/business/aum-breakup"],
  ["Business statistics", "/business/statistics"], ["Brokerage", "/business/brokerage"], ["Brokerage files", "/business/brokerage/import"],
  ["Article library", "/engage/library"], ["Greetings and reminders", "/engage/greetings"], ["Campaigns", "/engage/campaigns"],
  ["Delivery report", "/engage/delivery"], ["Branded material", "/engage/branded"],
  ["Scheme explorer", "/research/schemes"], ["Compare schemes", "/research/compare"], ["Returns summary", "/research/returns"], ["News", "/research/news"],
  ["Firm profile", "/settings/profile"], ["Branding and sign-in link", "/settings/branding"], ["ARNs", "/settings/arns"], ["Team", "/settings/team"],
  ["Investor logins", "/settings/investor-logins"], ["Audit log", "/settings/audit"], ["Change password", "/settings/password"], ["Security", "/settings/security"],
  ["RTA files", "/rta"], ["Zip passwords", "/rta/passwords"], ["Scheme mapping", "/rta/scheme-mapping"],
  ["Alerts", "/alerts"], ["Alert rules", "/settings/alerts"], ["Billing", "/settings/billing"], ["Privacy and consent", "/settings/privacy"],
  ["Data and closure", "/settings/data"], ["SIP book", "/business/sip-book", ["SIP mining", "missing SIP", "ceased", "maturing"]],
  ["Targets", "/business/targets", ["monthly targets", "achievement"]], ["Change of broker", "/business/broker-change", ["TICOB", "TOCOB", "COB"]],
  ["Redemption analysis", "/business/opportunities"], ["Cross-sell", "/business/opportunities"], ["Rate cards", "/business/brokerage/rates"],
  ["Portfolio overlap", "/research/overlap"], ["Mail inbox", "/rta/inbox"], ["Mailback automation", "/rta/automation"], ["Planning", "/planning"],
  ["CRM today", "/crm"], ["Leads", "/crm/leads"], ["Add lead", "/crm/leads?new=1"], ["Tasks", "/crm/tasks"], ["Service requests", "/crm/requests"],
  ["Support access", "/settings/support-access"], ["GST invoices", "/settings/billing/invoices", ["tax invoice", "GST"]],
  ["Families", "/families", ["household", "group"]], ["Import clients", "/clients/import", ["upload", "CSV", "Excel"]],
  ["Client segments", "/clients/segments", ["tags", "groups"]], ["Team hierarchy", "/settings/hierarchy", ["branches", "RM", "sub-broker"]],
  ["Roles and permissions", "/settings/roles", ["access", "rights"]], ["Policies and deposits", "/holdings", ["insurance", "FD", "fixed deposit"]],
  ["Risk profiles", "/risk", ["risk profile", "questionnaire"]], ["Model portfolios", "/risk/models"],
  ["Compliance reports", "/reports/compliance", ["SEBI", "AMFI"]], ["Corrections", "/corrections", ["merge", "fix", "transfer"]],
  ["WhatsApp & SMS", "/engage/whatsapp", ["WhatsApp", "SMS", "text message"]],
  ["Statements and schedules", "/reports/schedules", ["PDF", "statement", "email reports"]],
  ["Payouts", "/business/payouts", ["sub-broker", "commission", "incentive", "TDS"]],
  ["Payout rules", "/settings/payout-rules"],
];

const CLIENT_PAGES: readonly Page[] = [
  ["Alerts", "/my/alerts"], ["Requests", "/my/requests"], ["Ask for a call back", "/my/requests"], ["My data", "/my/data"],
  ["Privacy", "/my/privacy"], ["Documents", "/my/documents"], ["Insurance and deposits", "/my/assets", ["policy", "FD"]],
  ["Risk profile", "/my/risk-profile", ["questionnaire"]],
  ["SIPs", "/my/sips"], ["Tax", "/my/tax", ["capital gains", "Schedule 112A"]],
  ["Profile", "/my/profile", ["KYC", "nominee", "bank account"]], ["Statements", "/my/statements", ["PDF", "download"]],
];

const ADMIN_PAGES: readonly Page[] = [["Plans", "/admin/plans"], ["Approvals", "/admin/approvals", ["sign-ups", "applications"]], ["Invoices", "/admin/invoices"]];

let openPalette: () => void = () => {};
/** Opens the search box from anywhere (the search buttons call this). */
export const openCommand = () => openPalette();

export function CommandPalette({ me, nav }: { me: Me; nav: NavItem[] }) {
  const [open, setOpen] = useState(false);
  const router = useRouter();
  const signOut = useSignOut();
  const { resolved, setTheme } = useTheme();
  const office = !!me && me.role !== "client" && me.role !== "owner";
  const { data: clients = [] } = useClientOptions();
  const { data: rights } = useHierarchyMe(office);
  // the section pages for this role, less any the nav above already lists under the same name,
  // and, for an office login with limited rights, less those in menus it may not open
  const pages = (office ? OFFICE_PAGES : me.role === "client" ? CLIENT_PAGES : ADMIN_PAGES).filter(([label, href]) => {
    if (nav.some((n) => n.href === href && n.label === label)) return false;
    const menu = office ? menuForPath(href.split("?")[0]) : null;
    return !menu || canSeeMenu(rights, menu);
  });

  useEffect(() => {
    openPalette = () => setOpen(true);
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setOpen((o) => !o);
      }
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const go = (href: string) => {
    setOpen(false);
    router.push(href);
  };
  const item = "flex cursor-pointer items-center gap-3 rounded-xl px-3 py-2.5 text-sm aria-selected:bg-brand/10 aria-selected:text-brand";

  if (typeof document === "undefined") return null;
  return createPortal(
    <AnimatePresence>
      {open && (
        <div className="fixed inset-0 z-[60]">
          <motion.div className="absolute inset-0 bg-slate-950/45 backdrop-blur-[2px]" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} onClick={() => setOpen(false)} />
          <motion.div
            className="absolute inset-x-0 top-0 mx-auto w-full max-w-xl p-0 sm:top-[12vh] sm:px-4"
            initial={{ opacity: 0, y: -12, scale: 0.98 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: -8, scale: 0.98 }}
            transition={{ duration: 0.18, ease: tokens.easeOut }}
          >
            <Command label="Search" className="overflow-hidden rounded-b-3xl border border-line bg-surface shadow-pop sm:rounded-2xl" loop>
              <div className="flex items-center gap-2 border-b border-line px-4 pt-[env(safe-area-inset-top)]">
                <Search size={18} className="text-muted" />
                <Command.Input autoFocus placeholder={office ? "Search clients, reports, settings…" : "Search pages…"} className="h-14 flex-1 bg-transparent text-[16px] outline-none placeholder:text-muted focus-visible:outline-none" />
                <button onClick={() => setOpen(false)} className="rounded-lg border border-line px-2 py-1 text-xs text-muted">Esc</button>
              </div>
              <Command.List className="max-h-[60dvh] overflow-y-auto overscroll-contain p-2">
                <Command.Empty className="px-3 py-8 text-center text-sm text-muted">No match.</Command.Empty>
                {office && canSeeMenu(rights, "clients") && clients.length > 0 && (
                  <Command.Group heading="Clients" className="[&_[cmdk-group-heading]]:px-3 [&_[cmdk-group-heading]]:py-1.5 [&_[cmdk-group-heading]]:text-xs [&_[cmdk-group-heading]]:text-muted">
                    {clients.map((c) => (
                      <Command.Item key={c.id} value={`${c.name} ${c.pan ?? ""} client`} onSelect={() => go(`/clients/${c.id}`)} className={item}>
                        <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-brand/10 text-xs font-semibold text-brand">
                          {c.name.split(" ").map((w) => w[0]).slice(0, 2).join("")}
                        </span>
                        <span className="flex-1 truncate">{c.name}</span>
                        <span className="text-xs text-muted">{c.pan}</span>
                      </Command.Item>
                    ))}
                  </Command.Group>
                )}
                <Command.Group heading="Go to" className="[&_[cmdk-group-heading]]:px-3 [&_[cmdk-group-heading]]:py-1.5 [&_[cmdk-group-heading]]:text-xs [&_[cmdk-group-heading]]:text-muted">
                  {nav.map(({ href, label, icon: Icon }) => (
                    <Command.Item key={href} value={`${label} page`} onSelect={() => go(href)} className={item}>
                      <Icon size={16} /> <span className="flex-1">{label}</span> <CornerDownLeft size={13} className="text-muted opacity-0 [[aria-selected=true]_&]:opacity-100" />
                    </Command.Item>
                  ))}
                  {pages.map(([label, href, keywords]) => (
                    <Command.Item key={`${label} ${href}`} value={`${label} ${href}`} keywords={keywords ? [...keywords] : undefined} onSelect={() => go(href)} className={item}>
                      <span className="w-4" /> <span className="flex-1">{label}</span>
                    </Command.Item>
                  ))}
                </Command.Group>
                <Command.Group heading="Actions" className="[&_[cmdk-group-heading]]:px-3 [&_[cmdk-group-heading]]:py-1.5 [&_[cmdk-group-heading]]:text-xs [&_[cmdk-group-heading]]:text-muted">
                  <Command.Item value="dark light theme mode" onSelect={() => setTheme(resolved === "dark" ? "light" : "dark")} className={item}>
                    {resolved === "dark" ? <Sun size={16} /> : <Moon size={16} />} Switch to {resolved === "dark" ? "light" : "dark"} mode
                  </Command.Item>
                  {office && canSeeMenu(rights, "clients") && (
                    <Command.Item value="add new client" onSelect={() => go("/clients?new=1")} className={item}>
                      <User size={16} /> Add a client
                    </Command.Item>
                  )}
                  <Command.Item value="sign out log out" onSelect={signOut} className={item}>
                    <LogOut size={16} /> Sign out
                  </Command.Item>
                </Command.Group>
              </Command.List>
            </Command>
          </motion.div>
        </div>
      )}
    </AnimatePresence>,
    document.body,
  );
}
