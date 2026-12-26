"""Catalog sync worker — polls for pending sync jobs and executes them.

Runs as a separate Deployment (same codebase, different entrypoint).
Communicates sync progress to console-backend via HTTP webhook,
which relays it to the frontend through Socket.IO.
"""

import asyncio
import json
import logging
import os
import signal
from datetime import datetime, timezone
from typing import Any

import httpx
from ringier_a2a_sdk.cost_tracking.attribution import attribution_scope
from sqlalchemy import text

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("catalog_worker")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

POLL_INTERVAL = int(os.getenv("CATALOG_WORKER_POLL_INTERVAL", "5"))
TICK_INTERVAL = int(os.getenv("CATALOG_SYNC_TICK_INTERVAL_SECONDS", "300"))
SYNC_INTERVAL = int(os.getenv("CATALOG_SYNC_INTERVAL_SECONDS", "86400"))
MAX_CONCURRENT = int(os.getenv("CATALOG_SYNC_MAX_CONCURRENT", "3"))
AUTO_SYNC_ENABLED = os.getenv("CATALOG_AUTO_SYNC_ENABLED", "true").lower() == "true"
REINDEX_HEAL_INTERVAL = int(os.getenv("CATALOG_REINDEX_HEAL_INTERVAL_SECONDS", "600"))
HEARTBEAT_INTERVAL = int(os.getenv("CATALOG_HEARTBEAT_INTERVAL_SECONDS", "10"))
CONSOLE_BACKEND_URL = os.getenv("CONSOLE_BACKEND_URL", "http://console:8080")
HEARTBEAT_PATH = "/tmp/worker-heartbeat"

# Module-level cost logger — initialized in main(), used by sync/reindex jobs.
_cost_logger = None


def _embedding_block_error(reason: str | None) -> str:
    """Job-failure message when embeddings aren't ready (see resolve_embedding_readiness).

    `reason` already names the specific problem (no default set, or the set default isn't
    registered on the gateway); append the consistent remediation."""
    return (
        f"{reason or 'Embeddings are not ready.'} An administrator must set a registered "
        "default embedding model in the console (Admin → Model Gateway) before catalogs can "
        "be indexed."
    )


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


async def main() -> None:
    global _cost_logger

    from console_backend.catalog.executor import shutdown_executors
    from console_backend.db.connection import close_db, get_async_session_factory, init_db
    from console_backend.repositories.rate_card_repository import RateCardRepository
    from console_backend.repositories.usage_repository import UsageRepository
    from console_backend.services.llm_cost_tracking import InternalCostLogger
    from console_backend.services.rate_card_service import RateCardService
    from console_backend.services.usage_service import UsageService

    await init_db()
    logger.info("Database initialized")

    # Set up internal cost logger for LLM usage tracking during syncs
    rate_card_service = RateCardService()
    rate_card_service.set_repository(RateCardRepository())
    usage_service = UsageService()
    usage_service.set_repository(UsageRepository())
    usage_service.set_rate_card_service(rate_card_service)

    _cost_logger = InternalCostLogger(
        usage_service=usage_service,
        db_session_factory=get_async_session_factory(),
    )
    await _cost_logger.start()
    logger.info("Internal cost logger started")

    await _heal_stuck_jobs()

    semaphore = asyncio.Semaphore(MAX_CONCURRENT)
    shutdown_event = asyncio.Event()

    # This worker runs no migrations (console-backend does): sync nothing against an older schema.
    if not await _wait_for_catalog_schema(shutdown_event):
        await _cost_logger.shutdown()
        shutdown_executors()
        await close_db()
        return
    await _rebuild_flagged_catalogs()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: shutdown_event.set())

    poll_task = asyncio.create_task(_poll_loop(semaphore, shutdown_event), name="poll-loop")
    tick_task = asyncio.create_task(_scheduler_tick_loop(shutdown_event), name="tick-loop")
    heal_task = asyncio.create_task(_reindex_heal_loop(shutdown_event), name="reindex-heal")
    heartbeat_task = asyncio.create_task(_heartbeat_loop(shutdown_event), name="heartbeat-loop")

    logger.info(
        "Catalog worker started (poll=%ds, tick=%ds, heal=%ds, max_concurrent=%d)",
        POLL_INTERVAL,
        TICK_INTERVAL,
        REINDEX_HEAL_INTERVAL,
        MAX_CONCURRENT,
    )

    await shutdown_event.wait()
    logger.info("Shutdown signal received, draining in-flight jobs...")

    poll_task.cancel()
    tick_task.cancel()
    heal_task.cancel()
    heartbeat_task.cancel()
    await asyncio.gather(poll_task, tick_task, heal_task, heartbeat_task, return_exceptions=True)

    # Wait for in-flight sync tasks (bounded by semaphore)
    for _ in range(MAX_CONCURRENT):
        await semaphore.acquire()

    await _cost_logger.shutdown()
    logger.info("Internal cost logger stopped")
    shutdown_executors()
    await close_db()
    logger.info("Catalog worker stopped")


