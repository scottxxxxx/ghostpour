import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.database import init_db
from app.middleware.request_logging import RequestLoggingMiddleware, StreamingBypassMiddleware
from app.models.feature import load_feature_config
from app.models.tier import load_tier_config
from app.routers import generated_files as generated_files_router
from app.routers import generations as generations_router
from app.routers import devices as devices_router
from app.routers import (
    account,
    acquisition,
    app_version,
    apple_webhooks,
    auth,
    cert_pins,
    chat,
    config,
    features,
    health,
    n400_policy,
    preferences,
    promo,
    reports,
    resend_webhooks,
    telemetry,
    companion,
    unsubscribe,
    webhooks,
)
from app.services.apple_auth import AppleAuthVerifier
from app.services.jwt_service import JWTService
from app.services.pricing import PricingService
from app.services.provider_router import ProviderRouter
from app.services.rate_limiter import RateLimiter
from app.services.usage_tracker import UsageTracker


class _ExtraRenderingFormatter(logging.Formatter):
    """Append non-standard LogRecord attrs (i.e. anything passed via extra={})
    to the formatted line as `key=value` pairs, so callers' structured fields
    are visible in stdout instead of silently dropped."""

    _RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__.keys()) | {"message", "asctime"}

    def format(self, record: logging.LogRecord) -> str:
        from app.log_hygiene import redact
        base = super().format(record)
        extras = {
            k: v for k, v in record.__dict__.items()
            if k not in self._RESERVED and not k.startswith("_")
        }
        if not extras:
            return redact(base)
        # extra= values reach the record after the log_hygiene factory ran,
        # so the finished line is redacted here (gated, cheap when clean).
        return redact(f"{base} " + " ".join(f"{k}={v}" for k, v in extras.items()))


_handler = logging.StreamHandler()
_handler.setFormatter(_ExtraRenderingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)

# Outbound URLs can carry credentials (Amazon RVS puts the shared secret in
# the path): redact known shapes in every record. httpx stays at INFO, its
# request lines time the N-400 stream open.
from app import log_hygiene  # noqa: E402

log_hygiene.install()


