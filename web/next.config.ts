import type { NextConfig } from "next";

const API = process.env.API_ORIGIN ?? "http://localhost:8020";

// The app is a signed-in workspace: every page is a client component that reads
// the API, so cache components and partial prefetching are left off.
const nextConfig: NextConfig = {
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
  // Same-origin /api keeps the session cookie first-party.
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API}/api/:path*` }];
  },
};

export default nextConfig;
