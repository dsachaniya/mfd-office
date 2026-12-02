# Next.js standalone server on node 22, as a non-root user, on :3000.
#
# API_ORIGIN (default http://api:8000, the compose service) is needed TWICE:
#   - at build time: Next fixes the /api/* rewrite into the build (next.config.ts). Behind Caddy or the
#     ALB the proxy sends /api/* straight to the API, so the rewrite matters only when web is reached
#     directly;
#   - at run time: the server itself calls the API for white-label hosts (proxy.ts), the /p/<slug>
#     sign-in branding and the web app manifest (src/tenant.ts reads process.env.API_ORIGIN on each
#     request). The runtime stage keeps the build's value as its default; set API_ORIGIN on the
#     container (compose does; on ECS put the API's internal address in the web task definition)
#     whenever the API lives elsewhere. PLATFORM_HOSTS (comma list of the platform's own host names)
#     is read at run time too.
# Build-time only: EMBED_FRAME_ANCESTORS, CSP_REPORT_URI, CSP_CONNECT_EXTRA (see next.config.ts).
#
# NEXT_PUBLIC_* values are inlined into the browser bundle by `next build`, so they are build
# arguments too and setting them on the running container changes nothing:
#   NEXT_PUBLIC_SITE_URL                    the public https address (robots.txt, sitemap.xml)
#   NEXT_PUBLIC_SENTRY_DSN                  browser error reporting; empty leaves it off
#   NEXT_PUBLIC_SENTRY_ENVIRONMENT          e.g. production or staging
#   NEXT_PUBLIC_SENTRY_RELEASE              defaults to APP_VERSION
#   NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE   0 to 1, default 0
ARG NODE_VERSION=22

# ---------------------------------------------------------------- dependencies
FROM node:${NODE_VERSION}-bookworm-slim AS deps
WORKDIR /src
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

# ---------------------------------------------------------------- build
FROM node:${NODE_VERSION}-bookworm-slim AS build
WORKDIR /src
ARG API_ORIGIN=http://api:8000
ARG EMBED_FRAME_ANCESTORS=https:
ARG CSP_REPORT_URI=
ARG CSP_CONNECT_EXTRA=
ARG APP_VERSION=dev
ARG NEXT_PUBLIC_SITE_URL=http://localhost:3020
ARG NEXT_PUBLIC_SENTRY_DSN=
ARG NEXT_PUBLIC_SENTRY_ENVIRONMENT=production
ARG NEXT_PUBLIC_SENTRY_RELEASE=
ARG NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE=0
ENV NEXT_TELEMETRY_DISABLED=1 \
    API_ORIGIN=${API_ORIGIN} \
    EMBED_FRAME_ANCESTORS=${EMBED_FRAME_ANCESTORS} \
    CSP_REPORT_URI=${CSP_REPORT_URI} \
    CSP_CONNECT_EXTRA=${CSP_CONNECT_EXTRA} \
    NEXT_PUBLIC_SITE_URL=${NEXT_PUBLIC_SITE_URL} \
    NEXT_PUBLIC_SENTRY_DSN=${NEXT_PUBLIC_SENTRY_DSN} \
    NEXT_PUBLIC_SENTRY_ENVIRONMENT=${NEXT_PUBLIC_SENTRY_ENVIRONMENT} \
    NEXT_PUBLIC_SENTRY_RELEASE=${NEXT_PUBLIC_SENTRY_RELEASE:-${APP_VERSION}} \
    NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE=${NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE}
COPY --from=deps /src/node_modules ./node_modules
COPY . .
# public/ is empty and git does not keep empty folders, so a clean checkout has none
RUN mkdir -p public && npm run build

# ---------------------------------------------------------------- runtime
FROM node:${NODE_VERSION}-bookworm-slim AS runtime
ARG APP_VERSION=dev
ARG API_ORIGIN=http://api:8000
LABEL org.opencontainers.image.title="mfd-office-web" \
      org.opencontainers.image.version="${APP_VERSION}"
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0 \
    APP_VERSION=${APP_VERSION} \
    API_ORIGIN=${API_ORIGIN}
WORKDIR /app
RUN groupadd --system --gid 10001 web \
    && useradd --system --uid 10001 --gid web --home-dir /app --shell /usr/sbin/nologin web
COPY --from=build --chown=root:root /src/public ./public
COPY --from=build --chown=root:root /src/.next/standalone ./
COPY --from=build --chown=root:root /src/.next/static ./.next/static
# the image cache Next may write at runtime
RUN mkdir -p .next/cache && chown web:web .next/cache
USER web
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["node", "-e", "fetch('http://127.0.0.1:3000/login').then(r => process.exit(r.ok ? 0 : 1), () => process.exit(1))"]
CMD ["node", "server.js"]
