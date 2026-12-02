"use client";

import { useQuery } from "@tanstack/react-query";
import {
  Bell, ChevronRight, FileText, FileUp, FolderLock, Gauge, Mail, MessageSquare, Phone, PlusCircle, Receipt, Repeat, Shield,
  Umbrella, UserRound,
} from "lucide-react";
import Link from "next/link";
import { Donut, SplitBar, Trend } from "@/components/charts";
import { Hero, HeroFigures, QuickActions } from "@/components/hero";
import { FundedBar, type Goal, ProgressBadge } from "@/components/goal-views";
import { Badge, Card, Empty, ErrorNote, Loading } from "@/components/ui";
import { HealthTeaser } from "@/components/health";
import { useWealth } from "@/components/wealth-view";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, monthLabel, pct } from "@/lib/format";
import { useFamily } from "./portfolio/members";

type Summary = {
  as_on: string; cost: number; value: number; gain: number; abs_return: number | null; xirr: number | null;
  holdings: number; clients: number; sip_count: number; sip_monthly: number; by_category: { name: string; value: number }[];
};
type HistoryPoint = { date: string; aum: number; net: number };
type Sip = { id: number; client: string | null; scheme: string; amount: number; frequency: string; day: number; end_date: string | null };
/** GET /me/home: the adviser, counts for the bell and requests, and what is missing from the profile. */
export type MyHome = {
  firm: { name: string; tagline: string | null; contact_email: string | null; phone: string | null; address: string | null };
  adviser: { arn: string; holder_name: string; euin: string | null; valid_till: string | null; expired: boolean; disclosure: string } | null;
  alerts: { open: number; critical: number };
  requests_open: number;
  sips: { active: number; paused: number; ceased: number; bounced_90d: number };
  otp_fetch: "off" | "practice" | "live";
  show_otp_fetch: boolean;
  kyc_status: string | null;
  to_check: { key: string; text: string; href: string }[];
  family: boolean;
};

