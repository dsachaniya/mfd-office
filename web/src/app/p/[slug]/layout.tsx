import type { Metadata } from "next";
import { brandBySlug, brandIcon, HEX } from "@/tenant";

type Props = { params: Promise<{ slug: string }> };

/** The tab title, icon and installed-app name of an agent's sign-in (/p/<slug>, or / on their own domain). */
export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const { slug } = await params;
  const brand = await brandBySlug(slug.toLowerCase());
  if (!brand) return { title: "Sign in", robots: { index: false, follow: false } };
  const icon = brandIcon(brand, slug.toLowerCase())?.src;
  return {
    title: brand.name,
    description: brand.tagline ?? `Sign in to see your investments with ${brand.name}.`,
    applicationName: brand.name,
    appleWebApp: { capable: true, title: brand.name, statusBarStyle: "default" },
    manifest: `/manifest.webmanifest?slug=${encodeURIComponent(slug.toLowerCase())}`,
    icons: icon ? { icon, apple: icon } : undefined,
    robots: { index: false, follow: false },
  };
}

/**
 * Paints the firm's colour from the server, so the page never shows the colour another firm's
 * visitor left in this browser before the sign-in page sets its own.
 */
export default async function BrandedLayout({ children, params }: Props & { children: React.ReactNode }) {
  const { slug } = await params;
  const brand = await brandBySlug(slug.toLowerCase());
  const colour = brand && HEX.test(brand.brand_color) ? brand.brand_color.toLowerCase() : null;
  return (
    <>
      {colour && <style>{`:root{--brand-base:${colour} !important}`}</style>}
      {children}
    </>
  );
}
