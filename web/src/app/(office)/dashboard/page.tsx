"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { Bars, Donut, Trend } from "@/components/charts";
import { ExpiringDocuments } from "@/components/client-documents";
import { FileText, Sparkles, Upload, UserPlus } from "lucide-react";
import { Hero, HeroFigures, QuickActions } from "@/components/hero";
import { Card, ErrorNote, Loading } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, inr, inrShort, monthLabel, pct, tone } from "@/lib/format";
import { OFFICE_NAV } from "@/components/shell";
import { allowsMenu, canSeeMenu, menuForPath, useArn, useHierarchyMe } from "@/lib/session";

type Slice = { name: string; value: number };
type Dashboard = {
  aum: number; cost: number; gain: number; xirr: number | null;
  clients: number; investors: number; folios: number; sip_count: number; sip_monthly: number;
  flows_30d: { lumpsum: number; sip: number; redemption: number; net: number };
  by_category: Slice[]; by_amc: Slice[];
  top_clients: { client_id: number; client: string; value: number }[];
  history: { date: string; aum: number; inflow: number; outflow: number; net: number }[];
  occasions: { client_id: number; client: string; kind: string; date: string }[];
  sips_ending: { id: number; client_id: number; client: string; scheme: string; amount: number; end_date: string }[];
  held_elsewhere: number; held_elsewhere_clients: number;
};

