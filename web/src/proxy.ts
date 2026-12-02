import { type NextRequest, NextResponse } from "next/server";
import { brandByHost, FIRM_HEADER, isPlatformHost, requestHost, SLUG } from "./tenant";

/**
 * Runs before every page (not /api or static files).
 *
 * 1. A firm's own domain (verified in Settings, Branding) or <slug>.<platform domain>: the host is
 *    looked up at /api/public/brand-by-host (kept for a minute per host). Its / and /login show the
 *    firm's sign-in (/p/<slug>, which sends the slug with the login so only that firm's people get in),
 *    /forgot carries the firm, another firm's /p/<slug> and the owner's /admin go to /, and the slug
 *    goes to the pages in the x-mfd-firm-slug request header (app/manifest.ts reads it).
 * 2. A cookie gate: every page not listed in PUBLIC (so /admin, the office sections, /my, /onboarding
 *    and any section added later) needs the session cookie, or the browser is sent to /login before any
 *    of the page is served. It only checks the cookie is there; the API checks the session itself on
 *    every call.
 * 3. /manifest.webmanifest?slug=<slug> (the /p/<slug> pages link it) gets that firm's app name and icon.
 */

const SESSION_COOKIES = ["mfd_session", "__Host-mfd_session"];
// The first path segments anyone may open signed out. Everything else (/admin, every office section,
// /my, /onboarding and any section added later) needs the session cookie: private unless listed here.
const PUBLIC = new Set([
  "", // the home page; on a firm's own host, its sign-in
  "login", "p", "forgot", "reset", "invite", "verify", "signup", "status", "unsubscribe", "embed",
  // app/(public): the platform's own pages
  "pricing", "terms", "privacy", "security", "contact", "dpa", "grievance", "refunds", "delivery",
  // files Next serves from app/
  "manifest.webmanifest", "robots.txt", "sitemap.xml", "favicon.ico", "_next", ".well-known",
]);

type Cached = { slug: string | null; until: number };
const cache = new Map<string, Cached>();
const FOUND_MS = 60_000;
const MISSING_MS = 60_000;
const MAX_ENTRIES = 2000;

async function firmSlugFor(host: string): Promise<string | null> {
  if (isPlatformHost(host)) return null;
  const now = Date.now();
  const hit = cache.get(host);
  if (hit && hit.until > now) return hit.slug;
  const brand = await brandByHost(host);
  const slug = brand?.slug && SLUG.test(brand.slug) ? brand.slug : null;
  if (cache.size >= MAX_ENTRIES) cache.clear();
  cache.set(host, { slug, until: now + (slug ? FOUND_MS : MISSING_MS) });
  return slug;
}

function isPrivate(pathname: string): boolean {
  const first = pathname.split("/")[1] ?? "";
  return !PUBLIC.has(first);
}

function hasSession(req: NextRequest): boolean {
  return SESSION_COOKIES.some((name) => !!req.cookies.get(name)?.value);
}

/** A path in this app, for a rewrite (served here, whatever the host). */
function to(req: NextRequest, pathname: string, search = ""): URL {
  const url = req.nextUrl.clone();
  url.pathname = pathname;
  url.search = search;
  return url;
}

/** A redirect on the host the browser used: behind Caddy, req.nextUrl can name the server's own address. */
function away(req: NextRequest, pathname: string): NextResponse {
  const host = (req.headers.get("x-forwarded-host") ?? "").split(",")[0].trim() || req.headers.get("host");
  const proto = (req.headers.get("x-forwarded-proto") ?? "").split(",")[0].trim() || req.nextUrl.protocol.replace(/:$/, "");
  if (!host || !/^[a-z0-9.\-[\]:]+$/i.test(host)) return NextResponse.redirect(to(req, pathname));
  return NextResponse.redirect(new URL(pathname, `${proto === "https" ? "https" : "http"}://${host}`));
}

export async function proxy(req: NextRequest) {
  const { pathname, searchParams } = req.nextUrl;
  const headers = new Headers(req.headers);
  headers.delete(FIRM_HEADER); // only this proxy says which firm a request is for
  const slug = await firmSlugFor(requestHost(req.headers));
  const pass = () => NextResponse.next({ request: { headers } });

  if (slug) {
    headers.set(FIRM_HEADER, slug);
    if (pathname === "/admin" || pathname.startsWith("/admin/")) return away(req, "/");
    if (pathname.startsWith("/p/")) {
      const other = pathname.split("/")[2];
      if (other && other !== slug) return away(req, "/");
    }
  }

  if (isPrivate(pathname) && !hasSession(req)) return away(req, "/login");

  if (slug) {
    if (pathname === "/" || pathname === "/login") return NextResponse.rewrite(to(req, `/p/${slug}`), { request: { headers } });
    if (pathname === "/forgot" && !searchParams.get("firm")) {
      return NextResponse.rewrite(to(req, "/forgot", `?firm=${encodeURIComponent(slug)}`), { request: { headers } });
    }
    return pass();
  }

  if (pathname === "/manifest.webmanifest") {
    const asked = (searchParams.get("slug") ?? "").toLowerCase();
    if (SLUG.test(asked)) headers.set(FIRM_HEADER, asked);
  }
  return pass();
}

export const config = {
  // pages and the manifest; never /api (the rewrite to the API), Next's own files or static files
  matcher: ["/((?!api/|_next/static|_next/image|favicon\\.ico|robots\\.txt|sitemap\\.xml|.*\\.(?:png|jpg|jpeg|svg|webp|ico|css|js|map|txt)$).*)"],
};