# ---------------------------------------------------------------------------
# Job polling
# ---------------------------------------------------------------------------


async def _poll_loop(semaphore: asyncio.Semaphore, shutdown: asyncio.Event) -> None:
    """Poll for pending sync jobs every POLL_INTERVAL seconds."""
    from console_backend.db.connection import get_async_session_factory
    from console_backend.repositories.catalog_repository import CatalogRepository

    repo = CatalogRepository()

    while not shutdown.is_set():
        try:
            session_factory = get_async_session_factory()
            async with session_factory() as db:
                jobs = await repo.claim_pending_jobs(db, limit=MAX_CONCURRENT)
                await db.commit()

            for job in jobs:
                await semaphore.acquire()
                asyncio.create_task(
                    _run_job(job.catalog_id, job.id, job.status, semaphore),
                    name=f"sync-{job.catalog_id}",
                )

        except Exception:
            logger.exception("Error in poll loop")

        try:
            await asyncio.wait_for(shutdown.wait(), timeout=POLL_INTERVAL)
            break  # shutdown was set
        except asyncio.TimeoutError:
            pass  # normal timeout, continue polling


async def _run_job(catalog_id: str, sync_job_id: str, job_status: str, semaphore: asyncio.Semaphore) -> None:
    """Execute a single sync or reindex job."""
    try:
        if job_status == "reindexing":
            await _execute_reindex(catalog_id, sync_job_id)
        else:
            await _execute_sync(catalog_id, sync_job_id)
    except Exception:
        logger.exception("Unhandled error in sync job %s (catalog %s)", sync_job_id, catalog_id)
    finally:
        semaphore.release()