export default function DashboardPage() {
  const { arnId } = useArn();
  const router = useRouter();
  // every office login lands here (homeFor); one whose role has no Dashboard goes to the first page it may open
  const { data: rights } = useHierarchyMe();
  const allowed = allowsMenu(rights, "dashboard");
  useEffect(() => {
    if (!rights || allowed) return;
    const first = OFFICE_NAV.find((n) => {
      const menu = menuForPath(n.href);
      return n.href !== "/dashboard" && (!menu || canSeeMenu(rights, menu));
    });
    router.replace(first?.href ?? "/calculators");
  }, [rights, allowed, router]);
  const { data, error, isLoading } = useQuery({
    queryKey: ["dashboard", arnId],
    queryFn: () => api.get<Dashboard>("/dashboard", { arn_id: arnId }),
    enabled: allowed,
  });
  if (!allowed || isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const history = data.history.map((h) => ({ ...h, month: monthLabel(h.date) }));

  return (
    <>
      <Hero
        eyebrow={`${data.clients} clients · ${arnId ? "one ARN" : "all ARNs"}`}
        label="Assets under management"
        value={inrShort(data.aum)}
        delta={data.gain ? { text: `${inrShort(Math.abs(data.gain))} unrealised`, positive: data.gain >= 0 } : null}
        deltaLabel={data.xirr != null ? `XIRR ${pct(data.xirr)}` : undefined}
        trend={data.history.map((h) => h.aum)}
      >
        <HeroFigures
          items={[
            { label: "Monthly SIP book", value: inrShort(data.sip_monthly), sub: `${data.sip_count} running SIPs` },
            { label: "Net sales, 30 days", value: inrShort(data.flows_30d.net), sub: `SIP ${inrShort(data.flows_30d.sip)}` },
            { label: "Invested", value: inrShort(data.cost), sub: `${data.folios} folios` },
            { label: "Held elsewhere", value: inrShort(data.held_elsewhere), sub: `${data.held_elsewhere_clients} clients` },
          ]}
        />
      </Hero>
      <QuickActions
        items={[
          { href: "/clients?new=1", label: "Add client", icon: UserPlus },
          { href: "/rta", label: "Upload RTA file", icon: Upload },
          { href: "/reports/valuation", label: "Valuation report", icon: FileText },
          { href: "/business/opportunities", label: "Opportunities", icon: Sparkles },
        ]}
      />

      <div className="mb-5 grid gap-4 lg:grid-cols-3">
        <Card title="AUM, last 12 months" className="lg:col-span-2">
          <Trend data={history} x="month" series={[{ key: "aum", label: "AUM" }]} />
        </Card>
        <Card title="Last 30 days" action={<Link href="/business/statistics" className="text-xs text-brand">Statistics</Link>}>
          <dl className="space-y-3 text-sm">
            {[
              ["Lumpsum purchases", data.flows_30d.lumpsum],
              ["SIP instalments", data.flows_30d.sip],
              ["Redemptions", data.flows_30d.redemption ? -data.flows_30d.redemption : 0],
            ].map(([label, value]) => (
              <div key={label as string} className="flex justify-between">
                <dt className="text-muted">{label}</dt>
                <dd className="num">{inr(value as number)}</dd>
              </div>
            ))}
            <div className="flex justify-between border-t border-line pt-3 font-semibold">
              <dt>Net sales</dt>
              <dd className={`num ${tone(data.flows_30d.net)}`}>{inr(data.flows_30d.net)}</dd>
            </div>
          </dl>
          <p className="mt-3 text-xs text-muted">Funds bought through you only{arnId ? ", in this ARN" : ""}. Funds held elsewhere and CAS statements are left out.</p>
        </Card>
      </div>

      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="AUM by asset class">
          <Donut data={data.by_category} />
        </Card>
        <Card title="AUM by fund house" action={<Link href="/business/aum-breakup" className="text-xs text-brand">See all</Link>}>
          <Donut data={data.by_amc} />
        </Card>
      </div>

      <div className="mb-5 grid gap-4 lg:grid-cols-2">
        <Card title="Net sales by month">
          <Bars data={history.slice(1)} x="month" series={[{ key: "inflow", label: "Money in" }, { key: "outflow", label: "Money out", color: "#b91c1c" }]} />
        </Card>
        <Card title="Largest clients" action={<Link href="/clients" className="text-xs text-brand">All clients</Link>}>
          <ul className="divide-y divide-line text-sm">
            {data.top_clients.map((c) => (
              <li key={c.client_id} className="flex justify-between py-2">
                <Link href={`/clients/${c.client_id}`} className="hover:text-brand">{c.client}</Link>
                <span className="num">{inrShort(c.value)}</span>
              </li>
            ))}
          </ul>
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="Birthdays and anniversaries, next 14 days" action={<Link href="/engage/greetings" className="text-xs text-brand">Greetings</Link>}>
          {data.occasions.length ? (
            <ul className="divide-y divide-line text-sm">
              {data.occasions.map((o) => (
                <li key={`${o.client_id}-${o.kind}`} className="flex justify-between py-2">
                  <Link href={`/clients/${o.client_id}`} className="hover:text-brand">{o.client}</Link>
                  <span className="text-muted">{o.kind} · {fmtDate(o.date).slice(0, 6)}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted">None in the next fortnight.</p>
          )}
        </Card>
        <Card title="SIPs ending within 60 days" action={<Link href="/business/sip-book" className="text-xs text-brand">SIP book</Link>}>
          {data.sips_ending.length ? (
            <ul className="divide-y divide-line text-sm">
              {data.sips_ending.map((s) => (
                <li key={s.id} className="py-2">
                  <div className="flex justify-between">
                    <Link href={`/clients/${s.client_id}`} className="hover:text-brand">{s.client}</Link>
                    <span className="num">{inr(s.amount)}</span>
                  </div>
                  <div className="truncate text-xs text-muted">{s.scheme} · ends {fmtDate(s.end_date)}</div>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted">No SIP is about to end.</p>
          )}
        </Card>
        <ExpiringDocuments />
        <Card title="Held outside your firm">
          <div className="num text-2xl font-semibold">{inrShort(data.held_elsewhere)}</div>
          <p className="mt-1 text-sm text-muted">
            in mutual funds that {data.held_elsewhere_clients} of your clients hold elsewhere and have added to their own view. It is not part of your AUM.
          </p>
        </Card>
      </div>
    </>
  );
}
