"use client";

import { useState } from "react";
import { ClientDocuments } from "@/components/client-documents";
import { Loading, PageHeader } from "@/components/ui";
import { MemberSwitch, useFamily } from "../portfolio/members";

export default function MyDocuments() {
  const { profile, members } = useFamily();
  const [member, setMember] = useState<number | null>(null);
  return (
    <>
      <PageHeader title="Documents" hint="Policy copies, KYC papers and statements your adviser shared with you, and the ones you added.">
        <MemberSwitch members={members} value={member} onChange={setMember} />
      </PageHeader>
      {profile ? <ClientDocuments investor members={members.map((m) => ({ id: m.id, name: m.name }))} memberId={member} /> : <Loading />}
    </>
  );
}
