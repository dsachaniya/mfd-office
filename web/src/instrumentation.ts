import * as Sentry from "@sentry/nextjs";
import { scrubBreadcrumb, scrubEvent } from "./sentry-scrub";

/**
 * Error reporting for the web server (server rendering, route handlers, the /api proxy).
 * Off unless SENTRY_DSN (or NEXT_PUBLIC_SENTRY_DSN) is set; events are scrubbed of personal data first.
 */
export async function register() {
  const dsn = process.env.SENTRY_DSN || process.env.NEXT_PUBLIC_SENTRY_DSN;
  if (!dsn) return;
  if (process.env.NEXT_RUNTIME !== "nodejs" && process.env.NEXT_RUNTIME !== "edge") return;
  Sentry.init({
    dsn,
    environment: process.env.SENTRY_ENVIRONMENT || process.env.NEXT_PUBLIC_SENTRY_ENVIRONMENT || "development",
    release: process.env.SENTRY_RELEASE || undefined,
    tracesSampleRate: Number(process.env.SENTRY_TRACES_SAMPLE_RATE ?? 0) || 0,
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
}

/** Errors thrown while rendering or in a route handler. A no-op while Sentry is off. */
export const onRequestError = Sentry.captureRequestError;
