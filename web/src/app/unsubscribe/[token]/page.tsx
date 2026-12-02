"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { MailX, MailCheck } from "lucide-react";
import { useParams } from "next/navigation";
import { Button, Empty, ErrorNote, Loading } from "@/components/ui";
import { api } from "@/lib/api";

type State = { firm: string; brand_color: string | null; address: string; unsubscribed: boolean };

const HEX = /^#[0-9a-f]{6}$/i;

/** The page an unsubscribe link in a firm's marketing email opens. No sign-in. */
export default function Unsubscribe() {
  const { token } = useParams<{ token: string }>();
  const client = useQueryClient();
  const key = ["unsubscribe", token];
  const path = `/mail/unsubscribe/${encodeURIComponent(token)}`;
  const { data, isLoading, isError } = useQuery({ queryKey: key, queryFn: () => api.get<State>(path), retry: false });
  const change = useMutation({
    mutationFn: (undo: boolean) => api.post<State>(undo ? `${path}/undo` : path),
    onSuccess: (next) => client.setQueryData(key, next),
  });

  if (isLoading) return <Loading />;
  if (isError || !data)
    return (
      <main className="mx-auto max-w-md px-4 py-16">
        <Empty>This unsubscribe link is not valid. Use the link at the foot of the most recent email you received.</Empty>
      </main>
    );

  const brand = data.brand_color && HEX.test(data.brand_color) ? data.brand_color : undefined;
  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-start px-4 py-16 sm:items-center">
      <section className="w-full overflow-hidden rounded-2xl border border-line bg-surface shadow-card">
        <div className="h-1.5 bg-brand" style={brand ? { backgroundColor: brand } : undefined} />
        <div className="p-6">
          <div className="mb-4 flex items-center gap-2 text-sm text-muted">
            {data.unsubscribed ? <MailX size={18} /> : <MailCheck size={18} />}
            <span className="truncate">{data.firm}</span>
          </div>
          <ErrorNote error={change.error} />
          {data.unsubscribed ? (
            <>
              <h1 className="text-lg font-semibold tracking-tight">You are unsubscribed</h1>
              <p className="mt-2 text-sm leading-relaxed text-muted">
                {data.address} will get no more newsletters, greetings or campaigns from {data.firm}. Statements, reminders about your
                investments and other account emails will still reach you.
              </p>
              <Button className="mt-5" disabled={change.isPending} onClick={() => change.mutate(true)}>
                Subscribe again
              </Button>
            </>
          ) : (
            <>
              <h1 className="text-lg font-semibold tracking-tight">Unsubscribe from {data.firm}&apos;s emails?</h1>
              <p className="mt-2 text-sm leading-relaxed text-muted">
                {data.address} will stop getting newsletters, greetings and campaigns. Statements, reminders about your investments and other
                account emails will still reach you.
              </p>
              <Button variant="primary" className="mt-5" disabled={change.isPending} onClick={() => change.mutate(false)}>
                {change.isPending ? "Unsubscribing…" : "Unsubscribe"}
              </Button>
            </>
          )}
        </div>
      </section>
    </main>
  );
}
