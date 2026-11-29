"""
Application dependencies and initialization
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Optional, List
from contextlib import asynccontextmanager

import clickhouse_connect
from clickhouse_connect import get_client
from clickhouse_connect.driver.exceptions import ClickHouseError

from app_config import load_config
from parsers import ParserFactory
from storage_config import StorageConfigManager
from ttl_manager import TTLManager
from query_engine import AdvancedQueryEngine
from dashboard_engine import DashboardEngine
from alert_engine import AlertEngine
from observability_engine import ObservabilityEngine
from models import LogEntry

# Add events to Python path
import sys
import os
sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

# Event system imports
from events.publishers import EventPublisherManager
from events.publishers.log_publisher import LogEventPublisher
from events.publishers.alert_publisher import AlertEventPublisher
from events.subscribers import EventSubscriberManager

logger = logging.getLogger(__name__)

# Global instances
config = None
clickhouse_client = None
storage_manager = None
parser_factory = None
ttl_manager = None
query_engine = None
dashboard_engine = None
alert_engine = None
observability_engine = None
event_publisher_manager = None
event_subscriber_manager = None
log_event_publisher = None
alert_event_publisher = None
alert_rule_cache_instance = None
sigma_rule_cache_instance = None

def _no_clickhouse_sessions() -> None:
    """Clients are shared across threads (requests, to_thread calls, background workers).
    A client pinned to one ClickHouse session makes the server reject overlapping queries
    ("concurrent queries within the same session"), so no client gets a session id. This
    used to happen only as a side effect of utils.connection_pool being imported first."""
    clickhouse_connect.common.set_setting("autogenerate_session_id", False)


def get_clickhouse_client():
    """Get or create ClickHouse client"""
    global clickhouse_client, config

    if not clickhouse_client and config:
        _no_clickhouse_sessions()
        try:
            clickhouse_client = get_client(
                host=config["clickhouse_host"],
                port=config["clickhouse_port"],
                username=config["clickhouse_user"],
                password=config["clickhouse_password"],
                database=config["clickhouse_database"],
                send_receive_timeout=120
            )
            logger.info("ClickHouse connection established")
        except ClickHouseError as e:
            logger.error(f"Failed to connect to ClickHouse: {e}")
            raise

    return clickhouse_client

def get_alert_event_publisher():
    """Get alert event publisher instance"""
    global alert_event_publisher
    return alert_event_publisher

def get_event_publisher_manager():
    """Get event publisher manager instance"""
    global event_publisher_manager
    return event_publisher_manager

def get_sigma_rule_cache():
    """Get sigma rule cache instance"""
    global sigma_rule_cache_instance
    return sigma_rule_cache_instance

# process_log_batch() function removed - now handled by event_processing.py

def process_logs_background(logs: List[LogEntry], customer_id: str = "default"):
    """Legacy function - now redirects to event system"""
    try:
        # This function is now deprecated - the event system handles log processing
        # Import the event processing module
        import event_processing
        import asyncio

        # Use event-driven processing
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(event_processing.process_log_batch(logs, customer_id))
        finally:
            loop.close()

        logger.info(f"Legacy background processing redirected to event system for customer {customer_id}")
    except Exception as e:
        logger.error(f"Legacy background log processing failed: {e}")

def process_logs_and_tracking_background(
    logs: List[LogEntry],
    customer_id: str,
    endpoint: str,
    format_type: str,
    log_count: int,
    bytes_processed: int,
    processing_time_ms: int
):
    """
    Hand a batch to the ingest worker pool (ENH-009).

    This previously spawned a **daemon thread per batch**, each creating its own
    event loop AND its own ClickHouse client, then tearing both down. Three
    problems:

    1. Unbounded thread and connection creation. At even modest request rates
       this exhausts file descriptors and thread stacks, capping ingest
       throughput far below what the hardware allows.
    2. Connection setup dominated latency, for no benefit.
    3. The ClickHouse client was never actually used --
       `process_logs_and_tracking_async()` only publishes a Kafka event. Every
       batch paid for a connection that did nothing.

    Work is now submitted to a bounded asyncio queue drained by a fixed set of
    workers, so concurrency is capped and connections are reused.
    """
    from ingest_pipeline import get_ingest_pipeline

    get_ingest_pipeline().submit(
        logs=logs,
        customer_id=customer_id,
        endpoint=endpoint,
        format_type=format_type,
        log_count=log_count,
        bytes_processed=bytes_processed,
        processing_time_ms=processing_time_ms,
    )

async def publish_logs_durably(logs: List[LogEntry], customer_id: str, endpoint: str, format_type: str,
                               bytes_processed: int, processing_time_ms: int) -> bool:
    """Publish a batch to the ingest topic; True once the broker acknowledged it (Phase 12)."""
    if log_event_publisher is None:
        return False
    batch_info = {
        "batch_id": f"batch_{customer_id}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}",
        "log_count": len(logs), "bytes_processed": bytes_processed, "endpoint": endpoint,
        "timestamp": datetime.now(timezone.utc).isoformat(), "success_count": len(logs), "error_count": 0,
        "logs": [log.model_dump(mode='json') if hasattr(log, 'model_dump') else log.__dict__ for log in logs],
    }
    try:
        return bool(await log_event_publisher.publish_batch_ingested(
            customer_id=customer_id, batch_info=batch_info, source_format=format_type,
            processing_time_ms=float(processing_time_ms), durable=True))
    except Exception as e:
        logger.error(f"Durable publish failed: {e}")
        return False


async def process_logs_and_tracking_async(
    logs: List[LogEntry],
    customer_id: str,
    endpoint: str,
    format_type: str,
    log_count: int,
    bytes_processed: int,
    processing_time_ms: int,
    client
):
    """Event-driven log processing - publish event and let event system handle all processing"""
    try:
        # EVENT-DRIVEN ONLY - Publish log ingestion event for complete processing
        # The event-driven system handles all processing (logs, usage, stats)
        global log_event_publisher

        logger.info(f"🚀 EVENT-DRIVEN: Publishing event for complete processing - customer {customer_id}")

        batch_info = {
            "batch_id": f"batch_{customer_id}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}",
            "log_count": log_count,
            "bytes_processed": bytes_processed,
            "endpoint": endpoint,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "success_count": log_count,
            "error_count": 0,
            "logs": [log.model_dump(mode='json') if hasattr(log, 'model_dump') else log.__dict__ for log in logs]
        }

        await log_event_publisher.publish_batch_ingested(
            customer_id=customer_id,
            batch_info=batch_info,
            source_format=format_type,
            processing_time_ms=float(processing_time_ms)
        )

        logger.info(f"🚀 EVENT-DRIVEN: Event published - all processing delegated to event system - customer {customer_id}")
    except Exception as e:
        logger.error(f"🚀 EVENT-DRIVEN: Failed to publish event: {e}")
        raise

# Duplicate functions removed - now handled by event_processing.py:
# - track_usage_with_cost_calculation()
# - update_tenant_quota_only()

async def initialize_engines():
    """Initialize all engines with their dependencies"""
    global storage_manager, parser_factory, ttl_manager, query_engine
    global dashboard_engine, alert_engine, observability_engine
    global event_publisher_manager, event_subscriber_manager, log_event_publisher, alert_event_publisher

    logger.info("Initializing application engines...")

    try:
        # Initialize storage config manager
        storage_manager = StorageConfigManager()
        logger.info("Storage config manager initialized")

        # Initialize parser factory
        parser_factory = ParserFactory()
        logger.info("Parser factory initialized")

        # Get ClickHouse client
        client = get_clickhouse_client()

        # ENH-021: report (and optionally apply) schema migrations before any
        # engine touches a table. Defaults to a DRY RUN: it logs what is pending
        # without changing anything unless RUN_MIGRATIONS_ON_STARTUP=true.
        try:
            from schema_migrations import run_migrations_if_enabled
            run_migrations_if_enabled(client)
        except Exception as e:
            # A migration failure must be loud and must stop startup: continuing
            # would run the application against a half-migrated schema.
            logger.error(f"Schema migration failed: {e}")
            raise

        # Initialize TTL manager with storage manager
        ttl_manager = TTLManager(client, storage_manager)
        logger.info("TTL manager initialized")

        # Initialize query engine
        query_engine = AdvancedQueryEngine(client)
        logger.info("Query engine initialized")

        # Initialize dashboard engine
        dashboard_engine = DashboardEngine(query_engine)
        logger.info("Dashboard engine initialized")

        # Initialize alert engine
        alert_engine = AlertEngine()
        await alert_engine.start()
        logger.info("Alert engine initialized and started")

        # Initialize observability engine (M5)
        observability_engine = ObservabilityEngine(client)
        logger.info("Observability engine initialized")

        # Initialize event processing module config
        try:
            import event_processing
            event_processing.set_config(config)
            logger.info("Event processing module configured")
        except Exception as e:
            logger.warning(f"Failed to configure event processing module: {e}")

         # Initialize event system
        try:
            # Initialize event publisher manager
            event_publisher_manager = EventPublisherManager()
            await event_publisher_manager.start()
            logger.info("Event publisher manager started")

            # Initialize event subscriber manager
            event_subscriber_manager = EventSubscriberManager()
            await event_subscriber_manager.start()
            logger.info("Event subscriber manager started")

            # Initialize log event publisher
            log_event_publisher = LogEventPublisher(event_publisher_manager)
            logger.info("Log event publisher initialized")

            # Initialize alert event publisher
            alert_event_publisher = AlertEventPublisher(event_publisher_manager)
            logger.info("Alert event publisher initialized")

            logger.info("Event system initialized successfully")

        except Exception as e:
            logger.warning(f"Event system initialization failed: {e}")
            # Event system is optional, don't fail startup
            event_publisher_manager = None
            event_subscriber_manager = None
            log_event_publisher = None
            alert_event_publisher = None

        # Initialize Redis and Rule Caches (Alert + Sigma)
        try:
            logger.info("🔄 Initializing Redis and Rule Caches...")

            # Initialize Redis connection
            from events.management.cache import init_redis
            redis_manager = await init_redis()
            logger.info("✅ Redis connection initialized successfully")

            # Initialize Alert Rule Cache and load rules from database
            from events.management.cache.alert_rule_cache import AlertRuleCache
            alert_rule_cache = AlertRuleCache(redis_manager)

            # Load all alert rules from database into Redis cache
            cache_success = await alert_rule_cache.initialize_cache_from_db()
            if cache_success:
                logger.info("✅ Alert rule cache initialized and loaded from database")
            else:
                logger.warning("⚠️ Alert rule cache initialization completed with some failures")

            # Make alert rule cache globally available
            global alert_rule_cache_instance
            alert_rule_cache_instance = alert_rule_cache

            # Check for MITRE Rules Migration and Load if Needed
            try:
                logger.info("🔍 Checking MITRE rules migration status...")

                from dao.security_dao import SecurityDAO
                security_dao = SecurityDAO()

                # Check if migration marker exists and rules need to be loaded
                if await security_dao.should_load_mitre_rules():
                    logger.info("🎯 Loading default MITRE ATT&CK rules from migration...")
                    from mitre_default_loader import mitre_default_loader

                    # Load default MITRE rules into database (migration-triggered)
                    mitre_result = await mitre_default_loader.load_default_mitre_rules()

                    if mitre_result["status"] == "success":
                        # Mark migration as completed
                        await security_dao.mark_mitre_migration_completed()
                        logger.info(f"✅ Migration completed: {mitre_result['rules_loaded']}/{mitre_result['total_techniques']} MITRE rules loaded ({mitre_result['success_rate']:.1f}% success)")
                    else:
                        logger.warning(f"⚠️ MITRE rules migration completed with issues: {mitre_result.get('error', 'Unknown error')}")
                else:
                    mitre_count = await security_dao.get_mitre_rules_count()
                    logger.info(f"ℹ️ MITRE rules already loaded ({mitre_count}/286) or migration not required")

            except Exception as e:
                logger.error(f"❌ MITRE rules migration check failed: {e}")
                # Continue startup even if MITRE loading fails

            # Initialize Sigma Rule Cache and load rules from database
            from events.management.cache.sigma_rule_cache import SigmaRuleCache
            sigma_rule_cache = SigmaRuleCache(redis_manager)

            # Load all sigma rules from database into Redis cache (includes default MITRE rules)
            sigma_cache_success = await sigma_rule_cache.initialize_cache_from_db()
            if sigma_cache_success:
                logger.info("✅ Sigma rule cache initialized and loaded from database")
            else:
                logger.warning("⚠️ Sigma rule cache initialization completed with some failures")

            # Make sigma rule cache globally available
            global sigma_rule_cache_instance
            sigma_rule_cache_instance = sigma_rule_cache

        except Exception as e:
            logger.error(f"❌ Redis/Alert cache initialization failed: {e}")
            # This is not critical for startup, so don't fail
            alert_rule_cache_instance = None

        # Schedulers run in the API (or all-in-one) process, not in ingest
        # workers (LOGFORGE_ROLE, process_role.py).
        from process_role import runs_schedulers
        if runs_schedulers():
            # Initialize quota reset scheduler (disabled during development)
            # ENH-030: re-enabled. The scheduler was disabled pending "database
            # permissions"; the actual cause was that QuotaResetService was missing
            # from DatabaseLayer.AUTHORIZED_SERVICES, so construction raised
            # SecurityError. That registry gap is fixed.
            #
            # Without this running, tenant quotas never reset: usage accumulates
            # forever until tenants are wrongly blocked or wrongly billed.
            try:
                from services.quota_reset_service import get_quota_reset_scheduler
                scheduler = get_quota_reset_scheduler()
                asyncio.create_task(scheduler.start_scheduler())
                logger.info("Quota reset scheduler started")
            except Exception as e:
                # Billing correctness matters, but a scheduler failure must not
                # block the API from serving traffic. Logged at error level so it
                # is visible rather than silently skipped.
                logger.error(f"Failed to start quota reset scheduler: {e}")

            # Threat intelligence feeds (Phase 3): runs each tenant's due feeds.
            try:
                from threat_feed_scheduler import start_scheduler as start_threat_feeds
                if start_threat_feeds():
                    logger.info("Threat feed scheduler started")
            except Exception as e:
                logger.error(f"Failed to start the threat feed scheduler: {e}")

            # Saved searches (Phase 6): runs each tenant's due scheduled searches.
            try:
                from routers.searches_api import start_scheduler as start_saved_searches
                if start_saved_searches():
                    logger.info("Saved search scheduler started")
            except Exception as e:
                logger.error(f"Failed to start the saved search scheduler: {e}")

            # Storage tiers (Phase 12): buckets, the tiered policy and table TTLs,
            # then the hourly retention job (LOGFORGE_RETENTION_JOB).
            try:
                from routers.storage_tiers_api import start as start_storage_tiers
                if start_storage_tiers():
                    logger.info("Retention job started")
            except Exception as e:
                logger.error(f"Failed to start storage tiers: {e}")

            # Playbooks (Phase 13): start runs from new alerts and cases.
            try:
                from playbooks.service import start as start_playbooks
                if start_playbooks():
                    logger.info("Playbook dispatcher started")
                from integrations.sync_service import start as start_ticket_sync
                if start_ticket_sync():
                    logger.info("Ticket sync started")
                from routers.reports_api import start as start_reports
                if start_reports():
                    logger.info("Report scheduler started")
            except Exception as e:
                logger.error(f"Failed to start playbooks: {e}")

            # Stored daily risk (enterprise plan 3.3): hourly, LOGFORGE_RISK_HISTORY_JOB.
            try:
                from entity_risk_history import start as start_risk_history
                if start_risk_history():
                    logger.info("Risk history job started")
            except Exception as e:
                logger.error(f"Failed to start the risk history job: {e}")

            # Log patterns kept per service (enterprise plan 3.3): hourly, LOGFORGE_PATTERN_INDEX_JOB.
            try:
                from pattern_index import start as start_pattern_index
                if start_pattern_index():
                    logger.info("Pattern index job started")
            except Exception as e:
                logger.error(f"Failed to start the pattern index job: {e}")

            # Entity activity per hour for behaviour baselines (enterprise plan 3.3): LOGFORGE_ENTITY_ACTIVITY_JOB.
            try:
                from entity_activity import start as start_entity_activity
                if start_entity_activity():
                    logger.info("Entity activity job started")
            except Exception as e:
                logger.error(f"Failed to start the entity activity job: {e}")

            # Immutable audit log (enterprise plan Phase 6): LOGFORGE_AUDIT_SEAL_JOB.
            try:
                from routers.audit_chain_api import start as start_audit_seal
                if start_audit_seal():
                    logger.info("Audit sealing job started")
            except Exception as e:
                logger.error(f"Failed to start the audit sealing job: {e}")

            # Pull connectors (enterprise plan 2.1): one replica per tick (lease).
            if os.getenv("LOGFORGE_PULL_CONNECTORS", "on").lower() not in ("off", "false", "0"):
                try:
                    from connectors.runner import loop as connectors_loop
                    from connectors.store import ConnectorStore

                    asyncio.create_task(connectors_loop(lambda: ConnectorStore(get_clickhouse_client())))
                    logger.info("Pull connectors started")
                except Exception as e:
                    logger.error(f"Failed to start pull connectors: {e}")

        logger.info("All engines initialized successfully")

    except Exception as e:
        logger.error(f"Failed to initialize engines: {e}")
        raise

async def shutdown_engines():
    """Cleanup and shutdown all engines"""
    global event_publisher_manager, event_subscriber_manager, alert_rule_cache_instance

    logger.info("Shutting down application engines...")

    try:
        # First, gracefully shutdown all streaming connections
        try:
            from services.streaming_connection_manager import get_streaming_connection_manager
            streaming_manager = get_streaming_connection_manager()
            connection_count = streaming_manager.get_connection_count()
            if connection_count > 0:
                logger.info(f"Shutting down {connection_count} active streaming connections...")
            await streaming_manager.shutdown(timeout=5.0)
            logger.info("Streaming connections shutdown complete")
        except Exception as e:
            logger.warning(f"Error shutting down streaming connections: {e}")

        # Shutdown event system first
        if event_subscriber_manager:
            await event_subscriber_manager.stop()
            logger.info("Event subscriber manager stopped")

        if event_publisher_manager:
            await event_publisher_manager.stop()
            logger.info("Event publisher manager stopped")

        if alert_engine:
            await alert_engine.stop()
            logger.info("Alert engine stopped")

        if observability_engine:
            await observability_engine.shutdown()
            logger.info("Observability engine shutdown")

        # Cleanup Redis connection
        try:
            from events.management.cache import cleanup_redis
            await cleanup_redis()
            logger.info("Redis connection cleaned up")
        except Exception as e:
            logger.warning(f"Error cleaning up Redis: {e}")

        # Stop quota reset scheduler (ENH-030)
        try:
            from services.quota_reset_service import get_quota_reset_scheduler
            get_quota_reset_scheduler().stop_scheduler()
            logger.info("Quota reset scheduler stopped")
        except Exception as e:
            logger.warning(f"Failed to stop quota reset scheduler: {e}")

        if clickhouse_client:
            clickhouse_client.close()
            logger.info("ClickHouse connection closed")

        logger.info("All engines shutdown successfully")

    except Exception as e:
        logger.error(f"Error during shutdown: {e}")

def setup_router_dependencies():
    """Setup dependencies for all routers"""
    from routers import ingestion, query, dashboard, storage, alerts

    # Setup router dependencies
    ingestion.setup_dependencies(parser_factory, process_logs_background, process_logs_and_tracking_background,
                                 publish_logs_durably)
    query.setup_dependencies(query_engine, clickhouse_client)
    dashboard.setup_dependencies(dashboard_engine)
    storage.setup_dependencies(ttl_manager)
    alerts.setup_dependencies(alert_engine)

async def wait_for(check, what: str, attempts: int = 30, delay: float = 2.0) -> None:
    """Call `check` until it doesn't raise; after `attempts` tries, fail startup with the last error."""
    last = None
    for attempt in range(1, attempts + 1):
        try:
            result = check()
            if asyncio.iscoroutine(result):
                await result
            return
        except Exception as e:
            last = e
            logger.warning(f"Waiting for {what} ({attempt}/{attempts}): {e}")
            await asyncio.sleep(delay)
    raise RuntimeError(f"{what} isn't reachable: {last}")


