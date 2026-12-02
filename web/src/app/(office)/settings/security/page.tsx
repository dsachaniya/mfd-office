"use client";

import { Sessions } from "@/components/account/sessions";
import { TwoFactor } from "@/components/account/two-factor";
import { PageHeader } from "@/components/ui";
import { useMe } from "@/lib/session";

/** The signed-in team member's own two-step verification and sign-ins. */
export default function SecurityPage() {
  const { data: me } = useMe();
  return (
    <>
      <PageHeader title="Security" hint={me ? `Signed in as ${me.email}` : undefined} />
      <div className="space-y-4">
        <TwoFactor />
        <Sessions />
      </div>
    </>
  );
}
