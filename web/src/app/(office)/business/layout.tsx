"use client";

import { SubNav } from "@/components/ui";

const PAGES = [
  { href: "/business/summary", label: "Summary" },
  { href: "/business/sip-book", label: "SIP book" },
  { href: "/business/aum-growth", label: "AUM growth" },
  { href: "/business/aum-breakup", label: "AUM breakup" },
  { href: "/business/statistics", label: "Business statistics" },
  { href: "/business/targets", label: "Targets" },
  { href: "/business/brokerage", label: "Brokerage" },
  { href: "/business/payouts", label: "Payouts" },
  { href: "/business/broker-change", label: "Change of broker" },
  { href: "/business/opportunities", label: "Opportunities" },
];

export default function BusinessLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <SubNav items={PAGES} />
      {children}
    </>
  );
}
