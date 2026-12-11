# Nannos MCP function runtime.
#
# Two images come out of this file:
#
#   runtime (default target)  the runtime alone, published as
#                             ghcr.io/ringier-data/nannos-mcp-function-runtime.
#                             A tool server's image starts FROM it and copies its
#                             source to /app/function (see README.md).
#
#   server                    runtime + one tool server's source, built from a
#                             named build context `function`:
#                               docker buildx build --platform linux/arm64 \
#                                 --target server \
#                                 --build-context function=<path to the tool module dir> \
#                                 -t <image> packages/mcp-function-runtime

FROM node:24-alpine AS base
LABEL org.opencontainers.image.source=https://github.com/ringier-data/nannos

ENV NODE_ENV=production

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci --no-color --omit=dev --ignore-scripts --audit=false --fund=false \
    && npm cache clean --force

COPY src ./src

# /app/package.json is "type": "module", so a tool module without its own
# package.json is loaded as ESM, and `zod` resolves to /app/node_modules.
ENV FUNCTION_MODULE=/app/function \
    PORT=8080

EXPOSE 8080
USER node
CMD ["node", "src/main.js"]


FROM base AS server
USER root
# Root-owned and read-only for the runtime user.
COPY --from=function . /app/function/
# A tool server with its own dependencies ships a package.json + lockfile.
RUN if [ -f /app/function/package-lock.json ]; then \
      cd /app/function && npm ci --no-color --omit=dev --ignore-scripts --audit=false --fund=false && npm cache clean --force; \
    elif [ -f /app/function/package.json ]; then \
      echo "package.json without package-lock.json in the tool module: add a lockfile" >&2; exit 1; \
    fi
USER node


FROM base AS runtime