def _ping_clickhouse() -> None:
    from app_config import clickhouse_settings

    _no_clickhouse_sessions()
    get_client(**clickhouse_settings(), connect_timeout=3).query("SELECT 1")


@asynccontextmanager
async def lifespan(app):
    """Application lifespan manager"""
    global config

    # Startup
    logger.info("Starting Logforge API server...")

    # ENH-005: validate secrets BEFORE anything else starts. Outside
    # development this raises and aborts startup rather than serving traffic
    # with a publicly known JWT signing key. Deliberately the first step so a
    # misconfigured deployment fails fast and loudly.
    from security_config import validate_security_configuration
    validate_security_configuration()

    # ClickHouse may still be starting (compose, a rolling restart): wait for it rather
    # than fail half-way through startup. A startup that still fails stops the server
    # (uvicorn --lifespan on) instead of serving with nothing initialised.
    await wait_for(_ping_clickhouse, "ClickHouse",
                   attempts=int(os.getenv("LOGFORGE_STARTUP_WAIT_ATTEMPTS", "30")))

    # Load configuration
    config = load_config()
    logger.info("Configuration loaded")

    # Initialize engines
    await initialize_engines()

    # Setup router dependencies
    setup_router_dependencies()

    # Start storage quota sync service
    try:
        from services.storage_quota_sync_service import storage_quota_sync_service
        storage_quota_sync_service.start_periodic_sync()
        logger.info("Storage quota sync service started")
    except Exception as e:
        logger.warning(f"Failed to start storage quota sync service: {str(e)}")

    # Initialize write buffer service for batched ClickHouse writes
    try:
        from services.write_buffer_service import init_write_buffer, BufferConfig
        # Configure buffer: flush every 100 logs or 100ms, whichever comes first
        buffer_config = BufferConfig(
            max_buffer_size=100,
            flush_interval_ms=100
        )
        await init_write_buffer(buffer_config)
        logger.info("Write buffer service started (batch size: 100, interval: 100ms)")
    except Exception as e:
        logger.warning(f"Failed to start write buffer service: {str(e)}")

    # Initialize connection pools for improved performance
    try:
        from utils.connection_pool import initialize_pools
        await initialize_pools()
        logger.info("Connection pools initialized (ClickHouse + HTTP)")
    except Exception as e:
        logger.warning(f"Failed to initialize connection pools: {str(e)}")

    # ENH-009: bounded ingest worker pool. Must start before traffic is served,
    # because `process_logs_and_tracking_background()` submits to it -- a batch
    # arriving before startup is explicitly dropped and counted rather than
    # silently lost.
    from ingest_pipeline import start_ingest_pipeline
    await start_ingest_pipeline()

    # Ingest metering for the free tier (LICENSING.md): flushed every minute.
    import ingest_meter
    ingest_meter.start()
    import licensing
    from process_role import role as process_role
    if process_role() != "worker":
        licensing.start()
    logger.info(f"Process role: {process_role()}")

    logger.info("Logforge API server started successfully")

    yield

    # Shutdown
    logger.info("Shutting down Logforge API server...")

    # Stop storage quota sync service
    try:
        from services.storage_quota_sync_service import storage_quota_sync_service
        storage_quota_sync_service.stop_periodic_sync()
        logger.info("Storage quota sync service stopped")
    except Exception as e:
        logger.warning(f"Failed to stop storage quota sync service: {str(e)}")

    # Shutdown write buffer service (flushes remaining logs)
    try:
        import ingest_meter
        await asyncio.to_thread(ingest_meter.flush_now)
    except Exception as e:
        logger.warning(f"Failed to flush the ingest meter: {str(e)}")
    try:
        from services.write_buffer_service import shutdown_write_buffer
        await shutdown_write_buffer()
        logger.info("Write buffer service stopped (remaining logs flushed)")
    except Exception as e:
        logger.warning(f"Failed to stop write buffer service: {str(e)}")

    # ENH-009: drain the ingest pipeline BEFORE tearing down connections, so
    # batches already accepted from customers get a bounded chance to complete.
    try:
        from ingest_pipeline import stop_ingest_pipeline
        await stop_ingest_pipeline()
        logger.info("Ingest pipeline stopped")
    except Exception as e:
        logger.warning(f"Failed to stop ingest pipeline: {str(e)}")

    # Close connection pools
    try:
        from utils.connection_pool import close_pools
        await close_pools()
        logger.info("Connection pools closed")
    except Exception as e:
        logger.warning(f"Failed to close connection pools: {str(e)}")

    await shutdown_engines()
    logger.info("Logforge API server shutdown complete")
