"""
Ross House Rentals — Standalone FastAPI Backend
================================================
Property management API for Ross House Rentals LLC.
Handles: Auth, Properties, Tenants, Chat, Payments, Contracts, and more.
"""
import os
import sys
import logging
from datetime import datetime
from contextlib import asynccontextmanager

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient

from rental.background_job_policy import should_disable_background_jobs
from rental.runtime_business_boundary import deployed_cors_origins, resolve_database_name

# ─── Configuration ────────────────────────────────────────────
MONGO_URL = os.environ.get("MONGO_URL", "")
DB_NAME = resolve_database_name(os.environ)
# Security: Generate secure default if not set, log warning
_default_secret = "ross-house-" + os.urandom(16).hex()
SECRET_KEY = os.environ.get("JWT_SECRET_KEY", os.environ.get("JWT_SECRET", _default_secret))
if "ross-house-" in SECRET_KEY and len(SECRET_KEY) < 40:
    import warnings
    warnings.warn("⚠️ Using default JWT secret! Set JWT_SECRET_KEY in environment for production.")
PORT = int(os.environ.get("PORT", 8001))

# ─── Logging ──────────────────────────────────────────────────
class _BelowWarningFilter(logging.Filter):
    def filter(self, record):
        return record.levelno < logging.WARNING


_log_formatter = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
_stdout_handler = logging.StreamHandler(sys.stdout)
_stdout_handler.setLevel(logging.DEBUG)
_stdout_handler.addFilter(_BelowWarningFilter())
_stdout_handler.setFormatter(_log_formatter)

_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setLevel(logging.WARNING)
_stderr_handler.setFormatter(_log_formatter)

_root_logger = logging.getLogger()
_root_logger.handlers.clear()
_root_logger.setLevel(logging.INFO)
_root_logger.addHandler(_stdout_handler)
_root_logger.addHandler(_stderr_handler)

# Uvicorn installs its own stderr handlers before importing this app. Replace
# them so Railway receives INFO/access logs on stdout and warnings/errors on stderr.
for _logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    _uvicorn_logger = logging.getLogger(_logger_name)
    _uvicorn_logger.handlers.clear()
    _uvicorn_logger.addHandler(_stdout_handler)
    _uvicorn_logger.addHandler(_stderr_handler)
    _uvicorn_logger.propagate = False

# Successful outbound requests are routine telemetry, not application events.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ─── Database ─────────────────────────────────────────────────
client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]

# ─── Load API keys stored in DB into os.environ (BEFORE routers import) ───
# Allows rotating 3rd-party keys (SendGrid, Twilio, Lob, Plaid, etc.) from
# the Admin Panel without rebuilding or redeploying.
try:
    from rental.api_keys_router import load_db_keys_into_env
    load_db_keys_into_env(MONGO_URL, DB_NAME)
except Exception as e:
    logger.warning(f"⚠️ DB API keys not loaded (using .env only): {e}")