async def _execute_sync(catalog_id: str, sync_job_id: str) -> None:
    """Core sync execution — mirrors the old CatalogService.handle_sync_task()."""
    from console_backend.catalog.adapters.google_drive import GoogleDriveAdapter
    from console_backend.catalog.sync import CatalogSyncPipeline, normalize_source_config
    from console_backend.catalog.token_service import CatalogTokenService
    from console_backend.config import config
    from console_backend.db.connection import get_async_session_factory
    from console_backend.services.spend_attribution import SERVICE_CATALOG, billing_subject

    session_factory = get_async_session_factory()

    # Build the sync pipeline
    pipeline = CatalogSyncPipeline(
        adapter=GoogleDriveAdapter(),
        db_session_factory=session_factory,
        cost_logger=_cost_logger,
    )

    token_service = CatalogTokenService(
        kms_key_id=config.catalog.kms_key_id,
        client_id=config.catalog.google_oauth_client_id,
        client_secret=config.catalog.google_oauth_client_secret.get_secret_value(),
    )

    # Look up catalog
    from console_backend.repositories.catalog_repository import CatalogRepository

    repo = CatalogRepository()
    async with session_factory() as db:
        catalog = await repo.get_catalog(db, catalog_id)

    if not catalog:
        logger.error("Catalog %s not found; failing sync job %s", catalog_id, sync_job_id)
        async with session_factory() as db:
            await pipeline._update_sync_job(
                db,
                sync_job_id,
                status="failed",
                completed_at=datetime.now(timezone.utc),
                error_details={"error": "Catalog not found"},
            )
        return

    # Embedding-dependent: block up front unless a default embedding model is set AND
    # registered on the gateway — the same readiness check the System Status page makes, so a
    # retired/unregistered default fails cleanly here instead of mid-sync at the gateway.
    status, embedding_alias, reason = await pipeline.resolve_embedding_readiness()
    if status != "ready":
        logger.warning("Sync job %s blocked: %s", sync_job_id, reason)
        async with session_factory() as db:
            await pipeline._update_sync_job(
                db,
                sync_job_id,
                status="failed",
                completed_at=datetime.now(timezone.utc),
                error_details={"error": _embedding_block_error(reason)},
            )
        return

    # Set up progress callback (HTTP webhook to console-backend)
    progress_callback = _make_progress_callback(catalog_id, sync_job_id, catalog.owner_user_id)

    # Resolve the summarization model once per job from the chat:low/chat fleet default
    # (best-effort: None degrades to a filename-only summary, never blocks the sync).
    summarization_alias = await pipeline.resolve_summarization_alias()
    # Provider family of the embedding alias → picks the request profile (Gemini prefixes/fusion
    # vs generic). None (unknown) degrades to the generic profile, never blocks the sync.
    embedding_provider = await pipeline.resolve_embedding_provider(embedding_alias)

    # The whole job runs as its owner: every gateway call under it — the document
    # summaries today, whatever the pipeline adds next — is attributed without being
    # handed the payer. `catalog.owner_user_id` is the internal `users.id`, not the
    # OIDC subject the gateway bills by (they diverged at the id/sub split), so it is
    # resolved rather than passed through; the usage ingest has been quietly covering
    # for that with an id fallback.
    async with session_factory() as db:
        billing_sub = await billing_subject(db, catalog.owner_user_id, context=f"catalog {catalog_id}")
    with attribution_scope(user_sub=billing_sub, catalog_id=catalog_id, service=SERVICE_CATALOG):
        pipeline.setup_job(
            sync_job_id=sync_job_id,
            user_sub=billing_sub,
            catalog_id=catalog_id,
            progress_callback=progress_callback,
            embedding_model=embedding_alias,
            embedding_provider=embedding_provider,
            summarization_model=summarization_alias,
        )

        try:
            # Get OAuth credentials
            async with session_factory() as db:
                credentials = await token_service.get_credentials(db, catalog_id)

            if not credentials:
                logger.error("No active Google connection for catalog %s", catalog_id)
                async with session_factory() as db:
                    await pipeline._update_sync_job(
                        db,
                        sync_job_id,
                        status="failed",
                        completed_at=datetime.now(timezone.utc),
                        error_details={"error": "No active Google connection"},
                    )
                return

            source_config = catalog.source_config or {}
            sources = normalize_source_config(source_config)
            has_change_tokens = any(s.get("change_token") for s in sources)

            # Check for prior completed sync
            async with session_factory() as db:
                result = await db.execute(
                    text("""
                        SELECT id FROM catalog_sync_jobs
                        WHERE catalog_id = :cid AND status = 'completed'
                        ORDER BY completed_at DESC LIMIT 1
                    """),
                    {"cid": catalog_id},
                )
                has_prior_sync = result.first() is not None

            if has_prior_sync and has_change_tokens:
                new_tokens = await pipeline.run_incremental_sync(
                    catalog_id=catalog_id,
                    source_config=source_config,
                    sync_job_id=sync_job_id,
                    credentials=credentials,
                )
                if new_tokens:
                    await _persist_change_tokens(catalog_id, source_config, new_tokens, session_factory)
            else:
                await pipeline.run_full_sync(
                    catalog_id=catalog_id,
                    source_config=source_config,
                    sync_job_id=sync_job_id,
                    credentials=credentials,
                )

            logger.info("Sync completed for catalog %s (job %s)", catalog_id, sync_job_id)

        except Exception:
            logger.exception("Sync failed for catalog %s (job %s)", catalog_id, sync_job_id)
            try:
                async with session_factory() as db:
                    await pipeline._update_sync_job(
                        db,
                        sync_job_id,
                        status="failed",
                        completed_at=datetime.now(timezone.utc),
                        error_details={"error": "Unexpected sync failure. Check worker logs."},
                    )
            except Exception:
                logger.exception("Failed to mark sync job %s as failed", sync_job_id)
        finally:
            pipeline.teardown_job(sync_job_id)


