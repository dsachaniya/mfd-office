import type { NextConfig } from "next";

// Where /api is sent. Read when the config loads: by `next dev` at start, and by `next build`,
// which fixes rewrites into the build. The Docker image is built with API_ORIGIN=http://api:8000;
// in production the proxy in front (Caddy, or the ALB) sends /api/* straight to the API anyway,
// so this rewrite only matters when the web server is reached directly. The running server needs
// API_ORIGIN as well: src/tenant.ts reads it on each request for white-label hosts and branding
// (web/Dockerfile and docker-compose.prod.yml set it on the container).
const API = process.env.API_ORIGIN ?? "http://localhost:8020";
const isDev = process.env.NODE_ENV !== "production";

// Branded pages a firm may put inside its own website (an <iframe>), e.g. /embed/<slug>/…:
// space-separated sources for frame-ancestors. Everything else may not be framed at all.
const EMBED_ANCESTORS = process.env.EMBED_FRAME_ANCESTORS ?? "https:";
// Optional: where browsers send CSP violation reports (a URL), and extra hosts the pages may
// call (e.g. an error-reporting service), space-separated.
const CSP_REPORT_URI = process.env.CSP_REPORT_URI ?? "";
const CSP_CONNECT_EXTRA = process.env.CSP_CONNECT_EXTRA ?? "";
// Browser error reports go to the Sentry DSN's host, so it is allowed to be called.
const SENTRY_ORIGIN = (() => {
  try {
    return process.env.NEXT_PUBLIC_SENTRY_DSN ? new URL(process.env.NEXT_PUBLIC_SENTRY_DSN).origin : "";
  } catch {
    return "";
  }
})();
const CONNECT_EXTRA = [SENTRY_ORIGIN, CSP_CONNECT_EXTRA].filter(Boolean).join(" ");
// Razorpay Checkout (Settings, Billing): its script, the payment frame it opens, and the calls it makes.
const RAZORPAY = {
  script: "https://checkout.razorpay.com",
  frame: "https://api.razorpay.com https://checkout.razorpay.com",
  connect: "https://api.razorpay.com https://lumberjack.razorpay.com",
};
// Cloudflare Turnstile (the bot check on sign-up): its script and the frame the check runs in.
const TURNSTILE = "https://challenges.cloudflare.com";

function csp(frameAncestors: string): string {
  const directives: Record<string, string> = {
    "default-src": "'self'",
    // Next inlines its bootstrap scripts and the theme script; nonces come later, when this leaves report-only
    "script-src": `'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ""} ${RAZORPAY.script} ${TURNSTILE}`,
    "style-src": "'self' 'unsafe-inline'",
    // firm logos are stored as data: URLs
    "img-src": "'self' data: blob:",
    "font-src": "'self' data:",
    "connect-src": `'self'${isDev ? " ws: wss:" : ""} ${RAZORPAY.connect}${CONNECT_EXTRA ? ` ${CONNECT_EXTRA}` : ""}`,
    "frame-src": `${RAZORPAY.frame} ${TURNSTILE}`,
    "worker-src": "'self' blob:",
    "object-src": "'none'",
    "base-uri": "'self'",
    "form-action": "'self'",
    "frame-ancestors": frameAncestors,
  };
  if (!isDev) directives["upgrade-insecure-requests"] = "";
  if (CSP_REPORT_URI) directives["report-uri"] = CSP_REPORT_URI;
  return Object.entries(directives)
    .map(([k, v]) => (v ? `${k} ${v}` : k))
    .join("; ");
}

const common = [
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  {
    key: "Permissions-Policy",
    // Razorpay Checkout asks for the Payment Request API from its own frame
    value: 'camera=(), microphone=(), geolocation=(), payment=(self "https://api.razorpay.com"), usb=(), serial=(), bluetooth=(), browsing-topics=()',
  },
  { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
  // browsers ignore HSTS over plain http, but keep it out of local development anyway
  ...(isDev ? [] : [{ key: "Strict-Transport-Security", value: "max-age=63072000; includeSubDomains" }]),
];

// The app is a signed-in workspace: every page is a client component that reads
// the API, so cache components and partial prefetching are left off.
const nextConfig: NextConfig = {
  // the Docker image runs .next/standalone/server.js on node, without node_modules
  output: "standalone",
  poweredByHeader: false,
  // the dev-only badge covered the phone tab bar and account button
  devIndicators: false,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
  // Section roots land on their first page; Opportunities moved from Reports to Business.
  async redirects() {
    return [
      { source: "/reports", destination: "/reports/valuation", permanent: false },
      { source: "/business", destination: "/business/summary", permanent: false },
      { source: "/reports/opportunities", destination: "/business/opportunities", permanent: false },
    ];
  },
  // Same-origin /api keeps the session cookie first-party.
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API}/api/:path*` }];
  },
  async headers() {
    return [
      {
        // every page except /embed/…: never inside a frame. frame-ancestors is enforced
        // (report-only cannot enforce it); the rest of the policy is report-only for now.
        source: "/:path((?!embed(?:/|$)).*)",
        headers: [
          ...common,
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Content-Security-Policy", value: "frame-ancestors 'none'" },
          { key: "Content-Security-Policy-Report-Only", value: csp("'none'") },
        ],
      },
      {
        source: "/embed/:path*",
        headers: [
          ...common,
          { key: "Content-Security-Policy", value: `frame-ancestors ${EMBED_ANCESTORS}` },
          { key: "Content-Security-Policy-Report-Only", value: csp(EMBED_ANCESTORS) },
        ],
      },
    ];
  },
};

export default nextConfig;
