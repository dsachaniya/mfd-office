"use client";

import { SubNav } from "@/components/ui";

const SETTINGS = [
  { href: "/settings/profile", label: "Firm profile" },
  { href: "/settings/branding", label: "Branding" },
  { href: "/settings/arns", label: "ARNs" },
  { href: "/settings/team", label: "Team" },
  { href: "/settings/hierarchy", label: "Team hierarchy" },
  { href: "/settings/payout-rules", label: "Payout rules" },
  { href: "/settings/roles", label: "Roles" },
  { href: "/settings/alerts", label: "Alerts" },
  { href: "/settings/investor-logins", label: "Investor logins" },
  { href: "/settings/billing", label: "Billing", exact: true },
  { href: "/settings/billing/invoices", label: "GST invoices" },
  { href: "/settings/audit", label: "Audit log" },
  { href: "/settings/privacy", label: "Privacy and consent" },
  { href: "/settings/data", label: "Data and closure" },
  { href: "/settings/password", label: "My password" },
  { href: "/settings/security", label: "Security" },
  { href: "/settings/support-access", label: "Support access" },
];

export default function SettingsLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <SubNav items={SETTINGS} />
      {children}
    </>
  );
}