async def _execute_reindex(catalog_id: str, sync_job_id: str) -> None:
    """Re-index pages with indexed_at = NULL into the vector store."""
    from console_backend.catalog.adapters.google_drive import GoogleDriveAdapter
    from console_backend.catalog.sync import CatalogSyncPipeline
    from console_backend.db.connection import get_async_session_factory
    from console_backend.repositories.catalog_repository import CatalogRepository
    from console_backend.services.spend_attribution import SERVICE_CATALOG, billing_subject

    session_factory = get_async_session_factory()
    repo = CatalogRepository()

    async with session_factory() as db:
        catalog = await repo.get_catalog(db, catalog_id)

    if not catalog:
        logger.error("Catalog %s not found; failing reindex job %s", catalog_id, sync_job_id)
        async with session_factory() as db:
            await repo.update_sync_job(
                db,
                sync_job_id,
                {
                    "status": "failed",
                    "completed_at": datetime.now(timezone.utc),
                    "error_details": {"error": "Catalog not found"},
                },
            )
            await db.commit()
        return

    pipeline = CatalogSyncPipeline(
        adapter=GoogleDriveAdapter(),
        db_session_factory=session_factory,
        cost_logger=_cost_logger,
    )

    # Embedding-dependent: block up front unless a default embedding model is set AND
    # registered on the gateway (same readiness check as the sync path / System Status).
    status, embedding_alias, reason = await pipeline.resolve_embedding_readiness()
    if status != "ready":
        logger.warning("Reindex job %s blocked: %s", sync_job_id, reason)
        async with session_factory() as db:
            await pipeline._update_sync_job(
                db,
                sync_job_id,
                status="failed",
                completed_at=datetime.now(timezone.utc),
                error_details={"error": _embedding_block_error(reason)},
            )
        return

    progress_callback = _make_reindex_progress_callback(catalog_id, sync_job_id, catalog.owner_user_id)

    summarization_alias = await pipeline.resolve_summarization_alias()
    embedding_provider = await pipeline.resolve_embedding_provider(embedding_alias)

    # The whole job runs as its owner: every gateway call under it — the document
    # summaries today, whatever the pipeline adds next — is attributed without being
    # handed the payer. `catalog.owner_user_id` is the internal `users.id`, not the
    # OIDC subject the gateway bills by (they diverged at the id/sub split), so it is
    # resolved rather than passed through; the usage ingest has been quietly covering
    # for that with an id fallback.
    async with session_factory() as db:
        billing_sub = await billing_subject(db, catalog.owner_user_id, context=f"catalog {catalog_id}")
    with attribution_scope(user_sub=billing_sub, catalog_id=catalog_id, service=SERVICE_CATALOG):
        pipeline.setup_job(
            sync_job_id=sync_job_id,
            user_sub=billing_sub,
            catalog_id=catalog_id,
            embedding_model=embedding_alias,
            embedding_provider=embedding_provider,
            summarization_model=summarization_alias,
        )

        try:
            result = await pipeline.reindex_unindexed_pages(
                catalog_id,
                progress_callback=progress_callback,
                sync_job_id=sync_job_id,
            )
            async with session_factory() as db:
                await pipeline._update_sync_job(
                    db,
                    sync_job_id,
                    status="completed",
                    completed_at=datetime.now(timezone.utc),
                    processed_files=result.get("indexed", 0),
                    failed_files=result.get("failed", 0),
                )
            logger.info("Reindex completed for catalog %s (job %s)", catalog_id, sync_job_id)
        except Exception:
            logger.exception("Reindex failed for catalog %s (job %s)", catalog_id, sync_job_id)
            try:
                async with session_factory() as db:
                    await pipeline._update_sync_job(
                        db,
                        sync_job_id,
                        status="failed",
                        completed_at=datetime.now(timezone.utc),
                        error_details={"error": "Unexpected reindex failure. Check worker logs."},
                    )
            except Exception:
                logger.exception("Failed to mark reindex job %s as failed", sync_job_id)
        finally:
            pipeline.teardown_job(sync_job_id)