export default function MyOverviewPage() {
  const { me, members } = useFamily();
  const summary = useQuery({ queryKey: ["my", "summary"], queryFn: () => api.get<Summary>("/portfolio/summary") });
  const history = useQuery({ queryKey: ["my", "history"], queryFn: () => api.get<HistoryPoint[]>("/portfolio/history", { months: 12 }) });
  const sips = useQuery({ queryKey: ["my", "sips"], queryFn: () => api.get<Sip[]>("/portfolio/sips", { kind: "SIP", status: "active" }) });
  const goals = useQuery({ queryKey: ["goals", "mine"], queryFn: () => api.get<Goal[]>("/goals") });
  const wealth = useWealth({});
  const home = useQuery({ queryKey: ["my", "home"], queryFn: () => api.get<MyHome>("/me/home") });

  if (summary.isLoading || wealth.isLoading) return <Loading />;
  if (summary.error || !summary.data) return <ErrorNote error={summary.error ?? "No data"} />;
  const s = summary.data;
  const w = wealth.data;
  const family = members.length > 1;
  const live = (goals.data ?? []).filter((g) => g.status !== "dropped");
  const sipRows = sips.data ?? [];
  const h = home.data;

  return (
    <>
      <Hero
        eyebrow={me ? `Hello, ${me.name.split(" ")[0]}${family ? ` · ${members.length} family members` : ""}` : undefined}
        label="Net worth"
        value={inrShort(w?.net_worth ?? s.value)}
        delta={s.gain ? { text: `${inrShort(Math.abs(s.gain))} gain on funds`, positive: s.gain >= 0 } : null}
        deltaLabel={s.xirr != null ? `${pct(s.xirr)} a year` : undefined}
        trend={(history.data ?? []).map((h) => h.aum)}
      >
        <HeroFigures
          items={[
            { label: "Mutual funds", value: inrShort(s.value), sub: `${s.holdings} holdings` },
            { label: "Invested", value: inrShort(s.cost), sub: "in what you hold now" },
            { label: "Other assets", value: inrShort(w?.other_assets ?? 0), sub: w?.liabilities ? `Loans ${inrShort(w.liabilities)}` : "Stocks, deposits…" },
            { label: "Monthly SIPs", value: inr(s.sip_monthly), sub: `${s.sip_count} running` },
          ]}
        />
      </Hero>

      <QuickActions
        items={[
          { href: "/my/sips", label: "SIPs", icon: Repeat },
          { href: "/my/tax", label: "Tax", icon: Receipt },
          { href: "/my/profile", label: "Profile", icon: UserRound },
          // the practice (simulated) OTP fetch stays on Add holdings, where it says so; home offers only a real one
          h?.show_otp_fetch ? { href: "/my/import#otp", label: "Fetch with OTP", icon: FileUp } : { href: "/my/import", label: "Add holdings", icon: PlusCircle },
        ]}
      />

      {h && (h.alerts.open > 0 || h.sips.bounced_90d > 0 || h.to_check.length > 0) && (
        <Card title="Worth a look" className="mb-5 lg:mb-6">
          <ul className="divide-y divide-line">
            {h.alerts.open > 0 && (
              <AttentionRow href="/my/alerts" icon={Bell} text={`${h.alerts.open} open alert${h.alerts.open === 1 ? "" : "s"}${h.alerts.critical ? `, ${h.alerts.critical} urgent` : ""}`} badge={h.alerts.critical ? "Urgent" : undefined} />
            )}
            {h.sips.bounced_90d > 0 && (
              <AttentionRow href="/my/sips#bounced" icon={Repeat} text={`${h.sips.bounced_90d} SIP instalment${h.sips.bounced_90d === 1 ? "" : "s"} bounced in the last 90 days`} />
            )}
            {h.to_check.map((g) => (
              <AttentionRow key={g.key} href={g.href} icon={UserRound} text={g.text} />
            ))}
          </ul>
        </Card>
      )}

      <HealthTeaser />

      {w && w.by_platform.length > 0 && (
        <Card title="Where your money is held" action={<Link href="/my/wealth" className="text-brand">See all</Link>} className="mb-5 lg:mb-6">
          <SplitBar data={w.by_platform} />
        </Card>
      )}

      <div className="mb-5 grid gap-4 lg:grid-cols-5">
        <Card title="Mutual funds, last 12 months" className="lg:col-span-3">
          {history.isLoading ? <Loading /> : history.error ? <ErrorNote error={history.error} /> : (
            <Trend data={(history.data ?? []).map((h) => ({ ...h, month: monthLabel(h.date) }))} x="month" series={[{ key: "aum", label: "Value" }]} />
          )}
        </Card>
        <Card title="By kind of asset" className="lg:col-span-2" action={<Link href="/my/wealth" className="text-brand">Details</Link>}>
          <Donut data={w?.by_asset_class ?? s.by_category} />
        </Card>
      </div>

      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="Goals" action={<Link href="/my/goals" className="text-brand">All goals</Link>}>
          {goals.isLoading ? <Loading /> : goals.error ? <ErrorNote error={goals.error} /> : live.length === 0 ? (
            <Empty>
              No goals yet. <Link href="/my/goals" className="text-brand">Add one</Link> to see how far your investments take you.
            </Empty>
          ) : (
            <ul className="space-y-3">
              {live.slice(0, 5).map((g) => (
                <li key={g.id}>
                  <Link href={`/my/goals/${g.id}`} className="block hover:text-brand">
                    <span className="flex items-center justify-between gap-2 text-sm">
                      <span className="min-w-0 truncate font-medium">
                        {g.name} <span className="text-xs font-normal text-muted">· {g.target_year}</span>
                      </span>
                      <span className="flex shrink-0 items-center gap-2">
                        <span className="num text-xs text-muted">{pct(g.analysis.funded_pct, 0)} of {inrShort(g.analysis.future_cost)}</span>
                        <ProgressBadge progress={g.progress} />
                      </span>
                    </span>
                    <FundedBar pct={g.analysis.funded_pct} className="mt-1.5" />
                  </Link>
                </li>
              ))}
            </ul>
          )}
        </Card>
        <Card title={`Running SIPs (${sipRows.length})`} action={<Link href="/my/sips" className="text-brand">All SIPs</Link>}>
          {sips.isLoading ? <Loading /> : sips.error ? <ErrorNote error={sips.error} /> : sipRows.length === 0 ? (
            <Empty>No SIP is running.</Empty>
          ) : (
            <ul>
              {sipRows.slice(0, 6).map((x) => (
                <li key={x.id} className="flex items-center justify-between gap-3 border-b border-line py-2 text-sm last:border-0">
                  <span className="min-w-0">
                    <span className="block truncate">{x.scheme}</span>
                    <span className="text-xs text-muted">
                      {family && x.client ? `${x.client} · ` : ""}{x.frequency}, day {x.day}{x.end_date ? ` · until ${fmtDate(x.end_date)}` : ""}
                    </span>
                  </span>
                  <span className="num shrink-0 font-medium">{inr(x.amount)}</span>
                </li>
              ))}
              {sipRows.length > 6 && <li className="pt-2 text-xs text-muted">and {sipRows.length - 6} more</li>}
              <li className="flex justify-between border-t border-line pt-2 text-sm font-semibold">
                <span>Total</span>
                <span className="num">{inr(sipRows.reduce((a, x) => a + x.amount, 0))}</span>
              </li>
            </ul>
          )}
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        {me && (
          <Card title="Your distributor">
            <div className="space-y-3 text-sm">
              <div>
                <div className="font-semibold text-brand">{me.firm.name}</div>
                {me.firm.tagline && <div className="text-xs text-muted">{me.firm.tagline}</div>}
              </div>
              <div className="flex flex-wrap gap-x-4 gap-y-2">
                {me.firm.contact_email && (
                  <a href={`mailto:${me.firm.contact_email}`} className="inline-flex min-w-0 items-center gap-1.5 break-all hover:text-brand">
                    <Mail size={14} className="shrink-0" /> {me.firm.contact_email}
                  </a>
                )}
                {me.firm.phone && (
                  <a href={`tel:${me.firm.phone.replace(/\s/g, "")}`} className="inline-flex items-center gap-1.5 hover:text-brand">
                    <Phone size={14} /> {me.firm.phone}
                  </a>
                )}
                {!me.firm.contact_email && !me.firm.phone && <span className="text-muted">Contact details have not been added yet.</span>}
              </div>
              {h?.adviser && (
                <div className="rounded-xl bg-surface-2 px-3 py-2.5">
                  <div className="flex flex-wrap items-center gap-2 text-xs">
                    <span className="font-medium">{h.adviser.arn}</span>
                    {h.adviser.euin && <span className="text-muted">EUIN {h.adviser.euin}</span>}
                    {h.adviser.valid_till && <span className="text-muted">valid till {fmtDate(h.adviser.valid_till)}</span>}
                    {h.adviser.expired && <Badge tone="amber">Renewal due</Badge>}
                  </div>
                  <p className="mt-1.5 text-xs leading-relaxed text-muted">{h.adviser.disclosure}</p>
                </div>
              )}
            </div>
          </Card>
        )}
        <Card title="Your account">
          <ul className="grid grid-cols-1 gap-1 sm:grid-cols-2">
            {ACCOUNT_LINKS.map((l) => (
              <li key={l.href}>
                <Link href={l.href} className="flex items-center gap-2.5 rounded-xl px-2 py-2 text-sm hover:bg-surface-2">
                  <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-brand/10 text-brand"><l.icon size={16} /></span>
                  <span className="min-w-0 flex-1 truncate">{l.label}</span>
                  {l.href === "/my/requests" && (h?.requests_open ?? 0) > 0 && <span className="num text-xs text-muted">{h?.requests_open} open</span>}
                </Link>
              </li>
            ))}
          </ul>
        </Card>
      </div>
    </>
  );
}

