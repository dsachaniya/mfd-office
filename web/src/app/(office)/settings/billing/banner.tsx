"use client";

import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { api } from "@/lib/api";

type Status = { billed: boolean; state: "full" | "warning" | "read_only"; reason: string; read_only: boolean; banner: string | null; plan: string | null };

/**
 * The billing banner for the shell, above the page: a failed payment, a trial about to end or ended,
 * a cancelled plan, or a read-only account. Renders nothing when all is well.
 *
 *   <BillingBanner office />   in the office shell (links to Settings, Billing)
 *   <BillingBanner />          in the investor shell (a plain line, no billing details)
 */
export function BillingBanner({ office = false }: { office?: boolean }) {
  const { data } = useQuery({
    queryKey: ["billing-status"],
    queryFn: () => api.get<Status>("/billing/status"),
    staleTime: 60_000,
    refetchInterval: 5 * 60_000,
  });
  if (!data?.banner) return null;
  const tone = data.read_only
    ? "border-loss/25 bg-loss/8 text-loss"
    : "border-amber-500/25 bg-amber-500/10 text-amber-800 dark:text-amber-200";
  return (
    <div role="status" className={`no-print mb-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2.5 text-sm ${tone}`}>
      <span className="min-w-0">{data.banner}</span>
      {office && (
        <Link href="/settings/billing" className="shrink-0 font-medium underline underline-offset-2">
          Open Billing
        </Link>
      )}
    </div>
  );
}
