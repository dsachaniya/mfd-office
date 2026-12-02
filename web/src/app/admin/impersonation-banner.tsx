"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { Eye } from "lucide-react";
import { Button } from "@/components/ui";
import { api } from "@/lib/api";

type Status =
  | { active: false; ended?: boolean }
  | { active: true; read_only: boolean; impersonator: string | null; as_user: string | null; firm: string | null; firm_id: number; started_at: string; ends_at: string; reason: string | null };

function time(d: string): string {
  return new Date(d).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });
}

/**
 * The strip across the top of the office while the platform owner looks at it through support
 * access. Renders nothing for an ordinary sign-in. Mount it once at the top of the office shell.
 */
export function ImpersonationBanner() {
  const { data } = useQuery({
    queryKey: ["impersonation"],
    queryFn: () => api.get<Status>("/impersonation/status"),
    staleTime: 60_000,
    refetchInterval: 60_000, // notices the end of the session (time up, or the firm ended access)
    refetchOnWindowFocus: false,
  });
  const end = useMutation({
    mutationFn: () => api.post<{ back_to_console: boolean; firm_id: number }>("/impersonation/end"),
    onSuccess: (r) => { window.location.href = r.back_to_console ? `/admin/agents/${r.firm_id}` : "/login"; },
  });
  if (data && !data.active && data.ended)
    return (
      <div role="status" className="sticky top-0 z-40 flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-amber-500/30 bg-amber-500/15 px-4 py-2 text-sm text-amber-900 dark:text-amber-100">
        <Eye size={16} className="shrink-0" />
        <span className="min-w-0 flex-1">Your support session has ended.</span>
        <Button small onClick={() => end.mutate()} disabled={end.isPending}>Back to the console</Button>
      </div>
    );
  if (!data?.active) return null;
  return (
    <div role="status" className="sticky top-0 z-40 flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-amber-500/30 bg-amber-500/15 px-4 py-2 text-sm text-amber-900 dark:text-amber-100">
      <Eye size={16} className="shrink-0" />
      <span className="min-w-0 flex-1">
        Support access: {data.impersonator ?? "Support"} is viewing {data.firm ?? "this office"} as {data.as_user}
        {data.read_only ? ", view only" : ", changes allowed"}, until {time(data.ends_at)}. Every page is recorded.
      </span>
      <Button small onClick={() => end.mutate()} disabled={end.isPending}>End support session</Button>
    </div>
  );
}
