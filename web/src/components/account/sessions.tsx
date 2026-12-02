"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Laptop, Smartphone } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { Badge, Button, Card, ErrorNote, Modal, Skeleton } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";

export type SessionRow = {
  id: number; device: string; user_agent: string | null; ip: string | null; created_at: string; last_seen_at: string;
  expires_at: string; two_step: boolean; current: boolean;
};

function ago(iso: string): string {
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60_000);
  if (mins < 2) return "Active now";
  if (mins < 60) return `${mins} minutes ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours} ${hours === 1 ? "hour" : "hours"} ago`;
  return fmtDate(iso);
}

const isPhone = (device: string) => /iPhone|Android|App/.test(device);

/** Where this account is signed in, with a way to sign each one out. */
export function Sessions({ className }: { className?: string }) {
  const client = useQueryClient();
  const router = useRouter();
  const [confirmAll, setConfirmAll] = useState(false);
  const { data, isLoading, error } = useQuery({
    queryKey: ["auth", "sessions"],
    queryFn: () => api.get<SessionRow[]>("/auth/sessions"),
    refetchInterval: 60_000,
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["auth", "sessions"] });
  const remove = useMutation({ meta: { toast: "Signed out" }, mutationFn: (id: number) => api.del(`/auth/sessions/${id}`), onSuccess: refresh });
  const others = useMutation({
    meta: { toast: "Other devices signed out" },
    mutationFn: () => api.post("/auth/sessions/sign-out-others"),
    onSuccess: refresh,
  });
  const everywhere = useMutation({
    mutationFn: () => api.post("/auth/sign-out-everywhere"),
    onSuccess: () => {
      client.clear();
      router.replace("/login");
    },
  });
  const otherCount = data?.filter((s) => !s.current).length ?? 0;

  return (
    <Card
      title="Where you are signed in"
      className={className ?? "max-w-xl"}
      action={otherCount > 0 && <Button small onClick={() => others.mutate()} disabled={others.isPending}>Sign out other devices</Button>}
    >
      <ErrorNote error={error ?? remove.error ?? others.error ?? everywhere.error} />
      {isLoading ? (
        <Skeleton className="h-24" />
      ) : (
        <ul className="divide-y divide-line">
          {data?.map((s) => {
            const Icon = isPhone(s.device) ? Smartphone : Laptop;
            return (
              <li key={s.id} className="flex items-center gap-3 py-3 first:pt-0 last:pb-0">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-surface-2 text-muted"><Icon size={18} /></span>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                    {s.device}
                    {s.current && <Badge tone="green">This device</Badge>}
                  </div>
                  <div className="truncate text-xs text-muted">
                    {s.current ? "Active now" : ago(s.last_seen_at)}
                    {s.ip && ` · ${s.ip}`}
                    {` · signed in ${fmtDate(s.created_at)}`}
                  </div>
                </div>
                {!s.current && (
                  <Button small variant="ghost" onClick={() => remove.mutate(s.id)} disabled={remove.isPending}>Sign out</Button>
                )}
              </li>
            );
          })}
        </ul>
      )}
      <div className="mt-4 border-t border-line pt-4">
        <Button small variant="danger" onClick={() => setConfirmAll(true)}>Sign out everywhere</Button>
        <p className="mt-2 text-xs text-muted">You are signed out after a while with no activity, and every device is signed out when your password changes.</p>
      </div>
      <Modal title="Sign out everywhere?" open={confirmAll} onClose={() => setConfirmAll(false)}>
        <p className="text-sm">Every device signed in to your account, this one included, will be signed out. You will need your password to sign in again.</p>
        <div className="mt-4 flex justify-end gap-2">
          <Button onClick={() => setConfirmAll(false)}>Cancel</Button>
          <Button variant="danger" onClick={() => everywhere.mutate()} disabled={everywhere.isPending}>Sign out everywhere</Button>
        </div>
      </Modal>
    </Card>
  );
}
