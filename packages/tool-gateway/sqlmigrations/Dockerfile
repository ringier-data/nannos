# The migrations alone, for local stacks (scripts/local-dev/migrate.sh tool-gateway). The service
# image carries the same migrations and runs them before it starts (entrypoint.sh).
FROM zhaowde/rambler:5.4.0-rag2 AS rambler-source

FROM ubuntu:22.04
LABEL org.opencontainers.image.source=https://github.com/ringier-data/nannos

RUN apt-get update && apt-get install -y postgresql-client && rm -rf /var/lib/apt/lists/*

COPY --from=rambler-source /rambler /usr/local/bin/rambler
RUN chmod +x /usr/local/bin/rambler

COPY ddl /migrations
WORKDIR /migrations

ENV RAMBLER_DRIVER=postgresql
ENV RAMBLER_PROTOCOL=tcp
ENV RAMBLER_DIRECTORY=/migrations
ENV RAMBLER_TABLE=migrations
ENV RAMBLER_SSLMODE=require

COPY migrate.sh .
RUN chmod +x ./migrate.sh
USER 1000
ENTRYPOINT ["./migrate.sh"]