def _config_boot(app, config) -> None:
    """Seed, hydrate, drift-check and load the remote configs (lifespan)."""
    config.seed_remote_configs()
    # After seed (whole-file copy for net-new slugs), hydrate any
    # field-level additions from the bundle into existing overlays.
    # Additive only — never overwrites overlay values, never merges
    # lists. Closes the "PR adds a field but live config still serves
    # old shape until manual sync" trap. See issue #186.
    config.hydrate_overlay_additions()
    # Value changes are NOT auto-applied (overlay hot-edits win) but must
    # not drift silently either — warn per slug so ops knows to run
    # POST /webhooks/admin/config/{slug}/sync-from-bundle.
    config_drift = config.detect_overlay_drift()
    # Split declared-intentional drift out of the warning stream. A warning
    # that is always partly on stops being read: on 2026-09-06 a real drift
    # (a silently failed sync leaving a v24 prompt serving against v25
    # guards) sat between two permanent expected ones and was taken for
    # part of the usual block.
    _unexpected, _expected = config.split_drift(config_drift)
    for _slug, _ptrs in sorted(_expected.items()):
        logging.getLogger("app.main").info(
            "config_drift_expected slug=%s pointers=%s — declared in the "
            "overlay's _intentional_overrides, not a finding",
            _slug, _ptrs[:5],
        )
    for _slug, _ptrs in sorted(_unexpected.items()):
        logging.getLogger("app.main").warning(
            "config_drift slug=%s pointers=%d sample=%s — bundle and overlay "
            "values differ and the overlay does NOT declare this deliberate; "
            "sync-from-bundle if the bundle is intended",
            _slug, len(_ptrs), _ptrs[:5],
        )
    app.state.config_drift = config_drift
    app.state.remote_configs = config.load_remote_configs()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()

    # Startup phase timing. uvicorn binds its port only after this function
    # reaches its yield, so every phase below is measured downtime at the
    # edge on every deploy. Measured 2026-09-06: 17.6s of connection-refused
    # per deploy, 12.5s of it in here. These marks say which phase to move
    # next instead of leaving it to be guessed a second time.
    _boot_log = logging.getLogger("app.main")
    _boot_t0 = time.monotonic()
    _boot_last = [_boot_t0]

    def _mark(phase: str) -> None:
        now = time.monotonic()
        _boot_log.info(
            "startup_phase phase=%s seconds=%.2f cumulative=%.2f",
            phase, now - _boot_last[0], now - _boot_t0,
        )
        _boot_last[0] = now

    # Init database
    await init_db(settings.database_url)
    _mark("init_db")

    # Store services on app state
    app.state.settings = settings
    app.state.start_time = time.monotonic()
    app.state.tier_config = load_tier_config(settings.tier_config_path)
    app.state.feature_config = load_feature_config(settings.feature_config_path)
    app.state.apple_verifier = AppleAuthVerifier(settings.apple_bundle_id)
    app.state.jwt_service = JWTService(
        secret=settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
        access_expire_minutes=settings.jwt_access_token_expire_minutes,
        refresh_expire_days=settings.jwt_refresh_token_expire_days,
    )
    app.state.provider_router = ProviderRouter(
        settings.provider_config_path, settings
    )
    app.state.rate_limiter = RateLimiter()
    app.state.usage_tracker = UsageTracker()

    # Config boot. Each step below is built not to raise on a bad file
    # (QA r6: one malformed overlay used to stop GP from booting). This
    # guard is the second line: if any of them still raises, boot goes on
    # with what loads, loudly, rather than taking every app down.
    try:
        _config_boot(app, config)
    except Exception:
        logging.getLogger("app.main").exception(
            "config_boot_failed: continuing with whatever configs load")
        app.state.config_drift = getattr(app.state, "config_drift", {}) or {}
        try:
            app.state.remote_configs = config.load_remote_configs()
        except Exception:
            logging.getLogger("app.main").exception("config_load_failed: serving no remote configs")
            app.state.remote_configs = {}
    _mark("remote_config")

    # Entitlements matrix completeness (Phase 2, feature-entitlements.md):
    # a missing known feature × tier cell resolves "disabled" silently, so
    # surface any at boot. Warning only — never enforced.
    from app.services.entitlements import completeness_warnings
    _missing_cells = completeness_warnings(
        app.state.remote_configs,
        known_features=set(app.state.feature_config.features),
        known_tiers=set(app.state.tier_config.tiers),
    )
    if _missing_cells:
        logging.getLogger("app.main").warning(
            "entitlements_matrix_incomplete cells=%d sample=%s — these "
            "resolve 'disabled'; author them in the entitlements config",
            len(_missing_cells), _missing_cells[:8],
        )

    # Per-app version registry. Backs GET /v1/app/version. Missing file
    # is non-fatal; the endpoint just 404s every call until the file
    # lands. See app/services/app_version.py.
    # Effective registry = bundle YAML + any persisted admin override overlay
    # (#force-version-gate break-glass), so a runtime cutoff survives restart.
    from app.services.app_version import load_effective as _load_app_versions
    app.state.app_versions = _load_app_versions(settings.app_versions_path)
    logging.getLogger("app.main").info(
        "app_versions loaded apps=%d path=%s",
        len(app.state.app_versions), settings.app_versions_path,
    )

    # ⚠⚠ Uncapped AND reachable is the one combination that must never ship,
    # and it is produced by two safe-looking changes made in the wrong ORDER
    # rather than by one bad change (2026-09-08). Uncapping a tenant is safe
    # while no real user can authenticate to it; adding its bundle id to the
    # audience allowlist is safe while it is capped. Do either second and
    # every SIGNUP gets an unlimited allowance, because the flat cap is
    # per-user and an `own_account_meter` app has nothing behind it.
    # Loud at startup rather than left to a comment somebody has to remember.
    try:
        from app.routers.config import load_apps as _load_apps_for_audit
        from app.services.app_budget import audit_uncapped_reachable_apps
        for _v in audit_uncapped_reachable_apps(
                app.state.remote_configs, _load_apps_for_audit(),
                settings.apple_bundle_id):
            logging.getLogger("app.main").error(
                "UNCAPPED_AND_REACHABLE app=%s bundle_id=%s reachable_via=%s "
                "own_account_meter=%s: this app has NO spend ceiling and can be "
                "reached (bundle id passes the audience check, or it is in "
                "ANONYMOUS_APPS with no anonymous cap), so every signup has an "
                "unlimited allowance. Set a cap or close the door.",
                _v["app_id"], _v["bundle_id"], _v.get("reachable_via"),
                _v["own_account_meter"],
            )
    except Exception as _e:  # noqa: BLE001 — an audit must never block boot
        logging.getLogger("app.main").warning(
            "uncapped_reachable_audit failed (non-fatal): %s", _e)
    # An app that asks to leave the shared meter with a shape no gate runs,
    # or with no cap (QA r6 on #1347). Reachable or not: the config is wrong.
    try:
        from app.routers.config import load_apps as _load_apps_for_shapes
        from app.services.app_budget import audit_budget_shapes
        for _v in audit_budget_shapes(app.state.remote_configs, _load_apps_for_shapes()):
            logging.getLogger("app.main").error(
                "APP_BUDGET_SHAPE_UNCAPPED app=%s problem=%s shape=%r: apps.yml asks "
                "this app to meter itself (own_account_meter) but no gate would cap "
                "it. Fix its budget block.", _v["app_id"], _v["problem"], _v["shape"])
    except Exception as _e:  # noqa: BLE001 (an audit must never block boot)
        logging.getLogger("app.main").warning(
            "budget_shape_audit failed (non-fatal): %s", _e)

    # CQ is configured but the DEFAULT identity has no app id. Only a
    # dropped env var gets here (the code default is deliberately empty,
    # see config.py), and the runtime symptom is silence: CQ's app_id is
    # a uuid column, so a blank or non-UUID id never reaches their
    # verify_password or their failure counter, and our own cooldown
    # keys on 400/401/403 so it never fires. Every default-identity call
    # degrades to X-App-ID and nothing anywhere says why. Loud here
    # instead, at the one moment the value is known and nothing has been
    # sent yet.
    #
    # ⚠ This does NOT disable the hook. Per-app identities (apps.yml
    # apps.<id>.cq) carry their own app_id and are unaffected by the
    # default being unset, so refusing to register would break callers
    # that are correctly configured to fix one that is not.
    if settings.cq_base_url and not settings.cq_app_id:
        logging.getLogger("app.main").error(
            "startup_check cq_app_id_missing: CZ_CQ_APP_ID is unset while "
            "cq_base_url is configured, so every call on the DEFAULT CQ "
            "identity will fall back to the X-App-ID header and neither side "
            "will report an error. Per-app identities in apps.yml are "
            "unaffected. Set CZ_CQ_APP_ID to the UUID CQ provisioned."
        )

    # Register feature hooks
    feature_hooks: dict[str, object] = {}
    if settings.cq_base_url:
        from app.services.features.context_quilt_hook import ContextQuiltHook
        cq_feature_def = app.state.feature_config.features.get("context_quilt")
        feature_hooks["context_quilt"] = ContextQuiltHook(cq_feature_def)
        # Mint the CQ tokens now, in the BACKGROUND, so the first turn after
        # a restart does not pay for CQ's pbkdf2 hash inside its recall
        # budget. Never awaited here: boot and /health must not wait on CQ.
        try:
            from app.services.context_quilt import prewarm_tokens
            app.state.cq_token_prewarm = asyncio.create_task(prewarm_tokens())
        except Exception as e:  # noqa: BLE001 (fail-soft like every daemon here)
            logging.getLogger("app.main").warning("cq_token_prewarm failed to start: %s", e)
    app.state.feature_hooks = feature_hooks

    pricing = PricingService(
        source_url=settings.pricing_source_url,
        refresh_interval=settings.pricing_refresh_seconds,
    )
    await pricing.start()
    app.state.pricing = pricing
    _mark("pricing")

    # Startup-time sanity warning: if the Resend webhook signing secret
    # isn't reachable, /webhooks/resend will fail-closed (503) on every
    # call and we'll silently drop bounces / complaints. Better to
    # log loudly at startup so the misconfiguration is visible in
    # journald immediately rather than only when an event lands.
    from app.secrets import get_secret
    if not get_secret("resend-webhook-secret", env_var="CZ_RESEND_WEBHOOK_SECRET"):
        logging.getLogger("app.main").warning(
            "startup_check resend_webhook_secret_missing — /webhooks/resend "
            "will return 503 until secret is provisioned in CZ_RESEND_WEBHOOK_SECRET "
            "or GCP Secret Manager (cloudzap/resend-webhook-secret)."
        )

    # Device models periodic sync — keeps the iPhone/iPad identifier-to-
    # marketing-name table fresh from adamawolf's gist so we don't need
    # to manually edit a Python file every Apple release. Loads any
    # previously-cached JSON immediately and spawns a weekly refresh
    # task. Fail-soft: a missing/unreachable gist falls back to the
    # hand-curated static table in app/services/device_models.py.
    try:
        from app.services import device_models_sync
        device_models_sync.load_cached_from_disk()
        app.state.device_models_sync_daemon = asyncio.create_task(
            device_models_sync.run_daemon(app)
        )
    except Exception as e:
        logging.getLogger("app.main").warning(
            "device_models_sync daemon failed to start: %s", e,
        )

    # Provider health daemon — periodically pings managed LLM provider
    # keys so we get alerted on revoked/exhausted keys within minutes
    # instead of when iOS starts seeing failed chats. Daemon is fail-soft;
    # see app/services/provider_health.py for cadence + probe strategy.
    try:
        from app.services.provider_health import run_daemon as _ph_daemon
        app.state.provider_health_daemon = asyncio.create_task(_ph_daemon(app))
    except Exception as e:
        logging.getLogger("app.main").warning(
            "provider_health daemon failed to start: %s", e,
        )

    # Cert pin auto-republish daemon. Fail-soft: if it can't start, the
    # endpoint still works for manual publishes via /admin/cert-pins/publish.
    # See app/services/cert_pin_auto_republish.py for the policy.
    try:
        from app.services.cert_pin_auto_republish import run_daemon as _cp_daemon
        app.state.cert_pin_daemon = asyncio.create_task(_cp_daemon(app))
    except Exception as e:
        logging.getLogger("app.main").warning(
            "cert_pin auto-republish daemon failed to start: %s", e,
        )

    # Allocation reset sweep daemon — resets monthly_used_usd for users
    # whose allocation_resets_at has passed but who never hit the usage
    # path (lazy_reset_if_due only fires on request). Without it, inactive
    # users keep a stale counter that the Overview allocation-alert panel
    # reads directly, firing permanent false alerts. Fail-soft.
    try:
        from app.services.allocation_reset_sweep import run_daemon as _ar_daemon
        app.state.allocation_reset_sweep_daemon = asyncio.create_task(_ar_daemon(app))
    except Exception as e:
        logging.getLogger("app.main").warning(
            "allocation_reset_sweep daemon failed to start: %s", e,
        )

    # Poisoned-config-cache alerting — a client whose cached config fails to
    # decode deletes it, falls back to the copy bundled in the app, refetches,
    # and fails again on every launch forever. Nothing about that reaches
    # telemetry, so a server-side read of "took the full payload repeatedly
    # without ever advancing its version" is our only warning. Fail-soft.
    try:
        from app.services.config_stall import run_daemon as _cs_daemon
        app.state.config_stall_daemon = asyncio.create_task(_cs_daemon(app))
    except Exception as e:
        logging.getLogger("app.main").warning(
            "config_stall daemon failed to start: %s", e,
        )

    # Subscription reconciliation sweep — pulls Apple's authoritative state and
    # fixes drift from dropped Server Notifications. Dormant unless enabled +
    # App Store Server API configured (the daemon returns immediately if not).
    try:
        from app.services.subscription_reconcile import run_daemon as _sr_daemon
        app.state.subscription_reconcile_daemon = asyncio.create_task(_sr_daemon(app))
    except Exception as e:
        logging.getLogger("app.main").warning(
            "subscription_reconcile daemon failed to start: %s", e,
        )

    # Apple Ads attribution exchange sweep — exchanges pending AdServices
    # tokens (POST /v1/attribution) at Apple's API every minute and expires
    # rows past the 24h token-validity window. Fail-soft.
    try:
        from app.services.apple_ads_attribution import run_daemon as _aa_daemon
        app.state.ad_attribution_daemon = asyncio.create_task(_aa_daemon(app))
    except Exception as e:
        logging.getLogger("app.main").warning(
            "ad_attribution daemon failed to start: %s", e,
        )

    # Roll up telemetry events into telemetry_daily_rollups. Idempotent
    # (INSERT OR REPLACE on day+metric PK), recomputes the trailing
    # window so any late-arriving events get folded in. Fail-soft: a
    # rollup failure must not block app startup.
    try:
        import aiosqlite
        from app.services.telemetry_rollup import compute_rollups
        db_path = settings.database_url.replace("sqlite+aiosqlite:///", "")
        async with aiosqlite.connect(db_path) as db:
            written = await compute_rollups(db)
            logging.getLogger("app.main").info(
                "telemetry_rollup startup ok rows_written=%d", written,
            )
    except Exception as e:
        logging.getLogger("app.main").warning(
            "telemetry_rollup startup failed: %s", e,
        )

    # Purge expired generated-file staging entries (phase 2a): once at
    # startup, then hourly. Fail-soft — staging is a fetch window, and the
    # client holds the durable copy, so a missed sweep costs disk, not data.
    import asyncio as _asyncio

    async def _generated_files_sweep_loop():
        import aiosqlite
        from app.services.generated_files import purge_expired
        from app.services.generation_turns import purge_expired as purge_turns
        db_path = settings.database_url.replace("sqlite+aiosqlite:///", "")
        first = True
        while True:
            try:
                async with aiosqlite.connect(db_path) as db:
                    db.row_factory = aiosqlite.Row
                    if first:
                        # Every row still "running" belonged to the process
                        # that just died; say so rather than 404.
                        from app.services.generation_turns import sweep_lost_to_restart
                        await sweep_lost_to_restart(db)
                        first = False
                    await purge_expired(db)
                    await purge_turns(db)
                    from app.services.meeting_shares import purge_expired as purge_shares
                    await purge_shares(db)  # expired or revoked meeting shares
                    from app.services.translations import purge_transcript_translations
                    await purge_transcript_translations(db)  # cache never outlives its source
                    from app.services.recall_tuning import purge_observations
                    await purge_observations(db)  # recall telemetry, same 30d posture
            except Exception as e:  # noqa: BLE001 — sweep must never die
                logging.getLogger("app.main").warning(
                    "generated_files sweep failed: %s", e,
                )
            await _asyncio.sleep(3600)

    _gen_sweep_task = _asyncio.create_task(_generated_files_sweep_loop())

    # Retention. init_db already swept at boot; this keeps every TTL true
    # between deploys, which is the whole point of moving them off
    # startup. Its own connection and its own try/except so a failure
    # here cannot take the generated-files sweep down with it.
    async def _retention_sweep_loop():
        import aiosqlite
        from app.services.retention import (
            SWEEP_INTERVAL_SECONDS, purge_expired,
        )
        db_path = settings.database_url.replace("sqlite+aiosqlite:///", "")
        while True:
            await _asyncio.sleep(SWEEP_INTERVAL_SECONDS)
            try:
                async with aiosqlite.connect(db_path) as db:
                    db.row_factory = aiosqlite.Row
                    await purge_expired(db)
            except Exception as e:  # noqa: BLE001 — sweep must never die
                logging.getLogger("app.main").warning(
                    "retention sweep failed: %s", e,
                )

    _retention_task = _asyncio.create_task(_retention_sweep_loop())

    # Subscriber welcome letters: catch anything due at boot (the queue
    # survives restarts by design), then sweep every few minutes.
    from app.services.welcome_email import sweep_loop as _welcome_loop
    from app.services.welcome_email import sweep_once as _welcome_once
    await _welcome_once()
    _welcome_task = _asyncio.create_task(_welcome_loop())
    _mark("welcome_email")
    _boot_log.info(
        "startup_complete seconds=%.2f — the port opens now; everything "
        "before this answered 502 at the edge", time.monotonic() - _boot_t0)

    yield

    _welcome_task.cancel()
    _gen_sweep_task.cancel()
    _retention_task.cancel()
    _prewarm = getattr(app.state, "cq_token_prewarm", None)
    if _prewarm is not None and not _prewarm.done():
        _prewarm.cancel()

    # Stop the cert pin daemon cleanly on shutdown.
    daemon = getattr(app.state, "cert_pin_daemon", None)
    if daemon is not None and not daemon.done():
        daemon.cancel()
        try:
            await daemon
        except (asyncio.CancelledError, Exception):
            pass

    # Stop the provider health daemon cleanly on shutdown.
    ph_daemon = getattr(app.state, "provider_health_daemon", None)
    if ph_daemon is not None and not ph_daemon.done():
        ph_daemon.cancel()
        try:
            await ph_daemon
        except (asyncio.CancelledError, Exception):
            pass

    # Stop the device models sync daemon cleanly on shutdown.
    dms_daemon = getattr(app.state, "device_models_sync_daemon", None)
    if dms_daemon is not None and not dms_daemon.done():
        dms_daemon.cancel()
        try:
            await dms_daemon
        except (asyncio.CancelledError, Exception):
            pass

    # Stop the ad attribution sweep daemon cleanly on shutdown.
    aa_daemon = getattr(app.state, "ad_attribution_daemon", None)
    if aa_daemon is not None and not aa_daemon.done():
        aa_daemon.cancel()
        try:
            await aa_daemon
        except (asyncio.CancelledError, Exception):
            pass

    # Stop the allocation reset sweep daemon cleanly on shutdown.
    ar_daemon = getattr(app.state, "allocation_reset_sweep_daemon", None)
    if ar_daemon is not None and not ar_daemon.done():
        ar_daemon.cancel()
        try:
            await ar_daemon
        except (asyncio.CancelledError, Exception):
            pass

    # Whale checks scheduled after their requests (cost_alerts.check_whale_later)
    # are given a moment to finish, then cancelled, so a restart cannot leave
    # one mid-connect.
    from app.services import cost_alerts
    await cost_alerts.drain()
    await app.state.provider_router.close()
    await pricing.stop()


