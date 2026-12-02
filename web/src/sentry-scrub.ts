/**
 * Removes personal data from a Sentry event before it leaves the browser or the web server:
 * PANs, email addresses, account, card, Aadhaar and phone numbers, cookies, authorisation headers
 * and anything named like a secret. Only the user's id is kept. The API scrubs its own events the
 * same way (api/app/observability.py).
 */

import type { Event } from "@sentry/nextjs";

// Boundaries are letters and digits, not \b or \w, so a PAN or number joined by "_" (CAMS_ABCDE1234F_2024.pdf,
// acct_123456789012) is still found, and so is a number ending a sentence ("account 123456789012.").
const PAN = /(?<![A-Za-z0-9])[A-Za-z]{5}[0-9]{4}[A-Za-z](?![A-Za-z0-9])/g;
const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/g;
const AADHAAR = /(?<![A-Za-z0-9])\d{4}[ -]\d{4}[ -]\d{4}(?![A-Za-z0-9])/g;
// Indian mobile numbers written with a country code or spaces: +91 98765 43210, 98765 43210
const MOBILE = /(?<![A-Za-z0-9.])(?:\+?91[ -]?)?[6-9]\d{4}[ -]?\d{5}(?!\.?\d)(?![A-Za-z0-9])/g;
// bank accounts, cards, phone numbers: 9 to 18 digits standing on their own (not the digits of a decimal)
const LONG_NUMBER = /(?<![A-Za-z0-9.])\d{9,18}(?!\.?\d)(?![A-Za-z0-9])/g;
const COOKIE_PAIR = /\b(mfd_session|session|token)=[^;\s&]+/gi;

const SECRET_KEY =
  /pass(word|wd|phrase|code)?|pwd|(?<![a-z])otp|totp|secret|token|api[_-]?key|private[_-]?key|authori[sz]ation|cookie|csrf|captcha|cvv|mpin|^pin$|credential|signature|session/i;
const PII_KEY =
  /(^|_)pan(_|$|no|number)|account[_-]?(no|num|number)$|acc(t)?[_-]?(no|num|number)|^iban$|aadhaa?r|bank[_-]?ac|e-?mail|phone|mobile|^ip(_address)?$|x-forwarded-for|x-real-ip/i;
const KEEP = new Set([
  "event_id", "trace_id", "span_id", "parent_span_id", "release", "dist", "sdk", "platform", "timestamp",
  "start_timestamp", "level", "logger", "environment", "server_name", "request_id", "firm_id", "user_id",
]);
const REMOVED = "[removed]";

export function scrubText(text: string): string {
  return text
    .replace(PAN, "[PAN]")
    .replace(EMAIL, "[email]")
    .replace(AADHAAR, "[number]")
    .replace(MOBILE, "[number]")
    .replace(LONG_NUMBER, "[number]")
    .replace(COOKIE_PAIR, (_m, name: string) => `${name}=[removed]`);
}

export function scrub<T>(value: T, key?: string, depth = 0): T {
  if (key !== undefined && !KEEP.has(key) && (SECRET_KEY.test(key) || PII_KEY.test(key))) {
    return (value == null ? value : REMOVED) as T;
  }
  if (depth > 12) return "…" as T;
  if (typeof value === "string") return (key !== undefined && KEEP.has(key) ? value : scrubText(value)) as T;
  if (Array.isArray(value)) return value.map((v) => scrub(v, undefined, depth + 1)) as T;
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) out[k] = scrub(v, k, depth + 1);
    return out as T;
  }
  return value;
}

/** Sentry's `beforeSend` (and `beforeSendTransaction`). */
export function scrubEvent<E extends Event>(event: E): E {
  if (event.request) {
    delete event.request.cookies;
    if (event.request.headers) {
      event.request.headers = Object.fromEntries(
        Object.entries(event.request.headers).filter(([k]) => !SECRET_KEY.test(k) && !PII_KEY.test(k)),
      );
    }
  }
  const id = event.user?.id;
  event.user = id == null ? {} : { id: String(id) };
  return scrub(event);
}

export function scrubBreadcrumb<B>(crumb: B): B {
  return scrub(crumb);
}