def _make_reindex_progress_callback(catalog_id: str, sync_job_id: str, owner_user_id: str | None) -> Any:
    """Return an async callback for reindex progress (dict-based, not (job_id, fields))."""

    async def _progress(data: dict) -> None:
        if not owner_user_id:
            return
        payload = {
            "job_id": sync_job_id,
            "catalog_id": catalog_id,
            "user_id": owner_user_id,
            "processed_files": data.get("indexed", 0),
            "failed_files": data.get("failed", 0),
            "total": data.get("total", 0),
            "status": "reindexing",
        }
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(
                    f"{CONSOLE_BACKEND_URL}/api/internal/catalog-sync-progress",
                    json=payload,
                )
        except Exception:
            logger.debug("Failed to send reindex progress webhook for job %s", sync_job_id)

    return _progress


# ---------------------------------------------------------------------------
# Progress webhook
# ---------------------------------------------------------------------------


def _make_progress_callback(catalog_id: str, sync_job_id: str, owner_user_id: str | None) -> Any:
    """Return an async callback that POSTs progress updates to console-backend."""

    async def _progress(job_id: str, fields: dict) -> None:
        if not owner_user_id:
            return
        payload: dict[str, Any] = {}
        for k, v in fields.items():
            payload[k] = v.isoformat() if isinstance(v, datetime) else v
        payload["job_id"] = job_id
        payload["catalog_id"] = catalog_id
        payload["user_id"] = owner_user_id

        try:
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(
                    f"{CONSOLE_BACKEND_URL}/api/internal/catalog-sync-progress",
                    json=payload,
                )
        except Exception:
            logger.debug("Failed to send progress webhook for job %s", job_id)

    return _progress


# ---------------------------------------------------------------------------
# Scheduled sync tick
# ---------------------------------------------------------------------------


async def _scheduler_tick_loop(shutdown: asyncio.Event) -> None:
    """Periodically check for catalogs due for auto-sync and insert pending jobs."""
    if not AUTO_SYNC_ENABLED:
        logger.info("Auto-sync disabled, scheduler tick loop not started")
        return

    from console_backend.db.connection import get_async_session_factory
    from console_backend.repositories.catalog_repository import CatalogRepository

    repo = CatalogRepository()

    while not shutdown.is_set():
        try:
            session_factory = get_async_session_factory()
            async with session_factory() as db:
                catalogs = await repo.get_catalogs_due_for_sync(db, SYNC_INTERVAL)

            enqueued = 0
            for catalog in catalogs:
                async with session_factory() as db:
                    job_id = await repo.create_sync_job_atomic(db, catalog.id)
                    await db.commit()

                if job_id is None:
                    continue

                enqueued += 1
                logger.info(
                    "Scheduled sync for catalog %s (job %s)",
                    catalog.id,
                    job_id,
                )

            if enqueued:
                logger.info("Scheduler tick enqueued %d sync(s)", enqueued)

        except Exception:
            logger.exception("Error in scheduler tick")

        try:
            await asyncio.wait_for(shutdown.wait(), timeout=TICK_INTERVAL)
            break
        except asyncio.TimeoutError:
            pass


# ---------------------------------------------------------------------------
# Auto-heal: reindex catalogs with un-indexed pages
# ---------------------------------------------------------------------------


async def _reindex_heal_loop(shutdown: asyncio.Event) -> None:
    """Periodically find catalogs with un-indexed pages and create reindex jobs.

    Targets catalogs where:
    - The latest sync job is completed (sync finished normally)
    - There are pages with indexed_at = NULL (indexing partially failed)
    - No active job is already running/pending/reindexing
    """
    from console_backend.db.connection import get_async_session_factory
    from console_backend.repositories.catalog_repository import CatalogRepository

    repo = CatalogRepository()

    while not shutdown.is_set():
        try:
            # A rebuild that failed to start is retried here, before any re-index of its pages.
            await _rebuild_flagged_catalogs()
            session_factory = get_async_session_factory()
            async with session_factory() as db:
                # Find catalogs with completed last sync but un-indexed pages
                result = await db.execute(
                    text("""
                        SELECT DISTINCT cp.catalog_id
                        FROM catalog_pages cp
                        JOIN catalog_files cf ON cf.id = cp.file_id
                        WHERE cp.indexed_at IS NULL
                          AND cf.indexing_excluded = FALSE
                          -- Not while its vector rebuild is pending: its index is about to go
                          AND NOT EXISTS (
                              SELECT 1 FROM catalogs c WHERE c.id = cp.catalog_id AND c.vectors_rebuild_pending
                          )
                          -- Only if latest job for this catalog is terminal (completed/failed)
                          AND NOT EXISTS (
                              SELECT 1 FROM catalog_sync_jobs sj
                              WHERE sj.catalog_id = cp.catalog_id
                                AND sj.status IN ('pending', 'running', 'reindexing', 'paused', 'cancelling')
                          )
                    """)
                )
                catalog_ids = [row[0] for row in result.fetchall()]

            enqueued = 0
            for catalog_id in catalog_ids:
                async with session_factory() as db:
                    # Create a reindexing job
                    job_id = await repo.create_sync_job(db, catalog_id)
                    await repo.update_sync_job(db, job_id, {"status": "reindexing"})
                    await db.commit()

                enqueued += 1
                logger.info(
                    "Auto-heal: created reindex job %s for catalog %s",
                    job_id,
                    catalog_id,
                )

            if enqueued:
                logger.info("Reindex heal created %d job(s)", enqueued)

        except Exception:
            logger.exception("Error in reindex heal loop")

        try:
            await asyncio.wait_for(shutdown.wait(), timeout=REINDEX_HEAL_INTERVAL)
            break
        except asyncio.TimeoutError:
            pass


