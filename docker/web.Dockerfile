# syntax=docker/dockerfile:1
# UdyogSaathi dashboard (Next.js). Build with the web/ folder as context:
#   docker build -f docker/web.Dockerfile -t udyogsaathi-web:local web
# docker/web.Dockerfile.dockerignore keeps node_modules, .next, .env.local and every other .env file out.
#
# NEXT_PUBLIC_* values are compiled into the browser bundle at BUILD time (they are public by definition: never put
# a secret in one). Rebuild the image to change them.

ARG NODE_IMAGE=node:26-alpine

# ---------- all dependencies (lockfile, exact) for the build
FROM ${NODE_IMAGE} AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

# ---------- production build
FROM ${NODE_IMAGE} AS build
WORKDIR /app
ARG NEXT_PUBLIC_API_URL=http://localhost:8000
ARG NEXT_PUBLIC_USE_MOCKS=0
# Sign-in (Supabase Auth). Empty = no login. The anon key is public; never pass the service-role key.
ARG NEXT_PUBLIC_SUPABASE_URL=
ARG NEXT_PUBLIC_SUPABASE_ANON_KEY=
ENV NEXT_PUBLIC_API_URL=${NEXT_PUBLIC_API_URL} \
    NEXT_PUBLIC_USE_MOCKS=${NEXT_PUBLIC_USE_MOCKS} \
    NEXT_PUBLIC_SUPABASE_URL=${NEXT_PUBLIC_SUPABASE_URL} \
    NEXT_PUBLIC_SUPABASE_ANON_KEY=${NEXT_PUBLIC_SUPABASE_ANON_KEY} \
    NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
# The build cache and traces are not needed to serve (next start uses a tmpfs cache at runtime).
RUN npm run build && rm -rf .next/cache .next/trace .next/trace-build

# ---------- runtime dependencies only (no eslint, typescript, tailwind)
FROM ${NODE_IMAGE} AS prod-deps
WORKDIR /app
COPY package.json package-lock.json ./
# npm installs native binaries for both glibc and musl Linux; this image is musl (Alpine), so the glibc copies
# (~110 MB of SWC and image-optimisation binaries nobody can load here) are dropped. Only on a musl base image.
RUN npm ci --omit=dev --no-audit --no-fund && npm cache clean --force \
 && if ldd --version 2>&1 | grep -qi musl; then \
      rm -rf node_modules/@next/*-linux-*-gnu node_modules/@img/*-linux-x64 node_modules/@img/*-linux-arm64; \
    fi

# ---------- runtime: built output + production node_modules, non-root
FROM ${NODE_IMAGE} AS runtime
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 PORT=3000 HOSTNAME=0.0.0.0
COPY --from=prod-deps --chown=root:root /app/node_modules ./node_modules
COPY --from=build --chown=root:root /app/package.json /app/next.config.ts ./
COPY --from=build --chown=node:node /app/.next ./.next
USER node
EXPOSE 3000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD ["node", "-e", "fetch('http://127.0.0.1:'+(process.env.PORT||3000)+'/activity').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
STOPSIGNAL SIGTERM
# next start handles SIGTERM itself (node is PID 1 through exec form; no npm wrapper that would swallow signals).
CMD ["sh", "-c", "exec node node_modules/next/dist/bin/next start -H \"${HOSTNAME}\" -p \"${PORT}\""]