const ACCOUNT_LINKS: { href: string; label: string; icon: React.ComponentType<{ size?: number }> }[] = [
  { href: "/my/profile", label: "Profile, KYC and nominees", icon: UserRound },
  { href: "/my/requests", label: "Requests", icon: MessageSquare },
  { href: "/my/documents", label: "Documents", icon: FolderLock },
  { href: "/my/assets", label: "Insurance and deposits", icon: Umbrella },
  { href: "/my/risk-profile", label: "Risk profile", icon: Gauge },
  { href: "/my/transactions", label: "Transactions", icon: FileText },
  { href: "/my/privacy", label: "Privacy", icon: Shield },
  { href: "/my/data", label: "My data", icon: FolderLock },
  { href: "/my/account", label: "Password and sign-in", icon: Shield },
];

function AttentionRow({ href, icon: Icon, text, badge }: { href: string; icon: React.ComponentType<{ size?: number }>; text: string; badge?: string }) {
  return (
    <li>
      <Link href={href} className="flex items-center gap-3 py-2.5 text-sm hover:text-brand">
        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-amber-500/10 text-amber-700 dark:text-amber-300"><Icon size={16} /></span>
        <span className="min-w-0 flex-1">{text}</span>
        {badge && <Badge tone="red">{badge}</Badge>}
        <ChevronRight size={16} className="shrink-0 text-muted" />
      </Link>
    </li>
  );
}
