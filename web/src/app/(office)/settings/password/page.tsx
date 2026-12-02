"use client";

import { PasswordForm } from "@/components/account/password";
import { PageHeader } from "@/components/ui";
import { useMe } from "@/lib/session";

export default function PasswordPage() {
  const { data: me } = useMe();
  return (
    <>
      <PageHeader title="My password" hint={me ? `Signed in as ${me.email}` : undefined} />
      <PasswordForm />
    </>
  );
}
