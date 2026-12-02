"use client";

import { Plus } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { Card, Empty, ErrorNote, Loading, PageHeader, Stat, StatGrid, Button, Tabs } from "@/components/ui";
import { fmtDate, inr, inrShort } from "@/lib/format";
import { MemberSwitch, useFamily } from "../portfolio/members";
import { type Holding, HoldingForm, HoldingsTable, UpcomingList, useBook } from "./kit";

type Group = "all" | "insurance" | "deposits" | "savings" | "other";
const GROUPS: { value: Group; label: string; kinds: Holding["kind"][] }[] = [
  { value: "all", label: "All", kinds: [] },
  { value: "insurance", label: "Insurance", kinds: ["insurance"] },
  { value: "deposits", label: "Deposits and bonds", kinds: ["fd", "rd", "bond", "small_savings"] },
  { value: "savings", label: "PPF, EPF and NPS", kinds: ["ppf", "epf", "nps"] },
  { value: "other", label: "Gold, property and shares", kinds: ["gold", "real_estate", "shares", "other"] },
];

export default function MyAssets() {
  const { members } = useFamily();
  const [member, setMember] = useState<number | null>(null);
  const [group, setGroup] = useState<Group>("all");
  const [adding, setAdding] = useState(false);
  const { data, error, isLoading } = useBook({ client_id: member, days: 90 });

  const header = (
    <PageHeader title="Insurance and deposits" hint="Policies, deposits, small savings and everything else outside mutual funds, with the dates that matter.">
      <MemberSwitch members={members} value={member} onChange={setMember} />
      <Button variant="primary" onClick={() => setAdding(true)}>
        <Plus size={16} /> Add
      </Button>
    </PageHeader>
  );
  const form = <HoldingForm open={adding} onClose={() => setAdding(false)} holding={null} clientId={member} />;

  if (isLoading) return <>{header}<Loading /></>;
  if (error || !data) return <>{header}<ErrorNote error={error ?? "No data"} /></>;
  const t = data.totals;
  const kinds = GROUPS.find((g) => g.value === group)!.kinds;
  const rows = kinds.length ? data.items.filter((h) => kinds.includes(h.kind)) : data.items;
  const showClient = !member && members.length > 1;

  return (
    <>
      {header}
      <StatGrid>
        <Stat label="Worth today" value={inrShort(t.value)} sub={`${t.count} holding${t.count === 1 ? "" : "s"}, counted in net worth`} />
        <Stat label="Premiums a year" value={inrShort(t.annual_premium)} sub={`${t.policies} polic${t.policies === 1 ? "y" : "ies"}`} />
        <Stat label="Life cover" value={inrShort(t.life_cover)} sub={t.health_cover ? `Health cover ${inrShort(t.health_cover)}` : "Sum assured"} />
        <Stat
          label="Due in 90 days"
          value={t.premiums_due + t.maturing}
          sub={t.premiums_overdue ? `${t.premiums_overdue} premium not marked paid` : t.maturing ? `${inr(t.maturing_value)} maturing` : "Premiums and maturities"}
          tone={t.premiums_overdue ? "text-amber-700 dark:text-amber-300" : undefined}
        />
      </StatGrid>

      {data.items.length === 0 ? (
        <Empty>
          <p>Add a policy, fixed deposit, PPF or anything else you own outside mutual funds.</p>
          <p>Deposits grow with their interest every day; premiums and maturities show up in your alerts.</p>
          <Button variant="primary" onClick={() => setAdding(true)}><Plus size={16} /> Add a holding</Button>
        </Empty>
      ) : (
        <div className="grid gap-4 xl:grid-cols-[1fr_340px]">
          <div className="min-w-0">
            <Tabs tabs={GROUPS.map(({ value, label }) => ({ value, label }))} value={group} onChange={setGroup} />
            <HoldingsTable rows={rows} today={data.today} showClient={showClient} exportName="my-other-holdings" empty="Nothing of this kind yet." />
            <p className="mt-3 text-xs text-muted">
              Deposit values are worked out from the rate and dates entered, as banks do (whole compounding periods, then simple
              interest for the days since); check them against your statement. Balances and prices are as you entered them.{" "}
              <Link href="/my/wealth" className="text-brand">See them in all my money</Link>.
            </p>
          </div>
          <Card title="Coming up">
            <UpcomingList items={data.upcoming} today={data.today} showClient={showClient} />
            <p className="mt-3 text-xs text-muted">Next 90 days, from {fmtDate(data.today)}.</p>
          </Card>
        </div>
      )}
      {form}
    </>
  );
}