# ---------------------------------------------------------------------------
# Startup helpers
# ---------------------------------------------------------------------------

#: The schema this worker's sync writes: migration 131 (page keys, sections, vector rebuild).
_REQUIRED_COLUMN = ("catalogs", "vectors_rebuild_pending")
_SCHEMA_WAIT_SECONDS = 10
_SLIDE_MIME_TYPES = (
    "application/vnd.google-apps.presentation",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
)


async def _wait_for_catalog_schema(shutdown: asyncio.Event) -> bool:
    """Wait until the database has the schema this worker writes. console-backend applies the
    migrations; a worker rolled out before it would fail every page write. False on shutdown."""
    from console_backend.db.connection import get_async_session_factory

    table, column = _REQUIRED_COLUMN
    warned = False
    while not shutdown.is_set():
        async with get_async_session_factory()() as db:
            found = (
                await db.execute(
                    text("""
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c
                    """),
                    {"t": table, "c": column},
                )
            ).first()
        if found:
            return True
        if not warned:
            logger.warning("Waiting for console-backend's migrations (%s.%s missing); not syncing", table, column)
            warned = True
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=_SCHEMA_WAIT_SECONDS)
        except asyncio.TimeoutError:
            pass
    return False


def _delete_vector_index(catalog_id: str) -> None:
    """Delete a catalog's S3 Vectors index; one that does not exist is fine."""
    import boto3
    from botocore.exceptions import ClientError

    from console_backend.config import config

    client = boto3.client("s3vectors", region_name=os.environ.get("AWS_REGION", "eu-central-1"))
    try:
        client.delete_index(vectorBucketName=config.catalog.vector_bucket_name, indexName=f"catalog-{catalog_id}")
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") not in ("NotFoundException", "ResourceNotFoundException"):
            raise


