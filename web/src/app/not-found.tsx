import { Compass } from "lucide-react";
import Link from "next/link";

export const metadata = { title: "Page not found · MFD Office" };

/** Any address the app does not have. Outside the shell, so it works signed in or not. */
export default function NotFound() {
  return (
    <main className="flex min-h-dvh items-center justify-center bg-canvas px-4 py-12">
      <div className="w-full max-w-md rounded-2xl border border-line bg-surface p-8 text-center shadow-card">
        <span className="mx-auto mb-5 flex size-12 items-center justify-center rounded-2xl bg-brand/10 text-brand">
          <Compass size={22} />
        </span>
        <p className="text-xs font-medium uppercase tracking-wide text-muted">404</p>
        <h1 className="mt-1 text-xl font-semibold text-ink">This page does not exist</h1>
        <p className="mt-2 text-sm leading-relaxed text-muted">
          The link may be old or mistyped. Everything you can open is in the menu once you are signed in.
        </p>
        <div className="mt-6 flex flex-col gap-2 sm:flex-row sm:justify-center">
          <Link
            href="/"
            className="inline-flex h-11 items-center justify-center rounded-xl bg-brand px-4 text-sm font-medium text-white shadow-sm shadow-brand/20 hover:brightness-110 lg:h-9"
          >
            Go to my home page
          </Link>
          <Link
            href="/login"
            className="inline-flex h-11 items-center justify-center rounded-xl border border-line bg-surface px-4 text-sm font-medium hover:border-brand/40 hover:bg-surface-2 lg:h-9"
          >
            Sign in
          </Link>
        </div>
      </div>
    </main>
  );
}
