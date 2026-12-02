"use client";

import { SubNav } from "@/components/ui";

const ENGAGE = [
  { href: "/engage/library", label: "Library" },
  { href: "/engage/greetings", label: "Greetings & reminders" },
  { href: "/engage/campaigns", label: "Campaigns" },
  { href: "/engage/delivery", label: "Delivery report" },
  { href: "/engage/whatsapp", label: "WhatsApp & SMS" },
  { href: "/engage/branded", label: "Branded material" },
];

export default function EngageLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <SubNav items={ENGAGE} />
      {children}
    </>
  );
}
