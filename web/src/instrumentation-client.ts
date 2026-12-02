import * as Sentry from "@sentry/nextjs";
import { scrubBreadcrumb, scrubEvent } from "./sentry-scrub";

// Error reporting in the browser. Off unless NEXT_PUBLIC_SENTRY_DSN is set at build time.
// No session replay; events are scrubbed of PANs, account numbers, emails and cookies first.
const dsn = process.env.NEXT_PUBLIC_SENTRY_DSN;

if (dsn) {
  try {
    Sentry.init({
      dsn,
      environment: process.env.NEXT_PUBLIC_SENTRY_ENVIRONMENT || "development",
      release: process.env.NEXT_PUBLIC_SENTRY_RELEASE || undefined,
      tracesSampleRate: Number(process.env.NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE ?? 0) || 0,
      // no local variables in stack frames: they can hold investor names, addresses and folios
      dataCollection: {
        userInfo: false,
        cookies: false,
        urlQueryParams: false,
        httpBodies: [],
        databaseQueryData: false,
        stackFrameVariables: false,
      },
      beforeSend: (event) => scrubEvent(event),
      beforeSendTransaction: (event) => scrubEvent(event),
      beforeBreadcrumb: (crumb) => scrubBreadcrumb(crumb),
    });
  } catch {
    // monitoring must never stop the app from starting
  }
}

/** Marks the start of each App Router navigation for tracing (a no-op while Sentry is off). */
export const onRouterTransitionStart = Sentry.captureRouterTransitionStart;