async def _rebuild_flagged_catalogs() -> None:
    """Rebuild the vectors of the catalogs migration 131 flagged.

    Per catalog, skipped while a job of it runs, in an order that converges when retried from any
    point (a failure leaves the flag set; this runs at start and on every heal tick):
    1. its index is deleted (its vectors hold an older id and text format; a missing index is fine,
       so a retry after this step just goes on);
    2. in one transaction: its pages are marked unindexed, its slide files' change markers cleared,
       its change tokens dropped (so the next sync is a full one that re-extracts the decks: slide
       keys, positions, sections), a sync queued and the flag cleared. That sync embeds the decks'
       pages from the stored rows and thumbnails, without fetching thumbnails again; the re-index
       heal embeds the rest.
    """
    from console_backend.catalog.sync import normalize_source_config
    from console_backend.db.connection import get_async_session_factory
    from console_backend.repositories.catalog_repository import CatalogRepository

    session_factory = get_async_session_factory()
    async with session_factory() as db:
        rows = (
            (await db.execute(text("SELECT id::text AS id, source_config FROM catalogs WHERE vectors_rebuild_pending")))
            .mappings()
            .all()
        )
    active_job = text("""
        SELECT 1 FROM catalog_sync_jobs
        WHERE catalog_id = :cid AND status IN ('pending', 'running', 'reindexing', 'paused', 'cancelling')
    """)
    for row in rows:
        catalog_id = row["id"]
        try:
            # Not while a sync or re-index of it runs: it could write between the steps below, or
            # write back the change tokens dropped here. The next tick tries again.
            async with session_factory() as db:
                if (await db.execute(active_job, {"cid": catalog_id})).first():
                    continue

            await asyncio.to_thread(_delete_vector_index, catalog_id)

            sources = normalize_source_config(row["source_config"] or {})
            for source in sources:
                source.pop("change_token", None)
            async with session_factory() as db:
                if (await db.execute(active_job, {"cid": catalog_id})).first():
                    continue  # a job started meanwhile: start over on the next tick
                await db.execute(
                    text("UPDATE catalog_pages SET indexed_at = NULL, embed_hash = NULL WHERE catalog_id = :cid"),
                    {"cid": catalog_id},
                )
                await db.execute(
                    text("""
                        UPDATE catalog_files SET source_modified_at = NULL
                        WHERE catalog_id = :cid AND mime_type = ANY(:mimes)
                    """),
                    {"cid": catalog_id, "mimes": list(_SLIDE_MIME_TYPES)},
                )
                await db.execute(
                    text("UPDATE catalogs SET source_config = :cfg, vectors_rebuild_pending = FALSE WHERE id = :cid"),
                    {"cfg": json.dumps({"sources": sources}), "cid": catalog_id},
                )
                await CatalogRepository().create_sync_job(db, catalog_id)
                await db.commit()
            logger.info("Rebuilding vectors of catalog %s: index deleted, full sync queued", catalog_id)
        except Exception:
            logger.exception(
                "Could not start the vector rebuild of catalog %s; retried on the next heal tick", catalog_id
            )


async def _heal_stuck_jobs() -> None:
    """Mark all sync jobs stuck in active states as failed on startup."""
    from console_backend.db.connection import get_async_session_factory

    try:
        session_factory = get_async_session_factory()
        async with session_factory() as db:
            result = await db.execute(
                text("""
                    UPDATE catalog_sync_jobs
                    SET status = 'failed',
                        completed_at = NOW(),
                        error_details = '{"error": "Sync was interrupted (worker restart)"}'::jsonb
                    WHERE status IN ('pending', 'running', 'reindexing', 'paused', 'cancelling')
                    RETURNING id
                """)
            )
            healed = result.rowcount
            await db.commit()
        if healed:
            logger.warning("Healed %d stuck catalog sync job(s) on startup", healed)
    except Exception:
        logger.exception("Failed to heal stuck catalog sync jobs on startup")


async def _persist_change_tokens(
    catalog_id: str,
    source_config: dict,
    new_tokens: dict[str, str | None],
    session_factory: Any,
) -> None:
    """Write updated per-source change tokens back to source_config."""
    try:
        from console_backend.catalog.sync import normalize_source_config

        sources = normalize_source_config(source_config)
        updated = False
        for src in sources:
            token = new_tokens.get(src.get("id", ""))
            if token is not None:
                src["change_token"] = token
                updated = True
        if updated:
            async with session_factory() as db:
                await db.execute(
                    text("UPDATE catalogs SET source_config = :cfg WHERE id = :cid"),
                    {"cfg": json.dumps({"sources": sources}), "cid": catalog_id},
                )
                await db.commit()
    except Exception:
        logger.warning("Failed to persist change tokens for catalog %s", catalog_id)


def _touch_heartbeat() -> None:
    """Touch a file for the K8s exec liveness probe."""
    try:
        with open(HEARTBEAT_PATH, "w") as f:
            f.write(str(datetime.now(timezone.utc).isoformat()))
    except Exception:
        pass


async def _heartbeat_loop(shutdown: asyncio.Event) -> None:
    """Refresh the liveness heartbeat independently of job scheduling.

    Runs as a dedicated task so the kubelet probe stays green even when
    the poll loop is blocked acquiring a busy concurrency slot or waiting
    on slow Drive API calls.
    """
    while not shutdown.is_set():
        _touch_heartbeat()
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=HEARTBEAT_INTERVAL)
            break  # shutdown was set
        except asyncio.TimeoutError:
            pass  # normal tick


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    asyncio.run(main())