# ─── Lifespan ─────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🏠 Ross House Rentals API starting...")
    logger.info(f"   Database: {DB_NAME}")

    # Initialize rental storage if key available
    try:
        from rental_storage_service import init_storage
        init_storage()
        logger.info("   ✅ Object Storage initialized")
    except Exception as e:
        logger.warning(f"   ⚠️ Object Storage deferred: {e}")

    # Ensure Phase 1 security indexes (sessions, rate limit TTL, audit logs)
    try:
        await db.auth_sessions.create_index("sid", unique=True)
        await db.auth_sessions.create_index("user_id")
        await db.auth_sessions.create_index("expires_at")
        await db.auth_sessions.create_index("revoked_at")
        await db.rate_limit_events.create_index("created_at", expireAfterSeconds=3600)
        await db.rate_limit_events.create_index([("endpoint", 1), ("key", 1), ("created_at", -1)])
        await db.password_resets.create_index("expires_at", expireAfterSeconds=0)
        await db.admin_audit_logs.create_index([("timestamp", -1)])
        await db.admin_audit_logs.create_index([("admin_user_id", 1), ("timestamp", -1)])
        await db.admin_audit_logs.create_index([("action", 1), ("timestamp", -1)])
        logger.info("   ✅ Phase 1 security indexes ready")
    except Exception as e:
        logger.warning(f"   ⚠️ Security indexes deferred: {e}")

    # Ensure Mashvisor cache indexes
    try:
        from rental.mashvisor_cache import ensure_indexes as cache_ensure_indexes
        await cache_ensure_indexes()
        logger.info("   ✅ Mashvisor Cache indexes ready")
    except Exception as e:
        logger.warning(f"   ⚠️ Mashvisor Cache indexes deferred: {e}")

    # Ensure Admin 2FA indexes
    try:
        from rental.admin_2fa_router import ensure_indexes as admin_2fa_indexes
        await admin_2fa_indexes(db)
        logger.info("   ✅ Admin 2FA indexes ready")
    except Exception as e:
        logger.warning(f"   ⚠️ Admin 2FA indexes deferred: {e}")

    # Ensure Analytics AI cache indexes
    try:
        from rental.analytics_ai_router import ensure_indexes as _ai_ix
        await _ai_ix(db)
        logger.info("   ✅ Analytics AI indexes ready")
    except Exception as e:
        logger.warning(f"   ⚠️ Analytics AI indexes deferred: {e}")

    # Ensure Lease Renewals indexes
    try:
        from rental.lease_renewals_router import ensure_indexes as _lr_ix
        await _lr_ix(db)
        logger.info("   ✅ Lease Renewals indexes ready")
    except Exception as e:
        logger.warning(f"   ⚠️ Lease Renewals indexes deferred: {e}")

    # Ensure inspection lifecycle indexes
    try:
        from rental.inspection_security_router import ensure_indexes as _inspection_ix
        await _inspection_ix(db)
        logger.info("   ✅ Inspection indexes ready")
    except Exception as e:
        logger.warning(f"   ⚠️ Inspection indexes deferred: {e}")

    # Optional NOAA/NCEI historical weather storage. This is safe to initialize
    # even when no NCEI token has been configured.
    try:
        from rental.ncei_history import ensure_indexes as _ncei_ix
        await _ncei_ix(db)
        logger.info("   ✅ NCEI historical weather indexes ready")
    except Exception as e:
        logger.warning(f"   ⚠️ NCEI historical weather indexes deferred: {e}")

    from rental.notification_center import ensure_indexes as notification_indexes
    await notification_indexes(db)
    from rental.store_notifications import ensure_indexes as store_notification_indexes
    await store_notification_indexes(db)

    # Initialize climate indexes only after explicit provider activation.
    if os.getenv('CLIMATE_ENABLED') == 'true':
        from rental.climate_router import ensure_indexes as climate_indexes
        await climate_indexes(db)

    # Read-only climate telemetry is isolated from the general autonomous-job gate.
    # It may run in staging because it only reads thermostat/weather providers and
    # persists history/alert state; it never sends thermostat commands.
    climate_telemetry_task = None
    try:
        import asyncio
        from rental.climate_monitor import telemetry_enabled, telemetry_loop
        if telemetry_enabled():
            climate_telemetry_task = asyncio.create_task(telemetry_loop(db))
            logger.info("   ✅ Climate read-only telemetry worker scheduled")
        else:
            logger.info("   ⏸️ Climate telemetry disabled (explicit opt-in required)")
    except Exception as e:
        logger.warning(f"   ⚠️ Climate telemetry not started: {e}")

    # Staging must never execute general autonomous jobs (payments, messages, or syncs).
    # DISABLE_BACKGROUND_JOBS also provides an explicit kill switch elsewhere.
    if should_disable_background_jobs():
        logger.warning("   ⏸️ General background jobs disabled for this environment")
        yield
        if climate_telemetry_task and not climate_telemetry_task.done():
            climate_telemetry_task.cancel()
            try:
                await climate_telemetry_task
            except asyncio.CancelledError:
                pass
        client.close()
        logger.info("🏠 Ross House Rentals API stopped.")
        return

    # Automatic schedule execution can write to physical thermostats. It remains
    # behind the global job safety gate plus its dedicated write-capable flag.
    climate_schedule_task = None
    try:
        from rental.climate_monitor import schedule_worker_enabled, schedule_loop
        if schedule_worker_enabled():
            climate_schedule_task = asyncio.create_task(schedule_loop(db))
            logger.info("   ✅ Climate schedule execution worker scheduled")
        else:
            logger.info("   ⏸️ Climate schedule worker disabled (explicit write opt-in required)")
    except Exception as e:
        logger.warning(f"   ⚠️ Climate schedule worker not started: {e}")

    # Inspection emails are side-effecting: require an explicit opt-in even when
    # the environment-wide background-job policy permits autonomous work.
    inspection_delivery_task = None
    try:
        import asyncio
        from rental.inspection_delivery_worker import inspection_delivery_loop, worker_enabled
        if worker_enabled():
            inspection_delivery_task = asyncio.create_task(inspection_delivery_loop(db))
            logger.info("   ✅ Inspection delivery worker scheduled")
        else:
            logger.warning("   ⏸️ Inspection delivery worker disabled (explicit opt-in required)")
    except Exception as e:
        logger.warning(f"   ⚠️ Inspection delivery worker not started: {e}")

    # Start property/contract sync cron job in the background
    sync_task = None
    try:
        import asyncio
        from rental.property_sync_cron import property_sync_loop
        sync_task = asyncio.create_task(property_sync_loop())
        logger.info("   ✅ Property-Contract sync cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Property-sync cron not started: {e}")

    # Start rent-payment auto-generation cron job (creates pending payments
    # for every active contract each month; applies $50 late fee after day 5).
    try:
        from rental.rent_payment_cron import rent_payment_loop
        rent_task = asyncio.create_task(rent_payment_loop())
        logger.info("   ✅ Rent-payment auto-gen cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Rent-payment cron not started: {e}")

    # Start autopay cron — charges saved cards on the configured day_of_month
    autopay_task = None
    try:
        from rental.autopay_cron import autopay_loop
        autopay_task = asyncio.create_task(autopay_loop())
        logger.info("   ✅ Autopay cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Autopay cron not started: {e}")

    from rental.notification_center import scheduler as notification_scheduler
    asyncio.create_task(notification_scheduler())

    # Start newsletter scheduler — sends scheduled/recurring campaigns
    try:
        from rental.newsletter_pro_router import newsletter_scheduler_loop
        asyncio.create_task(newsletter_scheduler_loop())
        logger.info("   ✅ Newsletter scheduler started")
    except Exception as e:
        logger.warning(f"   ⚠️ Newsletter scheduler not started: {e}")

    # Start app-adoption re-engagement email cron (weekly)
    reengage_task = None
    try:
        from rental.app_adoption_reengage_cron import reengagement_loop
        reengage_task = asyncio.create_task(reengagement_loop())
        logger.info("   ✅ App-adoption re-engagement cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Re-engagement cron not started: {e}")

    # Start weekly metrics digest cron (Monday 8AM CT)
    digest_task = None
    try:
        from rental.weekly_digest_cron import weekly_digest_loop
        digest_task = asyncio.create_task(weekly_digest_loop())
        logger.info("   ✅ Weekly digest cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Weekly digest cron not started: {e}")

    # Start obituary scan cron (lunes 9AM CT — probate/herencias)
    obit_task = None
    radar_task = None
    try:
        from rental.client_radar_router import client_radar_scan_loop
        radar_task = asyncio.create_task(client_radar_scan_loop())
        logger.info("   ✅ Client radar cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Client radar cron not started: {e}")
    try:
        from rental.contact_enrichment_router import obituary_scan_loop
        obit_task = asyncio.create_task(obituary_scan_loop())
        logger.info("   ✅ Obituary scan cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Obituary scan cron not started: {e}")

    # Start struck-off request cron (día 1 de cada mes — Tax Office)
    struckoff_task = None
    try:
        from rental.contact_enrichment_router import struckoff_request_loop
        struckoff_task = asyncio.create_task(struckoff_request_loop())
        logger.info("   ✅ Struck-off request cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Struck-off cron not started: {e}")

    # Start Plaid bank sync cron (daily + alertas de movimientos grandes)
    plaid_task = None
    try:
        from rental.plaid_sync_cron import plaid_sync_loop
        plaid_task = asyncio.create_task(plaid_sync_loop())
        logger.info("   ✅ Plaid bank sync cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Plaid sync cron not started: {e}")

    # Start property tax reminder cron (Dec 1 & Jan 15, 9AM CT)
    tax_task = None
    try:
        from rental.tax_reminder_cron import tax_reminder_loop
        tax_task = asyncio.create_task(tax_reminder_loop())
        logger.info("   ✅ Tax reminder cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Tax reminder cron not started: {e}")

    # Start 1099-NEC deadline reminder cron (Jan 10 & Jan 28, 9AM CT)
    tax_1099_task = None
    try:
        from rental.tax_1099_router import tax_1099_deadline_loop
        tax_1099_task = asyncio.create_task(tax_1099_deadline_loop())
        logger.info("   ✅ 1099-NEC deadline cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ 1099-NEC deadline cron not started: {e}")

    # Start City of Dumas utilities cron (daily 8AM CT)
    city_utils_task = None
    try:
        from rental.city_utilities_router import city_utilities_loop
        city_utils_task = asyncio.create_task(city_utilities_loop())
        logger.info("   ✅ City utilities cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ City utilities cron not started: {e}")

    # Start daily county tax-due sync (Moore County eSearch)
    tax_sync_task = None
    try:
        from rental.property_taxes_router import property_tax_sync_loop
        tax_sync_task = asyncio.create_task(property_tax_sync_loop())
        logger.info("   ✅ Property tax sync cron scheduled (daily)")
    except Exception as e:
        logger.warning(f"   ⚠️ Property tax sync cron not started: {e}")

    # Start deal finder auto-scan cron (nightly county sweep + alerts)
    deal_finder_task = None
    try:
        from rental.deal_finder_cron import deal_finder_scan_loop
        deal_finder_task = asyncio.create_task(deal_finder_scan_loop())
        logger.info("   ✅ Deal finder auto-scan cron scheduled (daily)")
    except Exception as e:
        logger.warning(f"   ⚠️ Deal finder cron not started: {e}")

    # Start drip email cron (bilingual template queue, N per week)
    drip_task = None
    try:
        from rental.drip_cron import drip_loop
        drip_task = asyncio.create_task(drip_loop())
        logger.info("   ✅ Drip email cron scheduled")
    except Exception as e:
        logger.warning(f"   ⚠️ Drip cron not started: {e}")

    yield

    # Graceful shutdown of autonomous workers and cron jobs.
    if climate_telemetry_task and not climate_telemetry_task.done():
        climate_telemetry_task.cancel()
        try:
            await climate_telemetry_task
        except asyncio.CancelledError:
            pass

    if climate_schedule_task and not climate_schedule_task.done():
        climate_schedule_task.cancel()
        try:
            await climate_schedule_task
        except asyncio.CancelledError:
            pass

    if inspection_delivery_task and not inspection_delivery_task.done():
        inspection_delivery_task.cancel()
        try:
            await inspection_delivery_task
        except asyncio.CancelledError:
            pass

    if sync_task and not sync_task.done():
        sync_task.cancel()
        try:
            await sync_task
        except Exception:
            pass

    if reengage_task and not reengage_task.done():
        reengage_task.cancel()
        try:
            await reengage_task
        except Exception:
            pass

    if digest_task and not digest_task.done():
        digest_task.cancel()
        try:
            await digest_task
        except Exception:
            pass

    if obit_task and not obit_task.done():
        obit_task.cancel()
        try:
            await obit_task
        except Exception:
            pass

    if struckoff_task and not struckoff_task.done():
        struckoff_task.cancel()
        try:
            await struckoff_task
        except Exception:
            pass

    if tax_task and not tax_task.done():
        tax_task.cancel()
        try:
            await tax_task
        except Exception:
            pass

    if deal_finder_task and not deal_finder_task.done():
        deal_finder_task.cancel()
        try:
            await deal_finder_task
        except Exception:
            pass

    if drip_task and not drip_task.done():
        drip_task.cancel()
        try:
            await drip_task
        except Exception:
            pass

    client.close()
    logger.info("🏠 Ross House Rentals API stopped.")


