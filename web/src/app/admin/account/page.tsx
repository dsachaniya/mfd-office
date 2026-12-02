"use client";

import { PasswordForm } from "@/components/account/password";
import { Sessions } from "@/components/account/sessions";
import { TwoFactor } from "@/components/account/two-factor";
import { PageHeader } from "@/components/ui";
import { useMe } from "@/lib/session";

/** The platform owner's own account: password, two-step verification and where they are signed in. */
export default function AdminAccount() {
  const { data: me } = useMe();
  return (
    <>
      <PageHeader title="Account" hint={me ? `Signed in as ${me.email}` : undefined} />
      <div className="grid items-start gap-4 lg:grid-cols-2">
        <div className="space-y-4">
          <PasswordForm className="w-full" />
          <TwoFactor className="w-full" />
        </div>
        <Sessions className="w-full" />
      </div>
    </>
  );
}
