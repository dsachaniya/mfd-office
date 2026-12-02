"use client";

import { AlertTriangle } from "lucide-react";
import Link from "next/link";
import { useEffect } from "react";
import { Button } from "@/components/ui";

/**
 * A page broke while drawing. The message is kept short and plain; the code (`digest`) lets support match
 * the server log. Try again re-fetches the page; anything else goes home.
 */
export default function ErrorPage({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);
  const digest = error instanceof Error && "digest" in error ? String((error as Error & { digest?: string }).digest ?? "") : "";

  return (
    <main className="flex min-h-[70dvh] items-center justify-center px-4 py-12">
      <div role="alert" className="w-full max-w-md rounded-2xl border border-line bg-surface p-8 text-center shadow-card">
        <span className="mx-auto mb-5 flex size-12 items-center justify-center rounded-2xl bg-loss/10 text-loss">
          <AlertTriangle size={22} />
        </span>
        <h1 className="text-xl font-semibold text-ink">Something went wrong on this page</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">
          Your data is safe. Try again, and if it keeps happening, tell us what you were doing
          {digest ? " and quote the code below" : ""}.
        </p>
        {digest && <p className="mt-3 font-mono text-xs text-muted">Code {digest}</p>}
        <div className="mt-6 flex flex-col gap-2 sm:flex-row sm:justify-center">
          <Button variant="primary" onClick={() => retry()}>
            Try again
          </Button>
          <Link
            href="/"
            className="inline-flex h-11 items-center justify-center rounded-xl border border-line bg-surface px-4 text-sm font-medium hover:border-brand/40 hover:bg-surface-2 lg:h-9"
          >
            Go to my home page
          </Link>
        </div>
      </div>
    </main>
  );
}
