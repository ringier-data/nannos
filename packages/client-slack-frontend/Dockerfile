FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

# nginx 1.31.10 (mainline): includes the fixes for CVE-2026-123007 and CVE-2026-123633 (fixed in 1.31.9).
# ghcr.io/nginx carries current unprivileged builds; Docker Hub's nginxinc/nginx-unprivileged lags behind.
FROM ghcr.io/nginx/nginx-unprivileged:1.31.10-alpine@sha256:2f67b750ab262c5821e067286dd0dc1adaee0ee8418fbe4956e751ac614b668a
LABEL org.opencontainers.image.source=https://github.com/ringier-data/nannos

COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 8080
