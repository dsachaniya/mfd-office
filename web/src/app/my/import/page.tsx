"use client";

import { Loading, PageHeader } from "@/components/ui";
import { AddHoldings } from "@/components/wealth-view";
import { useFamily } from "../portfolio/members";

export default function AddHoldingsPage() {
  const { members } = useFamily();
  return (
    <>
      <PageHeader title="Add holdings" hint="Bring in what you hold outside your adviser, so the picture is complete. Your adviser can see what you add." />
      {members.length ? <AddHoldings members={members} who={{}} /> : <Loading />}
    </>
  );
}
