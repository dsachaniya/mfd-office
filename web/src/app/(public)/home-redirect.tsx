"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { homeFor, type Me } from "@/lib/session";

/**
 * Sends a signed-in visitor at / on to their home. It asks the API with plain fetch, not `api`,
 * because `api` sends anyone who is signed out to /login, and a visitor should stay on the home page.
 */
export function HomeRedirect() {
  const router = useRouter();
  const client = useQueryClient();
  useEffect(() => {
    const known = client.getQueryData<Me>(["me"]);
    if (known) {
      router.replace(homeFor(known.role));
      return;
    }
    const ctl = new AbortController();
    fetch("/api/auth/me", { credentials: "include", signal: ctl.signal })
      .then((res) => (res.ok ? (res.json() as Promise<Me>) : null))
      .then((me) => {
        if (!me?.role) return;
        client.setQueryData(["me"], me);
        router.replace(homeFor(me.role));
      })
      .catch(() => {});
    return () => ctl.abort();
  }, [client, router]);
  return null;
}
