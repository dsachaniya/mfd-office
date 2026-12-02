"use client";

import Link from "next/link";
import { useState } from "react";
import { Button, PageHeader } from "@/components/ui";
import { WealthView } from "@/components/wealth-view";
import { MemberSwitch, useFamily } from "../portfolio/members";

export default function AllMyMoney() {
  const { members } = useFamily();
  const [member, setMember] = useState<number | null>(null);
  return (
    <>
      <PageHeader title="All my money" hint="Everything you own in one picture, whichever platform holds it.">
        <MemberSwitch members={members} value={member} onChange={setMember} />
        <Link href="/my/import"><Button variant="primary">Add holdings</Button></Link>
      </PageHeader>
      <WealthView who={member ? { client_id: member } : {}} showClient={!member && members.length > 1} />
    </>
  );
}
