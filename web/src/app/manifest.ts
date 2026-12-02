import type { MetadataRoute } from "next";
import { headers } from "next/headers";
import { brandBySlug, brandIcon, FIRM_HEADER, HEX, isPlatformHost, requestHost, SLUG } from "@/tenant";

const DEFAULT_COLOUR = "#0f766e";

/**
 * The web app manifest (installing the app on a phone's home screen). On a firm's own domain, or
 * linked from its /p/<slug> page, it carries the firm's name, colour and logo; elsewhere the
 * platform's. proxy.ts puts the firm in the x-mfd-firm-slug request header.
 */
export default async function manifest(): Promise<MetadataRoute.Manifest> {
  const h = await headers();
  const slug = (h.get(FIRM_HEADER) ?? "").toLowerCase();
  const brand = SLUG.test(slug) ? await brandBySlug(slug) : null;

  if (!brand) {
    return {
      id: "/",
      name: "MFD Office",
      short_name: "MFD Office",
      description: "See where all your money is invested.",
      start_url: "/login",
      display: "standalone",
      background_color: "#f4f5f8",
      theme_color: DEFAULT_COLOUR,
      icons: [{ src: "/favicon.ico", sizes: "any", type: "image/x-icon" }],
    };
  }

  // on the firm's own domain the app opens on the investor's portfolio (the proxy sends a signed-out
  // visitor to the firm's sign-in); on the platform's host it opens on the firm's sign-in link
  const ownDomain = !isPlatformHost(requestHost(h));
  const start = ownDomain ? "/my" : `/p/${slug}`;
  const colour = HEX.test(brand.brand_color) ? brand.brand_color : DEFAULT_COLOUR;
  const short = brand.name.length > 12 ? brand.name.split(/\s+/)[0].slice(0, 12) : brand.name;
  const icon = brandIcon(brand, slug);

  return {
    id: start,
    name: brand.name,
    short_name: short,
    description: brand.tagline ?? `Your investments with ${brand.name}`,
    start_url: start,
    scope: "/",
    display: "standalone",
    background_color: "#f4f5f8",
    theme_color: colour,
    icons: icon
      ? [
          { src: icon.src, sizes: "any", ...(icon.type ? { type: icon.type } : {}), purpose: "any" },
          { src: "/favicon.ico", sizes: "any", type: "image/x-icon" },
        ]
      : [{ src: "/favicon.ico", sizes: "any", type: "image/x-icon" }],
  };
}
