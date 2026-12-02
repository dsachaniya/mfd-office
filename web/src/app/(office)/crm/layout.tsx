"use client";

import { SubNav } from "@/components/ui";

const CRM = [
  { href: "/crm", label: "Today", exact: true },
  { href: "/crm/leads", label: "Leads" },
  { href: "/crm/tasks", label: "Tasks" },
  { href: "/crm/requests", label: "Requests" },
];

export default function CrmLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <SubNav items={CRM} />
      {children}
    </>
  );
}