# ─── App ──────────────────────────────────────────────────────
app = FastAPI(
    title="Ross House Rentals API",
    version="1.0.0",
    description="Property Management Backend for Ross House Rentals LLC",
    lifespan=lifespan,
)

# ─── CORS ─────────────────────────────────────────────────────
# Security: production and staging use explicit, environment-bound origins.
ALLOWED_ORIGINS = list(deployed_cors_origins(os.environ))

_ENV = os.environ.get("ENVIRONMENT", "").lower()
_IS_DEV = _ENV in ("development", "dev", "local")

# Admin website session cookie -> Authorization header (rental/admin_cookie_session.py)
from rental.admin_cookie_session import AdminCookieAuthMiddleware
app.add_middleware(AdminCookieAuthMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _IS_DEV else ALLOWED_ORIGINS,
    allow_origin_regex=None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Health Check ─────────────────────────────────────────────
@app.get("/api/health")
async def health_check():
    """Health check endpoint"""
    try:
        await db.command("ping")
        db_status = "connected"
    except Exception:
        db_status = "disconnected"

    from rental.api_keys_router import get_last_load_stats
    return {
        "status": "ok",
        "service": "Ross House Rentals API",
        "version": "1.0.0",
        "database": db_status,
        "database_name": DB_NAME,
        "db_keys": get_last_load_stats(),
        "timestamp": datetime.utcnow().isoformat(),
    }


# ─── Register Rental Routers ─────────────────────────────────
try:
    from rental.shared import set_db
    set_db(db)

    # ── Initialize Mashvisor Cache ──
    from rental.mashvisor_cache import init_cache, ensure_indexes as cache_ensure_indexes
    init_cache(db)

    from rental.auth_router import router as auth_router
    from rental.properties_router import router as properties_router
    from rental.tenant_router import router as tenant_router
    from rental.dnc_registry_router import router as dnc_registry_router
    from rental.contracts_router import router as contracts_router
    from rental.finances_router import router as finances_router
    from rental.receipt_scanner_router import router as receipt_scanner_router
    from rental.owner_router import router as owner_router
    from rental.stripe_router import router as stripe_router
    from rental.investments_router import router as investments_router
    from rental.legal_router import router as legal_router
    from rental.communications_router import router as communications_router
    from rental.signatures_router import router as signatures_router
    from rental.chat_router import router as chat_router
    from rental.mashvisor_routes import router as mashvisor_router
    from rental.mashvisor_routes import public_router as mashvisor_public_router
    from rental.faq_router import router as faq_router
    from rental.faq_router import public_router as faq_public_router
    from rental.emergency_contacts_router import router as emergency_contacts_router
    from rental.utility_payments_router import router as utility_payments_router
    from rental.tenant_utilities_router import router as tenant_utilities_router
    from rental.credit_builder_router import router as credit_builder_router
    from rental.consent_forms_router import router as consent_forms_router
    from rental.xcel_energy_router import router as xcel_energy_router
    from rental.utility_billing_router import router as utility_billing_router
    from rental.tenant_invoices_router import router as tenant_invoices_router
    from rental.property_entity_router import router as property_entity_router
    from rental.utility_ocr_router import router as utility_ocr_router
    from rental.vault_router import router as vault_router
    from rental.payment_links_router import router as payment_links_router
    from rental.vault_cards_router import router as vault_cards_router
    from rental.feature_flags import router as feature_flags_router
    from rental.tenant_selection import router as tenant_selection_router
    from rental.tenant_inspections_router import router as tenant_inspections_router
    from rental.reports_router import router as reports_router
    from rental.syndication_router import router as syndication_router
    from rental.tenant_leads_router import router as tenant_leads_router
    from rental.newsletter_router import router as newsletter_router
    from rental.tax_reminder_cron import router as tax_reminder_router
    from rental.city_utilities_router import router as city_utilities_router
    from rental.service_providers_router import router as service_providers_router
    from rental.ai_brain_router import router as ai_brain_router
    from rental.chatbot_router import router as chatbot_router
    from rental.visitor_analytics_router import router as visitor_analytics_router
    from rental.admin_2fa_router import router as admin_2fa_router, ensure_indexes as admin_2fa_indexes
    from rental.analytics_ai_router import router as analytics_ai_router, ensure_indexes as analytics_ai_indexes
    from rental.lease_renewals_router import router as lease_renewals_router, ensure_indexes as lease_renewals_indexes
    from rental.pm_waitlist_router import router as pm_waitlist_router
    from rental.title_companies_router import router as title_companies_router
    from rental.app_adoption_router import router as app_adoption_router
    from rental.notification_center import router as notification_center_router
    from rental.resident_store import router as resident_store_router
    from rental.social_poster_router import router as social_poster_router
    from rental.tiktok_router import router as tiktok_router
    from rental.facebook_router import router as facebook_router
    from rental.payment_processors_router import router as payment_processors_router
    from rental.email_inbox_router import router as email_inbox_router
    from rental.screening_router import router as screening_router
    from rental.property_taxes_router import router as property_taxes_router
    from rental.admin_nav_router import router as admin_nav_router
    from rental.units_router import router as units_router
    from rental.tax_1099_router import router as tax_1099_router
    from rental.listing_feed_router import router as listing_feed_router
    from rental.plaid_router import router as plaid_router
    from rental.deal_finder_router import router as deal_finder_router
    from rental.contact_enrichment_router import router as contact_enrichment_router
    from rental.drip_router import router as drip_router
    from rental.api_keys_router import router as api_keys_router
    from rental.ncei_history_router import router as ncei_history_router
    from rental.newsletter_pro_router import router as newsletter_pro_router
    from rental.zelle_router import router as zelle_router
    from rental.client_radar_router import router as client_radar_router
    from rental.helcim_vault_router import router as helcim_vault_router
    from rental.helcim_reporting_router import router as helcim_reporting_router
    from rental.manual_confirmations_router import router as manual_confirmations_router
    from rental.maintenance_technician_router import router as maintenance_technician_router

    app.include_router(auth_router, prefix="/api")
    from rental.sessions_router import router as sessions_router
    app.include_router(sessions_router, prefix="/api")
    from rental.refresh_router import router as refresh_router
    app.include_router(refresh_router, prefix="/api")
    from rental.auth_metrics import router as auth_metrics_router
    app.include_router(auth_metrics_router, prefix="/api")
    app.include_router(properties_router, prefix="/api")
    app.include_router(tenant_router, prefix="/api")
    app.include_router(dnc_registry_router, prefix="/api")
    app.include_router(contracts_router, prefix="/api")
    app.include_router(finances_router, prefix="/api")
    app.include_router(receipt_scanner_router, prefix="/api")
    app.include_router(owner_router, prefix="/api")
    app.include_router(stripe_router, prefix="/api")
    app.include_router(investments_router, prefix="/api")
    app.include_router(legal_router, prefix="/api")
    app.include_router(communications_router, prefix="/api")
    app.include_router(signatures_router, prefix="/api")
    app.include_router(chat_router, prefix="/api")
    app.include_router(mashvisor_router, prefix="/api")
    app.include_router(mashvisor_public_router, prefix="/api")
    app.include_router(faq_router, prefix="/api")
    app.include_router(faq_public_router, prefix="/api")
    app.include_router(emergency_contacts_router, prefix="/api")
    app.include_router(utility_payments_router, prefix="/api")
    app.include_router(tenant_utilities_router, prefix="/api")
    app.include_router(credit_builder_router, prefix="/api")
    app.include_router(consent_forms_router, prefix="/api")
    app.include_router(xcel_energy_router, prefix="/api")
    app.include_router(utility_billing_router, prefix="/api")
    app.include_router(tenant_invoices_router, prefix="/api")
    app.include_router(property_entity_router, prefix="/api")
    app.include_router(utility_ocr_router, prefix="/api")
    app.include_router(vault_router, prefix="/api")
    app.include_router(payment_links_router, prefix="/api")
    app.include_router(vault_cards_router, prefix="/api")
    app.include_router(feature_flags_router, prefix="/api")
    app.include_router(tenant_selection_router, prefix="/api")
    app.include_router(tenant_inspections_router, prefix="/api")
    app.include_router(reports_router, prefix="/api")
    app.include_router(syndication_router, prefix="/api")
    app.include_router(tenant_leads_router, prefix="/api")
    app.include_router(newsletter_router, prefix="/api")
    app.include_router(tax_reminder_router, prefix="/api")
    app.include_router(city_utilities_router, prefix="/api")
    app.include_router(service_providers_router, prefix="/api")
    app.include_router(chatbot_router, prefix="/api")
    app.include_router(visitor_analytics_router, prefix="/api")
    app.include_router(admin_2fa_router, prefix="/api")
    app.include_router(analytics_ai_router, prefix="/api")
    app.include_router(lease_renewals_router, prefix="/api")
    app.include_router(pm_waitlist_router, prefix="/api")
    app.include_router(title_companies_router, prefix="/api")
    app.include_router(app_adoption_router, prefix="/api")
    app.include_router(notification_center_router, prefix="/api")
    app.include_router(resident_store_router, prefix="/api")
    app.include_router(social_poster_router, prefix="/api")
    app.include_router(tiktok_router, prefix="/api")
    app.include_router(facebook_router, prefix="/api")
    app.include_router(payment_processors_router, prefix="/api")
    app.include_router(email_inbox_router, prefix="/api")
    app.include_router(screening_router, prefix="/api")
    app.include_router(units_router, prefix="/api")
    app.include_router(tax_1099_router, prefix="/api")
    app.include_router(listing_feed_router, prefix="/api")
    app.include_router(plaid_router, prefix="/api")
    app.include_router(deal_finder_router, prefix="/api")
    app.include_router(contact_enrichment_router, prefix="/api")
    app.include_router(drip_router, prefix="/api")
    app.include_router(api_keys_router, prefix="/api")
    app.include_router(ncei_history_router, prefix="/api")
    app.include_router(newsletter_pro_router, prefix="/api")
    app.include_router(zelle_router, prefix="/api")
    app.include_router(client_radar_router, prefix="/api")
    app.include_router(helcim_vault_router, prefix="/api")
    app.include_router(helcim_reporting_router, prefix="/api")
    app.include_router(manual_confirmations_router, prefix="/api")
    app.include_router(maintenance_technician_router, prefix="/api")
    app.include_router(property_taxes_router, prefix="/api")
    app.include_router(admin_nav_router, prefix="/api")
    from rental.climate_router import router as climate_router
    app.include_router(climate_router, prefix="/api")
    # Synthetic fixture routes do not exist outside the explicit staging environment.
    if _ENV == "staging":
        from rental.staging_renewal_fixture_router import router as staging_fixture_router
        from rental.staging_inspection_fixture_router import router as staging_inspection_fixture_router
        app.include_router(staging_fixture_router, prefix="/api")
        app.include_router(staging_inspection_fixture_router, prefix="/api")
    # ensure_indexes() awaited inside lifespan startup.

    logger.info("  ✅ Credit Builder Router")
    logger.info("  ✅ Consent Forms Router")
    logger.info("  ✅ Syndication Router (Investor Portal)")

    # ── Initialize AI Brain ──
    from rental.ai_brain import RossHouseAIBrain
    from rental.ai_brain_router import router as ai_brain_router, set_ai_brain as set_router_brain
    from rental.chat_router import set_ai_brain as set_chat_ai_brain
    from rental.facebook_router import set_ai_brain as set_fb_ai_brain

    ai_brain = RossHouseAIBrain(db)
    set_router_brain(ai_brain)
    set_chat_ai_brain(ai_brain)
    set_fb_ai_brain(ai_brain)
    app.include_router(ai_brain_router, prefix="/api")
    logger.info("🧠 AI Brain initialized and connected to chat")

    logger.info("✅ All rental routers + AI Brain registered successfully")

except Exception as e:
    import traceback
    error_msg = f"❌ Failed to register rental routers: {e}"
    logger.error(error_msg)
    logger.error(traceback.format_exc())
    # Re-raise to make the error visible in Railway logs
    print(error_msg)
    print(traceback.format_exc())
    raise RuntimeError(error_msg) from e


# ─── Static photo serving ─────────────────────────────────────
from fastapi.staticfiles import StaticFiles
import pathlib

photos_dir = pathlib.Path("property_photos")
photos_dir.mkdir(exist_ok=True)
app.mount("/property_photos", StaticFiles(directory=str(photos_dir)), name="property_photos")


# ─── Image Upload Endpoint ─────────────────────────────────────
from fastapi import UploadFile, File, HTTPException, Header
import uuid

@app.post("/api/upload/image")
async def upload_image(
    file: UploadFile = File(...),
    authorization: str = Header(None)
):
    """Upload an image and return the URL. Used for receipts, photos, etc."""

    # SECURITY: validate the bearer token instead of accepting any non-empty
    # string. Prevents unauthenticated 10MB uploads. Accepts any valid token
    # signed with our JWT secret (tenant, marketplace or admin).
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authorization header required")
    import jwt as _jwt
    _token = authorization.split(" ", 1)[1].strip()
    # Only accept the strong secret used by real auth tokens (TENANT_JWT_SECRET).
    # The old JWT_SECRET_KEY had a guessable default and must NOT be trusted here.
    _sec = os.environ.get("TENANT_JWT_SECRET")
    _valid = False
    if _sec:
        try:
            _jwt.decode(_token, _sec, algorithms=["HS256"])
            _valid = True
        except Exception:
            _valid = False
    if not _valid:
        raise HTTPException(status_code=401, detail="Token inválido")

    # Validate file type
    allowed_types = ["image/jpeg", "image/png", "image/gif", "image/webp", "image/heic", "application/pdf"]
    content_type = file.content_type or "application/octet-stream"
    if content_type not in allowed_types:
        raise HTTPException(status_code=400, detail=f"File type {content_type} not allowed")
    
    # Read file content
    content = await file.read()
    if len(content) > 10 * 1024 * 1024:  # 10MB limit
        raise HTTPException(status_code=400, detail="File too large (max 10MB)")
    
    # Generate unique filename
    ext = file.filename.split(".")[-1] if "." in file.filename else "jpg"
    unique_name = f"receipts/{datetime.utcnow().strftime('%Y/%m')}/{uuid.uuid4().hex}.{ext}"
    
    try:
        # Try object storage first
        from rental_storage_service import put_object, init_storage
        init_storage()
        result = put_object(unique_name, content, content_type)
        
        # Return URL based on storage type
        if result.get("storage_type") == "object_storage":
            image_url = result.get("url", result.get("public_url", ""))
        else:
            # MongoDB fallback - return base64 data URL
            image_url = result.get("base64_data", "")
        
        return {
            "success": True,
            "url": image_url,
            "image_url": image_url,
            "filename": file.filename,
            "size": len(content),
            "storage_type": result.get("storage_type", "unknown")
        }
    except Exception as e:
        logger.error(f"Upload failed: {e}")
        # Fallback to base64 if storage fails
        import base64
        b64_data = base64.b64encode(content).decode('utf-8')
        image_url = f"data:{content_type};base64,{b64_data}"
        return {
            "success": True,
            "url": image_url,
            "image_url": image_url,
            "filename": file.filename,
            "size": len(content),
            "storage_type": "base64_fallback"
        }


# ─── Run ──────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=PORT, reload=False)
