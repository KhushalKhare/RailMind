# syntax=docker/dockerfile:1
# RailMind frontend: build the SPA with Node, serve it with unprivileged nginx on :8080.

FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src
# Production builds use the real API (relative /api/v1, proxied by nginx). Only VITE_* values are bundled;
# never pass secrets as build args.
ARG VITE_API_MODE=real
ARG VITE_GRAFANA_URL=http://127.0.0.1:3000/d/railmind-agent
ARG VITE_JAEGER_URL=http://127.0.0.1:16686
ARG VITE_MAP_STYLE_URL=
ENV VITE_API_MODE=$VITE_API_MODE VITE_GRAFANA_URL=$VITE_GRAFANA_URL VITE_JAEGER_URL=$VITE_JAEGER_URL \
    VITE_MAP_STYLE_URL=$VITE_MAP_STYLE_URL
RUN npm run build

FROM nginx:1.29-alpine@sha256:5616878291a2eed594aee8db4dade5878cf7edcb475e59193904b198d9b830de
# Run as the unprivileged nginx user (uid 101): pid file in /tmp, writable cache and conf.d (envsubst output).
RUN sed -i -e '/^user /d' -e 's,^pid .*;,pid /tmp/nginx.pid;,' /etc/nginx/nginx.conf \
 && rm -f /etc/nginx/conf.d/default.conf \
 && chown -R nginx:nginx /var/cache/nginx /etc/nginx/conf.d
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY nginx/05-require-api-key.sh /docker-entrypoint.d/05-require-api-key.sh
COPY --from=build /app/dist /usr/share/nginx/html
RUN chmod 0755 /docker-entrypoint.d/05-require-api-key.sh
USER nginx
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
