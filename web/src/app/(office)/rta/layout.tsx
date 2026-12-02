"use client";

import { SubNav } from "@/components/ui";

const RTA = [
  { href: "/rta", label: "Files", exact: true },
  { href: "/rta/inbox", label: "Mail inbox" },
  { href: "/rta/automation", label: "Mailback automation" },
  { href: "/rta/passwords", label: "Zip passwords" },
  { href: "/rta/scheme-mapping", label: "Scheme mapping" },
];

export default function RtaLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <SubNav items={RTA} />
      {children}
    </>
  );
}
