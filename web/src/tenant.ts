/**
 * Server-side helpers for white-label hosts, shared by proxy.ts, app/manifest.ts and the /p/[slug] layout.
 * Server only: they call the API directly at API_ORIGIN (the same variable next.config.ts reads).
 */

export const API_ORIGIN = process.env.API_ORIGIN ?? "http://localhost:8020";

// A production server without API_ORIGIN reaches for the API on its own localhost, which in a container
// is nothing: firm hosts, /p/<slug> branding and the manifest then fall back silently. Say so once.
if (process.env.NODE_ENV === "production" && !process.env.API_ORIGIN && typeof window === "undefined") {
  const flag = globalThis as typeof globalThis & { __mfdApiOriginWarned?: boolean };
  if (!flag.__mfdApiOriginWarned) {
    flag.__mfdApiOriginWarned = true;
    console.warn(`API_ORIGIN is not set: tenant lookups fall back to ${API_ORIGIN}. Set it on the web server (docker-compose.prod.yml sets http://api:8000).`);
  }
}

/** Request header the proxy sets to the firm a request belongs to (an incoming one is always dropped). */
export const FIRM_HEADER = "x-mfd-firm-slug";
export const SLUG = /^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$/;
export const HEX = /^#[0-9a-fA-F]{6}$/;

export type TenantBrand = {
  slug?: string | null;
  name: string;
  tagline: string | null;
  brand_color: string;
  logo: string | null;
};

/** The host the browser asked for, lower case, without the port. */
export function requestHost(headers: Headers): string {
  const forwarded = (headers.get("x-forwarded-host") ?? "").split(",")[0].trim();
  const host = forwarded || headers.get("host") || "";
  return host.toLowerCase().replace(/:\d+$/, "").replace(/\.$/, "");
}

function hostOf(url: string | undefined): string | null {
  if (!url) return null;
  try {
    return new URL(url).hostname.toLowerCase();
  } catch {
    return null;
  }
}

/** The platform's own names (never a firm's): localhost, NEXT_PUBLIC_SITE_URL's host and PLATFORM_HOSTS (comma list). */
export function isPlatformHost(host: string): boolean {
  if (!host || host === "localhost" || host === "127.0.0.1" || host === "[::1]" || /^\d+\.\d+\.\d+\.\d+$/.test(host)) return true;
  const own = new Set(
    [hostOf(process.env.NEXT_PUBLIC_SITE_URL), ...(process.env.PLATFORM_HOSTS ?? "").split(",").map((h) => h.trim().toLowerCase())].filter(
      (h): h is string => !!h,
    ),
  );
  return own.has(host);
}

async function getJson<T>(path: string, init?: RequestInit & { next?: { revalidate?: number } }): Promise<T | null> {
  try {
    const res = await fetch(`${API_ORIGIN}/api${path}`, { ...init, signal: AbortSignal.timeout(2000) });
    return res.ok ? ((await res.json()) as T) : null;
  } catch {
    return null;
  }
}

/** The firm whose verified domain (or <slug>.<platform domain>) this is, or null. Not cached here. */
export function brandByHost(host: string): Promise<TenantBrand | null> {
  return getJson<TenantBrand>(`/public/brand-by-host?host=${encodeURIComponent(host)}`, { cache: "no-store" });
}

/** What a firm shows on its sign-in page; cached for a minute by Next. */
export function brandBySlug(slug: string): Promise<TenantBrand | null> {
  if (!SLUG.test(slug)) return Promise.resolve(null);
  return getJson<TenantBrand>(`/public/brand/${encodeURIComponent(slug)}`, { next: { revalidate: 60 } });
}

export function iconUrl(slug: string): string {
  return `/api/public/brand-icon?slug=${encodeURIComponent(slug)}`;
}

const LOGO_FILE = /^\/api\/public\/logos\/\d+$/;
const LOGO_DATA = /^data:(image\/(?:png|jpeg|webp));base64,/;

/**
 * The firm's logo as an app icon, or null when it has none we can serve. The branding page keeps a
 * logo as a file (/api/public/logos/<id>, same origin, served as the image itself); a logo not yet
 * moved out of the database is a data: URL, served as an image by /api/public/brand-icon.
 */
export function brandIcon(brand: Pick<TenantBrand, "logo">, slug: string): { src: string; type?: string } | null {
  const logo = brand.logo ?? "";
  if (LOGO_FILE.test(logo)) return { src: logo };
  const type = logo.match(LOGO_DATA)?.[1];
  return type ? { src: iconUrl(slug), type } : null;
}
