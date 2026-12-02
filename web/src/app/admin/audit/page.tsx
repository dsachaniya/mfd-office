"use client";

import { PageHeader } from "@/components/ui";
import { AuditLog } from "@/app/(office)/settings/audit/audit-log";

export default function AdminAuditPage() {
  return (
    <>
      <PageHeader
        title="Audit log"
        hint="Every change and sign-in on the platform, across all firms. Nobody can edit or remove it; events are kept for at least a year."
      />
      <AuditLog base="/admin/audit" />
    </>
  );
}