app = FastAPI(
    title="GhostPour",
    description="Open-source LLM API gateway with auth, rate limiting, and multi-provider routing.",
    version="0.4.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(StreamingBypassMiddleware)
# Note: RequestLoggingMiddleware (BaseHTTPMiddleware) is NOT added.
# StreamingBypassMiddleware handles all logging as pure ASGI middleware
# to avoid BaseHTTPMiddleware's body materialization killing SSE streaming.

# Force-upgrade enforcement (#force-version-gate). Pure ASGI for the same
# streaming reason; fails open, off by default (min_supported_blocking).
from app.middleware.version_enforcement import VersionEnforcementMiddleware  # noqa: E402
app.add_middleware(VersionEnforcementMiddleware)

# gzip for /webhooks/admin/* and /admin only (431 KB uncompressed users page,
# measured 2026-10-31). Added LAST so it is OUTERMOST: StreamingBypassMiddleware
# captures response bodies for the live log and must see them as plaintext.
# Every non-admin path, /v1 streaming included, passes through untouched; the
# path check lives in app/middleware/admin_gzip.py with the measurement.
from app.middleware.admin_gzip import AdminGZipMiddleware  # noqa: E402
app.add_middleware(AdminGZipMiddleware)

app.include_router(health.router, tags=["health"])
app.include_router(auth.router, prefix="/auth", tags=["auth"])
app.include_router(chat.router, prefix="/v1", tags=["chat"])
app.include_router(generated_files_router.router, prefix="/v1", tags=["generated-files"])
app.include_router(generations_router.router, prefix="/v1", tags=["generations"])
app.include_router(devices_router.router, prefix="/v1", tags=["devices"])
# cert_pins must be registered BEFORE config so the explicit
# `/v1/config/cert-pins` path wins over config's path-parameter
# `/v1/config/{name}` catch-all.
app.include_router(cert_pins.router, prefix="/v1", tags=["cert-pins"])
app.include_router(config.router, tags=["config"])
app.include_router(webhooks.router, prefix="/webhooks", tags=["webhooks"])
app.include_router(resend_webhooks.router, prefix="/webhooks", tags=["resend-webhooks"])
app.include_router(apple_webhooks.router, prefix="/v1", tags=["apple-webhooks"])
app.include_router(reports.router, prefix="/v1", tags=["reports"])
app.include_router(features.router, prefix="/v1", tags=["features"])
app.include_router(preferences.router, prefix="/v1", tags=["preferences"])
app.include_router(unsubscribe.router, tags=["unsubscribe"])
app.include_router(telemetry.router, prefix="/v1", tags=["telemetry"])
app.include_router(companion.router, prefix="/v1", tags=["companion"])
app.include_router(promo.router, prefix="/v1", tags=["promo"])
app.include_router(acquisition.router, prefix="/v1", tags=["acquisition"])
app.include_router(app_version.router, prefix="/v1", tags=["app-version"])
app.include_router(n400_policy.router, prefix="/v1", tags=["n400-policy"])
from app.routers import n400_jev_gate as _n400_jev_gate  # noqa: E402
app.include_router(_n400_jev_gate.router, prefix="/v1", tags=["n400-jev-gate"])
app.include_router(account.router, prefix="/v1", tags=["account"])

# Context Quilt proxy routes — only included when CQ is configured
if get_settings().cq_base_url:
    from app.routers import cq_proxy
    app.include_router(cq_proxy.router, prefix="/v1", tags=["context-quilt"])
from app.routers import shares as _shares
app.include_router(_shares.router, prefix="/v1", tags=["shares"])
from app.routers import translations as _translations
app.include_router(_translations.router, prefix="/v1", tags=["translations"])
from app.routers import support as _support  # noqa: E402
app.include_router(_support.router, prefix="/v1", tags=["support"])
app.include_router(_shares.public, tags=["shares-public"])
# MetricKit crash and hang intake (no auth) and its admin read side.
from app.routers import diagnostics as _diagnostics  # noqa: E402
app.include_router(_diagnostics.router, prefix="/v1", tags=["diagnostics"])
app.include_router(_diagnostics.admin_router, prefix="/webhooks", tags=["diagnostics-admin"])
# Help Ask: answers a typed Help question from the articles the app sends
# (2026-11-26). No auth, its own daily budget.
from app.routers import help as _help  # noqa: E402
app.include_router(_help.router, prefix="/v1", tags=["help"])
# Purchases from stores other than Apple (Google Play, Amazon), 2026-12-08.
# Dark until each store's credential is provisioned: 503 store_disabled.
from app.routers import stores as _stores  # noqa: E402
app.include_router(_stores.router, prefix="/v1", tags=["stores"])
app.include_router(_stores.admin_router, prefix="/webhooks", tags=["stores-admin"])
# Same-task judge for SS (2026-12-09): Jev fallback, dark until the served flag.
from app.routers import same_task_judge as _same_task  # noqa: E402
app.include_router(_same_task.router, prefix="/v1", tags=["same-task-judge"])
# SonidoTV usage tab (2026-12-16): admin-only reads of SonidoTV's stats API.
from app.routers import sonidotv_stats as _sonidotv  # noqa: E402
app.include_router(_sonidotv.router, prefix="/webhooks", tags=["sonidotv-admin"])
