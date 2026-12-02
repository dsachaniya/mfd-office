"use client";

import { ReportScopeProvider } from "@/components/report-scope";
import { SubNav } from "@/components/ui";

const REPORTS = [
  { href: "/reports/valuation", label: "Valuation" },
  { href: "/reports/sips", label: "SIP / STP / SWP" },
  { href: "/reports/maturity", label: "Maturity" },
  { href: "/reports/capital-gains", label: "Capital gains" },
  { href: "/reports/notional-gains", label: "Notional gains" },
  { href: "/reports/tax-package", label: "Tax package" },
  { href: "/reports/profit-loss", label: "Profit & loss folios" },
  { href: "/reports/transactions", label: "Transactions" },
  { href: "/reports/net-worth", label: "Net worth" },
  { href: "/reports/compliance", label: "Compliance" },
  { href: "/reports/schedules", label: "Statements" },
];

export default function ReportsLayout({ children }: { children: React.ReactNode }) {
  return (
    <ReportScopeProvider>
      <SubNav items={REPORTS} />
      {children}
    </ReportScopeProvider>
  );
}
