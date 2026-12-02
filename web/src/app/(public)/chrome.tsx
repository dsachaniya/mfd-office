"use client";

import clsx from "clsx";
import { Monitor, Moon, Sun } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { CONTACT_PAGE, DISCLAIMERS, ENTITY, LEGAL_PAGES, PRODUCT } from "@/lib/legal";
import { useTheme, type ThemeChoice } from "@/lib/theme";
import { defaultBrand } from "@/lib/tokens";

/** The product's own colour, whatever firm last signed in on this browser (the root script paints theirs). */
const OWN_BRAND = "[--brand:var(--brand-base)] dark:[--brand:color-mix(in_oklab,var(--brand-base)_78%,white)]";

export function Logo({ className }: { className?: string }) {
  return (
    <Link href="/" className={clsx("flex shrink-0 items-center gap-2 font-semibold tracking-tight", className)} aria-label={`${PRODUCT} home`}>
      <span aria-hidden className="flex size-8 items-center justify-center rounded-[10px] bg-brand-deep text-white shadow-sm shadow-brand/30">
        <svg viewBox="0 0 24 24" className="size-[18px]" fill="none" stroke="currentColor" strokeWidth={2.2} strokeLinecap="round" strokeLinejoin="round">
          <path d="M4 18V7l5 6 3-4 3 4 5-6v11" />
        </svg>
      </span>
      <span className="text-[15px]">{PRODUCT}</span>
    </Link>
  );
}

const NEXT_THEME: Record<ThemeChoice, ThemeChoice> = { system: "light", light: "dark", dark: "system" };
const THEME_LABEL: Record<ThemeChoice, string> = { system: "Theme: same as device", light: "Theme: light", dark: "Theme: dark" };

function ThemeButton() {
  const { choice, setTheme } = useTheme();
  const Icon = choice === "light" ? Sun : choice === "dark" ? Moon : Monitor;
  return (
    <button
      type="button"
      onClick={() => setTheme(NEXT_THEME[choice])}
      aria-label={`${THEME_LABEL[choice]}. Change theme`}
      title={THEME_LABEL[choice]}
      className="flex size-9 shrink-0 items-center justify-center rounded-xl text-muted transition-colors hover:bg-surface-2 hover:text-ink"
    >
      <Icon size={17} />
    </button>
  );
}

function NavLink({ href, children, className }: { href: string; children: React.ReactNode; className?: string }) {
  const path = usePathname();
  const on = path === href;
  return (
    <Link
      href={href}
      aria-current={on ? "page" : undefined}
      className={clsx("rounded-lg px-2.5 py-1.5 text-sm transition-colors hover:text-ink", on ? "font-medium text-ink" : "text-muted", className)}
    >
      {children}
    </Link>
  );
}

function SiteHeader() {
  return (
    <header className="sticky top-0 z-30 border-b border-line/70 bg-canvas/85 backdrop-blur-md">
      <div className="mx-auto flex h-14 max-w-6xl items-center gap-2 px-4 sm:h-16 sm:px-6">
        <Logo />
        <nav aria-label="Site" className="ml-auto flex items-center gap-0.5 sm:gap-1">
          <NavLink href="/pricing">Pricing</NavLink>
          <NavLink href="/security" className="max-sm:hidden">Security</NavLink>
          <ThemeButton />
          <Link
            href="/login"
            className="ml-1 inline-flex h-9 items-center rounded-xl border border-line bg-surface px-3.5 text-sm font-medium transition-colors hover:border-brand/40 hover:bg-surface-2"
          >
            Sign in
          </Link>
        </nav>
      </div>
    </header>
  );
}

function SiteFooter() {
  return (
    <footer className="mt-16 border-t border-line bg-surface/60 pb-[calc(var(--safe-bottom)+8px)] sm:mt-24">
      <div className="mx-auto grid max-w-6xl gap-10 px-4 py-10 sm:px-6 lg:grid-cols-[1.4fr_1fr_1fr]">
        <div className="space-y-3">
          <Logo />
          <p className="max-w-sm text-sm text-muted">
            Portfolio software for mutual fund distributors and their investors. Nothing is bought or sold here.
          </p>
          <p className="text-sm font-medium">{DISCLAIMERS.amfiRisk}</p>
        </div>
        <nav aria-label="Product" className="space-y-2.5 text-sm">
          <h2 className="text-xs font-semibold uppercase tracking-wider text-muted">Product</h2>
          <ul className="space-y-2">
            <li><Link className="hover:text-brand" href="/">Home</Link></li>
            <li><Link className="hover:text-brand" href="/pricing">Pricing</Link></li>
            <li><Link className="hover:text-brand" href="/security">Security</Link></li>
            <li><Link className="hover:text-brand" href="/status">System status</Link></li>
            <li><Link className="hover:text-brand" href={CONTACT_PAGE.href}>{CONTACT_PAGE.title}</Link></li>
            <li><Link className="hover:text-brand" href="/login">Sign in</Link></li>
          </ul>
        </nav>
        <nav aria-label="Legal" className="space-y-2.5 text-sm">
          <h2 className="text-xs font-semibold uppercase tracking-wider text-muted">Legal</h2>
          <ul className="space-y-2">
            {LEGAL_PAGES.filter((p) => p.href !== "/security").map((p) => (
              <li key={p.href}>
                <Link className="hover:text-brand" href={p.href}>{p.title}</Link>
              </li>
            ))}
          </ul>
        </nav>
      </div>
      <div className="mx-auto max-w-6xl space-y-2 border-t border-line px-4 py-6 text-xs leading-relaxed text-muted sm:px-6">
        <p>{DISCLAIMERS.platform}</p>
        <p>{DISCLAIMERS.distributor}</p>
        <p>
          © {new Date().getFullYear()} {ENTITY.legalName}. {ENTITY.address}. GSTIN {ENTITY.gstin}.
        </p>
        <p>
          Email {ENTITY.supportEmail} · Phone {ENTITY.phone} ·{" "}
          <Link href={CONTACT_PAGE.href} className="underline underline-offset-2 hover:text-ink">All contact details</Link>
        </p>
      </div>
    </footer>
  );
}

/** Header, footer and the product's own colour around every public page. */
export function PublicFrame({ children }: { children: React.ReactNode }) {
  return (
    <div className={clsx("flex min-h-dvh flex-col", OWN_BRAND)} style={{ "--brand-base": defaultBrand } as React.CSSProperties}>
      <SiteHeader />
      <main className="flex-1">{children}</main>
      <SiteFooter />
    </div>
  );
}
