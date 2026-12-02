import type { MetadataRoute } from "next";
import { PUBLIC_PAGES, SITE_URL } from "@/lib/legal";

/** The public pages: home, pricing and the legal pages. Firms' own pages are left out. */
export default function sitemap(): MetadataRoute.Sitemap {
  return PUBLIC_PAGES.map((page) => ({
    url: `${SITE_URL}${page.href === "/" ? "" : page.href}`,
    changeFrequency: page.href === "/" || page.href === "/pricing" ? "weekly" : "monthly",
    priority: page.href === "/" ? 1 : page.href === "/pricing" ? 0.8 : 0.4,
  }));
}
