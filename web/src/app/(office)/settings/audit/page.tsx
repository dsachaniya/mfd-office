"use client";

import { Empty, PageHeader } from "@/components/ui";
import { useIsPartner } from "../shared";
import { AuditLog } from "./audit-log";

export default function AuditPage() {
  const partner = useIsPartner();
  return (
    <>
      <PageHeader
        title="Audit log"
        hint="Every change made in the office and every sign-in: who, when and from where. Nobody can edit or remove it; events are kept for at least a year."
      />
      {partner ? <AuditLog base="/audit" /> : <Empty>Only a partner can see the audit log.</Empty>}
    </>
  );
}
