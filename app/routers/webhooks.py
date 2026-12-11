import json
import logging
import math
import secrets
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import aiosqlite
import httpx
import yaml
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from app.database import get_db
from app.services.allocation_reset import compute_next_reset
from app.services.display_labels import display_call_type

logger = logging.getLogger(__name__)


# The dashboard's day follows the operator's clock (Scott, 2026-12-10: the
# Overview said no meetings "today" at 7 pm Central because today had
# already turned over at midnight UTC). The page sends its offset from UTC
# in minutes east (`-new Date().getTimezoneOffset()`, so -360 for CST) as
# X-TZ-Offset on every admin call. Absent or unreadable means 0, which is
# exactly the old UTC behaviour. Set per request by the router dependency
# below; each request runs in its own context, so it cannot leak.
_TZ_OFFSET_MIN: ContextVar[int] = ContextVar("dashboard_tz_offset_min", default=0)


async def _dashboard_tz(x_tz_offset: str | None = Header(default=None)) -> None:
    try:
        off = int(x_tz_offset) if x_tz_offset is not None else 0
    except ValueError:
        off = 0
    _TZ_OFFSET_MIN.set(max(-840, min(840, off)))


def _tz_offset() -> int:
    return _TZ_OFFSET_MIN.get()


def _tz_mod() -> str:
    """Extra SQLite date() argument that moves a stored UTC timestamp onto
    the operator's clock: '' at UTC (so the SQL is exactly what it was) and
    e.g. ", '-360 minutes'" otherwise. Built from a clamped int, never from
    request text."""
    off = _tz_offset()
    return f", '{off:+d} minutes'" if off else ""


def _day_sql(col: str) -> str:
    """`date(col)` on the operator's clock, for GROUP BY day buckets."""
    return f"date({col}{_tz_mod()})"


router = APIRouter(dependencies=[Depends(_dashboard_tz)])


def _verify_admin(request: Request, x_admin_key: str) -> None:
    settings = request.app.state.settings
    if not settings.admin_key or not secrets.compare_digest(x_admin_key, settings.admin_key):
        raise HTTPException(status_code=403, detail="Invalid admin key")


class SetTierRequest(BaseModel):
    user_id: str
    tier: str
    # True makes `tier` this account's comp floor (it never drops below it,
    # paying or not); False removes the comp; omitted leaves it as is.
    comp: bool | None = None


class SimulateTierRequest(BaseModel):
    user_id: str
    tier: str | None = None  # null to clear simulation
    exhausted: bool = True


class AdminCaptureTranscriptRequest(BaseModel):
    user_id: str
    transcript: str
    meeting_id: str | None = None
    project: str | None = None
    project_id: str | None = None


@router.post("/admin/set-tier")
async def set_tier(
    body: SetTierRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Set a user's subscription tier with dollar-value carryover on upgrade.

    On upgrade: unused allocation from the old tier is converted to dollar
    value and added to the new tier's allocation. monthly_used_usd resets to 0.

    On downgrade: allocation resets to the new tier's limit. No carryover
    (downgrades take effect at period end in production via StoreKit).
    """
    _verify_admin(request, x_admin_key)

    tier_config = request.app.state.tier_config
    if body.tier not in tier_config.tiers:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown tier: {body.tier}. Available: {list(tier_config.tiers.keys())}",
        )

    new_tier = tier_config.tiers[body.tier]

    # Read current user state
    cursor = await db.execute(
        "SELECT tier, monthly_used_usd, monthly_cost_limit_usd, overage_balance_usd FROM users WHERE id = ?",
        (body.user_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")

    old_tier_name = row["tier"]

    # Apply tier change — reset allocation to the new tier's limit, no carryover
    now = datetime.now(timezone.utc)
    new_limit = new_tier.monthly_cost_limit_usd
    # Admin tier-change has no Apple expiresDate to anchor on; use a
    # locally-computed 1-month rolling window.
    resets_at = compute_next_reset(now).isoformat()

    # The comp changes first, so removing a comp and lowering the tier in one
    # call works; the users_comp_floor trigger would otherwise put it back.
    if body.comp is not None:
        await db.execute("UPDATE users SET comp_tier = ? WHERE id = ?",
                         (body.tier if body.comp else None, body.user_id))

    await db.execute(
        """UPDATE users SET
            tier = ?,
            monthly_cost_limit_usd = ?,
            monthly_used_usd = 0,
            overage_balance_usd = 0,
            searches_used = 0,
            allocation_resets_at = ?,
            simulated_tier = NULL,
            simulated_exhausted = 0,
            updated_at = ?
           WHERE id = ?""",
        (body.tier, new_limit, resets_at, now.isoformat(), body.user_id),
    )
    await db.commit()

    # Echo the stored row, not the request: a comp floor can keep the tier
    # above what was asked for.
    stored = await (await db.execute(
        "SELECT tier, comp_tier, monthly_cost_limit_usd FROM users WHERE id = ?",
        (body.user_id,))).fetchone()

    return {
        "status": "ok",
        "user_id": body.user_id,
        "old_tier": old_tier_name,
        "new_tier": stored["tier"],
        "comp_tier": stored["comp_tier"],
        "monthly_limit_usd": stored["monthly_cost_limit_usd"],
        "allocation_resets_at": resets_at,
    }


class StatsExclusionRequest(BaseModel):
    user_id: str
    excluded: bool


@router.post("/admin/stats-exclusion")
async def set_stats_exclusion(
    body: StatsExclusionRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Keep a demo or test account out of the dashboard's counts and usage
    analytics, or put it back (Scott, 2026-10-13). Entitlements, tier and
    spend are untouched: the account behaves exactly as before, it is only
    not counted. Echoes the stored row so the caller can compare."""
    _verify_admin(request, x_admin_key)
    cur = await db.execute(
        "UPDATE users SET exclude_from_stats = ? WHERE id = ?",
        (1 if body.excluded else 0, body.user_id))
    await db.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="unknown user_id")
    row = await (await db.execute(
        "SELECT id, tier, exclude_from_stats FROM users WHERE id = ?", (body.user_id,))).fetchone()
    return {"user_id": row[0], "tier": row[1], "exclude_from_stats": bool(row[2])}


class AppFreeGrantRequest(BaseModel):
    user_id: str
    app_id: str
    granted: bool


@router.post("/admin/app-free-grant")
async def set_app_free_grant(
    body: AppFreeGrantRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Give one account the FREE plan of an app that sells its own plan (Tech
    Rehearsal), or take it back. For a test account that cannot sign in with
    Apple (Scott, 2026-12-02). Free only: a paid plan comes from Apple.
    Echoes what GET /v1/entitlement will answer, so the caller can compare."""
    _verify_admin(request, x_admin_key)
    from app.routers.config import load_apps
    from app.services import app_entitlements as ent
    if not ent.products(load_apps(), body.app_id):
        raise HTTPException(status_code=400, detail={"code": "no_app_plan",
                            "message": "That app has no plan of its own."})
    row = await (await db.execute("SELECT id, apple_sub FROM users WHERE id = ?",
                                  (body.user_id,))).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="unknown user_id")
    await ent.set_free_grant(db, user_id=body.user_id, app_id=body.app_id,
                             granted=body.granted)
    from types import SimpleNamespace
    from app.models.user import ANONYMOUS_SUB_PREFIX
    who = SimpleNamespace(id=body.user_id,
                          is_anonymous=str(row[1] or "").startswith(ANONYMOUS_SUB_PREFIX))
    plan = await ent.plan_for(db, who, body.app_id)
    return {"user_id": body.user_id, "app_id": body.app_id, "granted": body.granted,
            "is_anonymous": who.is_anonymous,
            "entitlement": ent.read_back(body.app_id, plan,
                                         await ent.current_row(db, body.user_id, body.app_id))}


@router.post("/admin/simulate-tier")
async def simulate_tier(
    body: SimulateTierRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Toggle tier simulation for testing upgrade flows.

    Sets a temporary tier override on a user without changing their real tier.
    When active, the user sees the simulated tier's constraints, and if
    exhausted=true, all chat requests return 429 allocation_exhausted.

    Send tier=null to clear the simulation and restore the real tier.
    """
    _verify_admin(request, x_admin_key)

    tier_config = request.app.state.tier_config

    # Validate tier if setting simulation
    if body.tier is not None and body.tier not in tier_config.tiers:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown tier: {body.tier}. Available: {list(tier_config.tiers.keys())}",
        )

    # Verify user exists
    cursor = await db.execute(
        "SELECT id, tier, simulated_tier FROM users WHERE id = ?",
        (body.user_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")

    real_tier = row["tier"]

    if body.tier is None:
        # Clear simulation
        await db.execute(
            "UPDATE users SET simulated_tier = NULL, simulated_exhausted = 0 WHERE id = ?",
            (body.user_id,),
        )
        await db.commit()
        return {
            "status": "ok",
            "simulation": "cleared",
            "user_id": body.user_id,
            "real_tier": real_tier,
        }

    # Activate simulation
    await db.execute(
        "UPDATE users SET simulated_tier = ?, simulated_exhausted = ? WHERE id = ?",
        (body.tier, 1 if body.exhausted else 0, body.user_id),
    )
    await db.commit()

    return {
        "status": "ok",
        "simulation": "active",
        "user_id": body.user_id,
        "real_tier": real_tier,
        "simulated_tier": body.tier,
        "exhausted": body.exhausted,
    }


# --- Admin Transcript Capture ---


@router.post("/admin/capture-transcript")
async def admin_capture_transcript(
    body: AdminCaptureTranscriptRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Send a transcript to Context Quilt on behalf of a user. Admin-only."""
    _verify_admin(request, x_admin_key)

    import asyncio
    from app.services import context_quilt as cq

    # Look up user for display_name, email, and effective tier (so the
    # admin path forwards subscription_tier to CQ like the user-driven
    # /v1/capture-transcript and chat after_llm hook do — closes the
    # last gap on extraction_metrics tier coverage).
    cursor = await db.execute(
        "SELECT id, email, display_name, tier, simulated_tier FROM users WHERE id = ?",
        (body.user_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")

    effective_tier = row["simulated_tier"] or row["tier"]

    # Admin captures have no originating device request, so source the
    # language from the user's most recent telemetry ping. app_locale is
    # Locale.current.identifier ("es_US") — underscore → hyphen for BCP-47.
    cursor = await db.execute(
        """SELECT app_locale FROM telemetry_events
           WHERE user_id = ? AND app_locale IS NOT NULL
           ORDER BY received_at DESC LIMIT 1""",
        (body.user_id,),
    )
    locale_row = await cursor.fetchone()
    language = locale_row["app_locale"].replace("_", "-") if locale_row else None

    asyncio.create_task(cq.capture(
        app_id=getattr(request.state, "app_id", None),
        user_id=row["id"],
        interaction_type="meeting_transcript",
        content=body.transcript,
        meeting_id=body.meeting_id,
        project=body.project,
        project_id=body.project_id,
        display_name=row["display_name"],
        email=row["email"],
        subscription_tier=effective_tier,
        language=language,
    ))

    return {
        "status": "queued",
        "user_id": body.user_id,
        "project": body.project,
        "transcript_length": len(body.transcript),
    }


# --- Live Request Log ---


@router.get("/admin/live-log")
async def get_live_log(
    request: Request,
    x_admin_key: str = Header(...),
    limit: int = 50,
):
    """Recent log entries from the in-memory buffer, WITHOUT their bodies.

    2026-10-31, measured on the live page: this returned 291 KB for 50 rows,
    239 KB of it `response` and 34 KB `request`, and the dashboard polled it
    every 5 seconds to draw a list that shows neither. Each row now carries
    the routing metadata plus has_request, has_response and captured_bytes;
    the bodies come from the per-entry route below when a row is expanded.
    The dashboard is the only caller of either route.
    """
    _verify_admin(request, x_admin_key)
    from app.middleware.request_logging import get_recent_log_summaries
    return {"entries": get_recent_log_summaries(limit)}


@router.get("/admin/live-log/{request_id}")
async def get_live_log_entry(
    request_id: str,
    request: Request,
    x_admin_key: str = Header(...),
):
    """One log entry in full (request and response) by request_id (from the
    X-Request-ID header). The list above drops the bodies; this is where
    the dashboard gets them for an expanded row."""
    _verify_admin(request, x_admin_key)
    from app.middleware.request_logging import get_log_by_request_id
    entry = get_log_by_request_id(request_id)
    if not entry:
        raise HTTPException(status_code=404, detail=f"No log entry for request_id: {request_id}")
    return entry


# --- Remote Config Management ---


def _install_channel(distribution, sub_environment):
    from app.services.app_registry import install_channel
    return install_channel(distribution, sub_environment)


def _config_app(slug: str) -> str:
    """Bucket a config slug to an app for dashboard grouping.

    Composite slugs (`techrehearsal/jd-analysis`) carry the app in their dir
    prefix — authoritative post-B2. Flat slugs (pre-B2) are bucketed by the
    legacy `tr-` convention so the dashboard segregates immediately; the
    internally-keyed `model-routing` is shared. Display only — no bearing on
    /v1/config resolution.
    """
    if "/" in slug:
        return slug.split("/", 1)[0]
    base = slug.split(".", 1)[0]
    if base.startswith("tr-"):
        return "techrehearsal"
    if base == "model-routing":
        return "shared"
    from app.services.app_registry import default_app_id
    return default_app_id()


@router.get("/admin/configs")
async def list_configs(
    request: Request,
    x_admin_key: str = Header(...),
):
    """List all remote config files with their versions and sizes.

    `drift` lists JSON pointers where the bundled config's value differs
    from the overlay's (recomputed live, not the boot-time snapshot).
    Non-empty drift means a PR changed a value that hasn't been synced —
    remediate via POST /admin/config/{slug}/sync-from-bundle.
    """
    _verify_admin(request, x_admin_key)
    configs: dict[str, dict] = request.app.state.remote_configs

    from app.routers.config import detect_overlay_drift
    drift = detect_overlay_drift()

    result = []
    for slug, data in sorted(configs.items()):
        result.append({
            "slug": slug,
            "app": _config_app(slug),
            "version": data.get("version"),
            "keys": list(data.keys()),
            "size": len(json.dumps(data)),
            "drift": drift.get(slug, []),
        })
    return {"configs": result}


@router.get("/admin/config/{slug:path}/bundle")
async def get_config_bundle(
    slug: str,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Return the bundled (repo-shipped) version of a remote config.

    The active value at /admin/config/{slug} comes from the persistent
    file on the data volume (dashboard-edited). This endpoint exposes
    the BUNDLED value from `config/remote/` for diff/sync UIs.

    Declared BEFORE the catch-all `{slug:path}` detail route on purpose: the
    greedy path converter would otherwise swallow `…/bundle` as a slug.
    """
    _verify_admin(request, x_admin_key)
    from app.routers.config import _BUNDLED_DIR

    bundle_path = _BUNDLED_DIR / f"{slug}.json"
    if not bundle_path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"No bundled file for slug '{slug}' at {bundle_path.name}",
        )
    try:
        data = json.loads(bundle_path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not read bundled {slug}.json: {exc}",
        )
    return {"slug": slug, "data": data}


@router.get("/admin/config/{slug:path}")
async def get_config_detail(
    slug: str,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Get the full JSON content of a remote config.

    Re-reads from disk on every call so direct file edits to the
    persistent config dir are reflected immediately in the dashboard.
    The persistent JSON file is the source of truth — `app.state.remote_configs`
    is just an in-memory cache for hot-path reads on /v1/* endpoints,
    and we refresh it here so dashboard reads stay consistent.
    """
    _verify_admin(request, x_admin_key)

    from app.routers.config import load_remote_configs
    request.app.state.remote_configs = load_remote_configs()
    configs: dict[str, dict] = request.app.state.remote_configs

    if slug not in configs:
        raise HTTPException(status_code=404, detail=f"Config '{slug}' not found")
    return {"slug": slug, "data": configs[slug]}


class UpdateConfigRequest(BaseModel):
    data: dict


@router.put("/admin/config/{slug:path}")
async def update_config(
    slug: str,
    body: UpdateConfigRequest,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Update a remote config. Writes to disk and hot-reloads into memory."""
    _verify_admin(request, x_admin_key)

    if "version" not in body.data:
        raise HTTPException(status_code=400, detail="Config must have a 'version' field")

    # Entitlements matrix writes are closed-enum validated (Phase 2,
    # feature-entitlements.md): a malformed matrix never loads — reject
    # the write and the last good config stays live. Locale/per-app
    # variants of the slug get the same check.
    if slug == "entitlements" or slug.endswith("/entitlements"):
        from app.services.entitlements import validate_matrix
        problems = validate_matrix(
            body.data,
            known_features=set(request.app.state.feature_config.features),
            known_tiers=set(request.app.state.tier_config.tiers),
        )
        if problems:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_entitlements_matrix",
                        "problems": problems})

    from app.routers.config import CONFIG_DIR, load_remote_configs

    config_path = CONFIG_DIR / f"{slug}.json"
    is_new = not config_path.exists() and slug not in request.app.state.remote_configs

    # Allow creating new locale variants (e.g., protected-prompts.es)
    # but block creating entirely new base configs via PUT
    if is_new:
        parts = slug.rsplit(".", 1)
        is_locale_variant = len(parts) == 2 and len(parts[1]) == 2 and parts[0] in request.app.state.remote_configs
        if not is_locale_variant:
            raise HTTPException(status_code=404, detail=f"Config '{slug}' not found")

    # Auto-increment version if content changed
    old_data = request.app.state.remote_configs.get(slug, {})
    old_version = old_data.get("version", 0)
    if body.data["version"] <= old_version:
        body.data["version"] = old_version + 1

    # Write to disk (create the app subdir on first per-app write)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(body.data, indent=2, ensure_ascii=False) + "\n")

    # Hot-reload all configs
    request.app.state.remote_configs = load_remote_configs()

    # ⚠ A served cap can go to -1 HERE, with no restart, so a startup-only
    # audit would never see it. The other half (a bundle id entering
    # CZ_APPLE_BUNDLE_ID) does require a container recreate and so is caught
    # at boot. This is the other way into the same dangerous state, and it is
    # the likelier one: it is a save in a browser rather than a deploy.
    from app.config import get_settings as _gs_audit
    from app.routers.config import load_apps as _load_apps_audit
    from app.services.app_budget import report_uncapped_reachable
    await report_uncapped_reachable(
        db, request.app.state.remote_configs, _load_apps_audit(),
        _gs_audit().apple_bundle_id,
        from_addr=_gs_audit().alert_email_from,
    )

    return {
        "status": "updated",
        "slug": slug,
        "version": body.data["version"],
    }


class SyncFromBundleRequest(BaseModel):
    """Force-sync entries from the bundled config into the persistent
    (live) config. Closes the silent-deploy gap left by
    `seed_remote_configs()`'s no-overwrite policy: bundle changes for
    these entries propagate to prod immediately, dashboard edits to
    OTHER entries are preserved.

    Each entry in `keys` is either:
      - a bare top-level key (e.g. `"alpha"`) — legacy semantics; the
        whole value is replaced verbatim.
      - a JSON pointer starting with `/` (RFC 6901, e.g.
        `"/limits/project_chat/defaultPromptReserveTokens"`) — only the
        leaf is replaced. Intermediate objects are created if missing
        on the persistent side. Use this to land deeply-nested bundle
        adds without clobbering sibling dashboard edits.
    """
    keys: list[str]


def _unescape_pointer_token(tok: str) -> str:
    """Decode an RFC 6901 reference token: ~1 → /, ~0 → ~."""
    return tok.replace("~1", "/").replace("~0", "~")


def _as_list_index(token: str) -> int | None:
    """Parse an RFC 6901 array-index token to a non-negative int, or None if
    it isn't one. Per RFC 6901, indices are digits with no leading zero (bare
    "0" is allowed). The end-of-array token "-" is not a resolvable index."""
    if token == "0":
        return 0
    if token.isdigit() and token[0] != "0":
        return int(token)
    return None


def _resolve_pointer(obj: dict, pointer: str) -> tuple[bool, object]:
    """Resolve a JSON pointer against `obj`. Returns (found, value).

    Walks dicts by key and lists by numeric array index, so a pointer like
    `/providers/3/models` — the shape detect_overlay_drift emits for a
    nested-array change — resolves instead of failing at the list.
    """
    if pointer == "":
        return True, obj
    if not pointer.startswith("/"):
        raise ValueError(f"Pointer must start with '/' or be empty: {pointer!r}")
    cur: object = obj
    for raw in pointer.split("/")[1:]:
        tok = _unescape_pointer_token(raw)
        if isinstance(cur, dict):
            if tok not in cur:
                return False, None
            cur = cur[tok]
        elif isinstance(cur, list):
            idx = _as_list_index(tok)
            if idx is None or idx >= len(cur):
                return False, None
            cur = cur[idx]
        else:
            return False, None
    return True, cur


def _set_pointer(obj: dict, pointer: str, value: object) -> None:
    """Set a value at a JSON pointer, creating intermediate dicts as needed.

    Walks lists by numeric array index; an existing dict/list intermediate is
    traversed, never clobbered. A leaf list index replaces that element, and
    the RFC 6901 end token "-" (or an index equal to the list length) appends.
    """
    if pointer == "" or not pointer.startswith("/"):
        raise ValueError(f"Pointer must start with '/': {pointer!r}")
    tokens = [_unescape_pointer_token(t) for t in pointer.split("/")[1:]]
    cur: object = obj
    for tok in tokens[:-1]:
        if isinstance(cur, list):
            idx = _as_list_index(tok)
            if idx is None or idx >= len(cur):
                raise ValueError(f"pointer traverses missing list index {tok!r}: {pointer!r}")
            cur = cur[idx]
        elif isinstance(cur, dict):
            nxt = cur.get(tok)
            if not isinstance(nxt, (dict, list)):
                nxt = {}
                cur[tok] = nxt
            cur = nxt
        else:
            raise ValueError(f"pointer traverses a scalar: {pointer!r}")
    last = tokens[-1]
    if isinstance(cur, list):
        if last == "-":
            cur.append(value)
            return
        idx = _as_list_index(last)
        if idx is None or idx > len(cur):
            raise ValueError(f"pointer sets invalid list index {last!r}: {pointer!r}")
        if idx == len(cur):
            cur.append(value)
        else:
            cur[idx] = value
    else:
        cur[last] = value


@router.post("/admin/geoip/reload")
async def reload_geoip(
    request: Request,
    x_admin_key: str = Header(...),
):
    """Drop the cached GeoIP readers so the next lookup re-opens the .mmdb files.
    The refresh cron downloads fresh dbip-city files into the volume, then calls
    this to hot-swap them without a container restart. Returns whether each
    family's DB is present + a sample lookup so the cron can verify the swap."""
    _verify_admin(request, x_admin_key)
    from app.services import geoip
    geoip.reset_cache()
    sample = {"v4": geoip.lookup("8.8.8.8"), "v6": geoip.lookup("2001:4860:4860::8888")}
    return {"reloaded": True, "sample": sample}


@router.post("/admin/config/{slug:path}/sync-from-bundle")
async def sync_config_from_bundle(
    slug: str,
    body: SyncFromBundleRequest,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Copy listed entries from the bundled config into the persistent
    config. Each entry is either a top-level key (legacy) or a JSON
    pointer (`/limits/project_chat/...`). Bumps version; hot-reloads
    `remote_configs`.

    Returns a per-entry change report (old → new value, or "unchanged"
    when bundle and persistent already matched). If the persistent
    file doesn't exist yet, it's created with the requested entries
    plus a starting `version: 1`.
    """
    _verify_admin(request, x_admin_key)
    if not body.keys:
        raise HTTPException(status_code=400, detail="keys list must not be empty")

    from app.routers.config import _BUNDLED_DIR, CONFIG_DIR, load_remote_configs

    bundle_path = _BUNDLED_DIR / f"{slug}.json"
    if not bundle_path.exists():
        raise HTTPException(
            status_code=404, detail=f"No bundled file for slug '{slug}'"
        )
    try:
        bundle = json.loads(bundle_path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not read bundle: {exc}")

    persistent_path = CONFIG_DIR / f"{slug}.json"
    if persistent_path.exists():
        try:
            persistent = json.loads(persistent_path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            raise HTTPException(
                status_code=500, detail=f"Could not read persistent: {exc}",
            )
    else:
        persistent = {"version": 0}

    changes: list[dict] = []
    any_change = False
    missing_entries: list[str] = []
    # Captured BEFORE any leaf writes. The floor below is old + 1, and when
    # /version is itself a requested leaf the write lands first, so a floor
    # read afterwards is (bundle + 1): that served v38 as 39 on the repair
    # run (2026-09-20), one worse than the 37 it was repairing.
    _version_before = persistent.get("version") or 0
    _version_requested = any(
        (e if e.startswith("/") else f"/{e}") == "/version" for e in body.keys)
    for entry in body.keys:
        pointer = entry if entry.startswith("/") else f"/{entry}"
        try:
            found, new_val = _resolve_pointer(bundle, pointer)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not found:
            missing_entries.append(entry)
            continue
        _, old_val = _resolve_pointer(persistent, pointer)
        if old_val == new_val:
            changes.append({"key": entry, "status": "unchanged"})
            continue
        _set_pointer(persistent, pointer, new_val)
        changes.append({
            "key": entry,
            "status": "synced",
            "old": old_val,
            "new": new_val,
        })
        any_change = True

    if missing_entries:
        raise HTTPException(
            status_code=400,
            detail=f"keys not in bundled file: {missing_entries}",
        )

    if any_change:
        # THE SERVED NUMBER MUST NAME THE BUNDLE IT CAME FROM. This was a
        # bare +1, and it matched the bundle's version only because every
        # cut so far had incremented by one. v38 skipped 37 on purpose (the
        # shelved v37 drafts still exist) and the sync served v38's text
        # under version 37, the number of the cut it was written to avoid
        # (2026-09-20, caught by the sync script's read-back refusing the
        # unlisted version). Adopt the bundle's version when it is ahead;
        # keep the +1 as the floor so a dashboard-edited overlay that is
        # already past the bundle still moves and clients still refetch.
        _bumped = _version_before + 1
        _bundle_v = bundle.get("version") if isinstance(bundle, dict) else None
        if isinstance(_bundle_v, int) and _version_requested:
            # An explicit /version sync is the operator saying "the served
            # number IS the bundle's". Exactly that, even downwards: it is
            # the only way to repair an overlay counted past the bundle, and
            # the text a device cached under the higher number is the same
            # text, so nothing it holds goes stale.
            persistent["version"] = _bundle_v
        elif isinstance(_bundle_v, int):
            persistent["version"] = max(_bumped, _bundle_v)
        else:
            persistent["version"] = _bumped
        persistent_path.write_text(
            json.dumps(persistent, indent=2, ensure_ascii=False) + "\n"
        )
        request.app.state.remote_configs = load_remote_configs()

    return {
        "status": "synced" if any_change else "no_changes",
        "slug": slug,
        "version": persistent["version"],
        "changes": changes,
    }


# --- Tunable parameters (per-tier dials editable from the dashboard) ---


class TunableTierFieldRequest(BaseModel):
    """Update a single per-tier numeric field across all locale variants
    of tiers.json (en + .es + .fr + .ja + .pt). Locale-independent values like
    max_input_tokens stay in lockstep so iOS sees the same number
    regardless of Accept-Language.

    `value: None` is allowed — used to *clear* an optional field (e.g.,
    `searches_soft_threshold` for tiers that don't have a soft cap).
    For required numeric fields the caller should pass a concrete int
    (e.g., 0 to disable rather than null)."""
    tier: str          # "free" | "plus" | "pro" | "admin"
    feature: str       # "project_chat" | "search" | "generation" | "images" | ...
    field: str         # "max_input_tokens" | "searches_per_month" | "max_long_edge" | "jpeg_quality" | ...
    value: int | float | None  # new value (float for jpeg_quality; None clears)


class EntitlementsMatrixCellRequest(BaseModel):
    """Single-cell edit of the entitlements matrix from the dashboard.
    Same closed enums as the full-config PUT; writes the persistent
    `entitlements` overlay and hot-reloads, so the flip IS the
    enforcement change (Phase 2 single source)."""

    feature: str
    tier: str
    state: str


class EntitlementsDocumentsRequest(BaseModel):
    """Targeted edit of the documents knobs from the Entitlements tab
    (Phase 1.5). `scope` picks the block — "passthrough" is the top-level
    documents gate, "generation" the nested file-generation gate. Partial
    update: only provided fields change. Writes ALL locale variants in
    lockstep (enabled/min_tier are locale-independent feature numbers;
    every historical flip kept the three files aligned)."""

    scope: str
    enabled: bool | None = None
    min_tier: str | None = None
    # Upsell copy. Unlike enabled/min_tier this is NOT locale
    # independent, so it writes only the locale named (base English when
    # omitted). Writing one language into four files is how a Spanish
    # user ends up reading English.
    text: str | None = None
    locale: str | None = None


class ProjectChatCapRequest(BaseModel):
    """Update the per-tier Project Chat context cap for one locale.

    Source of truth is `client-config.{locale}.json`'s
    `limits.project_chat.max_input_chars`. Server enforcement reads from
    there. We ALSO dual-write the legacy
    `tiers.{locale}.feature_definitions.project_chat.max_input_tokens`
    field (= max_input_chars / 4) so iOS builds that haven't migrated to
    `client-config` still see the right gauge denominator. Removing the
    dual-write is a follow-up once iOS picks up `client-config`.
    """
    tier: str           # "free" | "plus" | "pro" | "admin"
    locale: str = ""    # "" or "default" → English; "ja", "es", … for variants
    max_input_chars: int   # -1 for uncapped


@router.put("/admin/tunable/tier-field")
async def update_tier_tunable_field(
    body: TunableTierFieldRequest,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Update tiers.{tier}.feature_definitions.{feature}.{field} across
    all locale variants of tiers.json. Auto-bumps version on every
    locale that changed. Hot-reloads remote_configs.

    Source of truth is the persistent JSON file. Server-side enforcement
    (e.g., the budget gate's context cap check) reads from this file
    via app.services.tunable_config — so a save here changes both the
    iOS fuel gauge AND the server's 413 threshold.
    """
    _verify_admin(request, x_admin_key)

    from app.routers.config import CONFIG_DIR, load_remote_configs

    # Every shipped locale, in lockstep. French was added 2026-07-27 and
    # this list did not learn it until 2026-08-21, so every tier-field save
    # in between left tiers.fr.json on the old number.
    # Portuguese (pt-BR phones) joined 2026-11-24.
    locale_slugs = ["tiers", "tiers.es", "tiers.fr", "tiers.ja", "tiers.pt"]
    updated: list[dict] = []
    for slug in locale_slugs:
        path = CONFIG_DIR / f"{slug}.json"
        if not path.exists():
            continue  # locale not shipped — skip, not an error
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Could not read {slug}.json: {exc}",
            )

        tier_block = (data.get("tiers") or {}).get(body.tier)
        if tier_block is None:
            raise HTTPException(
                status_code=400,
                detail=f"Tier '{body.tier}' not found in {slug}.json",
            )

        feature_defs = tier_block.setdefault("feature_definitions", {})
        feature_block = feature_defs.setdefault(body.feature, {})
        old_value = feature_block.get(body.field)
        if old_value == body.value:
            continue  # no-op for this locale

        feature_block[body.field] = body.value
        data["version"] = (data.get("version") or 0) + 1

        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        updated.append({"slug": slug, "version": data["version"], "old": old_value, "new": body.value})

    # Hot-reload so the next /v1/chat call sees the new cap immediately.
    request.app.state.remote_configs = load_remote_configs()

    # The record. Served routing drifted eleven dial saves from its repo
    # mirror with no trace of who set what (found 2026-08-20); every
    # tunable save now logs old and new so the next drift is readable.
    # Mirroring to the repo is still a PR, by a person; this is the log
    # that PR is written from.
    logger.info(
        "tunable_tier_field_saved",
        extra={
            "tier": body.tier, "feature": body.feature, "field": body.field,
            "old": [u["old"] for u in updated][:1] or None,
            "new": body.value, "files": [u["slug"] for u in updated],
            "remote": getattr(getattr(request, "client", None), "host", None),
        },
    )

    return {
        "status": "updated",
        "tier": body.tier,
        "feature": body.feature,
        "field": body.field,
        "value": body.value,
        "files_updated": updated,
    }


@router.put("/admin/tunable/project-chat-cap")
async def update_project_chat_cap(
    body: ProjectChatCapRequest,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Set the per-tier Project Chat character cap for one locale.

    Writes `client-config.{locale}.json` (the new source of truth for
    server enforcement) AND `tiers.{locale}.json` (legacy, for iOS
    builds that haven't migrated to `client-config`). Both files'
    versions are bumped on change. Hot-reloads remote_configs.

    `locale=""` or `"default"` targets the unsuffixed default file.
    """
    _verify_admin(request, x_admin_key)

    from app.routers.config import CONFIG_DIR, load_remote_configs

    # Empty / "default" → the unsuffixed default files. Anything else
    # becomes a `.{locale}` suffix.
    suffix = ""
    locale_label = "default"
    if body.locale and body.locale.lower() not in ("default", "en"):
        suffix = f".{body.locale.lower()}"
        locale_label = body.locale.lower()

    if body.max_input_chars < -1:
        raise HTTPException(
            status_code=400,
            detail="max_input_chars must be -1 (uncapped) or a non-negative integer",
        )

    files_updated: list[dict] = []

    # 1. client-config.{locale}.json — write max_input_chars at
    #    limits.project_chat.max_input_chars[tier]
    cc_slug = f"client-config{suffix}"
    cc_path = CONFIG_DIR / f"{cc_slug}.json"
    if cc_path.exists():
        try:
            cc_data = json.loads(cc_path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Could not read {cc_slug}.json: {exc}",
            )
    else:
        # First write for a new locale — bootstrap with the v1 skeleton.
        cc_data = {"version": 0, "limits": {"project_chat": {"max_input_chars": {}}}, "flags": {}, "intervals": {}}

    limits = cc_data.setdefault("limits", {})
    pc = limits.setdefault("project_chat", {})
    chars_block = pc.setdefault("max_input_chars", {})
    old_chars = chars_block.get(body.tier)
    if old_chars != body.max_input_chars:
        chars_block[body.tier] = body.max_input_chars
        cc_data["version"] = (cc_data.get("version") or 0) + 1
        cc_path.write_text(json.dumps(cc_data, indent=2, ensure_ascii=False) + "\n")
        files_updated.append({
            "slug": cc_slug,
            "version": cc_data["version"],
            "old": old_chars,
            "new": body.max_input_chars,
        })

    # 2. tiers.{locale}.json — back-compat dual-write of
    #    feature_definitions.project_chat.max_input_tokens (= chars / 4).
    tiers_slug = f"tiers{suffix}"
    tiers_path = CONFIG_DIR / f"{tiers_slug}.json"
    if tiers_path.exists():
        try:
            tiers_data = json.loads(tiers_path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Could not read {tiers_slug}.json: {exc}",
            )
        tier_block = (tiers_data.get("tiers") or {}).get(body.tier)
        if tier_block is not None:
            feature_defs = tier_block.setdefault("feature_definitions", {})
            pc_legacy = feature_defs.setdefault("project_chat", {})
            new_tokens = (
                -1 if body.max_input_chars == -1 else body.max_input_chars // 4
            )
            old_tokens = pc_legacy.get("max_input_tokens")
            if old_tokens != new_tokens:
                pc_legacy["max_input_tokens"] = new_tokens
                tiers_data["version"] = (tiers_data.get("version") or 0) + 1
                tiers_path.write_text(
                    json.dumps(tiers_data, indent=2, ensure_ascii=False) + "\n"
                )
                files_updated.append({
                    "slug": tiers_slug,
                    "version": tiers_data["version"],
                    "old": old_tokens,
                    "new": new_tokens,
                })

    request.app.state.remote_configs = load_remote_configs()

    return {
        "status": "updated",
        "tier": body.tier,
        "locale": locale_label,
        "max_input_chars": body.max_input_chars,
        "files_updated": files_updated,
    }


# --- Provider Status & Key Management ---

# Providers we can check balance/status for
_PROVIDER_CHECKS = {
    "anthropic": {
        "display_name": "Anthropic",
        "env_key": "anthropic_api_key",
        "check_url": "https://api.anthropic.com/v1/messages",
        "has_balance_api": False,
        "console_url": "https://console.anthropic.com/settings/billing",
    },
    "openrouter": {
        "display_name": "OpenRouter",
        "env_key": "openrouter_api_key",
        "check_url": "https://openrouter.ai/api/v1/auth/key",
        "has_balance_api": True,
        "console_url": "https://openrouter.ai/credits",
    },
    "openai": {
        "display_name": "OpenAI",
        "env_key": "openai_api_key",
        "check_url": None,
        "has_balance_api": False,
        "console_url": "https://platform.openai.com/settings/organization/billing/overview",
    },
}


@router.get("/admin/provider-status")
async def provider_status(
    request: Request,
    x_admin_key: str = Header(...),
):
    """Check API key status and balance for configured providers."""
    _verify_admin(request, x_admin_key)
    settings = request.app.state.settings

    results = {}

    async with httpx.AsyncClient(timeout=5.0) as client:
        for name, info in _PROVIDER_CHECKS.items():
            key = getattr(settings, info["env_key"], "")
            masked = f"...{key[-4:]}" if key and len(key) > 4 else "(not set)"

            entry = {
                "display_name": info["display_name"],
                "key_set": bool(key),
                "key_masked": masked,
                "console_url": info["console_url"],
                "status": "unknown",
            }

            if not key:
                entry["status"] = "no_key"
                results[name] = entry
                continue

            try:
                if name == "openrouter":
                    # OpenRouter has a balance API
                    resp = await client.get(
                        "https://openrouter.ai/api/v1/auth/key",
                        headers={"Authorization": f"Bearer {key}"},
                    )
                    if resp.status_code == 200:
                        from app.services.provider_health import next_limit_reset
                        data = resp.json().get("data", {})
                        entry["status"] = "ok"
                        # Prefer OpenRouter's limit_remaining (accounts for the
                        # reset window). Fall back to limit - all-time usage only
                        # for older API shapes that omit it. See provider_health.
                        remaining = data.get("limit_remaining")
                        if remaining is None and data.get("limit") is not None:
                            remaining = round(data["limit"] - data.get("usage", 0), 4)
                        nxt = next_limit_reset(data.get("limit_reset"))
                        entry["balance"] = {
                            "label": data.get("label", ""),
                            "usage_usd": data.get("usage", 0),          # all-time
                            "limit_usd": data.get("limit", None),
                            "remaining_usd": remaining,                 # current period
                            "limit_reset": data.get("limit_reset"),     # daily|weekly|monthly|null
                            "usage_weekly_usd": data.get("usage_weekly"),
                            "usage_monthly_usd": data.get("usage_monthly"),
                            "next_reset_at": nxt.isoformat() if nxt else None,
                            "is_free_tier": data.get("is_free_tier", False),
                        }
                    else:
                        entry["status"] = "invalid_key"

                elif name == "anthropic":
                    # Anthropic has no balance API — verify key with a minimal call
                    resp = await client.post(
                        "https://api.anthropic.com/v1/messages",
                        headers={
                            "x-api-key": key,
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json",
                        },
                        json={
                            "model": "claude-haiku-4-5-20251001",
                            "max_tokens": 1,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                    if resp.status_code == 200:
                        entry["status"] = "ok"
                    elif resp.status_code == 401:
                        entry["status"] = "invalid_key"
                    elif resp.status_code == 429:
                        entry["status"] = "rate_limited"
                    else:
                        entry["status"] = "ok"  # 400 etc still means key works

                else:
                    # Generic: just mark as configured
                    entry["status"] = "configured"

            except httpx.TimeoutException:
                entry["status"] = "timeout"
            except Exception as e:
                entry["status"] = "error"
                entry["error"] = str(e)

            results[name] = entry

    return {"providers": results}


class UpdateKeyRequest(BaseModel):
    provider: str   # e.g., "anthropic", "openrouter"
    api_key: str    # new key value


@router.post("/admin/update-key")
async def update_key(
    body: UpdateKeyRequest,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Update a provider API key — takes effect immediately and persists to
    Secret Manager so it survives container restarts.

    Prior implementation tried to write a .env file at /app inside the
    container. The container can't reach /opt/ghostpour/.env.prod on
    the host (docker compose reads env_file once at start), so every
    update went memory-only and silently reverted on the next deploy.
    This path writes to the same Secret Manager secret that
    _ensure_secrets_in_env reads at startup, closing that loop.
    """
    _verify_admin(request, x_admin_key)
    settings = request.app.state.settings

    if body.provider not in _PROVIDER_CHECKS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown provider: {body.provider}. Available: {list(_PROVIDER_CHECKS.keys())}",
        )

    env_key = _PROVIDER_CHECKS[body.provider]["env_key"]

    if not hasattr(settings, env_key):
        raise HTTPException(status_code=400, detail=f"No setting for {env_key}")

    # Update in-memory first so the running process picks up the new key
    # immediately, regardless of whether SM persistence succeeds.
    # (pydantic-settings model is frozen, so use object.__setattr__)
    object.__setattr__(settings, env_key, body.api_key)
    # Also update the env var so any subprocess Python (e.g. tests,
    # debug shells) and any fresh `get_settings()` call sees it.
    import os
    env_var_name = f"CZ_{env_key.upper()}"
    os.environ[env_var_name] = body.api_key

    # Persist to Secret Manager. The mapping from env var to secret name
    # lives in app/config.py:_SECRET_MANAGER_MAPPINGS.
    from app.config import _SECRET_MANAGER_MAPPINGS
    sm_secret_name = _SECRET_MANAGER_MAPPINGS.get(env_var_name)
    if not sm_secret_name:
        # No mapping configured — the operator added a new provider
        # without wiring it through SM. Memory-only is the best we can
        # do, surface it.
        return {
            "status": "ok",
            "provider": body.provider,
            "key_masked": _mask_key(body.api_key),
            "persisted": False,
            "location": "memory_only",
            "detail": (
                f"No Secret Manager mapping for {env_var_name}. Add an "
                "entry to _SECRET_MANAGER_MAPPINGS in app/config.py to "
                "enable durable persistence."
            ),
        }

    success, detail = _persist_to_secret_manager(sm_secret_name, body.api_key)
    # Clear the secrets cache so a future startup or get_secret() call
    # reads the just-written value rather than the stale cached one.
    try:
        from app.secrets import _cache, _cache_lock
        with _cache_lock:
            _cache.clear()
    except Exception:
        pass

    return {
        "status": "ok",
        "provider": body.provider,
        "key_masked": _mask_key(body.api_key),
        "persisted": success,
        "location": "secret_manager" if success else "memory_only",
        "secret_name": sm_secret_name,
        "detail": detail,
    }


def _mask_key(value: str) -> str:
    return f"...{value[-4:]}" if len(value) > 4 else "***"


def _persist_to_secret_manager(secret_name: str, value: str) -> tuple[bool, str]:
    """Add a new version to the named Secret Manager secret. Auto-creates
    the secret if it doesn't exist yet. Returns (success, detail_message).

    PermissionDenied is reported separately so the dashboard can tell
    the operator exactly which IAM binding is missing instead of a
    generic "write failed."
    """
    try:
        from google.api_core.exceptions import (  # type: ignore[import-not-found]
            NotFound, PermissionDenied,
        )
        from google.cloud import secretmanager  # type: ignore[import-not-found]
        from google.auth import default as auth_default  # type: ignore[import-not-found]
    except ImportError as e:
        return False, f"google-cloud-secret-manager not installed: {e}"

    from app.secrets import _resolve_project
    project = _resolve_project()
    if not project:
        return False, (
            "No GCP project resolved. Set CZ_GCP_PROJECT or run on a "
            "GCE instance with Application Default Credentials."
        )

    try:
        # Same scope dance as app/secrets.py: GCE metadata-service
        # credentials need cloud-platform passed explicitly or every
        # SM call comes back 403.
        creds, _ = auth_default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        client = secretmanager.SecretManagerServiceClient(credentials=creds)
        secret_path = f"projects/{project}/secrets/{secret_name}"
        try:
            client.add_secret_version(
                request={
                    "parent": secret_path,
                    "payload": {"data": value.encode("utf-8")},
                }
            )
            return True, f"Added new version to projects/{project}/secrets/{secret_name}"
        except NotFound:
            # First write for this secret — create it then add v1.
            client.create_secret(
                request={
                    "parent": f"projects/{project}",
                    "secret_id": secret_name,
                    "secret": {"replication": {"automatic": {}}},
                }
            )
            client.add_secret_version(
                request={
                    "parent": secret_path,
                    "payload": {"data": value.encode("utf-8")},
                }
            )
            return True, (
                f"Created secret projects/{project}/secrets/{secret_name} "
                "and added v1."
            )
    except PermissionDenied as e:
        return False, (
            f"Runtime SA lacks Secret Manager write permission: {e}. "
            f"Grant roles/secretmanager.admin on projects/{project} (or "
            f"roles/secretmanager.secretVersionAdder on the specific "
            f"secret if you pre-create it via gcloud)."
        )
    except Exception as e:  # noqa: BLE001 — surface any other failure with detail
        return False, f"Secret Manager write failed: {e}"


@router.get("/admin/apps")
async def admin_apps(request: Request, x_admin_key: str = Header(...)):
    """The tenant list, straight from the registry the server actually uses.

    This exists so the dashboard's app filter is DERIVED rather than typed.
    Its options used to be four hardcoded `<option>` tags, which is how
    N-400 came to be a registered tenant with its own config, its own spend
    cap and no way to be isolated on any screen: registering an app touched
    apps.yml and nothing told the dashboard. Reading the same
    `load_apps()` the request path reads means adding a tenant is one edit
    and the filter follows.

    `unknown` is appended deliberately and is not a tenant. Requests with a
    missing or unrecognised X-App-ID are logged with that literal app_id, so
    without it there would be traffic no filter selection could ever show,
    which is the failure this endpoint exists to prevent.
    """
    _verify_admin(request, x_admin_key)
    from app.routers.config import load_apps

    from app.services.admin_stores import registry_stores

    reg = load_apps()
    from app.services import app_registry
    specs = app_registry.all_apps()
    # id and label are what the filter reads; the rest is additive (stores
    # and platforms per app, 2026-12-08) so a dashboard can show them.
    apps = []
    for app_id, entry in (reg.get("apps") or {}).items():
        spec = specs.get(app_id)
        row = {"id": app_id, "label": (entry or {}).get("label") or app_id}
        if spec is not None:
            row.update(display_name=spec.display_name, bundle_id=spec.bundle_id,
                       platforms=list(spec.platforms),
                       stores=app_registry.spec_stores(spec))
        apps.append(row)
    apps.append({"id": "unknown", "label": "Unknown / unattributed"})
    # Top-level `stores` builds the dashboard's store filter: every store
    # any app sells through, Apple first, each with its apps.
    return {"default_app": reg.get("default_app"), "apps": apps,
            "stores": registry_stores(reg)}


# The dashboard's period select offers "Today" and "Last 7 / 30 / 90 days".
# Every windowed query starts at a midnight UTC, and until 2026-12-08 that
# midnight was `date('now', '-N days')`: N full days BEFORE today plus today,
# so "Today" showed yesterday and today, and "Last 7 days" drew eight bars
# (QA round 1, D3). An N-day window is today and the N - 1 dates before it.
# Since 2026-12-10 the midnight is the operator's (`_window_bound`), and
# `_since_days` is left only for telemetry_summary, whose rollup rows are
# whole UTC days that cannot be cut at another midnight.
def _since_days(days: int) -> str:
    """SQLite date() modifier for the first midnight of an N-date window."""
    return f"-{max(int(days), 1) - 1} days"


def _window_start(now: datetime, days: int) -> datetime:
    """The window's first midnight on the operator's clock (`_tz_offset`),
    as a UTC instant, for Python-side buckets and string bounds. At offset 0
    it is the same first midnight UTC as `_since_days`."""
    shift = timedelta(minutes=_tz_offset())
    start = now + shift - timedelta(days=max(int(days), 1) - 1)
    return start.replace(hour=0, minute=0, second=0, microsecond=0) - shift


def _window_bound(days: int) -> str:
    """The string every windowed WHERE compares against, `col >= ?`. Every
    windowed column is written as datetime.now(timezone.utc).isoformat()
    (read on prod 2026-12-11: all rows of usage_log, telemetry_events,
    users, typesafe_calls, email_events, help_tour_events, ad_attribution,
    telemetry_devices and the companion tables carry 'T' and +00:00), so an
    ISO prefix compares correctly as a string and the indexes stay usable.
    At offset 0 it is the bare date, exactly what `date('now', ?)` gave."""
    start = _window_start(datetime.now(timezone.utc), days)
    if _tz_offset() == 0:
        return start.strftime("%Y-%m-%d")
    return start.strftime("%Y-%m-%dT%H:%M:%S")


def _local_today() -> date:
    """Today's date on the operator's clock."""
    return (datetime.now(timezone.utc) + timedelta(minutes=_tz_offset())).date()


def _apps_from_filter(app: str | None) -> tuple[str, ...]:
    """Parse the dashboard's app filter into a tuple of app ids.

    Empty or absent means EVERY app, returned as `()`, because the operator
    view is holistic by default and narrowing is the deliberate act. The
    wire form is one comma-separated `app` param rather than a repeated one,
    so every caller that already sends a single app id keeps working with no
    change at either end.

    Ids are lowercased and de-duplicated, matching `resolve_app_dir`, so a
    filter built from a checkbox list cannot disagree with config resolution
    about what "N400" means.
    """
    if not app:
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for part in app.split(","):
        norm = part.strip().lower()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return tuple(out)


# Accounts flagged exclude_from_stats (demo and test accounts, Scott
# 2026-10-13) stay out of the dashboard's counts and usage analytics. They keep
# their tier and every entitlement; only the numbers skip them. `col` is the
# user id column of the table being counted; NULL user ids (device-only
# telemetry) are kept.
def _not_excluded(col: str = "user_id") -> str:
    return (f" AND ({col} IS NULL OR {col} NOT IN "
            "(SELECT id FROM users WHERE exclude_from_stats = 1))")


def _app_sql(apps: tuple[str, ...], column: str = "app_id") -> str:
    """` AND <column> IN (?, ?)` for these apps, or '' for all of them.

    Returns only the CLAUSE. The caller binds `apps` itself, in the same
    order, because these queries interleave several parameter groups and a
    helper that returned both would have to know where in the statement it
    was being spliced.
    """
    if not apps:
        return ""
    return f" AND {column} IN ({', '.join('?' * len(apps))})"


def _percentile(values: list[int], p: float) -> int | None:
    """Nearest-rank percentile of `values`, or None when there are none.

    None rather than 0 on an empty group: 0 would read as "instant" on a
    group that was never measured, which is the exact confusion the
    coverage figure next to it exists to prevent.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = math.ceil(p * len(ordered)) - 1
    return int(ordered[max(0, min(rank, len(ordered) - 1))])


async def _ttft_percentiles_by(
    db: aiosqlite.Connection,
    key_cols: tuple[str, ...],
    where_sql: str,
    params: tuple,
) -> dict[tuple, tuple[int | None, int | None]]:
    """(p50, p95) of ttft_ms per group key, over rows WITH a ttft only.

    SQLite has no percentile aggregate, so the values come back and the
    ranking happens here. The caller's `where_sql` already restricts to
    success rows; the `ttft_ms IS NOT NULL` is added HERE so a NULL can
    never enter the percentile list. Coverage is computed separately by
    the caller against the group's full success count, which is what
    keeps NULL rows in the denominator and out of the percentiles.
    """
    select_keys = ", ".join(key_cols)
    cursor = await db.execute(
        f"SELECT {select_keys}, ttft_ms FROM usage_log WHERE {where_sql}"
        " AND ttft_ms IS NOT NULL",
        params,
    )
    groups: dict[tuple, list[int]] = {}
    n = len(key_cols)
    for r in await cursor.fetchall():
        groups.setdefault(tuple(r[:n]), []).append(int(r[n]))
    return {
        k: (_percentile(v, 0.50), _percentile(v, 0.95))
        for k, v in groups.items()
    }


_KIND_LABELS = {
    "jobInterview": "Job interview", "payNegotiation": "Pay negotiation",
    "purchaseNegotiation": "Purchase negotiation", "hardConversation": "Hard conversation",
    "repairConversation": "Repair conversation", "protectConversation": "Protect conversation",
    "pitch": "Pitch", "somethingElse": "Something else",
    "somethingElseWords": "Something else (words)",
    "somethingElseScored": "Something else (scored)",
}


def request_type_label(scenario: str | None, kind: str | None) -> str:
    """The display name for a (scenario, scenario_kind) pair."""
    if scenario == "other" and kind == "hardConversation":
        return "Something else"
    if kind:
        return _KIND_LABELS.get(kind, kind)
    if scenario == "unattached":
        return "No rehearsal attached"
    return scenario or "(untagged)"


def _ttft_fields(
    stats: dict[tuple, tuple[int | None, int | None]],
    key: tuple,
    ttft_rows: int,
    requests: int,
) -> dict:
    """The three dashboard keys for one group. `ttft_coverage` is the
    share of the group's success rows that carry a ttft at all, so a
    p50 shown next to a coverage of 0.04 is understood as four percent
    of that traffic and not as the group's latency."""
    p50, p95 = stats.get(key, (None, None))
    return {
        "ttft_p50_ms": p50,
        "ttft_p95_ms": p95,
        "ttft_coverage": round(ttft_rows / requests, 4) if requests else 0.0,
    }


from app.services.retention import USAGE_LOG_RETENTION_DAYS as _USAGE_LOG_DAYS


@router.get("/admin/dashboard")
async def dashboard(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=7, ge=1, le=90),
    app: str | None = Query(default=None),
):
    """Admin dashboard: users, usage, costs, latency. Protected by admin key."""
    _verify_admin(request, x_admin_key)

    today = _window_bound(1)

    # Optional per-app scoping. Empty/absent `app` means all apps. When set,
    # every usage_log-derived metric below is restricted to that app_id. The
    # users/trial/allocation counts stay global (users are shared across apps).
    apps_filter = _apps_from_filter(app)
    # Every usage_log query below appends app_clause, so the stats exclusion
    # rides on it (it binds no parameters).
    app_clause = _app_sql(apps_filter) + _not_excluded()
    app_clause_l = _app_sql(apps_filter, "l.app_id") + _not_excluded("l.user_id")
    app_params = apps_filter

    # --- Users ---
    cursor = await db.execute("SELECT COUNT(*) FROM users WHERE exclude_from_stats = 0")
    total_users = (await cursor.fetchone())[0]

    cursor = await db.execute("SELECT COUNT(*) FROM users WHERE is_active = 1 AND exclude_from_stats = 0")
    active_users = (await cursor.fetchone())[0]

    cursor = await db.execute(
        "SELECT tier, COUNT(*) FROM users WHERE is_active = 1 AND exclude_from_stats = 0 GROUP BY tier"
    )
    tier_breakdown = {row[0]: row[1] for row in await cursor.fetchall()}

    # People, not accounts (Scott, 2026-09-26): an anonymous buyer who
    # restores on a second device has two accounts and is one person. Active
    # accounts that `account_links` connects count once. Anonymous accounts
    # are shown on their own line. Users are global across apps, like the
    # counts above; anonymous accounts exist for ShoulderSurf only.
    from app.services.account_groups import groups as _groups
    _gmap = await _groups(db)
    _active = await (await db.execute(
        "SELECT id, tier, apple_sub LIKE 'anonymous:%' AS anon FROM users WHERE is_active = 1 AND exclude_from_stats = 0"
    )).fetchall()
    people_keys = {_gmap.get(r["id"], r["id"]) for r in _active}
    anon_rows = [r for r in _active if r["anon"]]
    anonymous_block = {
        "accounts": len(anon_rows),
        "people": len({_gmap.get(r["id"], r["id"]) for r in anon_rows}),
        "with_plan": sum(1 for r in anon_rows if (r["tier"] or "free") != "free"),
    }

    # --- Usage (last N days) ---
    since = f"{days}d"
    cursor = await db.execute(
        """SELECT
            COUNT(*) as total_requests,
            SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) as successful,
            SUM(CASE WHEN """ + SQL_IS_ERROR + """ THEN 1 ELSE 0 END) as errors,
            SUM(CASE WHEN status = 'rate_limited' THEN 1 ELSE 0 END) as rate_limited,
            COALESCE(SUM(input_tokens), 0) as total_input_tokens,
            COALESCE(SUM(output_tokens), 0) as total_output_tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as total_cost_usd,
            ROUND(AVG(response_time_ms), 0) as avg_latency_ms,
            MAX(response_time_ms) as max_latency_ms,
            MIN(response_time_ms) as min_latency_ms,
            COUNT(DISTINCT user_id) as window_users,
            SUM(CASE WHEN """ + SQL_IS_ABANDONED + """ THEN 1 ELSE 0 END) as abandoned,
            SUM(CASE WHEN """ + SQL_IS_RETRIED + """ THEN 1 ELSE 0 END) as retried
           FROM usage_log
           WHERE request_timestamp >= ?""" + app_clause,
        (_window_bound(days), *app_params),
    )
    row = await cursor.fetchone()
    usage_summary = {
        "period_days": days,
        "total_requests": row[0],
        "successful": row[1],
        "errors": row[2],
        "rate_limited": row[3],
        "total_input_tokens": row[4],
        "total_output_tokens": row[5],
        "total_tokens": row[4] + row[5],
        "total_cost_usd": round(row[6], 4),
        "avg_latency_ms": int(row[7]) if row[7] else 0,
        "max_latency_ms": row[8],
        "min_latency_ms": row[9],
        # Additive (2026-12-08): see ABANDONED_STATUS. `errors` above now
        # uses the shared definition (it counted only status='error').
        "abandoned": row[11] or 0,
        "retried": row[12] or 0,
        "error_rate": error_rate(row[2] or 0, row[0] or 0, row[11] or 0, row[12] or 0),
    }
    window_users = row[10]

    # --- Usage by provider ---
    # Time to first token rides alongside the wall-clock average: p50 and
    # p95 over the rows that carry one, plus the share of the group that
    # does. Only the token-streaming chat path can measure it, so most
    # groups will show a low coverage and that is the honest reading.
    by_model_where = (
        "request_timestamp >= ? AND status = 'success'" + app_clause
    )
    cursor = await db.execute(
        """SELECT provider, model,
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) as input_tokens,
            COALESCE(SUM(output_tokens), 0) as output_tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost_usd,
            ROUND(AVG(response_time_ms), 0) as avg_latency_ms,
            SUM(CASE WHEN ttft_ms IS NOT NULL THEN 1 ELSE 0 END) as ttft_rows
           FROM usage_log
           WHERE """ + by_model_where + """
           GROUP BY provider, model
           ORDER BY requests DESC""",
        (_window_bound(days), *app_params),
    )
    by_model_rows = await cursor.fetchall()
    by_model_ttft = await _ttft_percentiles_by(
        db, ("provider", "model"), by_model_where, (_window_bound(days), *app_params),
    )
    by_model = [
        {
            "provider": r[0],
            "model": r[1],
            "requests": r[2],
            "input_tokens": r[3],
            "output_tokens": r[4],
            "cost_usd": round(r[5], 4),
            "avg_latency_ms": int(r[6]) if r[6] else 0,
            **_ttft_fields(by_model_ttft, (r[0], r[1]), r[7], r[2]),
        }
        for r in by_model_rows
    ]
    # Jev (TypeSafe) judgments bill outside usage_log, in typesafe_calls, so
    # the model list never showed them (Scott, 2026-11-26: "why do we not
    # show Jev"). One row, marked so the page can say it is a separate
    # ledger: it is NOT in the usage_log totals above. No output tokens are
    # recorded for a judgment. Test-account exclusion cannot apply, the
    # table holds no user.
    cursor = await db.execute(
        """SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(cost_usd), 0),
                  ROUND(AVG(jev_ms), 0)
             FROM typesafe_calls
            WHERE created_at >= ?""" + _app_sql(apps_filter),
        (_window_bound(days), *app_params),
    )
    jev = await cursor.fetchone()
    if jev and jev[0]:
        by_model.append({
            "provider": "typesafe", "model": "jev", "requests": jev[0],
            "input_tokens": jev[1], "output_tokens": 0, "cost_usd": round(jev[2], 4),
            "avg_latency_ms": int(jev[3]) if jev[3] else 0,
            **_ttft_fields({}, ("typesafe", "jev"), 0, jev[0]),
            "separate_ledger": True,
        })

    # --- Usage by call type ---
    # The app-agnostic breakdown. Every row carries a call_type, so this
    # populates for both apps, unlike `scenario` below which only TR tags.
    #
    # Automation accounts are excluded from here and from `scenario` below.
    # TR's harness runs on every change and tags every managed call, so its
    # traffic would quietly become a large share of exactly the per-call-type
    # and per-scenario signal we calibrate rubric anchors against (their ask,
    # 2026-07-31: the cost cap protects the money, nothing protected the
    # signal). Deliberately NOT excluded from the users list or the cost
    # totals: the spend is real and should stay visible, it just wears its
    # own tier there.
    by_call_type_where = (
        "request_timestamp >= ? AND status = 'success'" + app_clause
        + " AND user_id NOT IN (SELECT id FROM users WHERE tier = 'automation')"
    )
    cursor = await db.execute(
        """SELECT COALESCE(call_type, '(untyped)') as call_type,
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) as tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost_usd,
            ROUND(AVG(response_time_ms), 0) as avg_latency_ms,
            SUM(CASE WHEN ttft_ms IS NOT NULL THEN 1 ELSE 0 END) as ttft_rows
           FROM usage_log
           WHERE """ + by_call_type_where + """
           GROUP BY call_type
           ORDER BY requests DESC""",
        (_window_bound(days), *app_params),
    )
    by_call_type_rows = await cursor.fetchall()
    by_call_type_ttft = await _ttft_percentiles_by(
        db, ("COALESCE(call_type, '(untyped)')",), by_call_type_where,
        (_window_bound(days), *app_params),
    )
    by_call_type = [
        {
            "call_type": r["call_type"],
            "requests": r["requests"],
            "tokens": r["tokens"],
            "cost_usd": round(r["cost_usd"], 4),
            "avg_latency_ms": int(r["avg_latency_ms"]) if r["avg_latency_ms"] else 0,
            **_ttft_fields(
                by_call_type_ttft, (r["call_type"],), r["ttft_rows"], r["requests"]),
        }
        for r in by_call_type_rows
    ]

    # --- Usage by scenario (Tech Rehearsal scenario sub-dimension) ---
    # interview / negotiation / personal / pitch (open vocab). Rows the
    # client hasn't tagged read as "(untagged)". Honors the app + period
    # filters like every other usage_log query here.
    cursor = await db.execute(
        """SELECT COALESCE(scenario, '(untagged)') as scenario,
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) as tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost_usd
           FROM usage_log
           WHERE request_timestamp >= ? AND status = 'success'""" + app_clause + """
           AND user_id NOT IN (SELECT id FROM users WHERE tier = 'automation')
           GROUP BY scenario
           ORDER BY requests DESC""",
        (_window_bound(days), *app_params),
    )
    by_scenario = [
        {
            "scenario": r["scenario"],
            "requests": r["requests"],
            "tokens": r["tokens"],
            "cost_usd": round(r["cost_usd"], 4),
        }
        for r in await cursor.fetchall()
    ]

    # --- Usage by user (top 10) ---
    cursor = await db.execute(
        """SELECT u.id, u.email, u.tier,
            COUNT(*) as requests,
            COALESCE(SUM(l.input_tokens), 0) + COALESCE(SUM(l.output_tokens), 0) as total_tokens,
            COALESCE(SUM(l.estimated_cost_usd), 0) as cost_usd,
            MAX(l.request_timestamp) as last_request
           FROM usage_log l
           JOIN users u ON l.user_id = u.id
           WHERE l.request_timestamp >= ? AND l.status = 'success'""" + app_clause_l + """
           GROUP BY u.id
           ORDER BY total_tokens DESC
           LIMIT 10""",
        (_window_bound(days), *app_params),
    )
    top_users = [
        {
            "user_id": r[0],
            "email": r[1],
            "tier": r[2],
            "requests": r[3],
            "total_tokens": r[4],
            "cost_usd": round(r[5], 4),
            "last_request": r[6],
        }
        for r in await cursor.fetchall()
    ]

    # --- Today's usage ---
    cursor = await db.execute(
        """SELECT
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) as tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost_usd
           FROM usage_log
           WHERE request_timestamp >= ? AND status = 'success'""" + app_clause,
        (today, *app_params),
    )
    today_row = await cursor.fetchone()
    today_usage = {
        "requests": today_row[0],
        "tokens": today_row[1],
        "cost_usd": round(today_row[2], 4),
    }

    # --- Latency percentiles (last N days) ---
    cursor = await db.execute(
        """SELECT response_time_ms FROM usage_log
           WHERE request_timestamp >= ? AND status = 'success'""" + app_clause + """
           ORDER BY response_time_ms""",
        (_window_bound(days), *app_params),
    )
    latencies = [r[0] for r in await cursor.fetchall() if r[0] is not None]
    percentiles = {}
    if latencies:
        for p in [50, 75, 90, 95, 99]:
            idx = int(len(latencies) * p / 100)
            percentiles[f"p{p}"] = latencies[min(idx, len(latencies) - 1)]

    # Allocation alerts: users whose REAL spend this period is above 80%.
    # Not the meter: a downgrade sets the meter to the cap on purpose, so a
    # meter-read alert fired on every lapsed trial (a "$2 overage" for a user
    # whose real spend was $0.17, 2026-09-20). Same shape as the stalled
    # alert that could not tell its two causes apart: fix the signal, not
    # the threshold. See allocation_reset.real_spend_alerts.
    from app.services.allocation_reset import real_spend_alerts
    allocation_alerts = await real_spend_alerts(db, datetime.now(timezone.utc))

    # Trial stats
    cursor = await db.execute(
        "SELECT COUNT(*) FROM users WHERE is_trial = 1 AND exclude_from_stats = 0"
    )
    active_trials = (await cursor.fetchone())[0]

    cursor = await db.execute(
        "SELECT COUNT(*) FROM users WHERE is_trial = 0 AND tier != 'free' AND tier != 'admin' AND exclude_from_stats = 0"
    )
    converted = (await cursor.fetchone())[0]

    cursor = await db.execute(
        """SELECT id, email, tier, trial_end FROM users
           WHERE is_trial = 1
           ORDER BY trial_end ASC"""
    )
    trial_users = [
        {"user_id": r["id"], "email": r["email"], "tier": r["tier"], "trial_end": r["trial_end"]}
        for r in await cursor.fetchall()
    ]

    # Cached token savings
    cursor = await db.execute(
        """SELECT
            COALESCE(SUM(cached_tokens), 0) as total_cached,
            COALESCE(SUM(input_tokens), 0) as total_input,
            COALESCE(SUM(output_tokens), 0) as total_output
           FROM usage_log
           WHERE request_timestamp >= ? AND status = 'success'""" + app_clause,
        (_window_bound(days), *app_params),
    )
    cache_row = await cursor.fetchone()
    total_cached = cache_row["total_cached"]
    # Estimate savings: cached tokens would have been billed as input tokens
    # Use approximate Haiku input rate ($0.80/1M) as baseline
    estimated_savings = total_cached * 0.80 / 1_000_000

    # Daily usage trend
    cursor = await db.execute(
        """SELECT
            """ + _day_sql("request_timestamp") + """ as day,
            COUNT(*) as requests,
            COALESCE(SUM(estimated_cost_usd), 0) as cost,
            SUM(CASE WHEN """ + SQL_IS_ERROR + """ THEN 1 ELSE 0 END) as errors,
            SUM(CASE WHEN """ + SQL_IS_ABANDONED + """ THEN 1 ELSE 0 END) as abandoned,
            SUM(CASE WHEN """ + SQL_IS_RETRIED + """ THEN 1 ELSE 0 END) as retried,
            COUNT(DISTINCT user_id) as users
           FROM usage_log
           WHERE request_timestamp >= ?""" + app_clause + """
           GROUP BY """ + _day_sql("request_timestamp") + """
           ORDER BY day""",
        (_window_bound(days), *app_params),
    )
    daily_usage = [
        {"day": r["day"], "requests": r["requests"], "cost": round(r["cost"], 4), "errors": r["errors"],
         "abandoned": r["abandoned"] or 0, "retried": r["retried"] or 0,
         "users": r["users"]}
        for r in await cursor.fetchall()
    ]

    # Users who made a call in the window, and the same two numbers for the
    # window before it, for the KPI cards' change chips. usage_log keeps 90
    # days (anonymous form apps excepted), so a prior window past that is
    # null rather than a short count.
    prior_window = None
    if 2 * days <= _USAGE_LOG_DAYS:
        cursor = await db.execute(
            """SELECT COALESCE(SUM(estimated_cost_usd), 0), COUNT(DISTINCT user_id) FROM usage_log
               WHERE request_timestamp >= ? AND request_timestamp < ?""" + app_clause,
            (_window_bound(2 * days), _window_bound(days), *app_params),
        )
        r = await cursor.fetchone()
        prior_window = {"cost_usd": round(r[0], 4), "users": r[1]}

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "users": {
            "total": total_users,
            "active": active_users,
            "by_tier": tier_breakdown,
            "people": len(people_keys),
            "anonymous": anonymous_block,
        },
        "today": today_usage,
        "usage": usage_summary,
        "by_model": by_model,
        "by_call_type": by_call_type,
        "by_scenario": by_scenario,
        "top_users": top_users,
        "latency_percentiles": percentiles,
        "allocation_alerts": allocation_alerts,
        "trials": {
            "active_trials": active_trials,
            "converted_subscribers": converted,
            "trial_users": trial_users,
        },
        "cache_savings": {
            "cached_tokens": total_cached,
            "estimated_savings_usd": round(estimated_savings, 4),
        },
        "daily_usage": daily_usage,
        "window_users": window_users,
        "prior": prior_window,
    }


# ---------------------------------------------------------------------------
# Latency trends (Scott, 2026-09-13: "I want to see our responses
# historically and be able to spot trends"). The dashboard's
# `latency_percentiles` above is ONE sorted list over the whole window, so
# it cannot show a trend by construction. This endpoint buckets by hour or
# day and splits by model and call type. It reads only columns already
# recorded on usage_log. Time to first token (usage_log.ttft_ms) is recorded
# on streaming calls only and is NULL everywhere else, so every TTFT figure
# here is served with its coverage and nothing approximates the NULLs.
# ---------------------------------------------------------------------------

# ONE definition of "error" for every admin surface (2026-12-08; Overview,
# the Errors tab and Performance had three). Rulings from the lead:
#
# * `client_disconnect` (the user left a stream before it finished) is NOT
#   an error of ours or the provider's: counted on its own as `abandoned`.
# * A row whose status ends `_retry` is NOT an error: `retried` counts calls
#   that were retried. Two shapes write it, and they are not the same call
#   (read in chat.py, 2026-12-08):
#     - envelope_retry is the DISCARDED FIRST call, logged before the retry
#       runs and whether or not the retry then works. A retry that works
#       becomes the turn's answer and is logged as `success`; one that does
#       not is logged as `envelope_retry_failed`.
#     - The N-400 guard retries (checkpoint_, oath_modification_,
#       closing_while_open_, date_inversion_retry; `_log_guard_retry`) are
#       the RETRY's own row, written when it resolved. The first call was
#       already logged as `success` at step 9.
# * Everything else that is not a success IS an error: error, timeout,
#   rate_limited, and every `*_retry_failed`.
#
# An error RATE is errors over the rows that stand for a turn's outcome:
# all rows minus abandons minus `_retry` rows. In both shapes the turn
# already has its outcome row elsewhere, so a `_retry` row is an extra call
# inside a turn, not a turn of its own.
ABANDONED_STATUS = "client_disconnect"
RETRIED_SUFFIX = "_retry"


def sql_is_abandoned(col: str = "status") -> str:
    return f"{col} = 'client_disconnect'"


def sql_is_retried(col: str = "status") -> str:
    # `_` is a LIKE wildcard, so it is escaped; `_retry_failed` does not end
    # in `_retry` and stays an error.
    return f"{col} LIKE '%\\_retry' ESCAPE '\\'"


def sql_is_error(col: str = "status") -> str:
    return (f"({col} NOT IN ('success', 'client_disconnect') "
            f"AND {col} NOT LIKE '%\\_retry' ESCAPE '\\')")


SQL_IS_ERROR = sql_is_error()
SQL_IS_ABANDONED = sql_is_abandoned()
SQL_IS_RETRIED = sql_is_retried()


def is_retried_status(status: str | None) -> bool:
    return bool(status) and status.endswith(RETRIED_SUFFIX)


def error_rate(errors: int, total: int, abandoned: int = 0,
               retried: int = 0) -> float | None:
    """errors over the rows that stand for a turn's outcome."""
    ran = total - abandoned - retried
    return round(errors / ran, 4) if ran > 0 else None


def _nearest_rank(sorted_values: list, p: int):
    """Nearest-rank percentile: the value at rank ceil(p/100 * n), 1-based.

    On a 10-row list p50 is the 5th smallest and p99 the 10th. Chosen over
    interpolation because every reported number is then a latency that
    actually happened, which is the one thing a percentile of a small
    hourly bucket should promise.
    """
    n = len(sorted_values)
    if n == 0:
        return None
    rank = math.ceil(p / 100 * n)
    return sorted_values[max(0, min(rank, n) - 1)]


def _latency_stats(rows: list) -> dict:
    """Percentiles and throughput for one group of usage_log rows.

    Latency numbers (n, p50, p95, p99, mean, max) come from SUCCESS rows
    only; an error row's response_time_ms is the time to fail, which is
    not the number an operator means by latency. error_rate is error rows
    (see ABANDONED_STATUS: abandons and resolved retries are not errors)
    over the rows that stand for a turn's outcome, so a bucket that is entirely errors reports n=0
    with error_rate=1.0 rather than vanishing.
    """
    # ONE pass over the rows (2026-12-08). This runs once per bucket and
    # per breakdown group, about 1,200 times on a 90-day view, and the
    # nine generator passes it used to make were most of that endpoint's
    # time on a 94k-row seed. Every output is the same value as before:
    # the lists are built in row order and the float cost still goes
    # through sum() on a list. sum() over floats is compensated since Python
    # 3.12, so a hand-rolled += can differ in the last bits; the 6-place
    # rounding of cost_per_call hid that on every seed tried (sabotage
    # S-F4 stayed green), so this is defensive rather than proven needed.
    total = len(rows)
    ok_n = 0
    abandoned = 0
    retried = 0
    lat: list = []
    out_tokens = cached = in_tokens = 0
    costs: list = []
    ttft: list = []
    stream_total: list = []
    gen: list = []
    gen_tokens = 0
    for r in rows:
        if r["status"] != "success":
            if r["status"] == ABANDONED_STATUS:
                abandoned += 1
            elif is_retried_status(r["status"]):
                retried += 1
            continue
        ok_n += 1
        rt = r["response_time_ms"]
        ot = r["output_tokens"] or 0
        ct = r["cached_tokens"] or 0
        out_tokens += ot
        cached += ct
        # Anthropic's input_tokens EXCLUDES cache reads (they arrive beside
        # it as cache_read_input_tokens), while OpenAI's prompt_tokens
        # includes its cached share. So the denominator adds the cache back
        # for Anthropic rows only; dividing by input_tokens alone read 150%
        # on the 7-day view (2026-11-08) and 559% on one day.
        in_tokens += (r["input_tokens"] or 0) + (ct if r.get("provider") == "anthropic" else 0)
        costs.append(r["estimated_cost_usd"] or 0.0)
        if rt is None:
            continue
        lat.append(rt)
        # Time to first token. Non-null ONLY on streaming Anthropic calls
        # (SS query, meeting_chat, tr_brief_analysis and the like); every
        # N-400 turn, summary, report, generation build and every other
        # provider is NULL by construction. So the TTFT percentiles run over
        # the rows that HAVE one and nothing else, and ttft_coverage divides
        # that count by every success row, NULLs included, so a p50 is
        # always read next to the share of traffic it describes. The
        # generation figures are the same rows' (response_time_ms - ttft_ms).
        tf = r.get("ttft_ms")
        if tf is not None:
            ttft.append(tf)
            stream_total.append(rt)
            gen.append(rt - tf)
            gen_tokens += ot
    lat.sort()
    ttft.sort()
    stream_total.sort()
    gen.sort()
    n = len(lat)
    cost = sum(costs)
    total_ms = sum(lat)
    gen_ms = sum(gen)
    ttft_n = len(ttft)
    coverage = round(ttft_n / ok_n, 4) if ok_n else None
    return {
        "n": n,
        "total": total,
        "errors": total - ok_n - abandoned - retried,
        "abandoned": abandoned,
        "retried": retried,
        "p50": _nearest_rank(lat, 50),
        "p95": _nearest_rank(lat, 95),
        "p99": _nearest_rank(lat, 99),
        "mean": round(total_ms / n) if n else None,
        "max": lat[-1] if n else None,
        "error_rate": error_rate(total - ok_n - abandoned - retried, total,
                                 abandoned, retried),
        # TOTAL-time throughput: output tokens over the whole wall clock of
        # the call, including whatever the model spent before the first
        # token, over EVERY success row. generation_tokens_per_second below
        # is the streaming-phase figure and exists only where TTFT does.
        "tokens_per_second": round(out_tokens / total_ms * 1000, 2) if total_ms else None,
        "cache_hit_ratio": round(cached / in_tokens, 4) if in_tokens else None,
        "cost_per_call": round(cost / n, 6) if n else None,
        "ttft_n": ttft_n,
        "ttft_p50": _nearest_rank(ttft, 50),
        "ttft_p95": _nearest_rank(ttft, 95),
        "ttft_coverage": coverage,
        # The same number under the name the streaming-share chart plots.
        "streaming_share": coverage,
        # p50 of the WHOLE response time over the streaming rows only, so
        # the stacked view can draw first token + generation as two parts
        # of one measured total (streaming_p50 - ttft_p50 is never negative:
        # each row's total is at least its ttft, so the order statistics
        # keep that order).
        "streaming_p50": _nearest_rank(stream_total, 50),
        # Per-row generation time, nearest rank. NOT streaming_p50 minus
        # ttft_p50: a median of differences is not a difference of medians.
        "generation_p50_ms": _nearest_rank(gen, 50),
        "generation_tokens_per_second": round(gen_tokens / gen_ms * 1000, 2) if gen_ms else None,
    }


def _trend_stats(rows: list) -> dict:
    """n, p50 and p95 for one small-multiple cell: exactly the values
    _latency_stats gives for those keys, without computing the eleven the
    trend line never reads. One cell per group per bucket, so this is the
    hot loop of the breakdown."""
    lat = sorted(r["response_time_ms"] for r in rows
                 if r["status"] == "success" and r["response_time_ms"] is not None)
    return {"n": len(lat), "p50": _nearest_rank(lat, 50), "p95": _nearest_rank(lat, 95)}


# The KPI keys the page shows as tiles with a delta against `previous`.
_KPI_KEYS = (
    "n", "p50", "p95", "p99", "ttft_n", "ttft_p50", "ttft_coverage", "error_rate",
    "tokens_per_second", "cost_per_call", "cache_hit_ratio",
)


def _kpis(rows: list) -> dict:
    stats = _latency_stats(rows)
    return {k: stats[k] for k in _KPI_KEYS}


def _bucket_key(ts: str, bucket: str) -> str:
    """Bucket start for an ISO-8601 UTC timestamp, by string prefix.

    usage_log.request_timestamp is written by usage_tracker as
    datetime.now(timezone.utc).isoformat(), so the first 13 characters are
    always YYYY-MM-DDTHH and the first 10 YYYY-MM-DD, whatever follows.
    Off UTC (`_tz_offset`), the timestamp is first moved onto the
    operator's clock, so a bucket is a local hour or a local date.
    """
    off = _tz_offset()
    if off:
        t = datetime.fromisoformat(ts)
        if t.tzinfo is not None:
            t = t.astimezone(timezone.utc).replace(tzinfo=None)
        ts = (t + timedelta(minutes=off)).isoformat()
    if bucket == "hour":
        return ts[:13] + ":00:00"
    return ts[:10]


def _bucket_range(bucket: str, days: int, now: datetime) -> list[str]:
    """Every bucket start from the window's first to now, so a quiet hour
    shows as a gap on the chart instead of being squeezed out of the axis.

    Starts at the window's first midnight on the operator's clock
    (`_window_start`, today and the `days - 1` dates before it) for BOTH
    bucket sizes, because that is where the SQL window starts
    (`_window_bound`); an hourly range that began at now-minus-N-days would leave
    the rows of that first partial day with no generated bucket.
    """
    start = _window_start(now, days)
    step = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
    keys = []
    cur = start
    while cur <= now:
        keys.append(_bucket_key(cur.isoformat(), bucket))
        cur += step
    return keys


@router.get("/admin/latency-trends")
async def latency_trends(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=7, ge=1, le=90),
    bucket: str = Query(default="day"),
    model: str | None = Query(default=None),
    call_type: str | None = Query(default=None),
    app: str | None = Query(default=None),
):
    """Latency percentiles per time bucket, plus a per-model and per-call-type
    breakdown over the whole window.

    Scoped by the same `app` filter as the rest of the dashboard: one
    filtered multi-app view, never a page per app. `model` and `call_type`
    narrow the series. The breakdown honours the OTHER dimension's filter
    (by_model respects call_type, by_call_type respects model) so each table
    still lists every option for the dropdown it feeds while reflecting the
    narrowing the operator already made.

    `metadata` is deliberately not selected: it carries raw_request and
    raw_response and would multiply the payload for no number on this page.
    """
    _verify_admin(request, x_admin_key)
    if bucket not in ("hour", "day"):
        raise HTTPException(status_code=400, detail="bucket must be 'hour' or 'day'")

    apps_filter = _apps_from_filter(app)
    app_clause = _app_sql(apps_filter)
    # One query over TWICE the window. The rows before `cur_start` are the
    # `previous` window (the `days` days ending where the selected window
    # begins), from which the page draws its deltas; the split happens here
    # rather than in a second query so both windows are the same rows under
    # the same clause. Both ends are midnight UTC, the same convention as
    # `?`, compared as ISO strings because request_timestamp
    # is written by usage_tracker as datetime.now(timezone.utc).isoformat().
    now = datetime.now(timezone.utc)
    cur_start = _window_start(now, days)
    prev_start = cur_start - timedelta(days=days)
    cursor = await db.execute(
        """SELECT request_timestamp, model, call_type, status, response_time_ms,
                  input_tokens, output_tokens, cached_tokens, estimated_cost_usd,
                  ttft_ms, provider
           FROM usage_log
           WHERE request_timestamp >= ?""" + app_clause + """
           ORDER BY request_timestamp""",
        (prev_start.isoformat(), *apps_filter),
    )
    all_rows = [
        {
            "ts": r[0], "model": r[1], "call_type": r[2] or "(untyped)",
            "status": r[3], "response_time_ms": r[4], "input_tokens": r[5],
            "output_tokens": r[6], "cached_tokens": r[7], "estimated_cost_usd": r[8],
            "ttft_ms": r[9], "provider": r[10],
        }
        for r in await cursor.fetchall()
    ]
    cur_key = cur_start.isoformat()
    rows = [r for r in all_rows if r["ts"] >= cur_key]
    prev_rows = [r for r in all_rows if r["ts"] < cur_key]

    def _narrow(src):
        by_model_src = [r for r in src if not call_type or r["call_type"] == call_type]
        by_ct_src = [r for r in src if not model or r["model"] == model]
        series_src = [r for r in by_model_src if not model or r["model"] == model]
        return by_model_src, by_ct_src, series_src

    by_model_src, by_ct_src, series_src = _narrow(rows)
    _, _, prev_series_src = _narrow(prev_rows)

    grouped: dict[str, list] = {}
    for r in series_src:
        grouped.setdefault(_bucket_key(r["ts"], bucket), []).append(r)
    keys = _bucket_range(bucket, days, now)
    # A row can only fall outside the generated range if the clock moved,
    # so union the observed keys rather than lose the row silently.
    for k in grouped:
        if k not in keys:
            keys.append(k)
    keys.sort()
    buckets = [{"bucket": k, **_latency_stats(grouped.get(k, []))} for k in keys]

    def _split(src, field):
        groups: dict[str, list] = {}
        for r in src:
            groups.setdefault(r[field], []).append(r)
        out = []
        for k, v in groups.items():
            # The small multiples: p50 and p95 per bucket for this group,
            # aligned to the top-level `buckets` order so every mini chart
            # shares the same x range. n rides along for the tooltip.
            by_bucket: dict[str, list] = {}
            for r in v:
                by_bucket.setdefault(_bucket_key(r["ts"], bucket), []).append(r)
            per = [_trend_stats(by_bucket.get(bk, [])) for bk in keys]
            out.append({
                field: k,
                **_latency_stats(v),
                "trend": {
                    "n": [s["n"] for s in per],
                    "p50": [s["p50"] for s in per],
                    "p95": [s["p95"] for s in per],
                },
            })
        out.sort(key=lambda d: (-(d["total"]), d[field]))
        return out

    by_model = _split(by_model_src, "model")
    # Share of successful calls per model, the same population as the
    # by_model table's Calls column, so the two agree to the row. Honours
    # the call_type filter and not the model filter, like by_model, because
    # a share visual of one model at 100% says nothing.
    model_calls = sum(m["n"] for m in by_model)
    models = [
        {"model": m["model"], "n": m["n"],
         "share": round(m["n"] / model_calls, 4) if model_calls else 0.0}
        for m in by_model
    ]

    return {
        "generated_at": now.isoformat(),
        "days": days,
        "bucket": bucket,
        "filters": {"model": model, "call_type": call_type, "app": list(apps_filter)},
        "percentile_method": "nearest-rank",
        # True when at least one success row in the selected window, under
        # the current filters, carries a ttft. False means "no streaming
        # call in this view", which is the page's empty state for every
        # first-token figure; nothing is ever approximated to fill it.
        "ttft_recorded": any(
            r["status"] == "success" and r["ttft_ms"] is not None for r in series_src
        ),
        "window": {"from": cur_key, "to": now.isoformat()},
        "current": _kpis(series_src),
        "previous": {
            "from": prev_start.isoformat(), "to": cur_key,
            **_kpis(prev_series_src),
        },
        "models": models,
        "buckets": buckets,
        "breakdown": {
            "by_model": by_model,
            "by_call_type": _split(by_ct_src, "call_type"),
        },
    }



@router.get("/admin/typesafe-health")
async def typesafe_health(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=7, ge=1, le=90),
    app: str | None = Query(default=None),
    bucket: str = Query(default="day"),
):
    """How the TypeSafe (Jev) judge is doing: is it on, is the breaker open,
    how often it fails, how often Haiku had to decide instead, and how fast
    it is next to the Haiku judge it replaces.

    Scoped by the dashboard's shared `app` filter. The breaker and the mode
    are process state and NOT per app, and the payload says so rather than
    letting a filtered view imply otherwise.

    Two denominators, kept apart on purpose. `attempts` counts every time
    the judge was wanted, including the ones the breaker skipped. `asked`
    counts only the calls that reached TypeSafe, and the failure rate is
    over THAT: a breaker that is open makes no calls, so a failure rate over
    attempts would fall toward zero during exactly the outage it should show.
    """
    _verify_admin(request, x_admin_key)
    from app.services import typesafe_judge
    from app.services.document_generation import _typesafe_mode

    if bucket not in ("hour", "day"):
        raise HTTPException(status_code=400, detail="bucket must be 'hour' or 'day'")
    apps_filter = _apps_from_filter(app)
    app_clause = _app_sql(apps_filter)
    now = datetime.now(timezone.utc)
    start = _window_start(now, days)
    cursor = await db.execute(
        """SELECT created_at, judgment, mode, outcome, error_type, fell_back,
                  jev_ms, fallback_ms, input_tokens, cost_usd, confidence, agreed,
                  facts_checked, facts_marked
           FROM typesafe_calls
           WHERE created_at >= ?""" + app_clause + """
           ORDER BY created_at""",
        (start.isoformat(), *apps_filter),
    )
    rows = [dict(zip(("ts", "judgment", "mode", "outcome", "error_type", "fell_back",
                      "jev_ms", "fallback_ms", "input_tokens", "cost_usd",
                      "confidence", "agreed", "facts_checked", "facts_marked"), r))
            for r in await cursor.fetchall()]

    def _summary(src: list[dict]) -> dict:
        asked = [r for r in src if r["outcome"] != "breaker_open"]
        failed = [r for r in asked if r["outcome"] in ("error", "timeout")]
        answered = [r["jev_ms"] for r in asked
                    if r["outcome"] in ("ok", "low_confidence") and r["jev_ms"] is not None]
        compared = [r for r in src if r["agreed"] is not None]
        outcomes: dict[str, int] = {}
        for r in src:
            outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        # Marks per turn: over the turns Jev ANSWERED about facts (a failed
        # call has facts_marked None and is not a turn with zero marks).
        judged = [r for r in src if r["facts_marked"] is not None]
        turns_with_a_mark = sum(1 for r in judged if r["facts_marked"] > 0)
        facts_checked = sum(r["facts_checked"] or 0 for r in judged)
        facts_marked = sum(r["facts_marked"] for r in judged)
        return {
            "marks": {
                "turns_judged": len(judged),
                "turns_with_a_mark": turns_with_a_mark,
                "mark_rate_per_turn": round(turns_with_a_mark / len(judged), 4) if judged else None,
                "facts_checked": facts_checked,
                "facts_marked": facts_marked,
                "mark_rate_per_fact": round(facts_marked / facts_checked, 4) if facts_checked else None,
            },
            "attempts": len(src),
            "asked": len(asked),
            "failed": len(failed),
            "failure_rate": round(len(failed) / len(asked), 4) if asked else None,
            "fell_back": sum(1 for r in src if r["fell_back"]),
            "outcomes": outcomes,
            "jev_p50_ms": _percentile(answered, 0.50),
            "jev_p95_ms": _percentile(answered, 0.95),
            "shadow_compared": len(compared),
            "shadow_agreed": sum(1 for r in compared if r["agreed"]),
            "cost_usd": round(sum(r["cost_usd"] or 0 for r in src), 6),
        }

    by_day: dict[str, list[dict]] = {}
    by_judgment: dict[str, list[dict]] = {}
    for r in rows:
        by_day.setdefault(_bucket_key(r["ts"], "day"), []).append(r)
        by_judgment.setdefault(r["judgment"], []).append(r)

    # The same per-bucket p50/p95 the Performance tab draws for every other
    # model (`latency-trends`), so the panel's small multiples are the same
    # chart and the same scale rules: one series per judgment, aligned to
    # `buckets`, a quiet bucket a gap rather than a squeeze.
    keys = _bucket_range(bucket, days, now)

    def _trend(src: list[dict]) -> dict:
        by_bucket: dict[str, list[dict]] = {}
        for r in src:
            by_bucket.setdefault(_bucket_key(r["ts"], bucket), []).append(r)
        n, p50, p95, failed, marked = [], [], [], [], []
        for k in keys:
            b = by_bucket.get(k, [])
            answered = [r["jev_ms"] for r in b
                        if r["outcome"] in ("ok", "low_confidence") and r["jev_ms"] is not None]
            n.append(len(answered))
            p50.append(_percentile(answered, 0.50))
            p95.append(_percentile(answered, 0.95))
            failed.append(sum(1 for r in b if r["outcome"] in ("error", "timeout")))
            marked.append(sum(1 for r in b if (r["facts_marked"] or 0) > 0))
        return {"n": n, "p50": p50, "p95": p95, "failed": failed, "turns_with_a_mark": marked}

    # The Haiku judge's own latency over the same window, from usage_log, so
    # "faster than Haiku" is read off a second source and not off the rows
    # this feature wrote about itself.
    cursor = await db.execute(
        """SELECT response_time_ms FROM usage_log
           WHERE request_timestamp >= ? AND prompt_mode = 'GenerationOfferReply'
             AND status = 'success' AND response_time_ms IS NOT NULL""" + app_clause,
        (start.isoformat(), *apps_filter),
    )
    haiku_ms = [r[0] for r in await cursor.fetchall()]

    mode, key = _typesafe_mode()
    return {
        "days": days,
        "bucket": bucket,
        "buckets": [{"bucket": k} for k in keys],
        "window": {"from": start.isoformat(), "to": now.isoformat()},
        "apps": list(apps_filter),
        # Process state, the same for every app filter.
        "process": {
            "mode": mode,
            "key_configured": bool(key),
            "model": typesafe_judge.MODEL,
            "confidence_floor": typesafe_judge.CONFIDENCE_FLOOR,
            "breaker": typesafe_judge.breaker.state(),
        },
        "summary": _summary(rows),
        "haiku_judge": {"calls": len(haiku_ms), "p50_ms": _percentile(haiku_ms, 0.50),
                        "p95_ms": _percentile(haiku_ms, 0.95)},
        # One row per thing Jev is asked to judge. They share a breaker and
        # fail together, but they are slow and wrong independently.
        "by_judgment": [{"judgment": j, **_summary(v), "n": len(v), "trend": _trend(v)}
                        for j, v in sorted(by_judgment.items())],
        "by_day": [{"date": d, **_summary(v)} for d, v in sorted(by_day.items())],
        "recent_failures": [
            {"ts": r["ts"], "judgment": r["judgment"], "mode": r["mode"],
             "outcome": r["outcome"], "error_type": r["error_type"], "jev_ms": r["jev_ms"]}
            for r in rows if r["outcome"] in ("error", "timeout", "breaker_open")
        ][-15:][::-1],
    }

@router.get("/admin/request-types")
async def request_types(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=365),
    app: str | None = Query(default=None),
):
    """Requests by type: the labelled view of scenario-driven traffic
    (Scott, 2026-11-26). Its own route and not a key of /admin/dashboard
    because it reads label columns the dashboard's covering index does not
    carry; the filter below uses only indexed columns, so the table is
    fetched for the labelled rows alone."""
    _verify_admin(request, x_admin_key)
    apps_filter = _apps_from_filter(app)
    app_clause = _app_sql(apps_filter) + _not_excluded()
    app_params = apps_filter
    # One row per (app, scenario, kind, step, phase, round, grounding,
    # focus), for every app that tags a scenario plus all of Tech
    # Rehearsal (so its untagged calls stay visible as a gap to close).
    # `label` is the name to show: Tech Rehearsal sends its "Something
    # else" kinds as scenario other + kind hardConversation until GP serves
    # them, so that pair is named for what it is.
    cursor = await db.execute(
        """SELECT app_id, scenario, scenario_kind, call_type, prompt_mode, phase,
                  round_format, grounding, practice_focus,
                  COUNT(*) as requests,
                  COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) as tokens,
                  COALESCE(SUM(estimated_cost_usd), 0) as cost_usd
             FROM usage_log
            WHERE request_timestamp >= ? AND status = 'success'""" + app_clause + """
              AND user_id NOT IN (SELECT id FROM users WHERE tier = 'automation')
              AND (app_id = 'techrehearsal' OR scenario IS NOT NULL)
            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9
            ORDER BY requests DESC
            LIMIT 300""",
        (_window_bound(days), *app_params),
    )
    by_request_type = [
        {
            "app_id": r[0], "scenario": r[1], "scenario_kind": r[2],
            "label": request_type_label(r[1], r[2]),
            "call_type": r[3], "prompt_mode": r[4], "phase": r[5],
            "round_format": r[6], "grounding": r[7], "practice_focus": r[8],
            "requests": r[9], "tokens": r[10], "cost_usd": round(r[11], 4),
        }
        for r in await cursor.fetchall()
    ]
    return {"days": days, "by_request_type": by_request_type}


# Latest request IP place per account, read from idx_usage_user_geo alone
# (tests/test_admin_users_query.py pins the plan). Same packing argmax as
# the telemetry columns in _list_users_sql.
USER_IP_PLACE_SQL = """
    SELECT l.user_id,
           MAX(l.request_timestamp || char(1) || l.geo_country || char(1)
               || COALESCE(l.geo_region, '') || char(1)
               || COALESCE(l.geo_city, '')) AS packed
      FROM usage_log l
     WHERE l.geo_country IS NOT NULL
     GROUP BY l.user_id
"""


@router.get("/admin/usage-by-place")
async def usage_by_place(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=365),
    app: str | None = Query(default=None),
):
    """Spend, cases and users by place (Scott, 2026-10-05). Three views of one
    question because there are three sources: the state the user picked
    (`jurisdiction`), the applicant's city the client sends (`form_city`,
    from onboarding or Part 4, under that state), and the request
    IP (`geo_*`). Only N-400 fills these columns today, but the panel is app
    aware like every other one: the global filter narrows it, and an app that
    starts filling the columns shows up with no new surface.

    `cases` counts distinct (user, case_id), because N-400's 8-hex case ids
    collide across users at scale; a call without one is still spend and
    still a user, it just cannot be counted as an interview."""
    _verify_admin(request, x_admin_key)
    apps_filter = _apps_from_filter(app)
    app_clause = _app_sql(apps_filter, "l.app_id")
    since = (_window_bound(days),)

    async def group(cols: list[str], where: str) -> list[dict]:
        sel = ", ".join(f"l.{c}" for c in cols)
        cur = await db.execute(
            f"""SELECT l.app_id, {sel},
                   COALESCE(SUM(l.estimated_cost_usd), 0) AS spend,
                   COUNT(DISTINCT l.user_id || ':' || l.case_id) AS cases,
                   COUNT(DISTINCT l.user_id) AS users,
                   COUNT(DISTINCT CASE WHEN u.apple_sub LIKE 'anonymous:%'
                                       THEN l.user_id END) AS anonymous_users,
                   COUNT(*) AS calls
                FROM usage_log l LEFT JOIN users u ON u.id = l.user_id
               WHERE l.request_timestamp >= ? AND {where}{app_clause}
               GROUP BY l.app_id, {sel}
               ORDER BY spend DESC
               LIMIT 200""",
            (*since, *apps_filter))
        return [dict(r) for r in await cur.fetchall()]

    return {
        "days": days,
        "by_jurisdiction": await group(["jurisdiction"], "l.jurisdiction IS NOT NULL"),
        "by_city": await group(["jurisdiction", "form_city"], "l.form_city IS NOT NULL"),
        "by_ip_location": await group(["geo_country", "geo_region", "geo_city"],
                                      "l.geo_country IS NOT NULL"),
        # Users per IP country, counted once each. Summing by_ip_location's
        # per-city users would count a traveller once per city, so the world
        # map gets its own grouping.
        "by_ip_country": await group(["geo_country"], "l.geo_country IS NOT NULL"),
    }


@router.get("/admin/errors")
async def error_log(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=7, ge=1, le=90),
    limit: int = Query(default=50, ge=1, le=200),
    app: str | None = Query(default=None),
):
    """Recent failed requests for debugging."""
    _verify_admin(request, x_admin_key)

    apps_filter = _apps_from_filter(app)
    app_clause = _app_sql(apps_filter)
    app_clause_l = _app_sql(apps_filter, "l.app_id")
    app_params = apps_filter

    cursor = await db.execute(
        """SELECT l.id, l.user_id, u.email, l.provider, l.model,
            l.status, l.error_message, l.response_time_ms,
            l.request_timestamp, l.call_type, l.prompt_mode
           FROM usage_log l
           LEFT JOIN users u ON l.user_id = u.id
           WHERE """ + sql_is_error("l.status") + """
             AND l.request_timestamp >= ?""" + app_clause_l + """
           ORDER BY l.request_timestamp DESC
           LIMIT ?""",
        (_window_bound(days), *app_params, limit),
    )
    errors = [
        {
            "id": r["id"],
            "user_email": r["email"],
            "provider": r["provider"],
            "model": r["model"],
            "status": r["status"],
            "error_message": r["error_message"],
            "response_time_ms": r["response_time_ms"],
            "timestamp": r["request_timestamp"],
            "call_type": display_call_type(r["call_type"], r["prompt_mode"]),
            "prompt_mode": r["prompt_mode"],
        }
        for r in await cursor.fetchall()
    ]

    # Error summary by type
    cursor = await db.execute(
        """SELECT status, COUNT(*) as count
           FROM usage_log
           WHERE """ + SQL_IS_ERROR + """
             AND request_timestamp >= ?""" + app_clause + """
           GROUP BY status
           ORDER BY count DESC""",
        (_window_bound(days), *app_params),
    )
    by_status = {r["status"]: r["count"] for r in await cursor.fetchall()}

    # Error summary by provider
    cursor = await db.execute(
        """SELECT provider, COUNT(*) as count
           FROM usage_log
           WHERE """ + SQL_IS_ERROR + """
             AND request_timestamp >= ?""" + app_clause + """
           GROUP BY provider
           ORDER BY count DESC""",
        (_window_bound(days), *app_params),
    )
    by_provider = {r["provider"]: r["count"] for r in await cursor.fetchall()}

    # Abandons and resolved retries, on their own (see ABANDONED_STATUS):
    # not in the list above.
    cursor = await db.execute(
        """SELECT COUNT(*) FROM usage_log
           WHERE """ + SQL_IS_ABANDONED + """
             AND request_timestamp >= ?""" + app_clause,
        (f"-{days} days", *app_params),
    )
    abandoned = (await cursor.fetchone())[0] or 0
    cursor = await db.execute(
        """SELECT COUNT(*) FROM usage_log
           WHERE """ + SQL_IS_RETRIED + """
             AND request_timestamp >= ?""" + app_clause,
        (f"-{days} days", *app_params),
    )
    retried = (await cursor.fetchone())[0] or 0

    return {
        "errors": errors,
        "total": len(errors),
        "by_status": by_status,
        "by_provider": by_provider,
        "abandoned": abandoned,
        "retried": retried,
    }


@router.get("/admin/tiers")
async def get_tiers(
    request: Request,
    x_admin_key: str = Header(...),
):
    """View all tier configurations with their model/provider access rules.

    Re-reads the persistent tiers.json from disk so the dashboard always
    sees the current value of any JSON-sourced tunable (max_input_tokens
    today; more tunables to follow). The yaml-sourced fields come from
    tier_config which is loaded at startup; tunables come from
    app.services.tunable_config which prefers the JSON.
    """
    _verify_admin(request, x_admin_key)

    from app.routers.config import load_remote_configs
    from app.services.entitlements import resolved_features as _resolved_features
    from app.services.tunable_config import project_chat_max_input_tokens

    # Refresh remote_configs so any direct edit to /app/data/remote-config/
    # tiers.json shows up in the dashboard immediately.
    request.app.state.remote_configs = load_remote_configs()
    remote_configs = request.app.state.remote_configs

    tier_config = request.app.state.tier_config

    from app.services.search_caps import get_search_caps

    tiers = {}
    for name, tier in tier_config.tiers.items():
        # Resolve current search-cap values from tiers.json so the
        # dashboard renders whatever's persisted (admin tunable edits
        # land in the JSON, not yaml).
        sc = get_search_caps(remote_configs, name, locale=None)
        from app.services.document_generation import (
            generation_monthly_cap as _gen_cap,
            tier_feature_block as _tier_feature_block,
        )
        from app.services.recall_window import recall_max_age_days as _recall_window
        from app.services.recall_window import project_chat_window_days as _pc_window
        from app.services.meeting_shares import tier_share_caps as _share_caps
        tiers[name] = {
            "display_name": tier.display_name,
            "default_model": tier.default_model,
            "monthly_cost_limit_usd": tier.monthly_cost_limit_usd,
            "requests_per_minute": tier.requests_per_minute,
            "summary_mode": tier.summary_mode,
            "summary_interval_minutes": tier.summary_interval_minutes,
            "allowed_providers": tier.allowed_providers,
            "allowed_models": tier.allowed_models,
            "max_images_per_request": tier.max_images_per_request,
            "storekit_product_id": tier.storekit_product_id,
            # Phase 2: feature states live in the entitlements matrix (the
            # persistent remote config), not tiers.yml — read the resolver.
            # Flat on purpose: /admin/tiers is the global catalog and takes
            # no `app` param. The per-app view is GET /admin/entitlements.
            "features": _resolved_features(remote_configs, name),
            # JSON-sourced tunables (dashboard-editable, JSON file is the
            # source of truth, yaml is the fallback default).
            "max_input_tokens": project_chat_max_input_tokens(
                remote_configs, name, yaml_default=tier.max_input_tokens,
            ),
            "searches_per_month": sc.searches_per_month,
            "searches_soft_threshold": sc.searches_soft_threshold,
            "generations_per_month": _gen_cap(remote_configs, name),
            # Plus recall window (2026-08-21): days of Memory a tier's chat
            # recalls; None = unlimited. Served copy is templated from it.
            "recall_max_age_days": _recall_window(remote_configs, name),
            # Project Chat meeting window (split from the memory window
            # 2026-10-15); None = unlimited. Served copy is templated from it.
            "project_chat_window_days": _pc_window(remote_configs, name),
            # Meeting share dials (2026-08-22): archive size cap in MB, None =
            # no cap (Scott's default); creations per day.
            "share_max_archive_mb": _share_caps(remote_configs, name)["max_archive_bytes"] and round(_share_caps(remote_configs, name)["max_archive_bytes"] / 1048576, 2),
            "share_creations_per_day": _share_caps(remote_configs, name)["creations_per_day"],
            # Per-tier image send config GP dictates to SS (chat +
            # generation send path): downscale long-edge + JPEG quality.
            # SS-AI tiers only; BYOK is SS's own call. 2026-07-20.
            "images": _tier_feature_block(remote_configs, name, "images"),
        }

    return {"tiers": tiers}


@router.get("/admin/entitlements")
async def get_entitlements(
    request: Request,
    x_admin_key: str = Header(...),
    app: str | None = Query(default=None),
):
    """Entitlements Phase 1 (docs/design/feature-entitlements.md §3):
    read-only, per-app aggregation of everything that decides what a user
    may do — the features × tiers matrix, the config-shaped knobs that
    grew outside it, and where each served value comes from (bundle vs
    overlay, via the drift machinery). Pure read; the editable matrix is
    Phase 2, and this view doubles as its migration-verification surface.
    """
    _verify_admin(request, x_admin_key)

    from app.routers.config import (
        detect_overlay_drift,
        load_apps,
        load_remote_configs,
        resolve_app_dir,
        tier_overrides_for_app,
    )
    from app.services.client_config import project_chat_max_input_chars
    from app.services.document_generation import load_generation_config
    from app.services.documents import load_documents_config
    from app.services.search_caps import get_search_caps

    apps = load_apps()
    from app.services.app_registry import FALLBACK_DEFAULT_APP
    app_id = (app or apps.get("default_app") or FALLBACK_DEFAULT_APP).strip().lower()
    if app is not None and app_id not in (apps.get("apps") or {}):
        raise HTTPException(status_code=404, detail=f"Unknown app '{app}'")
    app_dir = resolve_app_dir(app_id)
    overrides = tier_overrides_for_app(app_id)

    # Same freshness rule as get_tiers: re-read the persistent overlay so
    # direct edits show up without a restart.
    request.app.state.remote_configs = load_remote_configs()
    remote_configs = request.app.state.remote_configs

    tier_config = request.app.state.tier_config
    feature_config = request.app.state.feature_config
    tier_names = list(tier_config.tiers)

    # 1. The features × tiers matrix — Phase 2: cells come from the
    # entitlements remote config through the SAME resolver enforcement
    # uses (features.yml still carries definitions/copy). Union both
    # directions so a matrix row missing a definition — or a defined
    # feature missing from the matrix — still renders; a missing cell
    # resolves "disabled", same as the resolver.
    from app.services.entitlements import (
        entitlement_matrix,
        entitlement_state,
    )
    feature_names = sorted(
        set(feature_config.features)
        | set(entitlement_matrix(remote_configs, app_id)))
    matrix = {}
    for fname in feature_names:
        fdef = feature_config.features.get(fname)
        matrix[fname] = {
            "display_name": fdef.display_name if fdef else fname,
            "description": fdef.description if fdef else None,
            "teaser_description": fdef.teaser_description if fdef else None,
            "upgrade_cta": fdef.upgrade_cta if fdef else None,
            "category": fdef.category if fdef else None,
            "tiers": {t: entitlement_state(remote_configs, t, fname, app_id)
                      for t in tier_names},
        }

    # 2. Config-shaped knobs outside the matrix, resolved through the SAME
    # loaders enforcement uses — the view shows what the server actually
    # does (defaults merged), not what a file happens to contain.
    docs_cfg = load_documents_config(remote_configs)
    gen_cfg = load_generation_config(remote_configs)
    # Derived per-tier availability, computed with the SAME rank logic the
    # gates use — this is the "which subscription level gets file
    # creation" answer, rendered in the per-tier table. Unranked tiers
    # (admin) read disabled because the real gate's tier check fails them
    # today (pre-existing _TIER_RANK gap, reported truthfully).
    from app.services.document_generation import _TIER_RANK

    def _tier_availability(cfg: dict) -> dict:
        return {
            t: bool(cfg.get("enabled"))
            and t in _TIER_RANK
            and _TIER_RANK[t] >= _TIER_RANK.get(cfg.get("min_tier"), 2)
            for t in tier_names
        }

    search = {}
    for t in tier_names:
        sc = get_search_caps(remote_configs, t, locale=None)
        search[t] = {
            "searches_per_month": sc.searches_per_month,
            "searches_soft_threshold": sc.searches_soft_threshold,
        }
    knobs = {
        "documents": {
            **{k: v for k, v in docs_cfg.items() if k != "generation"},
            "tier_availability": _tier_availability(docs_cfg),
        },
        "document_generation": {
            **gen_cfg,
            "tier_availability": _tier_availability(gen_cfg),
        },
        "project_chat_max_input_chars": {
            t: project_chat_max_input_chars(remote_configs, t)
            for t in tier_names},
        "search": search,
        "max_images_per_request": {
            t: overrides.get("max_images_per_request",
                             tier_config.tiers[t].max_images_per_request)
            for t in tier_names},
    }

    # 3. Provenance: served value = overlay; drifted pointers = overlay
    # differs from the repo bundle (#240's view of truth). The matrix
    # itself is boot-loaded repo YAML until Phase 2 moves it.
    drift = detect_overlay_drift()
    configs_prov = {}
    for name in ("entitlements", "client-config", "tiers"):
        # The exact slugs the knob loaders read. Enforcement is
        # app-agnostic today — documents/limits/search all read the flat
        # files; per-app dirs affect config SERVING, not these knobs — so
        # provenance must name the flat slug or it would misreport in any
        # environment where a per-app dir also exists.
        entry = remote_configs.get(name) or {}
        configs_prov[name] = {
            "slug": name if name in remote_configs else None,
            "version": entry.get("version"),
            "drifted_pointers": drift.get(name, []),
        }
    provenance = {
        "matrix_source": ("entitlements remote config (persistent, "
                          "dashboard-edited, hot-reloaded) x features.yml "
                          "definitions"),
        "configs": configs_prov,
        "tier_overrides": overrides,
    }

    return {
        "app": {
            "id": app_id,
            "label": ((apps.get("apps") or {}).get(app_id) or {}).get(
                "label", app_id),
            "dir": app_dir,
        },
        "apps": [{"id": aid, "label": (a or {}).get("label", aid)}
                 for aid, a in (apps.get("apps") or {}).items()],
        "tiers": tier_names,
        "matrix": matrix,
        "knobs": knobs,
        "provenance": provenance,
    }


@router.put("/admin/entitlements/matrix")
async def update_entitlements_matrix_cell(
    body: EntitlementsMatrixCellRequest,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Flip one features × tiers cell (Phase 2). Validates against the
    closed enums, writes the persistent entitlements overlay, bumps its
    version, and hot-reloads remote_configs — enforcement, the served
    /v1/config/entitlements, and the dashboard all read the same object,
    so the flip takes effect on the next request."""
    _verify_admin(request, x_admin_key)

    from app.routers.config import CONFIG_DIR, load_remote_configs
    from app.services.entitlements import SLUG, STATES

    if body.feature not in request.app.state.feature_config.features:
        raise HTTPException(
            status_code=400, detail=f"Unknown feature '{body.feature}'")
    if body.tier not in request.app.state.tier_config.tiers:
        raise HTTPException(
            status_code=400, detail=f"Unknown tier '{body.tier}'")
    if body.state not in STATES:
        raise HTTPException(
            status_code=400,
            detail=f"state must be one of {', '.join(STATES)}")

    path = CONFIG_DIR / f"{SLUG}.json"
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="entitlements config not seeded yet (restart seeds it "
                   "from the bundle)")
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(
            status_code=500, detail=f"Could not read {SLUG}.json: {exc}")

    matrix = data.setdefault("matrix", {})
    cells = matrix.setdefault(body.feature, {})
    old_state = cells.get(body.tier)
    if old_state == body.state:
        return {"status": "unchanged", "feature": body.feature,
                "tier": body.tier, "state": body.state}
    cells[body.tier] = body.state
    data["version"] = (data.get("version") or 0) + 1
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    request.app.state.remote_configs = load_remote_configs()
    logger.info(
        "entitlements_matrix_cell_updated feature=%s tier=%s %s->%s v%s",
        body.feature, body.tier, old_state, body.state, data["version"])
    return {
        "status": "updated",
        "feature": body.feature,
        "tier": body.tier,
        "old_state": old_state,
        "new_state": body.state,
        "version": data["version"],
    }


@router.put("/admin/entitlements/documents")
async def update_entitlements_documents(
    body: EntitlementsDocumentsRequest,
    request: Request,
    x_admin_key: str = Header(...),
):
    """Entitlements Phase 1.5 (Scott 2026-07-14): edit the documents knobs
    (enabled / min_tier for passthrough and generation) straight from the
    Entitlements tab. Writes the persistent client-config overlay — the
    single home documents keeps until the Phase 2 matrix fold — across ALL
    locale variants in lockstep, bumps each changed file's version, and
    hot-reloads remote_configs so enforcement flips on the same request.
    Closed enums on every field: a malformed write never lands.
    """
    _verify_admin(request, x_admin_key)

    from app.routers.config import CONFIG_DIR, load_remote_configs

    if body.scope not in ("passthrough", "generation", "upsell"):
        raise HTTPException(
            status_code=400,
            detail='scope must be "passthrough", "generation", or "upsell"')
    if body.enabled is None and body.min_tier is None and body.text is None:
        raise HTTPException(
            status_code=400,
            detail="provide at least one of enabled / min_tier / text")
    if body.text is not None:
        if body.scope != "upsell":
            raise HTTPException(
                status_code=400, detail="text is only valid on the upsell scope")
        if len(body.text) > 600:
            raise HTTPException(
                status_code=400, detail="text must be 600 characters or fewer")
        # House rule, enforced rather than remembered: no dash may stand
        # in for punctuation in anything we serve to a user.
        if any(d in body.text for d in ("\u2014", "\u2013")):
            raise HTTPException(
                status_code=400,
                detail="text must not contain em or en dashes")
    if body.locale is not None and body.locale not in ("en", "es", "ja", "fr", "pt"):
        raise HTTPException(
            status_code=400, detail='locale must be en, es, ja, fr, or pt')
    if body.min_tier is not None and body.min_tier not in (
            "free", "plus", "pro"):
        raise HTTPException(
            status_code=400,
            detail='min_tier must be "free", "plus", or "pro"')

    files_updated: list[dict] = []
    for slug in ("client-config", "client-config.es", "client-config.ja",
                 "client-config.fr", "client-config.pt"):
        path = CONFIG_DIR / f"{slug}.json"
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            raise HTTPException(
                status_code=500, detail=f"Could not read {slug}.json: {exc}")
        # Copy is per locale; switches are not. A text edit touches only
        # the named file, everything else stays in lockstep as before.
        if body.text is not None:
            want = ("client-config" if (body.locale or "en") == "en"
                    else f"client-config.{body.locale}")
            if slug != want:
                continue
        docs = data.setdefault("documents", {})
        if body.scope == "passthrough":
            block = docs
        elif body.scope == "generation":
            block = docs.setdefault("generation", {})
        else:
            block = docs.setdefault("generation", {}).setdefault("upsell", {})
        changes: dict = {}
        if body.text is not None and block.get("text") != body.text:
            changes["text"] = {"old": block.get("text"), "new": body.text}
            block["text"] = body.text
        if body.enabled is not None and block.get("enabled") != body.enabled:
            changes["enabled"] = {
                "old": block.get("enabled"), "new": body.enabled}
            block["enabled"] = body.enabled
        if (body.min_tier is not None
                and block.get("min_tier") != body.min_tier):
            changes["min_tier"] = {
                "old": block.get("min_tier"), "new": body.min_tier}
            block["min_tier"] = body.min_tier
        if changes:
            data["version"] = (data.get("version") or 0) + 1
            path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            files_updated.append(
                {"slug": slug, "version": data["version"], **changes})

    if files_updated:
        request.app.state.remote_configs = load_remote_configs()
        logger.info(
            "entitlements_documents_updated scope=%s enabled=%s min_tier=%s "
            "files=%s",
            body.scope, body.enabled, body.min_tier,
            [f["slug"] + ":v" + str(f["version"]) for f in files_updated],
        )

    return {
        "status": "updated" if files_updated else "unchanged",
        "scope": body.scope,
        "files_updated": files_updated,
    }


@router.get("/admin/user/{user_id}")
async def user_detail(
    user_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=90),
    app: str | None = Query(default=None),
):
    """Detailed user view with budget, usage breakdown by call type, and query history."""
    _verify_admin(request, x_admin_key)
    tier_config = request.app.state.tier_config

    apps_filter = _apps_from_filter(app)
    app_clause = _app_sql(apps_filter)
    app_params = apps_filter

    # User info
    cursor = await db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")

    user_tier = row["tier"]
    tier = tier_config.tiers.get(user_tier)

    # Budget stats — filtered by the requested time period
    cursor = await db.execute(
        """SELECT
            COALESCE(SUM(COALESCE(input_tokens, 0)), 0) as input_tokens,
            COALESCE(SUM(COALESCE(output_tokens, 0)), 0) as output_tokens,
            COALESCE(SUM(COALESCE(cached_tokens, 0)), 0) as cached_tokens,
            COALESCE(SUM(COALESCE(estimated_cost_usd, 0)), 0) as total_cost,
            COUNT(*) as total_requests
           FROM usage_log
           WHERE user_id = ? AND request_timestamp >= ?
             AND status = 'success'""" + app_clause,
        (user_id, _window_bound(days), *app_params),
    )
    month_row = await cursor.fetchone()

    # Use the user's stored limit (set during verify-receipt/sync), fall back to tier config
    db_limit = row["monthly_cost_limit_usd"]
    if db_limit is not None and db_limit >= 0:
        monthly_limit = db_limit
    elif tier and tier.monthly_cost_limit_usd >= 0:
        monthly_limit = tier.monthly_cost_limit_usd
    else:
        monthly_limit = -1
    monthly_used = month_row["total_cost"]

    # Usage by call type. The SummaryConsolidation pass ships as
    # call_type="analysis"; relabel it "consolidation" for display so it
    # doesn't merge with genuine PostSessionAnalysis. Grouping on the CASE
    # (not on call_type) keeps the AVG latency weighted correctly. Mirrors
    # display_labels.display_call_type — keep the two in sync.
    cursor = await db.execute(
        """SELECT
            CASE WHEN call_type = 'analysis' AND prompt_mode = 'SummaryConsolidation'
                 THEN 'consolidation' ELSE call_type END AS call_type,
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) as input_tokens,
            COALESCE(SUM(output_tokens), 0) as output_tokens,
            COALESCE(SUM(cached_tokens), 0) as cached_tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost,
            ROUND(AVG(response_time_ms), 0) as avg_latency_ms,
            COALESCE(SUM(image_count), 0) as total_images
           FROM usage_log
           WHERE user_id = ? AND request_timestamp >= ?
             AND status = 'success'""" + app_clause + """
           GROUP BY CASE WHEN call_type = 'analysis' AND prompt_mode = 'SummaryConsolidation'
                 THEN 'consolidation' ELSE call_type END
           ORDER BY requests DESC""",
        (user_id, _window_bound(days), *app_params),
    )
    by_call_type = [
        {
            "call_type": r["call_type"] or "unknown",
            "requests": r["requests"],
            "input_tokens": r["input_tokens"],
            "output_tokens": r["output_tokens"],
            "cached_tokens": r["cached_tokens"],
            "cost": round(r["cost"], 4),
            "avg_latency_ms": int(r["avg_latency_ms"]) if r["avg_latency_ms"] else 0,
            "total_images": r["total_images"],
        }
        for r in await cursor.fetchall()
    ]

    # Usage by prompt mode
    cursor = await db.execute(
        """SELECT
            prompt_mode,
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) as total_tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost,
            ROUND(AVG(response_time_ms), 0) as avg_latency_ms
           FROM usage_log
           WHERE user_id = ? AND request_timestamp >= ?
             AND status = 'success'""" + app_clause + """
           GROUP BY prompt_mode
           ORDER BY requests DESC""",
        (user_id, _window_bound(days), *app_params),
    )
    by_prompt_mode = [
        {
            "prompt_mode": r["prompt_mode"] or "unknown",
            "requests": r["requests"],
            "total_tokens": r["total_tokens"],
            "cost": round(r["cost"], 4),
            "avg_latency_ms": int(r["avg_latency_ms"]) if r["avg_latency_ms"] else 0,
        }
        for r in await cursor.fetchall()
    ]

    # Usage by model
    cursor = await db.execute(
        """SELECT
            provider, model,
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) as input_tokens,
            COALESCE(SUM(output_tokens), 0) as output_tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost,
            ROUND(AVG(response_time_ms), 0) as avg_latency_ms
           FROM usage_log
           WHERE user_id = ? AND request_timestamp >= ?
             AND status = 'success'""" + app_clause + """
           GROUP BY provider, model
           ORDER BY requests DESC""",
        (user_id, _window_bound(days), *app_params),
    )
    by_model = [
        {
            "provider": r["provider"],
            "model": r["model"],
            "requests": r["requests"],
            "input_tokens": r["input_tokens"],
            "output_tokens": r["output_tokens"],
            "cost": round(r["cost"], 4),
            "avg_latency_ms": int(r["avg_latency_ms"]) if r["avg_latency_ms"] else 0,
        }
        for r in await cursor.fetchall()
    ]

    # Daily usage trend (last N days)
    cursor = await db.execute(
        """SELECT
            """ + _day_sql("request_timestamp") + """ as day,
            COUNT(*) as requests,
            COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) as tokens,
            COALESCE(SUM(estimated_cost_usd), 0) as cost
           FROM usage_log
           WHERE user_id = ? AND request_timestamp >= ?
             AND status = 'success'""" + app_clause + """
           GROUP BY """ + _day_sql("request_timestamp") + """
           ORDER BY day""",
        (user_id, _window_bound(days), *app_params),
    )
    daily_trend = [
        {"day": r["day"], "requests": r["requests"], "tokens": r["tokens"], "cost": round(r["cost"], 4)}
        for r in await cursor.fetchall()
    ]

    # Most recent coarse location for this user (country + region + city
    # derived from the IP via GeoIP at telemetry ingestion; the raw IP is never
    # stored, no lat/long). City collected since #318/#364 (2026-07-08) — null
    # on rows ingested before that or when the geo DB lacks it.
    loc_row = await (await db.execute(
        "SELECT country, region, city FROM telemetry_events "
        "WHERE user_id = ? AND country IS NOT NULL "
        "ORDER BY received_at DESC LIMIT 1",
        (user_id,),
    )).fetchone()
    location = (
        {"country": loc_row["country"], "region": loc_row["region"], "city": loc_row["city"]}
        if loc_row else None
    )

    return {
        "user": {
            "id": row["id"],
            "email": row["email"],
            "tier": user_tier,
            "created_at": row["created_at"],
            "is_active": bool(row["is_active"]),
            "location": location,
        },
        "budget": {
            "tier": user_tier,
            "monthly_limit_usd": round(monthly_limit, 2) if monthly_limit != -1 else -1,
            "monthly_used_usd": round(monthly_used, 4),
            "monthly_remaining_usd": round(monthly_limit - monthly_used, 4) if monthly_limit != -1 else -1,
            "percent_used": round(monthly_used / monthly_limit * 100, 1) if monthly_limit > 0 else 0,
            "this_month": {
                "requests": month_row["total_requests"],
                "input_tokens": month_row["input_tokens"],
                "output_tokens": month_row["output_tokens"],
                "cached_tokens": month_row["cached_tokens"],
            },
        },
        "by_call_type": by_call_type,
        "by_prompt_mode": by_prompt_mode,
        "by_model": by_model,
        "daily_trend": daily_trend,
    }


@router.get("/admin/user/{user_id}/search-usage")
async def user_search_usage(
    user_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=90),
    limit: int = Query(default=100, ge=1, le=500),
):
    """Per-user web-search usage history.

    Returns the live counter (`searches_used` from users table — the
    rolling-period number that the gate checks against) and a recent
    audit trail from `search_usage`. Useful for verifying the gate is
    counting accurately and for debugging "why did my CTA fire" reports.
    """
    _verify_admin(request, x_admin_key)

    # Live state — the same fields the chat-router gate reads.
    cursor = await db.execute(
        "SELECT searches_used, allocation_resets_at, tier "
        "FROM users WHERE id = ?",
        (user_id,),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")

    # Per-tier cap from current remote-config (English locale here —
    # the dashboard is admin-only, no localization needed).
    from app.services.search_caps import get_search_caps
    caps = get_search_caps(
        request.app.state.remote_configs,
        row["tier"],
        locale=None,
    )

    # Recent audit rows — one per search-bearing response.
    cursor = await db.execute(
        """SELECT id, request_timestamp, meeting_id, provider, model,
                  searches_count, search_cost_usd, usage_log_id
           FROM search_usage
           WHERE user_id = ? AND request_timestamp >= ?
           ORDER BY request_timestamp DESC
           LIMIT ?""",
        (user_id, _window_bound(days), limit),
    )
    rows = await cursor.fetchall()
    history = [
        {
            "id": r["id"],
            "timestamp": r["request_timestamp"],
            "meeting_id": r["meeting_id"],
            "provider": r["provider"],
            "model": r["model"],
            "searches_count": r["searches_count"],
            "search_cost_usd": r["search_cost_usd"],
            "usage_log_id": r["usage_log_id"],
        }
        for r in rows
    ]

    # Aggregates over the requested window — useful for "this user has
    # generated $X in search fees this month" queries.
    cursor = await db.execute(
        """SELECT COALESCE(SUM(searches_count), 0) AS total_searches,
                  COALESCE(SUM(search_cost_usd), 0) AS total_cost_usd,
                  COUNT(*) AS total_requests
           FROM search_usage
           WHERE user_id = ? AND request_timestamp >= ?""",
        (user_id, _window_bound(days)),
    )
    agg = await cursor.fetchone()

    return {
        "user_id": user_id,
        "tier": row["tier"],
        "current_period": {
            "used": int(row["searches_used"] or 0),
            "total": caps.searches_per_month,
            "soft_threshold": caps.searches_soft_threshold,
            "resets_at": row["allocation_resets_at"],
        },
        "window_days": days,
        "window_aggregate": {
            "total_searches": int(agg["total_searches"] or 0),
            "total_cost_usd": round(float(agg["total_cost_usd"] or 0), 4),
            "total_requests": int(agg["total_requests"] or 0),
        },
        "history": history,
    }


@router.get("/admin/user/{user_id}/queries")
async def user_queries(
    user_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(7, ge=1, le=90),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """List individual queries for a user with raw request/response JSON."""
    _verify_admin(request, x_admin_key)

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    # Get total count for pagination
    count_row = await (await db.execute(
        "SELECT COUNT(*) as cnt FROM usage_log WHERE user_id = ? AND request_timestamp >= ?",
        (user_id, cutoff),
    )).fetchone()
    total = count_row["cnt"] if count_row else 0

    cursor = await db.execute(
        """SELECT id, provider, model, input_tokens, output_tokens, cached_tokens,
                  estimated_cost_usd, response_time_ms, status, error_message,
                  call_type, prompt_mode, image_count, request_timestamp, metadata
           FROM usage_log
           WHERE user_id = ? AND request_timestamp >= ?
           ORDER BY request_timestamp DESC
           LIMIT ? OFFSET ?""",
        (user_id, cutoff, limit, offset),
    )
    rows = await cursor.fetchall()

    queries = []
    for row in rows:
        meta = json.loads(row["metadata"]) if row["metadata"] else {}
        queries.append({
            "id": row["id"],
            "provider": row["provider"],
            "model": row["model"],
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "cached_tokens": row["cached_tokens"],
            "cost": row["estimated_cost_usd"],
            "latency_ms": row["response_time_ms"],
            "status": row["status"],
            "error": row["error_message"],
            "call_type": display_call_type(row["call_type"], row["prompt_mode"]),
            "prompt_mode": row["prompt_mode"],
            "image_count": row["image_count"],
            "timestamp": row["request_timestamp"],
            "raw_request": meta.get("raw_request"),
            "raw_response": meta.get("raw_response"),
        })

    return {"queries": queries, "total": total, "limit": limit, "offset": offset}


def _list_users_sql(apps_filter: tuple[str, ...], days: int) -> tuple[str, tuple]:
    """The users-list SELECT and its bound parameters.

    One grouped pass over usage_log, one grouped pass over telemetry_events,
    one window-function pass over subscription_events, LEFT JOINed onto
    users.
    Until 2026-11-01 this was thirty correlated subqueries per user row, so
    N users meant N times thirty scans, four of them json_extract over a
    metadata column that carries a 24 KB raw_request for 30 days. Receipt:
    the live list took 15.8 s and 16.9 s right after a restart and 2 to 3 s
    warm on 2026-10-31 for 296 users. The roll-up reads only columns that
    idx_usage_user_rollup carries (app/database.py), so SQLite serves it
    from the index and never opens a usage_log row.

    Every value is the same as the subquery form produced, including the
    types: COALESCE at the join gives users with no rows the 0 the old
    COUNT and COALESCE(SUM) did, and last_request stays NULL for them.
    Ties on timestamps were unspecified before and stay unspecified.

    A module-level function rather than inline SQL so a test can EXPLAIN
    it against the real schema.
    """
    _in = ", ".join("?" * len(apps_filter))
    # The unary plus is SQLite's documented way to keep a term out of index
    # selection without changing its value. Without it the planner, which
    # has no statistics here, takes the partial idx_usage_app for the IN
    # and then opens every matching row for the other columns, which is
    # the blob read this query exists to avoid. With it the roll-up index
    # is the only covering candidate, filter or no filter, and
    # tests/test_admin_users_query.py pins that plan.
    usage_where = f" WHERE +l.app_id IN ({_in})" if apps_filter else ""

    # When an app is selected, HIDE users with no activity in it: keep only
    # users with at least one usage_log OR telemetry_events row tagged with
    # that app_id. So filtering by Tech Rehearsal drops users who only touch
    # SS, and vice versa. Users are shared across apps, so someone active in
    # both apps shows up under both filters. The usage half of that test is
    # the roll-up itself: it is already scoped to the apps and has a row for
    # exactly the users with a usage_log row in them, any status.
    app_user_filter = (
        " WHERE r.user_id IS NOT NULL"
        " OR EXISTS (SELECT 1 FROM telemetry_events tx"
        f" WHERE tx.user_id = u.id AND tx.app_id IN ({_in}))"
        if apps_filter else ""
    )

    # Latest non-null value of one telemetry column per user. Per-field
    # rather than latest-row so an older build that doesn't send
    # device_model/app_locale doesn't blank out a value a newer ping set.
    #
    # Argmax by packing: MAX over `received_at || char(1) || value` taken
    # only where the value is non-null, then the prefix stripped off. This
    # picks the row `ORDER BY received_at DESC LIMIT 1` picked: both
    # compare received_at as BINARY text, and where one timestamp is a
    # prefix of another the shorter one carries char(1) at the first
    # differing byte, which is below every byte a timestamp can contain, so
    # it still sorts first. received_at is ISO-8601 text from one ingest
    # (telemetry.py) and never holds byte 1. Equal timestamps were an
    # unspecified pick before and are an unspecified pick now. Measured on
    # a 15k-row seed, 2026-11-01: this is one ordered scan of
    # idx_telemetry_user in 12 ms; nine FIRST_VALUE windows with nine
    # orderings cost 390 ms because each ordering is its own full sort,
    # slower than the correlated subqueries they replaced (20 ms).
    def _packed(col: str) -> str:
        return (f"MAX(CASE WHEN t.{col} IS NOT NULL"
                f" THEN t.received_at || char(1) || t.{col} END) AS p_{col}")

    def _unpacked(col: str) -> str:
        return f"substr(p_{col}, instr(p_{col}, char(1)) + 1) AS {col}"

    sql = f"""
        WITH usage_rollup AS (
            -- Windowed totals (last `days` days) and lifetime totals in one
            -- pass. The "window_" prefix makes the date filter visible at
            -- the call site so future editors don't confuse these with the
            -- all-time aggregates. Lifetime is bounded by the usage_log
            -- table's lifetime, which is never purged today. Every column
            -- but last_request counts successful calls only.
            SELECT user_id,
                   SUM(CASE WHEN ok AND in_window THEN 1 ELSE 0 END) AS window_requests,
                   SUM(CASE WHEN ok AND in_window THEN input_tokens ELSE 0 END) AS window_input_tokens,
                   SUM(CASE WHEN ok AND in_window THEN output_tokens ELSE 0 END) AS window_output_tokens,
                   SUM(CASE WHEN ok AND in_window THEN estimated_cost_usd END) AS window_cost_usd,
                   SUM(CASE WHEN ok THEN 1 ELSE 0 END) AS lifetime_requests,
                   SUM(CASE WHEN ok THEN input_tokens ELSE 0 END) AS lifetime_input_tokens,
                   SUM(CASE WHEN ok THEN output_tokens ELSE 0 END) AS lifetime_output_tokens,
                   SUM(CASE WHEN ok THEN estimated_cost_usd END) AS lifetime_cost_usd,
                   -- Usage-visibility metrics (Scott 2026-08-23): what people
                   -- actually put through the AI, all intercepted server-side
                   -- from usage_log, zero client involvement. Windowed like the
                   -- token columns; lifetime shown in the user detail. Counts:
                   -- files GENERATED (metadata.generated.count, one per staged
                   -- artifact, not per request), DOCUMENTS included in queries
                   -- (metadata.documents.count), PHOTOS included (image_count
                   -- column), TRANSLATION requests (call_type='translation').
                   SUM(CASE WHEN ok AND in_window THEN files_generated END) AS window_files_generated,
                   SUM(CASE WHEN ok AND in_window THEN documents END) AS window_documents,
                   SUM(CASE WHEN ok AND in_window THEN image_count ELSE 0 END) AS window_photos,
                   SUM(CASE WHEN ok AND in_window AND is_translation THEN 1 ELSE 0 END) AS window_translations,
                   SUM(CASE WHEN ok THEN files_generated END) AS lifetime_files_generated,
                   SUM(CASE WHEN ok THEN documents END) AS lifetime_documents,
                   SUM(CASE WHEN ok THEN image_count ELSE 0 END) AS lifetime_photos,
                   SUM(CASE WHEN ok AND is_translation THEN 1 ELSE 0 END) AS lifetime_translations,
                   MAX(request_timestamp) AS last_request
            FROM (
                SELECT l.user_id,
                       l.request_timestamp,
                       l.status = 'success' AS ok,
                       l.request_timestamp >= ? AS in_window,
                       COALESCE(l.input_tokens, 0) AS input_tokens,
                       COALESCE(l.output_tokens, 0) AS output_tokens,
                       l.estimated_cost_usd,
                       COALESCE(l.image_count, 0) AS image_count,
                       l.call_type = 'translation' AS is_translation,
                       -- Plain columns written beside metadata (and
                       -- backfilled from it once); the old json_extract
                       -- over the 24 KB blob is what this query stops doing.
                       l.generated_count AS files_generated,
                       l.documents_count AS documents
                FROM usage_log l{usage_where}
            )
            GROUP BY user_id
        ),
        telemetry_latest AS (
            SELECT user_id,
                   {_unpacked('app_locale')},
                   {_unpacked('os_version')},
                   {_unpacked('app_version')},
                   {_unpacked('device_model')},
                   {_unpacked('app_build')},
                   {_unpacked('distribution')},
                   {_unpacked('country')},
                   {_unpacked('region')},
                   {_unpacked('city')},
                   telemetry_events
            FROM (
                SELECT t.user_id,
                       {_packed('app_locale')},
                       {_packed('os_version')},
                       {_packed('app_version')},
                       {_packed('device_model')},
                       {_packed('app_build')},
                       -- Install channel: telemetry distribution (production/
                       -- sandbox/xcode) is the device-side truth; subscription
                       -- environment below is the StoreKit-side fallback for
                       -- paid users on older builds that don't send it yet.
                       {_packed('distribution')},
                       -- Coarse location (GeoIP-derived at ingestion; never
                       -- the raw IP). Unscoped like the other device columns:
                       -- location is the user's, not per-app.
                       {_packed('country')},
                       {_packed('region')},
                       {_packed('city')},
                       COUNT(*) AS telemetry_events
                FROM telemetry_events t
                WHERE t.user_id IS NOT NULL
                GROUP BY t.user_id
            )
        ),
        sub_environment AS (
            SELECT user_id, environment
            FROM (
                SELECT e.user_id, e.environment,
                       ROW_NUMBER() OVER (PARTITION BY e.user_id
                                          ORDER BY e.recorded_at DESC) AS rn
                FROM subscription_events e
                WHERE e.environment IS NOT NULL
            )
            WHERE rn = 1
        )
        SELECT u.id, u.apple_sub, u.email, u.display_name, u.tier, u.created_at, u.is_active,
               u.simulated_tier, u.simulated_exhausted,
               u.monthly_used_usd, u.monthly_cost_limit_usd, u.allocation_resets_at,
               u.searches_used, u.generations_used,
               u.is_trial, u.trial_end, u.exclude_from_stats,
               COALESCE(r.window_requests, 0) AS window_requests,
               COALESCE(r.window_input_tokens, 0) AS window_input_tokens,
               COALESCE(r.window_output_tokens, 0) AS window_output_tokens,
               COALESCE(r.window_cost_usd, 0) AS window_cost_usd,
               COALESCE(r.lifetime_requests, 0) AS lifetime_requests,
               COALESCE(r.lifetime_input_tokens, 0) AS lifetime_input_tokens,
               COALESCE(r.lifetime_output_tokens, 0) AS lifetime_output_tokens,
               COALESCE(r.lifetime_cost_usd, 0) AS lifetime_cost_usd,
               COALESCE(r.window_files_generated, 0) AS window_files_generated,
               COALESCE(r.window_documents, 0) AS window_documents,
               COALESCE(r.window_photos, 0) AS window_photos,
               COALESCE(r.window_translations, 0) AS window_translations,
               COALESCE(r.lifetime_files_generated, 0) AS lifetime_files_generated,
               COALESCE(r.lifetime_documents, 0) AS lifetime_documents,
               COALESCE(r.lifetime_photos, 0) AS lifetime_photos,
               COALESCE(r.lifetime_translations, 0) AS lifetime_translations,
               r.last_request,
               u.marketing_opt_in,
               t.app_locale, t.os_version, t.app_version, t.device_model, t.app_build,
               t.distribution,
               s.environment AS sub_environment,
               COALESCE(t.telemetry_events, 0) AS telemetry_events,
               t.country, t.region, t.city
        FROM users u
        LEFT JOIN usage_rollup r ON r.user_id = u.id
        LEFT JOIN telemetry_latest t ON t.user_id = u.id
        LEFT JOIN sub_environment s ON s.user_id = u.id{app_user_filter}
        ORDER BY u.created_at DESC"""
    params = (
        _window_bound(days),   # usage_rollup: in_window
        *apps_filter,      # usage_rollup: WHERE l.app_id IN (...)
        *apps_filter,      # outer WHERE: telemetry EXISTS
    )
    return sql, params


@router.get("/admin/users")
async def list_users(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=7, ge=1, le=90),
    app: str | None = Query(default=None),
):
    """List all users with their usage stats, filtered by time period."""
    _verify_admin(request, x_admin_key)

    from app.services.device_models import to_marketing_name

    tier_config = request.app.state.tier_config

    # Optional per-app scoping. When `app` is set, the usage_log roll-up
    # (windowed and lifetime) is restricted to those app_ids so the row
    # reflects a single app end to end; an empty/absent `app` keeps it
    # global. The telemetry device/locale columns stay unscoped: they
    # describe the user's device, not per-app activity.
    apps_filter = _apps_from_filter(app)
    sql, params = _list_users_sql(apps_filter, days)
    cursor = await db.execute(sql, params)
    rows_fetched = await cursor.fetchall()

    # Offer badge (Scott 2026-07-28/29): any subscription born from an
    # offer code wears OFFER, independent of the trial flag — the flag
    # was decoupled from offer redemptions by #560, which silently
    # dropped the badge off gifted accounts. Latest offer wins; one
    # batch query over the event log.
    user_offers: dict[str, str] = {}
    ids = [r["id"] for r in rows_fetched]
    from app.models.user import ANONYMOUS_SUB_PREFIX
    from app.services.account_groups import groups as _groups
    _account_groups = await _groups(db)
    _group_sizes: dict[str, int] = {}
    for _k in _account_groups.values():
        _group_sizes[_k] = _group_sizes.get(_k, 0) + 1
    if ids:
        ph = ",".join("?" * len(ids))
        for ev in await (await db.execute(
            f"SELECT user_id, offer_id FROM subscription_events "
            f"WHERE user_id IN ({ph}) AND offer_id IS NOT NULL "
            f"ORDER BY recorded_at ASC", ids
        )).fetchall():
            user_offers[ev["user_id"]] = ev["offer_id"]

    # Measured meeting time (2026-07-31). The hours gauge below is DERIVED
    # from spend at an assumed rate; this is the observed thing, straight off
    # the meeting_start / meeting_stop pings SS has been sending since #204.
    # They are not the same quantity and the dashboard now shows both, because
    # for most users they disagree by 2x and the derived one was the only one
    # on screen.
    #
    # `unfinished` is the honesty column: 15 of 121 starts in the 30 days to
    # 2026-07-31 had no matching stop, and each one contributes zero seconds
    # here. Measured time is therefore a FLOOR, not a total.
    meeting_stats: dict[str, dict] = {}
    if ids:
        ph = ",".join("?" * len(ids))
        for m in await (await db.execute(
            f"""SELECT user_id,
                  SUM(CASE WHEN event_type = 'meeting_stop'
                           THEN COALESCE(duration_seconds, 0) ELSE 0 END) AS secs,
                  SUM(CASE WHEN event_type = 'meeting_start' THEN 1 ELSE 0 END) AS starts,
                  SUM(CASE WHEN event_type = 'meeting_stop' THEN 1 ELSE 0 END) AS stops
                FROM telemetry_events
                WHERE user_id IN ({ph})
                  AND event_type IN ('meeting_start', 'meeting_stop')
                  AND received_at >= ?
                GROUP BY user_id""",
            (*ids, _window_bound(days)),
        )).fetchall():
            meeting_stats[m["user_id"]] = {
                "hours": round((m["secs"] or 0) / 3600, 2),
                "meetings": int(m["starts"] or 0),
                "unfinished": max(0, int(m["starts"] or 0) - int(m["stops"] or 0)),
            }

    # Signed-out meeting time (Scott, 2026-11-15: Steven's meetings never
    # reached his row because he recorded them signed out). The phone still
    # sends meeting_start/stop with its device_id and no user_id. Per device:
    # the time those pings add up to. A device that ever pinged signed in is
    # credited to the LAST account seen on it, so a shared phone credits
    # whoever signed in last; the time is kept apart from the signed-in
    # column and never folded into it.
    def _meeting_row(m) -> dict:
        return {
            "hours": round((m["secs"] or 0) / 3600, 2),
            "meetings": int(m["starts"] or 0),
            "unfinished": max(0, int(m["starts"] or 0) - int(m["stops"] or 0)),
        }

    device_meetings: dict[str, dict] = {}
    for m in await (await db.execute(
        """SELECT device_id,
              SUM(CASE WHEN event_type = 'meeting_stop'
                       THEN COALESCE(duration_seconds, 0) ELSE 0 END) AS secs,
              SUM(CASE WHEN event_type = 'meeting_start' THEN 1 ELSE 0 END) AS starts,
              SUM(CASE WHEN event_type = 'meeting_stop' THEN 1 ELSE 0 END) AS stops
            FROM telemetry_events
            WHERE user_id IS NULL
              AND event_type IN ('meeting_start', 'meeting_stop')
              AND received_at >= ?
            GROUP BY device_id""",
        (_window_bound(days),),
    )).fetchall():
        device_meetings[m["device_id"]] = _meeting_row(m)

    device_owner: dict[str, str] = {}
    if device_meetings:
        dph = ",".join("?" * len(device_meetings))
        for o in await (await db.execute(
            f"""SELECT t.device_id,
                   (SELECT t2.user_id FROM telemetry_events t2
                     WHERE t2.device_id = t.device_id AND t2.user_id IS NOT NULL
                     ORDER BY t2.received_at DESC LIMIT 1) AS owner
                FROM (SELECT DISTINCT device_id FROM telemetry_events
                      WHERE device_id IN ({dph})) t""",
            tuple(device_meetings),
        )).fetchall():
            if o["owner"]:
                device_owner[o["device_id"]] = o["owner"]

    signed_out_stats: dict[str, dict] = {}
    for dev, owner in device_owner.items():
        acc = signed_out_stats.setdefault(owner, {"hours": 0.0, "meetings": 0, "unfinished": 0})
        st = device_meetings[dev]
        acc["hours"] = round(acc["hours"] + st["hours"], 2)
        acc["meetings"] += st["meetings"]
        acc["unfinished"] += st["unfinished"]

    # Where an account has no telemetry location, fall back to the place of
    # its most recent call's request IP (Scott, 2026-11-26). N-400 and I-765
    # send no telemetry ping, so under those filters the map showed one
    # account out of fourteen. Unscoped like the telemetry location: the
    # place is the account's, not per app.
    ip_places = {
        r["user_id"]: r for r in await (await db.execute(USER_IP_PLACE_SQL)).fetchall()
    }

    def _location(r):
        if r["country"]:
            return {"country": r["country"], "region": r["region"], "city": r["city"]}
        ip = ip_places.get(r["id"])
        if not ip:
            return None
        _, country, region, city = ip["packed"].split(chr(1))
        return {"country": country, "region": region or None,
                "city": city or None, "source": "ip"}

    users = []
    for r in rows_fetched:
        monthly_used = float(r["monthly_used_usd"] or 0)
        window_cost = float(r["window_cost_usd"] or 0)
        tier_name = r["tier"]
        tier_def = tier_config.tiers.get(tier_name)
        # users.monthly_cost_limit_usd is a per-user OVERRIDE and is NULL
        # for almost everyone; fall back to the tier's limit. Without the
        # fallback every free user rendered as "∞ hrs" while the budget
        # gate (usage_tracker, which reads the tier config) was enforcing
        # $1.75 the whole time (2026-07-27).
        raw_limit = r["monthly_cost_limit_usd"]
        if raw_limit is None and tier_def:
            raw_limit = tier_def.monthly_cost_limit_usd
        monthly_limit = float(raw_limit or 0)

        # Derive the display gauge from `window_cost_usd` (the sum from
        # usage_log over the last `days` window), NOT from
        # `monthly_used_usd`. The latter is the budget-gate counter, and
        # `usage_tracker.record_cost` early-returns out of it for
        # unlimited tiers (`effective_limit == -1`) — so Plus/Pro/admin
        # users would always show 0 hours / 0% no matter how active they
        # are. usage_log is the source of truth, so derive from there.
        # Cost per meeting-hour, CALIBRATED against measured meeting time
        # rather than assumed (2026-07-31, 30d fleet, spend divided by
        # telemetry meeting seconds): Sonnet tiers came in at $0.20/hr
        # against the $0.19 guess, near enough to leave alone; everyone
        # else came in at $0.09 to $0.12 against a $0.05 guess, so the
        # derived hours read about double reality and the derived LIMIT
        # claimed roughly double the meeting time the budget actually
        # buys. Recalibrate from the measured column when the fleet grows.
        model_cost_per_hour = 0.20 if tier_def and "sonnet" in (tier_def.default_model or "") else 0.11
        hours_used = window_cost / model_cost_per_hour if model_cost_per_hour > 0 else 0
        hours_limit = monthly_limit / model_cost_per_hour if monthly_limit > 0 else -1
        percent_used = round(window_cost / monthly_limit * 100, 1) if monthly_limit > 0 else 0

        window_input = r["window_input_tokens"] or 0
        window_output = r["window_output_tokens"] or 0
        lifetime_input = r["lifetime_input_tokens"] or 0
        lifetime_output = r["lifetime_output_tokens"] or 0

        _gkey = _account_groups.get(r["id"])
        users.append({
            "id": r["id"],
            "apple_sub": r["apple_sub"][:8] + "..." if r["apple_sub"] else None,
            "email": r["email"],
            # An anonymous purchase account has no Apple identity; linked
            # accounts are ONE person on several devices (Scott, 2026-09-26).
            "is_anonymous": str(r["apple_sub"] or "").startswith(ANONYMOUS_SUB_PREFIX),
            "account_group": _gkey,
            "linked_devices": _group_sizes.get(_gkey, 1) if _gkey else 1,
            "display_name": r["display_name"],
            "tier": tier_name,
            "tier_display_name": tier_def.display_name if tier_def else tier_name,
            "created_at": r["created_at"],
            "is_active": bool(r["is_active"]),
            "simulated_tier": r["simulated_tier"],
            "simulated_exhausted": bool(r["simulated_exhausted"]),
            "is_trial": bool(r["is_trial"]),
            # non-null when this subscription came from an offer code;
            # the dashboard renders an OFFER badge with the offer name.
            "subscription_offer_id": user_offers.get(r["id"]),
            "trial_end": r["trial_end"],
            "exclude_from_stats": bool(r["exclude_from_stats"]),
            # Current month allocation
            "monthly_used_usd": round(monthly_used, 4),
            "monthly_limit_usd": round(monthly_limit, 4),
            "percent_used": percent_used,
            "hours_used": round(hours_used, 1),
            "hours_limit": round(hours_limit, 1) if hours_limit != -1 else -1,
            # observed, not derived; see meeting_stats above
            "meeting_hours": meeting_stats.get(r["id"], {}).get("hours", 0.0),
            "meeting_count": meeting_stats.get(r["id"], {}).get("meetings", 0),
            "meetings_unfinished": meeting_stats.get(r["id"], {}).get(
                "unfinished", 0),
            # signed-out time on a phone this account last signed in on
            "signed_out_meeting_hours": signed_out_stats.get(r["id"], {}).get("hours", 0.0),
            "signed_out_meeting_count": signed_out_stats.get(r["id"], {}).get("meetings", 0),
            "signed_out_meetings_unfinished": signed_out_stats.get(r["id"], {}).get(
                "unfinished", 0),
            "allocation_resets_at": r["allocation_resets_at"],
            "searches_used": int(r["searches_used"] or 0),
            "generations_used": int(r["generations_used"] or 0),
            # Windowed totals — bound by the `days` query parameter.
            "window_requests": r["window_requests"],
            "window_input_tokens": window_input,
            "window_output_tokens": window_output,
            "window_tokens": window_input + window_output,
            "window_cost_usd": round(window_cost, 4),
            # Usage-visibility metrics (Scott 2026-08-23): counted
            # server-side off usage_log, no client field involved.
            "window_files_generated": int(r["window_files_generated"] or 0),
            "window_documents": int(r["window_documents"] or 0),
            "window_photos": int(r["window_photos"] or 0),
            "window_translations": int(r["window_translations"] or 0),
            "lifetime_files_generated": int(r["lifetime_files_generated"] or 0),
            "lifetime_documents": int(r["lifetime_documents"] or 0),
            "lifetime_photos": int(r["lifetime_photos"] or 0),
            "lifetime_translations": int(r["lifetime_translations"] or 0),
            # Lifetime totals — all time, no date filter.
            "lifetime_requests": r["lifetime_requests"],
            "lifetime_input_tokens": lifetime_input,
            "lifetime_output_tokens": lifetime_output,
            "lifetime_tokens": lifetime_input + lifetime_output,
            "lifetime_cost_usd": round(r["lifetime_cost_usd"] or 0, 4),
            "last_request": r["last_request"],
            # Profile / device dimensions (marketing opt-in from users;
            # language/iOS/device from the user's latest telemetry pings).
            "marketing_opt_in": bool(r["marketing_opt_in"]),
            "language": r["app_locale"],
            "ios_version": r["os_version"],
            "app_version": r["app_version"],
            "app_build": r["app_build"],
            "telemetry_events": r["telemetry_events"] or 0,
            # appstore | testflight | dev | play | play_testing | amazon |
            # amazon_testing | None. Telemetry distribution wins (device
            # truth); StoreKit environment is the fallback. The Play and
            # Amazon values are additive (app_registry.install_channel).
            "channel": _install_channel(r["distribution"], r["sub_environment"]),
            "device": to_marketing_name(r["device_model"]),
            "location": _location(r),
        })

    # Anonymous devices: telemetry senders that have never pinged with a
    # user_id, folded into the single dashboard user list (Scott
    # 2026-07-28: the Telemetry-tab directory and this list collapsed
    # into one). Latest-non-null per field, same posture as above.
    def _dev_latest(col: str) -> str:
        return (f"(SELECT t2.{col} FROM telemetry_events t2 "
                f"WHERE t2.device_id = t.device_id AND t2.{col} IS NOT NULL "
                f"ORDER BY t2.received_at DESC LIMIT 1) AS {col}")

    anon_cur = await db.execute(
        f"""SELECT t.device_id,
                   MAX(t.received_at) AS last_seen,
                   COUNT(*) AS events,
                   {_dev_latest('device_model')},
                   {_dev_latest('app_locale')},
                   {_dev_latest('os_version')},
                   {_dev_latest('app_version')},
                   {_dev_latest('app_build')},
                   {_dev_latest('country')},
                   {_dev_latest('region')},
                   {_dev_latest('city')}
            FROM telemetry_events t
            WHERE t.device_id NOT IN (
                SELECT DISTINCT device_id FROM telemetry_events
                WHERE user_id IS NOT NULL)
            GROUP BY t.device_id
            ORDER BY last_seen DESC""")
    anonymous_devices = []
    for a in await anon_cur.fetchall():
        anonymous_devices.append({
            "device_id": a["device_id"],
            "language": a["app_locale"],
            "ios_version": a["os_version"],
            "app_version": a["app_version"],
            "app_build": a["app_build"],
            "telemetry_events": a["events"] or 0,
            "device": to_marketing_name(a["device_model"]),
            "meeting_hours": device_meetings.get(a["device_id"], {}).get("hours", 0.0),
            "meeting_count": device_meetings.get(a["device_id"], {}).get("meetings", 0),
            "meetings_unfinished": device_meetings.get(a["device_id"], {}).get(
                "unfinished", 0),
            "last_request": a["last_seen"],
            "location": (
                {"country": a["country"], "region": a["region"], "city": a["city"]}
                if a["country"] else None
            ),
        })

    # A Response, not a dict: FastAPI runs a returned dict through
    # jsonable_encoder, which walks every value of every user (about 360k
    # calls for 2,854 users) and was three quarters of this endpoint's time
    # on the qa-ux scale seed (2026-12-08). Everything here is already a
    # JSON-native value, so the bytes are identical;
    # tests/test_admin_perf_equivalence.py holds that.
    return JSONResponse({"users": users, "count": len(users),
                         "anonymous_devices": anonymous_devices})


# --- Telemetry summary (anonymous lifecycle pings) ---


@router.get("/admin/meetings/live")
async def meetings_live(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    window_hours: int = Query(default=6, ge=1, le=48),
    quiet_minutes: int = Query(default=3, ge=1, le=60),
    summary_minutes: int = Query(default=10, ge=1, le=120),
    app: str | None = Query(default=None),
):
    """Meetings in progress right now, and how long each has run (Scott,
    2026-10-09). A meeting is in progress when its meeting_start has no
    meeting_stop. What else GP hears decides how sure that is:

    - a meeting_heartbeat row (once a minute while recording, builds that
      send it): `live` when the last beat is inside quiet_minutes, `paused`
      when the beat says so, else `quiet` (paused, suspended or dead; SS
      saw iOS suspend a paused phone-mic meeting, so silence is not death);
    - no heartbeat (older builds): the AutoSummary and live-query rows in
      usage_log carry the meeting_id about every summary_minutes, so a row
      inside 2x that is `live`, a meeting younger than that is `early` (no
      signal is expected yet), and anything else is `quiet`.

    One in four starts never gets a stop (118 of 469 in the 30 days to
    2026-10-09; some are crash-recovered meetings that restarted under a new
    id and name the old one in resumed_from_meeting_id, which hides the
    orphan half here). So a start older than window_hours is never shown as
    running: it is counted in summary.unfinished_beyond_window instead. The
    longest real meeting in 90 days was 4.9 h, so the default window covers
    every meeting that has ever happened. running_seconds is GP's clock from
    the start ping; phone_seconds is the phone's own clock from its last
    heartbeat or summary row, when it sent one.
    """
    _verify_admin(request, x_admin_key)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    window_start = (now - timedelta(hours=window_hours)).isoformat()
    app_clause = "AND s.app_id = ?" if app else ""
    app_params: tuple = (app,) if app else ()

    starts = await (await db.execute(
        f"""SELECT s.meeting_id, s.device_id, s.user_id, s.app_id, s.app_version,
                   s.app_build, s.device_model, s.model_id, s.received_at,
                   s.resumed_from_meeting_id, u.email,
                   (SELECT r.meeting_id FROM telemetry_events r
                     WHERE r.event_type = 'meeting_start'
                       AND r.resumed_from_meeting_id = s.meeting_id LIMIT 1) AS resumed_into,
                   h.received_at AS hb_last_at, h.duration_seconds AS hb_seconds,
                   h.paused AS hb_paused, h.beats AS hb_beats,
                   (SELECT COUNT(*) FROM meeting_heartbeats d
                     WHERE d.device_id = s.device_id) AS device_heartbeats
              FROM telemetry_events s
              LEFT JOIN users u ON u.id = s.user_id
              LEFT JOIN meeting_heartbeats h ON h.meeting_id = s.meeting_id
             WHERE s.event_type = 'meeting_start'
               AND s.received_at >= ?
               AND s.meeting_id IS NOT NULL
               {app_clause}
               AND NOT EXISTS (SELECT 1 FROM telemetry_events e
                                WHERE e.event_type = 'meeting_stop'
                                  AND e.meeting_id = s.meeting_id)
             ORDER BY s.received_at ASC""",
        (window_start, *app_params),
    )).fetchall()

    def _age(iso: str | None) -> int | None:
        if not iso:
            return None
        try:
            return max(0, int((now - datetime.fromisoformat(iso)).total_seconds()))
        except ValueError:
            return None

    meetings = []
    counts = {"live": 0, "paused": 0, "quiet": 0, "early": 0, "resumed": 0}
    for s in starts:
        if s["resumed_into"]:
            # The orphan half of a crash-recovered meeting: its time lives
            # on under the new id, so it is not a second meeting in progress.
            counts["resumed"] += 1
            continue
        running = _age(s["received_at"]) or 0
        heard = await (await db.execute(
            """SELECT request_timestamp, call_type, prompt_mode, session_duration_sec
                 FROM usage_log
                WHERE meeting_id = ? AND request_timestamp >= ?
                ORDER BY request_timestamp DESC LIMIT 1""",
            (s["meeting_id"], s["received_at"]),
        )).fetchone()
        if s["hb_last_at"]:
            signal, last_heard = "heartbeat", s["hb_last_at"]
            phone_seconds = s["hb_seconds"]
            silence = _age(last_heard) or 0
            if s["hb_paused"]:
                state = "paused"
            elif silence <= quiet_minutes * 60:
                state = "live"
            else:
                state = "quiet"
            last_kind = f"heartbeat x{s['hb_beats']}"
        elif heard:
            signal, last_heard = "usage", heard["request_timestamp"]
            phone_seconds = heard["session_duration_sec"]
            silence = _age(last_heard) or 0
            state = "live" if silence <= 2 * summary_minutes * 60 else "quiet"
            last_kind = heard["prompt_mode"] or heard["call_type"]
        else:
            signal, last_heard, phone_seconds, last_kind = "none", None, None, None
            state = "early" if running < 2 * summary_minutes * 60 else "quiet"
        counts[state] += 1
        meetings.append({
            "meeting_id": s["meeting_id"],
            "app_id": s["app_id"],
            "email": s["email"],
            "user_id": s["user_id"],
            "device_id": s["device_id"],
            "device_model": s["device_model"],
            "app_version": s["app_version"],
            "app_build": s["app_build"],
            "model_id": s["model_id"],
            "started_at": s["received_at"],
            "running_seconds": running,
            "phone_seconds": phone_seconds,
            "state": state,
            "signal": signal,
            "last_heard_at": last_heard,
            "last_heard_kind": last_kind,
            # A build that has never sent a heartbeat from this device is an
            # older build, so "no heartbeat" means nothing about the meeting.
            "build_heartbeats": bool(s["device_heartbeats"]),
            "resumed_from_meeting_id": s["resumed_from_meeting_id"],
        })

    beyond = await (await db.execute(
        f"""SELECT COUNT(*) FROM telemetry_events s
             WHERE s.event_type = 'meeting_start' AND s.meeting_id IS NOT NULL
               AND s.received_at < ? AND s.received_at >= ?
               {app_clause}
               AND NOT EXISTS (SELECT 1 FROM telemetry_events e
                                WHERE e.event_type = 'meeting_stop'
                                  AND e.meeting_id = s.meeting_id)
               AND NOT EXISTS (SELECT 1 FROM telemetry_events r
                                WHERE r.event_type = 'meeting_start'
                                  AND r.resumed_from_meeting_id = s.meeting_id)""",
        (window_start, (now - timedelta(days=7)).isoformat(), *app_params),
    )).fetchone()
    # One pass for both unpressed stops, so the two counts read the same rows
    # over the same window: app_quit (swiped away, iOS warned) and recovered
    # (died with no warning) are the split Scott asked for.
    unpressed = await (await db.execute(
        f"""SELECT SUM(s.stop_reason = 'recovered'), SUM(s.stop_reason = 'app_quit')
              FROM telemetry_events s
             WHERE s.event_type = 'meeting_stop'
               AND s.stop_reason IN ('recovered', 'app_quit')
               AND s.received_at >= ? {app_clause}""",
        ((now - timedelta(hours=24)).isoformat(), *app_params),
    )).fetchone()

    return {
        "now": now_iso,
        "window_hours": window_hours,
        "quiet_minutes": quiet_minutes,
        "summary_minutes": summary_minutes,
        "meetings": meetings,
        "summary": {
            **counts,
            "in_progress": len(meetings),
            "unfinished_beyond_window_7d": int(beyond[0] or 0) if beyond else 0,
            "recovered_stops_24h": int(unpressed[0] or 0) if unpressed else 0,
            "app_quit_stops_24h": int(unpressed[1] or 0) if unpressed else 0,
        },
    }


@router.get("/admin/telemetry/summary")
async def telemetry_summary(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=180),
):
    """Aggregated telemetry data for the admin dashboard's Telemetry tab.

    Reads from `telemetry_daily_rollups` (kept indefinitely, populated by
    the startup job in `app.services.telemetry_rollup`) so this endpoint
    can answer trend queries beyond the raw 30-day TTL on
    `telemetry_events`.
    """
    _verify_admin(request, x_admin_key)

    cursor = await db.execute(
        """SELECT day, metric, value
           FROM telemetry_daily_rollups
           WHERE day >= date('now', ?)
           ORDER BY day ASC, metric ASC""",
        (_since_days(days),),
    )

    by_day: dict[str, dict[str, float]] = {}
    model_totals: dict[str, float] = {}
    for r in await cursor.fetchall():
        day, metric, value = r["day"], r["metric"], r["value"]
        by_day.setdefault(day, {})[metric] = value
        if metric.startswith("meetings_per_model:"):
            model_id = metric.split(":", 1)[1]
            model_totals[model_id] = model_totals.get(model_id, 0) + value

    series_keys = [
        "app_starts",
        "meetings_started",
        "meetings_stopped",
        "distinct_devices",
        "distinct_users",
    ]
    series = {
        k: [{"day": d, "value": by_day[d].get(k, 0)} for d in sorted(by_day)]
        for k in series_keys
    }

    # New-installs trend: first ping ever per device, from the durable
    # telemetry_devices table (survives the 30-day raw purge). Values on
    # days before the table shipped (2026-07-27) are backfill-capped by
    # the purge horizon and undercount genuinely older devices.
    cursor = await db.execute(
        """SELECT date(first_seen_at) AS day, COUNT(*) AS c
           FROM telemetry_devices
           WHERE date(first_seen_at) >= date('now', ?)
           GROUP BY day ORDER BY day ASC""",
        (_since_days(days),),
    )
    series["new_devices"] = [
        {"day": r["day"], "value": r["c"]} for r in await cursor.fetchall()
    ]

    # New accounts per day (SIWA sign-ins). Complements new_devices:
    # devices count installs including never-signed-in users; accounts
    # count the ones who finished sign-in.
    cursor = await db.execute(
        """SELECT date(created_at) AS day, COUNT(*) AS c
           FROM users
           WHERE date(created_at) >= date('now', ?)
           GROUP BY day ORDER BY day ASC""",
        (_since_days(days),),
    )
    series["new_accounts"] = [
        {"day": r["day"], "value": r["c"]} for r in await cursor.fetchall()
    ]

    # Rolling 7-day active users (Scott, 2026-08-03). Distinct signed-in
    # users seen in the trailing 7 days ending on each day. Accounts flagged
    # exclude_from_stats are left out of this and regular_users_7d (Scott,
    # 2026-10-15), like every other user count on the dashboard.
    #
    # This has to be computed here rather than summed from the daily
    # series on the client, because the daily rollup stores COUNTS, not
    # identities: adding seven days of distinct-user counts double-counts
    # anyone who showed up on more than one of them, which is most active
    # users. So it reads raw telemetry_events, which is why it is bounded
    # by the 30-day purge horizon like every other raw-event query.
    cursor = await db.execute(
        """WITH days(day) AS (
               SELECT DISTINCT date(received_at) FROM telemetry_events
               WHERE date(received_at) >= date('now', ?)
           )
           SELECT d.day AS day,
                  (SELECT COUNT(DISTINCT e.user_id) FROM telemetry_events e
                    WHERE e.user_id IS NOT NULL
                      AND date(e.received_at) <= d.day
                      AND date(e.received_at) > date(d.day, '-7 days')"""
        + _not_excluded("e.user_id") + """
                  ) AS c
           FROM days d ORDER BY d.day ASC""",
        (_since_days(days),),
    )
    series["active_users_7d"] = [
        {"day": r["day"], "value": r["c"]} for r in await cursor.fetchall()
    ]

    # Regular users (Scott, 2026-10-15): the active_users_7d people who had
    # already used the app before that window, so a burst of new sign-ups
    # cannot pass for retention. "Used before" is the account existing on or
    # before the window's opening day. users.created_at is durable, where a
    # prior telemetry event would vanish with the 30-day purge, and every
    # telemetry user_id on prod joins to users.id (75 of 75, read 10-15).
    cursor = await db.execute(
        """WITH days(day) AS (
               SELECT DISTINCT date(received_at) FROM telemetry_events
               WHERE date(received_at) >= date('now', ?)
           )
           SELECT d.day AS day,
                  (SELECT COUNT(DISTINCT e.user_id) FROM telemetry_events e
                     JOIN users u ON u.id = e.user_id
                    WHERE date(e.received_at) <= d.day
                      AND date(e.received_at) > date(d.day, '-7 days')
                      AND date(u.created_at) <= date(d.day, '-7 days')"""
        + _not_excluded("e.user_id") + """
                  ) AS c
           FROM days d ORDER BY d.day ASC""",
        (_since_days(days),),
    )
    series["regular_users_7d"] = [
        {"day": r["day"], "value": r["c"]} for r in await cursor.fetchall()
    ]

    # Duration aggregate over the window. Weight the average by
    # meetings_stopped that day so the period mean reflects activity,
    # not unweighted day averages.
    weighted_sum = 0.0
    weighted_n = 0.0
    min_secs: list[float] = []
    max_secs: list[float] = []
    for m in by_day.values():
        stopped = m.get("meetings_stopped", 0)
        if "duration_avg_sec" in m and stopped > 0:
            weighted_sum += m["duration_avg_sec"] * stopped
            weighted_n += stopped
        if "duration_min_sec" in m:
            min_secs.append(m["duration_min_sec"])
        if "duration_max_sec" in m:
            max_secs.append(m["duration_max_sec"])

    duration_summary = {
        "avg_sec": round(weighted_sum / weighted_n, 1) if weighted_n > 0 else None,
        "min_sec": min(min_secs) if min_secs else None,
        "max_sec": max(max_secs) if max_secs else None,
        "sample_size": int(weighted_n),
    }

    return {
        "days": days,
        "series": series,
        "models": sorted(
            ({"model_id": k, "meetings": v} for k, v in model_totals.items()),
            key=lambda x: -x["meetings"],
        ),
        "duration": duration_summary,
    }


# Raw telemetry_events retention (app/services/retention.py); a prior window
# older than this cannot be counted from raw events.
_TELEMETRY_RAW_DAYS = 30


@router.get("/admin/telemetry/rich")
async def telemetry_rich(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=90),
    app: str | None = Query(default=None),
    app_version: str | None = Query(default=None),
    device_model: str | None = Query(default=None),
    model_id: str | None = Query(default=None),
    os_version: str | None = Query(default=None),
):
    """Ad-hoc rich telemetry rollups for the visual dashboard.

    Queries raw `telemetry_events` directly so we can slice by any
    dimension within the 30-day TTL window. Filters cascade — every
    query honors all four optional filters.

    The trade-off vs. /admin/telemetry/summary: this can't go past the
    raw-events TTL, but it can answer every breakdown the dashboard
    renders without pre-aggregation. For the dashboard's typical 7-30
    day windows that's the right call.
    """
    _verify_admin(request, x_admin_key)
    from app.services.device_models import to_marketing_name
    from app.services.model_display import to_display_name

    # Build a reusable WHERE clause + bound parameters.
    clauses = ["received_at >= ?"]
    params: list[object] = [_window_bound(days)]
    if _apps_from_filter(app):
        _apps = _apps_from_filter(app)
        clauses.append(f"app_id IN ({', '.join('?' * len(_apps))})")
        params.extend(_apps)
    if app_version:
        clauses.append("app_version = ?")
        params.append(app_version)
    if device_model:
        clauses.append("device_model = ?")
        params.append(device_model)
    if model_id:
        clauses.append("model_id = ?")
        params.append(model_id)
    if os_version:
        clauses.append("os_version = ?")
        params.append(os_version)
    clauses.append(_not_excluded()[5:])
    # The orphan half of a resumed meeting is not a second meeting.
    from app.services.telemetry_rollup import NOT_RESUMED_ORPHAN
    clauses.append(NOT_RESUMED_ORPHAN[5:])
    where = " AND ".join(clauses)

    async def _all(sql: str, *extra: object) -> list[dict]:
        cur = await db.execute(sql, (*params, *extra))
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # --- KPIs --------------------------------------------------------------
    kpi_rows = await _all(f"""
        SELECT
            COUNT(*) AS total_events,
            COUNT(DISTINCT device_id) AS distinct_devices,
            COUNT(DISTINCT user_id) AS distinct_users,
            SUM(CASE WHEN event_type='app_start' THEN 1 ELSE 0 END) AS app_starts,
            SUM(CASE WHEN event_type='meeting_start' THEN 1 ELSE 0 END) AS meeting_starts,
            SUM(CASE WHEN event_type='meeting_stop' THEN 1 ELSE 0 END) AS meeting_stops,
            AVG(CASE WHEN event_type='meeting_stop' THEN duration_seconds END) AS avg_duration_sec
        FROM telemetry_events
        WHERE {where}
    """)
    kpis = kpi_rows[0] if kpi_rows else {}

    # --- Daily meetings and devices, and the window before this one ---------
    # The KPI cards draw a trend line from the daily counts and a change chip
    # from the prior window. Raw events are kept 30 days, so a prior window
    # reaching past that would compare against a truncated count; it is null
    # instead and the card says there is nothing to compare against.
    daily_rows = await _all(f"""
        SELECT {_day_sql("received_at")} AS day,
               SUM(CASE WHEN event_type='meeting_start' THEN 1 ELSE 0 END) AS meetings,
               COUNT(DISTINCT device_id) AS devices
        FROM telemetry_events
        WHERE {where}
        GROUP BY day
        ORDER BY day
    """)
    daily = [{"day": r["day"], "meetings": int(r["meetings"] or 0), "devices": r["devices"]} for r in daily_rows]
    prior = None
    if 2 * days <= _TELEMETRY_RAW_DAYS:
        cur = await db.execute(f"""
            SELECT SUM(CASE WHEN event_type='meeting_start' THEN 1 ELSE 0 END) AS meeting_starts,
                   COUNT(DISTINCT device_id) AS distinct_devices
            FROM telemetry_events
            WHERE {where} AND received_at < ?
        """, (_window_bound(2 * days), *params[1:], _window_bound(days)))
        r = await cur.fetchone()
        prior = {"meeting_starts": int(r["meeting_starts"] or 0), "distinct_devices": r["distinct_devices"]}

    # --- Daily app_starts stacked by version -------------------------------
    series_rows = await _all(f"""
        SELECT {_day_sql("received_at")} AS day,
               COALESCE(app_version, 'unknown') AS app_version,
               COUNT(*) AS n
        FROM telemetry_events
        WHERE {where} AND event_type='app_start'
        GROUP BY day, app_version
        ORDER BY day, app_version
    """)
    # Pivot into per-version series.
    days_seen: list[str] = sorted({r["day"] for r in series_rows})
    versions_seen: list[str] = sorted({r["app_version"] for r in series_rows})
    lookup = {(r["day"], r["app_version"]): r["n"] for r in series_rows}
    version_series = [
        {
            "name": v,
            "data": [{"x": d, "y": int(lookup.get((d, v), 0))} for d in days_seen],
        }
        for v in versions_seen
    ]

    # --- Meetings by model_id ---------------------------------------------
    raw_models = await _all(f"""
        SELECT COALESCE(model_id, 'unknown') AS model_id, COUNT(*) AS meetings
        FROM telemetry_events
        WHERE {where} AND event_type='meeting_start'
        GROUP BY model_id
        ORDER BY meetings DESC
    """)
    # Attach the product-facing display name (e.g. cloudzap/auto → "SS AI")
    # so the dashboard doesn't leak internal routing aliases to the operator.
    models = [
        {
            "model_id": r["model_id"],
            "display_name": (
                to_display_name(r["model_id"])
                if r["model_id"] != "unknown" else "unknown"
            ),
            "meetings": r["meetings"],
        }
        for r in raw_models
    ]

    # --- Meetings by device_model (with marketing name) -------------------
    raw_devices = await _all(f"""
        SELECT COALESCE(device_model, 'unknown') AS device_model, COUNT(*) AS meetings
        FROM telemetry_events
        WHERE {where} AND event_type='meeting_start'
        GROUP BY device_model
        ORDER BY meetings DESC
    """)
    # Null device_model on the wire means a pre-1.13 iOS build — SS only
    # added the field in 1.13. Label the bucket clearly so the dashboard
    # doesn't look like we have a mountain of unrecognized device codes,
    # which gives the wrong impression of mapping coverage. Decays
    # naturally as old builds churn out of the 30-day raw event TTL.
    _DEVICE_MISSING_LABEL = "Field missing (pre-1.13 build)"
    devices = [
        {
            "device_model": r["device_model"],
            "marketing_name": (
                to_marketing_name(r["device_model"])
                if r["device_model"] != "unknown" else _DEVICE_MISSING_LABEL
            ),
            "meetings": r["meetings"],
        }
        for r in raw_devices
    ]

    # --- Devices by os_version and by iOS major ---------------------------
    # One device, one version: each device counts under the version its
    # LATEST event in the window reported (a non-null one when it sent any).
    # Counting distinct devices per version put a device that updated
    # 26.0 to 26.1 mid-window under both, so the columns summed past the
    # device total (the Overview card read 69% + 63% + 56%, 2026-12-08).
    # Now each list sums to distinct_devices.
    latest_os = f"""
        SELECT device_id, os_version FROM (
            SELECT device_id, os_version,
                   ROW_NUMBER() OVER (PARTITION BY device_id
                                      ORDER BY os_version IS NULL, received_at DESC, rowid DESC) AS rn
            FROM telemetry_events
            WHERE {where}
        ) WHERE rn = 1
    """
    os_versions = await _all(f"""
        SELECT COALESCE(os_version, 'unknown') AS os_version,
               COUNT(*) AS devices
        FROM ({latest_os})
        GROUP BY 1
        ORDER BY devices DESC
    """)
    os_majors = await _all(f"""
        SELECT CASE WHEN os_version IS NULL THEN 'unknown'
                    ELSE substr(os_version, 1, instr(os_version || '.', '.') - 1) END AS major,
               COUNT(*) AS devices
        FROM ({latest_os})
        GROUP BY major
        ORDER BY devices DESC
    """)

    # --- Distinct devices by distribution channel ------------------------
    # TestFlight vs App Store, from StoreKit 2 AppTransaction.environment.
    # NULL means an older build that predates the field; label it so it
    # doesn't read as an unknown channel. Decays as old builds churn out.
    raw_distribution = await _all(f"""
        SELECT COALESCE(distribution, 'unknown') AS distribution,
               COUNT(DISTINCT device_id) AS devices,
               SUM(CASE WHEN event_type='app_start' THEN 1 ELSE 0 END) AS app_starts
        FROM telemetry_events
        WHERE {where}
        GROUP BY distribution
        ORDER BY devices DESC
    """)
    from app.services.app_registry import DISTRIBUTION_LABELS as _DIST_LABELS
    distribution = [
        {
            "channel": r["distribution"],
            "label": (
                _DIST_LABELS.get(r["distribution"])
                or ("Field missing (older build)"
                    if r["distribution"] == "unknown" else r["distribution"])
            ),
            "devices": r["devices"],
            "app_starts": int(r["app_starts"] or 0),
        }
        for r in raw_distribution
    ]

    # --- Heatmap: meetings by (day_of_week, hour) ------------------------
    # SQLite: strftime('%w') = day of week 0-6 (Sun=0). strftime('%H') = hour.
    heat_rows = await _all(f"""
        SELECT CAST(strftime('%w', received_at{_tz_mod()}) AS INTEGER) AS dow,
               CAST(strftime('%H', received_at{_tz_mod()}) AS INTEGER) AS hour,
               COUNT(*) AS n
        FROM telemetry_events
        WHERE {where} AND event_type='meeting_start'
        GROUP BY dow, hour
    """)
    heatmap = [{"dow": r["dow"], "hour": r["hour"], "n": r["n"]} for r in heat_rows]

    # --- Funnel (totals) -------------------------------------------------
    funnel = [
        {"stage": "App start", "n": int(kpis.get("app_starts") or 0)},
        {"stage": "Meeting start", "n": int(kpis.get("meeting_starts") or 0)},
        {"stage": "Meeting stop", "n": int(kpis.get("meeting_stops") or 0)},
    ]

    # --- Per-build breakdown (2026-07-22 blind-spot fix): version + build
    # composite, so same-marketing-version builds (749 vs 777, both
    # "1.14") are distinguishable once clients send app_build. Additive:
    # the version chart and filters keep their raw app_version semantics.
    builds = await _all(f"""
        SELECT COALESCE(app_version, 'unknown') AS version,
               COALESCE(app_build, '') AS build,
               COUNT(DISTINCT device_id) AS devices,
               COUNT(*) AS events,
               MAX(received_at) AS last_seen
        FROM telemetry_events
        WHERE {where}
        GROUP BY version, build
        ORDER BY last_seen DESC
        LIMIT 50
    """)

    # --- Filter options (so the dashboard can populate dropdowns) ---------
    # Strip filter so dropdowns show ALL options, not just ones matching
    # the current filter set. Otherwise picking "iPhone 16" hides every
    # other device.
    opt_rows = await db.execute(
        "SELECT DISTINCT app_version, os_version, device_model, model_id "
        "FROM telemetry_events WHERE received_at >= ?",
        (_window_bound(days),),
    )
    options = {
        "app_versions": set(),
        "os_versions": set(),
        "device_models": set(),
        "model_ids": set(),
    }
    for r in await opt_rows.fetchall():
        d = dict(r)
        for k, src in [
            ("app_versions", d["app_version"]),
            ("os_versions", d["os_version"]),
            ("device_models", d["device_model"]),
            ("model_ids", d["model_id"]),
        ]:
            if src:
                options[k].add(src)

    # --- Per-device directory: name (if signed in) + language -------------
    # One row per device. Name comes from users.display_name via the most
    # recent signed-in event; language from the latest app_locale ping.
    # Both are sparse by design: anonymous devices have no name, older
    # builds sent no locale.
    _LANG_NAMES = {
        "en": "English", "es": "Spanish", "ja": "Japanese", "fr": "French",
        "de": "German", "pt": "Portuguese", "zh": "Chinese", "it": "Italian",
        "ko": "Korean", "ru": "Russian", "nl": "Dutch", "ar": "Arabic",
    }

    def _lang_name(locale: str | None) -> str | None:
        if not locale:
            return None
        code = locale.replace("-", "_").split("_")[0].lower()
        return _LANG_NAMES.get(code, code)

    dir_rows = await _all(f"""
        SELECT e.device_id AS device_id,
          (SELECT COALESCE(NULLIF(u.display_name, ''), u.email)
             FROM telemetry_events e3 JOIN users u ON u.id = e3.user_id
             WHERE e3.device_id = e.device_id AND e3.user_id IS NOT NULL
             ORDER BY e3.received_at DESC LIMIT 1) AS name,
          (SELECT app_locale FROM telemetry_events e2 WHERE e2.device_id = e.device_id
             AND e2.app_locale IS NOT NULL ORDER BY e2.received_at DESC LIMIT 1) AS locale,
          (SELECT app_version FROM telemetry_events e4 WHERE e4.device_id = e.device_id
             AND e4.app_version IS NOT NULL ORDER BY e4.received_at DESC LIMIT 1) AS app_version,
          (SELECT app_build FROM telemetry_events e5 WHERE e5.device_id = e.device_id
             AND e5.app_build IS NOT NULL ORDER BY e5.received_at DESC LIMIT 1) AS app_build,
          MAX(e.device_model) AS device_model,
          COUNT(*) AS events,
          MAX(e.received_at) AS last_seen,
          MAX(CASE WHEN e.user_id IS NOT NULL THEN 1 ELSE 0 END) AS signed_in
        FROM telemetry_events e
        WHERE {where}
        GROUP BY e.device_id
        ORDER BY events DESC
        LIMIT 200
    """)
    directory = []
    lang_devices: dict[str, int] = {}
    for r in dir_rows:
        lang = _lang_name(r["locale"])
        directory.append({
            "name": r["name"],
            "locale": r["locale"],
            "language": lang,
            "device": to_marketing_name(r["device_model"]) if r["device_model"] else None,
            "app_version": r["app_version"],
            "app_build": r["app_build"],
            "events": r["events"],
            "last_seen": r["last_seen"],
            "signed_in": bool(r["signed_in"]),
        })
        key = lang or "Unknown"
        lang_devices[key] = lang_devices.get(key, 0) + 1
    by_language = sorted(
        ({"language": k, "devices": v} for k, v in lang_devices.items()),
        key=lambda x: -x["devices"],
    )

    # --- Location breakdown: distinct users/devices by country + region --
    # Coarse GeoIP (country + region only; city and raw IP are never stored).
    # Honors the same filters. A null country means the geo DB isn't installed
    # or the ping predates geo capture — excluded from the breakdown.
    by_location = await _all(f"""
        SELECT country,
               COALESCE(NULLIF(region, ''), NULL) AS region,
               COUNT(DISTINCT device_id) AS devices,
               COUNT(DISTINCT user_id) AS users,
               COUNT(*) AS events
        FROM telemetry_events
        WHERE {where} AND country IS NOT NULL
        GROUP BY country, region
        ORDER BY devices DESC, users DESC
    """)

    return {
        "days": days,
        "filters": {
            "app_version": app_version,
            "device_model": device_model,
            "model_id": model_id,
            "os_version": os_version,
        },
        "kpis": {
            "total_events": int(kpis.get("total_events") or 0),
            "distinct_devices": int(kpis.get("distinct_devices") or 0),
            "distinct_users": int(kpis.get("distinct_users") or 0),
            "app_starts": int(kpis.get("app_starts") or 0),
            "meeting_starts": int(kpis.get("meeting_starts") or 0),
            "meeting_stops": int(kpis.get("meeting_stops") or 0),
            "avg_duration_sec": (
                round(kpis["avg_duration_sec"], 1)
                if kpis.get("avg_duration_sec") is not None else None
            ),
        },
        "version_series": version_series,
        "builds": builds,
        "models": models,
        "directory": directory,
        "by_language": by_language,
        "devices": devices,
        "os_versions": os_versions,
        "os_majors": os_majors,
        "daily": daily,
        "prior": prior,
        "distribution": distribution,
        "by_location": by_location,
        "heatmap": heatmap,
        "funnel": funnel,
        "options": {k: sorted(v) for k, v in options.items()},
    }


@router.get("/admin/telemetry/companion")
async def telemetry_companion(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=180),
):
    """Shoulder Surf Companion (Mac + Windows), split by platform: website
    downloads, installs (first launch), active installs, linked accounts,
    sessions and minutes, versions in use, and a daily trend. Reads the
    companion tables only; iPhone telemetry is never mixed in. Companion
    rows are all Shoulder Surf, so there is no app filter."""
    _verify_admin(request, x_admin_key)
    since = _window_bound(days)

    async def _all(sql: str, *args) -> list[dict]:
        cur = await db.execute(sql, args)
        return [dict(r) for r in await cur.fetchall()]

    downloads = {r["platform"]: r["n"] for r in await _all(
        "SELECT platform, COUNT(*) AS n FROM companion_downloads "
        "WHERE received_at >= ? GROUP BY platform", since)}
    ev = {r["platform"]: r for r in await _all(
        """SELECT platform,
                  COUNT(DISTINCT CASE WHEN event_type='companion_start' THEN device_id END) AS active,
                  SUM(CASE WHEN event_type='companion_start' THEN 1 ELSE 0 END) AS launches,
                  SUM(CASE WHEN event_type='companion_session_stop' THEN 1 ELSE 0 END) AS sessions,
                  ROUND(SUM(CASE WHEN event_type='companion_session_stop'
                                 THEN COALESCE(duration_seconds, 0) ELSE 0 END) / 60.0) AS minutes
           FROM companion_events
           WHERE received_at >= ? AND platform IN ('mac', 'windows')
           GROUP BY platform""", since)}
    # An install is the first event GP ever saw from a device_id, whatever
    # its type, not a first_run flag: a first launch with no network (or a
    # 5xx) marks itself reported and never says first_run again (SS,
    # 2026-09-29), so the flag undercounts.
    new_installs = {r["platform"]: r["n"] for r in await _all(
        "SELECT platform, COUNT(*) AS n FROM companion_installs "
        "WHERE first_seen_at >= ? GROUP BY platform", since)}
    linked = {r["platform"]: r["n"] for r in await _all(
        """SELECT companion_platform AS platform, COUNT(DISTINCT user_id) AS n
           FROM companion_events
           WHERE event_type='companion_linked' AND companion_device_id IS NOT NULL
             AND user_id IS NOT NULL AND received_at >= ?
           GROUP BY companion_platform""", since)}
    by_platform = []
    for plat in ("mac", "windows"):
        e = ev.get(plat) or {}
        by_platform.append({
            "platform": plat, "downloads": downloads.get(plat, 0),
            "installs": new_installs.get(plat, 0), "active_installs": int(e.get("active") or 0),
            "launches": int(e.get("launches") or 0), "linked_accounts": linked.get(plat, 0),
            "sessions": int(e.get("sessions") or 0), "session_minutes": int(e.get("minutes") or 0),
        })
    versions = await _all(
        """SELECT platform, last_version AS version, last_build AS build, COUNT(*) AS installs,
                  MAX(last_seen_at) AS last_seen
           FROM companion_installs WHERE last_seen_at >= ?
           GROUP BY platform, last_version, last_build
           ORDER BY platform, CAST(last_build AS INTEGER) DESC""", since)
    daily = await _all(
        """SELECT day, platform, SUM(downloads) AS downloads, SUM(installs) AS installs FROM (
             SELECT """ + _day_sql("received_at") + """ AS day, platform, 1 AS downloads, 0 AS installs
               FROM companion_downloads WHERE received_at >= ?
             UNION ALL
             SELECT """ + _day_sql("first_seen_at") + """, platform, 0, 1
               FROM companion_installs WHERE first_seen_at >= ?
           ) GROUP BY day, platform ORDER BY day""", since, since)
    all_time = {r["platform"]: r["n"] for r in await _all(
        "SELECT platform, COUNT(*) AS n FROM companion_installs GROUP BY platform")}
    return {"days": days, "by_platform": by_platform, "versions": versions, "daily": daily,
            "installs_all_time": all_time}


@router.get("/admin/telemetry/onboarding")
async def telemetry_onboarding(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=90),
    app: str | None = Query(default=None),
    distribution: str | None = Query(default=None),
):
    """Onboarding funnel rollups for the dashboard, off the
    onboarding_events table (one row per finished-or-abandoned onboarding).
    Returns completion, tour-skip, the outcome-boolean cohort rates, the
    auth split, and where abandoners dropped. The booleans are END-STATE
    (name_provided / voice_enrolled reflect whether the user has done it at
    all, not just this run), so the rates read as "share of onboarders who
    have a name / a voice profile / signed in with Apple". Optional
    `distribution` filter lets the operator exclude dev/TestFlight (e.g.
    `distribution=production`) to look at a real cohort."""
    _verify_admin(request, x_admin_key)

    clauses = ["received_at >= ?"]
    params: list[object] = [_window_bound(days)]
    if _apps_from_filter(app):
        _apps = _apps_from_filter(app)
        clauses.append(f"app_id IN ({', '.join('?' * len(_apps))})")
        params.extend(_apps)
    if distribution:
        clauses.append("distribution = ?")
        params.append(distribution)
    where = " AND ".join(clauses)

    async def _all(sql: str) -> list[dict]:
        cur = await db.execute(sql, tuple(params))
        return [dict(r) for r in await cur.fetchall()]

    k = (await _all(f"""
        SELECT
          COUNT(*) AS total,
          SUM(CASE WHEN completed=1 THEN 1 ELSE 0 END) AS completed,
          SUM(CASE WHEN completed=0 THEN 1 ELSE 0 END) AS abandoned,
          SUM(CASE WHEN tour_skipped=1 THEN 1 ELSE 0 END) AS tour_skipped,
          SUM(CASE WHEN name_provided=1 THEN 1 ELSE 0 END) AS name_provided,
          SUM(CASE WHEN voice_enrolled=1 THEN 1 ELSE 0 END) AS voice_enrolled,
          AVG(total_duration_ms) AS avg_duration_ms
        FROM onboarding_events WHERE {where}
    """))[0]
    total = int(k.get("total") or 0)

    def _pct(n: object) -> float:
        return round(100.0 * int(n or 0) / total, 1) if total else 0.0

    avg_ms = k.get("avg_duration_ms")
    kpis = {
        "total": total,
        "completed": int(k.get("completed") or 0),
        "abandoned": int(k.get("abandoned") or 0),
        "completion_rate": _pct(k.get("completed")),
        "tour_skipped_rate": _pct(k.get("tour_skipped")),
        "name_provided_rate": _pct(k.get("name_provided")),
        "voice_enrolled_rate": _pct(k.get("voice_enrolled")),
        "avg_duration_sec": round(avg_ms / 1000.0, 1) if avg_ms is not None else None,
    }
    completion = [
        {"label": "Completed", "n": kpis["completed"]},
        {"label": "Abandoned", "n": kpis["abandoned"]},
    ]
    _AUTH_LABELS = {"apple": "Signed in with Apple",
                    "on_device": "On-device (not signed in)"}
    raw_auth = await _all(f"""
        SELECT COALESCE(auth_choice, 'unknown') AS auth_choice, COUNT(*) AS n
        FROM onboarding_events WHERE {where}
        GROUP BY auth_choice ORDER BY n DESC
    """)
    auth = [
        {
            "choice": r["auth_choice"],
            "label": _AUTH_LABELS.get(r["auth_choice"])
            or ("Not reached" if r["auth_choice"] == "unknown" else r["auth_choice"]),
            "n": r["n"],
        }
        for r in raw_auth
    ]
    # Drop-off: where the abandoners were when they left. abandoned_at_step
    # is a column, so no JSON parsing; and it sidesteps the non-monotonic
    # steps array (back-navigation logs revisits) which is not a clean
    # funnel to read positionally.
    raw_drop = await _all(f"""
        SELECT COALESCE(abandoned_at_step, 'unknown') AS step, COUNT(*) AS n
        FROM onboarding_events WHERE {where} AND completed=0
        GROUP BY step ORDER BY n DESC
    """)
    drop_off = [{"step": r["step"], "n": r["n"]} for r in raw_drop]

    return {"days": days, "kpis": kpis, "completion": completion,
            "auth": auth, "drop_off": drop_off}


@router.get("/admin/telemetry/help-tour")
async def telemetry_help_tour(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=180),
    app: str | None = Query(default=None),
    app_version: str | None = Query(default=None),
    os_version: str | None = Query(default=None),
    device_model: str | None = Query(default=None),
):
    """Everything the dashboard's "Help and learning" section draws, in one
    response: Help visits and Settings tour views off help_tour_events (one
    row per help_viewed or tour_viewed ping, kept 180 days), reach against
    active devices, when a device first looked relative to its first-seen
    date, and what onboarding_completed records about the first-run tour.

    Rates are percentages. Medians are computed in app/services/
    help_tour_stats.py because SQLite has none; the window is small.
    Accounts flagged exclude_from_stats are left out and device-only rows
    are kept, the rule the lifecycle telemetry reads under. The search
    lists return the stored text, which intake normalized and screened."""
    _verify_admin(request, x_admin_key)
    import json as _json

    from app.services import help_tour_stats as hts

    _apps = _apps_from_filter(app)

    def _where(since_days: int, prefix: str = "", user_col: str | None = "user_id",
               dims: bool = True) -> tuple[str, list[object]]:
        # N dates, today and the N - 1 before it, like every other window
        # the period select drives (QA D3), so the totals match the daily
        # series daily_series() draws.
        clauses = [f"{prefix}received_at >= ?"]
        params: list[object] = [_window_bound(since_days)]
        if _apps:
            clauses.append(f"{prefix}app_id IN ({', '.join('?' * len(_apps))})")
            params.extend(_apps)
        if dims:
            for col, val in (("app_version", app_version), ("os_version", os_version),
                             ("device_model", device_model)):
                if val:
                    clauses.append(f"{prefix}{col} = ?")
                    params.append(val)
        if user_col:
            clauses.append(_not_excluded(f"{prefix}{user_col}")[5:])
        return " AND ".join(clauses), params

    async def _all(sql: str, params: list[object]) -> list[tuple]:
        cur = await db.execute(sql, tuple(params))
        return [tuple(r) for r in await cur.fetchall()]

    now = datetime.now(timezone.utc)
    reach_days = min(days, hts.REACH_MAX_DAYS)
    reach_since = _window_start(now, reach_days)

    where, params = _where(days)
    views: dict[str, list[tuple[str, dict]]] = {"help_viewed": [], "tour_viewed": []}
    view_days: dict[str, list[str]] = {"help_viewed": [], "tour_viewed": []}
    reach_devices: dict[str, set] = {"help_viewed": set(), "tour_viewed": set()}
    for event_type, device_id, received_at, payload in await _all(
            "SELECT event_type, device_id, received_at, payload FROM help_tour_events "
            f"WHERE {where}", params):
        if event_type not in views:
            continue
        views[event_type].append((device_id, _json.loads(payload)))
        view_days[event_type].append(_bucket_key(received_at, "day"))
        ts = hts.parse_ts(received_at)
        if ts and ts >= reach_since:
            reach_devices[event_type].add(device_id)

    help_out = hts.summarize_help(views["help_viewed"])
    tour_out = hts.summarize_tour(views["tour_viewed"])

    # Reach: of the devices active in the window, how many opened Help or
    # the tour. "Active" is any lifecycle ping in telemetry_events under the
    # same filters; those rows live 30 days, so the reach window is capped
    # there and reported. A Help or tour device counts as active even if
    # its own lifecycle ping never landed, so a rate cannot pass 100.
    where, params = _where(reach_days)
    active = {r[0] for r in await _all(
        f"SELECT DISTINCT device_id FROM telemetry_events WHERE {where}", params)}
    active |= reach_devices["help_viewed"] | reach_devices["tour_viewed"]
    reach = {
        "window_days": reach_days,
        "active_devices": len(active),
        "help_devices": len(reach_devices["help_viewed"]),
        "help_rate": hts.pct(len(reach_devices["help_viewed"]), len(active)),
        "tour_devices": len(reach_devices["tour_viewed"]),
        "tour_rate": hts.pct(len(reach_devices["tour_viewed"]), len(active)),
    }

    # When a device FIRST opened Help or the tour, in days since GP first
    # saw it (telemetry_devices, pinned by every ping and never purged).
    # The first view is the earliest one still stored (180 days), not the
    # earliest in the window, and only devices seen in the window are
    # bucketed. The version, OS and device filters are left off the lookup
    # so a first view on an older build still counts as the first.
    where, params = _where(180, prefix="h.", dims=False)
    in_window = {et: {d for d, _ in views[et]} for et in views}
    timing = {et: dict.fromkeys(hts.INSTALL_BUCKETS, 0) for et in views}
    unknown = {et: 0 for et in views}
    for event_type, device_id, first_view, first_seen in await _all(
            "SELECT h.event_type, h.device_id, MIN(h.received_at), d.first_seen_at "
            "FROM help_tour_events h LEFT JOIN telemetry_devices d ON d.device_id = h.device_id "
            f"WHERE {where} GROUP BY h.event_type, h.device_id", params):
        if device_id not in in_window.get(event_type, ()):
            continue
        bucket = hts.install_bucket(hts.parse_ts(first_seen), hts.parse_ts(first_view))
        if bucket is None:
            unknown[event_type] += 1
        else:
            timing[event_type][bucket] += 1
    install_timing = {
        "buckets": list(hts.INSTALL_BUCKETS),
        "help": timing["help_viewed"], "tour": timing["tour_viewed"],
        "help_unknown": unknown["help_viewed"], "tour_unknown": unknown["tour_viewed"],
    }

    # The first-run tour, from the onboarding event. That table has no
    # user_id, so no account can be excluded from it.
    where, params = _where(days, user_col=None)
    onboarding_rows = []
    for completed, tour_skipped, abandoned_at_step, steps in await _all(
            "SELECT completed, tour_skipped, abandoned_at_step, steps "
            f"FROM onboarding_events WHERE {where}", params):
        try:
            parsed = _json.loads(steps) if steps else []
        except ValueError:
            parsed = []
        onboarding_rows.append({
            "completed": bool(completed), "tour_skipped": bool(tour_skipped),
            "abandoned_at_step": abandoned_at_step,
            "steps": [s for s in parsed if isinstance(s, dict)]})

    # Help Ask (POST /v1/help/ask): the questions GP answered from the
    # Help articles, off help_ask_events. Those rows carry no user, OS or
    # device model, so no account can be left out and those two filters do
    # not apply (the payload says so). Today's spend and the cap are the
    # whole feature's and ignore every filter.
    from app.services import help_ask as _help_ask
    where, params = _where(days, user_col=None, dims=False)
    if app_version:
        where += " AND app_version = ?"
        params.append(app_version)
    ask_rows = [
        {"device_id": r[0], "question": r[1], "outcome": r[2], "cost_usd": r[3],
         "latency_ms": r[4]}
        for r in await _all(
            "SELECT device_id, question, outcome, cost_usd, latency_ms "
            f"FROM help_ask_events WHERE {where}", params)]
    ask_cfg = _help_ask.load_config(getattr(request.app.state, "remote_configs", None))
    ask_out = hts.summarize_ask(
        ask_rows,
        spend_today_usd=await _help_ask.spend_today(db, now.date().isoformat()),
        cap_usd=ask_cfg.daily_spend_cap_usd, enabled=ask_cfg.usable)
    ask_out["filters_not_applied"] = [
        name for name, val in (("os_version", os_version), ("device_model", device_model))
        if val]

    return {
        "days": days,
        "filters": {"app": app, "app_version": app_version,
                    "os_version": os_version, "device_model": device_model},
        "ask": ask_out,
        "has_activity": bool(help_out["views"] or tour_out["views"]),
        "takeaway_min_views": hts.TAKEAWAY_MIN_VIEWS,
        "takeaways": hts.takeaways(help_out, tour_out, reach),
        "daily": hts.daily_series(days, _local_today(), view_days["help_viewed"],
                                  view_days["tour_viewed"]),
        "reach": reach,
        "install_timing": install_timing,
        "help": help_out,
        "tour": tour_out,
        "onboarding_tour": hts.summarize_onboarding_tour(onboarding_rows),
    }


@router.get("/admin/telemetry/cases")
async def telemetry_cases(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=365),
    app: str | None = Query(default=None),
):
    """Usage and purchases for case-based apps, one block per app (Scott,
    2026-10-18). With no app filter, every app that records Apple purchases
    (`purchase_ledger: true` in apps.yml). See app/services/case_stats.py for
    which numbers are measured and which are inferred."""
    _verify_admin(request, x_admin_key)
    from app.services import app_purchases, case_stats

    apps = _apps_from_filter(app) or tuple(sorted(set(app_purchases.ledger_bundles().values())))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    out = []
    for app_id in apps:
        rows = await (await db.execute(case_stats.CASE_ROWS_SQL, (app_id, since))).fetchall()
        cur = await db.execute(
            # A charge with no signed date yet is dated by when GP recorded
            # it, the same rule the Portfolio uses (QA on #1319).
            "SELECT * FROM app_purchases WHERE app_id = ? "
            "AND COALESCE(purchased_at, recorded_at) >= ?", (app_id, since))
        purchases = [dict(r) for r in await cur.fetchall()]
        out.append({"app_id": app_id, **case_stats.summarize(
            [(r[0], r[1], r[2]) for r in rows], purchases)})
    return {"days": days, "apps": out}


@router.get("/admin/acquisition")
async def acquisition_report(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=365),
    app: str | None = Query(default=None),
):
    """Apple Ads install-attribution rollups for the Acquisition tab, off
    the ad_attribution table (one row per device+app, written by
    POST /v1/attribution and resolved by the AdServices exchange sweep).

    Phase 1: raw campaign/keyword ids with install → linked → activated →
    started → trialing / paid counts, plus a per-country breakdown crossed
    with campaign. Names + spend (true CAC) arrive with the
    Apple Ads Campaign Management API integration (phase 2). Placeholder rows
    (standard_payload=1, personalized ads off) are counted separately and
    excluded from the keyword table since their ids are the literal
    1234567890. "activated" = the device has at least one meeting_start in
    raw telemetry_events, which is purged at 30 days, so it undercounts on
    longer windows.

    ⚠ THE SUBSCRIBER COLUMNS ARE THREE, NOT ONE, and the distinction is the
    whole point for a freemium app with a 7-day trial (2026-09-08, for the
    Apple Search Ads keyword test):

      started  = users.ever_subscribed. Apple confirms A SUBSCRIPTION RECORD,
                 which a FREE TRIAL START ALSO CREATES. So this is
                 "began a trial or bought", NOT "paid". It is the funnel step
                 and the denominator for trial→paid, never the numerator.
      trialing = users.is_trial. CURRENT state only.
      paid     = the user has a `renewed` or `upgraded` event in
                 subscription_events, i.e. Apple actually BILLED a period
                 beyond the first. This is the CAC-correct number.

    A seven-day trial that lapses lands in `started` alone: `is_trial` is
    cleared to 0 on downgrade (apple_webhooks.py `_downgrade_to_free`) and it
    never renewed, so it counts in NEITHER `trialing` NOR `paid`. That case is
    the reason these are split; counting it as a subscriber flatters every
    keyword in the direction nobody would catch.

    ⚠ KNOWN UNDERCOUNT in `paid`: a subscriber who bought outright with no
    introductory offer has no `renewed` row until their first renewal, so they
    read as `started` for up to one billing period. Keying on renewal is
    deliberate anyway — it is the only signal here that means money moved.
    Distinguishing a first purchase from a trial start needs the offer type
    out of the `raw` transaction JSON and should not be guessed at from
    `price_usd`, which is a TIER LOOKUP (subscriptions.py `price_for_tier`)
    and is populated for a trial period too.

    `paid_unconfirmed` MEASURES that undercount instead of leaving it as a
    caveat: a linked user on a paid tier, not trialing, ever_subscribed, with
    no renewal row yet. That is exactly the population `paid` may be missing —
    an outright purchase inside its first period, or a conversion whose
    renewal has not been recorded. **If it is always 0, the undercount never
    fires and the question is closed by observation rather than by asking
    App Store Connect.** If it is not, the number is the size of the problem.
    Written 2026-09-08 because the alternative was waiting on a config answer
    to a question the data can answer itself."""
    _verify_admin(request, x_admin_key)

    clauses = ["a.created_at >= ?"]
    params: list[object] = [_window_bound(days)]
    if _apps_from_filter(app):
        _apps = _apps_from_filter(app)
        clauses.append(f"a.app_id IN ({', '.join('?' * len(_apps))})")
        params.extend(_apps)
    where = " AND ".join(clauses)

    async def _all(sql: str) -> list[dict]:
        cur = await db.execute(sql, tuple(params))
        return [dict(r) for r in await cur.fetchall()]

    k = (await _all(f"""
        SELECT
          COUNT(*) AS total,
          SUM(CASE WHEN a.status='attributed' AND a.standard_payload=0 THEN 1 ELSE 0 END) AS attributed,
          SUM(CASE WHEN a.status='attributed' AND a.standard_payload=1 THEN 1 ELSE 0 END) AS attributed_limited,
          SUM(CASE WHEN a.status='organic' THEN 1 ELSE 0 END) AS organic,
          SUM(CASE WHEN a.status='pending' THEN 1 ELSE 0 END) AS pending,
          SUM(CASE WHEN a.status IN ('no_token','expired','error') THEN 1 ELSE 0 END) AS unknown,
          SUM(CASE WHEN a.user_id IS NOT NULL THEN 1 ELSE 0 END) AS linked,
          SUM(CASE WHEN u.ever_subscribed=1 THEN 1 ELSE 0 END) AS started,
          SUM(CASE WHEN u.is_trial=1 THEN 1 ELSE 0 END) AS trialing,
          SUM(CASE WHEN p.user_id IS NOT NULL THEN 1 ELSE 0 END) AS paid,
          SUM(CASE WHEN u.ever_subscribed=1 AND u.is_trial=0
                    AND u.tier NOT IN ('free','') AND p.user_id IS NULL
                   THEN 1 ELSE 0 END) AS paid_unconfirmed
        FROM ad_attribution a LEFT JOIN users u ON u.id = a.user_id
        LEFT JOIN (SELECT DISTINCT user_id FROM subscription_events
                   WHERE event_type IN ('renewed','upgraded')) p
          ON p.user_id = a.user_id
        WHERE {where}
    """))[0]
    kpis = {key: int(k.get(key) or 0) for key in (
        "total", "attributed", "attributed_limited", "organic",
        "pending", "unknown", "linked", "started", "trialing", "paid",
        "paid_unconfirmed",
    )}
    source = [
        {"label": "Apple Ads (keyword-level)", "n": kpis["attributed"]},
        {"label": "Apple Ads (limited ads)", "n": kpis["attributed_limited"]},
        {"label": "Organic / other", "n": kpis["organic"]},
        {"label": "Pending exchange", "n": kpis["pending"]},
        {"label": "Unknown", "n": kpis["unknown"]},
    ]

    campaigns = await _all(f"""
        SELECT a.campaign_id,
          COUNT(*) AS installs,
          SUM(CASE WHEN a.user_id IS NOT NULL THEN 1 ELSE 0 END) AS linked,
          SUM(CASE WHEN act.device_id IS NOT NULL THEN 1 ELSE 0 END) AS activated,
          SUM(CASE WHEN u.ever_subscribed=1 THEN 1 ELSE 0 END) AS started,
          SUM(CASE WHEN u.is_trial=1 THEN 1 ELSE 0 END) AS trialing,
          SUM(CASE WHEN p.user_id IS NOT NULL THEN 1 ELSE 0 END) AS paid,
          SUM(CASE WHEN u.ever_subscribed=1 AND u.is_trial=0
                    AND u.tier NOT IN ('free','') AND p.user_id IS NULL
                   THEN 1 ELSE 0 END) AS paid_unconfirmed
        FROM ad_attribution a
        LEFT JOIN users u ON u.id = a.user_id
        LEFT JOIN (SELECT DISTINCT device_id FROM telemetry_events
                   WHERE event_type='meeting_start') act
          ON act.device_id = a.device_id
        LEFT JOIN (SELECT DISTINCT user_id FROM subscription_events
                   WHERE event_type IN ('renewed','upgraded')) p
          ON p.user_id = a.user_id
        WHERE a.status='attributed' AND {where}
        GROUP BY a.campaign_id ORDER BY installs DESC LIMIT 50
    """)

    keywords = await _all(f"""
        SELECT a.keyword_id, a.campaign_id,
          COUNT(*) AS installs,
          SUM(CASE WHEN a.user_id IS NOT NULL THEN 1 ELSE 0 END) AS linked,
          SUM(CASE WHEN act.device_id IS NOT NULL THEN 1 ELSE 0 END) AS activated,
          SUM(CASE WHEN u.ever_subscribed=1 THEN 1 ELSE 0 END) AS started,
          SUM(CASE WHEN u.is_trial=1 THEN 1 ELSE 0 END) AS trialing,
          SUM(CASE WHEN p.user_id IS NOT NULL THEN 1 ELSE 0 END) AS paid,
          SUM(CASE WHEN u.ever_subscribed=1 AND u.is_trial=0
                    AND u.tier NOT IN ('free','') AND p.user_id IS NULL
                   THEN 1 ELSE 0 END) AS paid_unconfirmed
        FROM ad_attribution a
        LEFT JOIN users u ON u.id = a.user_id
        LEFT JOIN (SELECT DISTINCT device_id FROM telemetry_events
                   WHERE event_type='meeting_start') act
          ON act.device_id = a.device_id
        LEFT JOIN (SELECT DISTINCT user_id FROM subscription_events
                   WHERE event_type IN ('renewed','upgraded')) p
          ON p.user_id = a.user_id
        WHERE a.status='attributed' AND a.standard_payload=0 AND {where}
        GROUP BY a.keyword_id, a.campaign_id ORDER BY installs DESC LIMIT 100
    """)

    # Per-country, crossed with campaign (2026-09-08, for the Apple Search
    # Ads test). The LatAm campaign spans five storefronts and its entire
    # question is which country converts to PAID at LatAm price sensitivity,
    # which nothing here could answer before: `country_or_region` was written
    # on every row since the table shipped and was a dimension on nothing.
    #
    # Crossed with campaign rather than a bare country rollup on purpose. One
    # campaign spanning five countries and one country served by two campaigns
    # are both real here (US Exact and US Discovery), and a rollup answers
    # neither. Same shape as the keyword table above so the two read alike.
    #
    # ⚠ standard_payload rows are excluded, exactly as in the keyword table.
    # A limited-ads install carries the literal placeholder as its campaign id,
    # so it cannot be attributed to a campaign at all; including it would add a
    # row under a meaningless campaign. Those installs are still counted in the
    # KPI row as `attributed_limited`, so nothing disappears silently.
    countries = await _all(f"""
        SELECT a.country_or_region, a.campaign_id,
          COUNT(*) AS installs,
          SUM(CASE WHEN a.user_id IS NOT NULL THEN 1 ELSE 0 END) AS linked,
          SUM(CASE WHEN act.device_id IS NOT NULL THEN 1 ELSE 0 END) AS activated,
          SUM(CASE WHEN u.ever_subscribed=1 THEN 1 ELSE 0 END) AS started,
          SUM(CASE WHEN u.is_trial=1 THEN 1 ELSE 0 END) AS trialing,
          SUM(CASE WHEN p.user_id IS NOT NULL THEN 1 ELSE 0 END) AS paid,
          SUM(CASE WHEN u.ever_subscribed=1 AND u.is_trial=0
                    AND u.tier NOT IN ('free','') AND p.user_id IS NULL
                   THEN 1 ELSE 0 END) AS paid_unconfirmed
        FROM ad_attribution a
        LEFT JOIN users u ON u.id = a.user_id
        LEFT JOIN (SELECT DISTINCT device_id FROM telemetry_events
                   WHERE event_type='meeting_start') act
          ON act.device_id = a.device_id
        LEFT JOIN (SELECT DISTINCT user_id FROM subscription_events
                   WHERE event_type IN ('renewed','upgraded')) p
          ON p.user_id = a.user_id
        WHERE a.status='attributed' AND a.standard_payload=0 AND {where}
        GROUP BY a.country_or_region, a.campaign_id
        ORDER BY installs DESC LIMIT 100
    """)

    return {"days": days, "kpis": kpis, "source": source,
            "campaigns": campaigns, "keywords": keywords,
            "countries": countries}


# --- Email management (Resend webhook events + suppression list) ---


@router.get('/admin/email/stats')
async def email_stats(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=7, ge=1, le=90),
):
    """Aggregate email-event counts for the dashboard overview cards.

    Returns counts by event type over the last N days, the current
    suppression-list size, and a breakdown of suppression reasons.
    """
    _verify_admin(request, x_admin_key)

    cursor = await db.execute(
        '''SELECT event_type, COUNT(*) as count
           FROM email_events
           WHERE received_at >= ?
           GROUP BY event_type
           ORDER BY count DESC''',
        (_window_bound(days),),
    )
    by_type = {r['event_type']: r['count'] for r in await cursor.fetchall()}

    cursor = await db.execute(
        '''SELECT COUNT(*) as count, MIN(received_at) as oldest, MAX(received_at) as newest
           FROM email_events
           WHERE received_at >= ?''',
        (_window_bound(days),),
    )
    activity = (await cursor.fetchone()) or {}

    cursor = await db.execute(
        '''SELECT reason, COUNT(*) as count
           FROM email_suppression
           GROUP BY reason
           ORDER BY count DESC'''
    )
    by_reason = {r['reason']: r['count'] for r in await cursor.fetchall()}

    cursor = await db.execute('SELECT COUNT(*) as c FROM email_suppression')
    suppression_count = (await cursor.fetchone())['c']

    cursor = await db.execute(
        '''SELECT COUNT(*) as c FROM email_events
           WHERE event_type = 'email.bounced'
             AND bounce_type = 'hard'
             AND received_at >= ?''',
        (_window_bound(days),),
    )
    hard_bounces = (await cursor.fetchone())['c']

    cursor = await db.execute(
        '''SELECT COUNT(*) as c FROM email_events
           WHERE event_type = 'email.complained'
             AND received_at >= ?''',
        (_window_bound(days),),
    )
    complaints = (await cursor.fetchone())['c']

    total_events = sum(by_type.values())

    # Webhook health: is the signing secret reachable, and how long
    # since the last successful inbound event? Surfaces "we silently
    # stopped receiving events" — e.g. dashboard secret rotated but
    # SM not updated → 401 storm → no rows added → counters look
    # normal until you check this field.
    from app.secrets import get_secret as _get_secret
    webhook_secret_configured = bool(
        _get_secret("resend-webhook-secret", env_var="CZ_RESEND_WEBHOOK_SECRET")
    )
    cursor = await db.execute(
        "SELECT MAX(received_at) as last FROM email_events",
    )
    row = await cursor.fetchone()
    last_event_at = row["last"] if row else None

    return {
        'days': days,
        'total_events': total_events,
        'by_type': by_type,
        'hard_bounces': hard_bounces,
        'complaints': complaints,
        'suppression_count': suppression_count,
        'suppression_by_reason': by_reason,
        'oldest_event': activity['oldest'] if activity else None,
        'newest_event': activity['newest'] if activity else None,
        'webhook': {
            'signing_secret_configured': webhook_secret_configured,
            'last_event_received_at': last_event_at,
        },
    }


@router.get('/admin/email/events')
async def email_events_list(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=7, ge=1, le=90),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    event_type: str | None = Query(default=None),
    recipient: str | None = Query(default=None),
):
    """Paginated email-event log, filterable by type and recipient."""
    _verify_admin(request, x_admin_key)

    where = ['received_at >= ?']
    params: list = [_window_bound(days)]
    if event_type:
        where.append('event_type = ?')
        params.append(event_type)
    if recipient:
        where.append('recipient = ?')
        params.append(recipient.strip().lower())

    where_sql = ' AND '.join(where)

    cursor = await db.execute(
        f'''SELECT id, event_type, recipient, email_id, bounce_type, received_at
            FROM email_events
            WHERE {where_sql}
            ORDER BY received_at DESC
            LIMIT ? OFFSET ?''',
        params + [limit, offset],
    )
    events = [dict(r) for r in await cursor.fetchall()]

    cursor = await db.execute(
        f'SELECT COUNT(*) as c FROM email_events WHERE {where_sql}',
        params,
    )
    total = (await cursor.fetchone())['c']

    return {'events': events, 'total': total, 'limit': limit, 'offset': offset}


@router.get('/admin/email/suppression')
async def email_suppression_list(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
):
    """Active suppression list (recipients we will never send to)."""
    _verify_admin(request, x_admin_key)

    cursor = await db.execute(
        '''SELECT recipient, reason, source_event_id, suppressed_at
           FROM email_suppression
           ORDER BY suppressed_at DESC
           LIMIT ? OFFSET ?''',
        (limit, offset),
    )
    rows = [dict(r) for r in await cursor.fetchall()]

    cursor = await db.execute('SELECT COUNT(*) as c FROM email_suppression')
    total = (await cursor.fetchone())['c']

    return {'suppression': rows, 'total': total, 'limit': limit, 'offset': offset}



# ---------------------------------------------------------------------------
# Critical-failure alert administration
#
# Recipients CRUD + incident history + test-send. The detection +
# email dispatch live in app/services/alerting.py; this surface is
# purely operator-facing.
# ---------------------------------------------------------------------------


class AlertRecipientRequest(BaseModel):
    """Create or update an alert recipient.

    `email` is required on create, optional on update (PATCH-style).
    `categories` is a list of category tokens from
    `alerting.KNOWN_CATEGORIES`. Empty or null = receive every category.
    """
    email: str | None = None
    display_name: str | None = None
    active: bool | None = None
    categories: list[str] | None = None


class AlertTestSendRequest(BaseModel):
    """Force a test alert send to every active recipient. Used by the
    dashboard to verify deliverability after adding a new address."""
    category: str = "cq_unreachable"
    subject: str = "test-send"
    note: str | None = None


@router.get("/admin/alerts/categories")
async def list_alert_categories(
    request: Request,
    x_admin_key: str = Header(...),
):
    """Stable category catalog. Dashboard renders the subscription
    picker against this; clients shouldn't hardcode the list."""
    _verify_admin(request, x_admin_key)
    from app.services.alerting import KNOWN_CATEGORIES
    return {
        "categories": [
            {"id": k, "label": v["label"], "description": v["description"]}
            for k, v in KNOWN_CATEGORIES.items()
        ],
    }


@router.get("/admin/alerts/recipients")
async def list_alert_recipients(
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """All recipients, active and inactive. UI distinguishes by the
    `active` column."""
    _verify_admin(request, x_admin_key)
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(
        "SELECT id, email, display_name, active, categories, "
        "       created_at, updated_at "
        "FROM alert_recipients ORDER BY email"
    )
    rows = []
    for row in await cursor.fetchall():
        d = dict(row)
        d["active"] = bool(d["active"])
        try:
            d["categories"] = json.loads(d["categories"]) if d["categories"] else []
        except (json.JSONDecodeError, TypeError):
            d["categories"] = []
        rows.append(d)
    return {"recipients": rows}


@router.post("/admin/alerts/recipients")
async def create_alert_recipient(
    body: AlertRecipientRequest,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Add a recipient. Email is required, must be unique. Categories
    list is optional — empty/missing = subscribed to everything."""
    _verify_admin(request, x_admin_key)
    if not body.email or "@" not in body.email:
        raise HTTPException(status_code=400, detail="valid email required")

    import uuid
    from app.services.alerting import KNOWN_CATEGORIES

    if body.categories:
        bad = [c for c in body.categories if c not in KNOWN_CATEGORIES]
        if bad:
            raise HTTPException(
                status_code=400,
                detail=f"unknown categories: {bad} (known: {list(KNOWN_CATEGORIES)})",
            )

    now = datetime.now(timezone.utc).isoformat()
    rid = str(uuid.uuid4())
    try:
        await db.execute(
            "INSERT INTO alert_recipients "
            "(id, email, display_name, active, categories, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                rid,
                body.email.lower().strip(),
                body.display_name,
                1 if body.active is None else (1 if body.active else 0),
                json.dumps(body.categories) if body.categories else None,
                now, now,
            ),
        )
        await db.commit()
    except aiosqlite.IntegrityError:
        raise HTTPException(status_code=409, detail="email already registered")

    return {"id": rid, "email": body.email.lower().strip()}


@router.patch("/admin/alerts/recipients/{recipient_id}")
async def update_alert_recipient(
    recipient_id: str,
    body: AlertRecipientRequest,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Patch a recipient. Only the fields present in the body are
    updated. Toggling `active=false` keeps the row but stops alerts."""
    _verify_admin(request, x_admin_key)
    from app.services.alerting import KNOWN_CATEGORIES

    if body.categories is not None and body.categories:
        bad = [c for c in body.categories if c not in KNOWN_CATEGORIES]
        if bad:
            raise HTTPException(
                status_code=400,
                detail=f"unknown categories: {bad}",
            )

    db.row_factory = aiosqlite.Row
    cursor = await db.execute(
        "SELECT id FROM alert_recipients WHERE id = ?", (recipient_id,),
    )
    if await cursor.fetchone() is None:
        raise HTTPException(status_code=404, detail="recipient not found")

    sets: list[str] = []
    args: list = []
    if body.email is not None:
        sets.append("email = ?")
        args.append(body.email.lower().strip())
    if body.display_name is not None:
        sets.append("display_name = ?")
        args.append(body.display_name)
    if body.active is not None:
        sets.append("active = ?")
        args.append(1 if body.active else 0)
    if body.categories is not None:
        sets.append("categories = ?")
        args.append(json.dumps(body.categories) if body.categories else None)

    if not sets:
        return {"id": recipient_id, "updated": False}

    sets.append("updated_at = ?")
    args.append(datetime.now(timezone.utc).isoformat())
    args.append(recipient_id)

    try:
        await db.execute(
            f"UPDATE alert_recipients SET {', '.join(sets)} WHERE id = ?",
            tuple(args),
        )
        await db.commit()
    except aiosqlite.IntegrityError:
        raise HTTPException(status_code=409, detail="email already in use")

    return {"id": recipient_id, "updated": True}


@router.delete("/admin/alerts/recipients/{recipient_id}")
async def delete_alert_recipient(
    recipient_id: str,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    _verify_admin(request, x_admin_key)
    cursor = await db.execute(
        "DELETE FROM alert_recipients WHERE id = ?", (recipient_id,),
    )
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="recipient not found")
    await db.commit()
    return {"id": recipient_id, "deleted": True}


@router.get("/admin/alerts/incidents")
async def list_alert_incidents(
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=500),
):
    """Recent incidents (open + resolved). Newest first. Used by the
    dashboard's history panel."""
    _verify_admin(request, x_admin_key)
    from app.services.alerting import list_incidents
    rows = await list_incidents(db, limit=limit)
    return {"incidents": rows}


@router.post("/admin/alerts/test-send")
async def test_send_alert(
    body: AlertTestSendRequest,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Fire a synthetic incident under the chosen category so all
    subscribed-active recipients receive an email. Useful after
    adding a new address to confirm deliverability + Resend DKIM
    setup. The synthetic incident lands in the history list and
    auto-resolves like any other."""
    _verify_admin(request, x_admin_key)
    from app.services.alerting import report_incident, KNOWN_CATEGORIES
    if body.category not in KNOWN_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown category: {body.category}",
        )

    settings = request.app.state.settings
    result = await report_incident(
        db,
        category=body.category,
        subject=f"test-send/{body.subject}",
        details={
            "test_send": True,
            "note": body.note or "Manual deliverability check from admin dashboard.",
            "triggered_at": datetime.now(timezone.utc).isoformat(),
        },
        from_addr=settings.alert_email_from,
    )
    return {
        "incident_id": result.incident_id,
        "is_new": result.is_new,
        "emailed_to": result.emailed_to,
        "suppressed_reason": result.suppressed_reason,
    }


# --- Cert pin manifest (admin) ---------------------------------------------
# Proposal: /Users/scottguida/ShoulderSurf/docs/CERT_PINNING_PROPOSAL.md
# Service: app/services/cert_pin_signing.py
# Public read endpoint: GET /v1/config/cert-pins (in app/routers/cert_pins.py).

class PublishCertPinsRequest(BaseModel):
    pins: list[str]
    days_valid: int = 60


@router.get("/admin/cert-pins/current")
async def admin_cert_pins_current(
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Show the most-recent signed manifest plus the public key so the
    operator can hand the public key to SS for baking into iOS. Also
    runs a round-trip signature verification as a sanity check — if it
    returns verified=false the signing key the server holds doesn't
    match the manifest in the DB (key rotation got out of sync).
    """
    _verify_admin(request, x_admin_key)
    from app.services.cert_pin_signing import (
        get_public_key_b64, latest_manifest, verify_signature,
    )
    settings = request.app.state.settings
    pub_b64 = get_public_key_b64(settings)
    manifest = await latest_manifest(db)
    verified = (
        verify_signature(pub_b64, manifest)
        if (pub_b64 and manifest) else None
    )
    return {
        "signing_configured": pub_b64 is not None,
        "public_key_b64": pub_b64,
        "manifest": manifest,
        "verified": verified,
    }


@router.get("/admin/provider-health/status")
async def admin_provider_health_status(
    request: Request,
    x_admin_key: str = Header(...),
):
    """Most recent probe result per provider. Backs the dashboard tile.
    Cache lives in app/services/provider_health._last_check (process
    memory; first tick after restart populates it ~10s in)."""
    _verify_admin(request, x_admin_key)
    from app.services.provider_health import get_last_check
    checks = get_last_check()
    return {
        "providers": {name: r.to_dict() for name, r in checks.items()},
        "interval_seconds": request.app.state.settings.provider_health_check_interval_seconds,
    }


@router.get("/admin/cert-pins/status")
async def admin_cert_pins_status(
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Banner data for the dashboard. Read-only, no side effects.
    Returned shape is consumed by app/static/admin.html."""
    _verify_admin(request, x_admin_key)
    from app.services.cert_pin_auto_republish import (
        compute_status, get_last_check,
    )
    from app.services.cert_pin_signing import latest_manifest
    settings = request.app.state.settings
    signing_configured = bool((settings.cert_pin_signing_key_raw_b64 or "").strip())
    current = await latest_manifest(db)
    return compute_status(
        signing_configured=signing_configured,
        current=current,
        last_check=get_last_check(),
    )


@router.post("/admin/cert-pins/publish")
async def admin_cert_pins_publish(
    body: PublishCertPinsRequest,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Sign and persist a new pin manifest with monotonically increasing
    version. Returns the wire-shape dict served at /v1/config/cert-pins.

    Pin format is whatever iOS expects — currently base64 SPKI SHA-256
    hashes — but this endpoint stores them as opaque strings so the wire
    format can evolve without a server change.
    """
    _verify_admin(request, x_admin_key)
    from app.services.cert_pin_signing import publish_manifest, CertPinSigningError
    suffix = (x_admin_key or "")[-6:]
    try:
        manifest = await publish_manifest(
            db, request.app.state.settings,
            pins=body.pins, days_valid=body.days_valid,
            admin_key_suffix=suffix,
        )
    except CertPinSigningError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return manifest


# --- Promo Campaign Management (#promo, slice 1) ---
#
# CRUD for server-decided promo campaigns. GP is the brains: these rows are the
# authored campaigns the decision engine reads (targeting/frequency/schedule are
# GP-internal; `variants` carry the SS-facing render payload). The Campaigns
# dashboard tab drives these endpoints. The decision engine + event ingestion +
# analytics are separate slices.

_CAMPAIGN_STATUSES = {"draft", "active", "paused", "archived"}
_CAMPAIGN_JSON_COLS = ("targeting", "frequency", "placements", "variants")
# Locked allowlist of CTA action targets a native variant may author. The
# client allowlists the same set and ignores anything else, so an unknown type
# in a payload can't make the app open something it shouldn't. "none" =
# display-only. Purchases (storekit_offer/paywall) resolve through StoreKit on
# device; prices and purchase tokens never ride in the payload.
_CTA_ACTION_TYPES = {"appstore", "storekit_offer", "paywall", "url", "deeplink", "none"}
# Plans a paywall CTA may feature (action.plan). Absent => default paywall, no
# featured plan. Matches the paid subscription tiers.
_PAYWALL_PLANS = {"plus", "pro"}
# The whole placement vocabulary, confirmed by SS 2026-08-05. Each id is a
# render host they have to build, so an unknown one is not a new moment, it
# is a typo that authors clean and then never appears. Reject at authoring
# time: a silently dark campaign is indistinguishable from a flat result.
# `launch` and `feature_locked` are built; the other three are reserved
# names they will build when a campaign needs one.
#
# `n400_complete` belongs to N-400 Helper, not SS (Scott, 2026-10-09): the
# moment the applicant's N-400 is built complete, where the I-765 Helper
# card shows. The N-400 client (build 154) requires this exact string echoed
# back on resolve and stays dark otherwise.
# `i765_complete` is its mirror in I-765 Helper, where the N-400 card shows.
# `n400_share` (the share card on the Form screen) and `n400_home_forms` (the
# Other forms section on Home) are N-400 Helper's too (2026-10-13). The share
# campaign shipped seeded at boot without its id here, so the dashboard's
# Save rejected it and Scott could not pause or edit a live campaign.
# `i765_share` and `i765_home_forms` are I-765 Helper's mirrors (2026-10-18),
# added in the same change that seeds them, so that Save works from day one.
_PLACEMENTS = {"launch", "feature_locked", "post_meeting", "paywall", "settings",
               "n400_complete", "i765_complete", "n400_share", "n400_home_forms",
               "i765_share", "i765_home_forms"}
# Per-app allowlist of campaign-authorable deeplink targets. The client
# allowlists the same routes; GP only authors what it will accept. SS provided
# (2026-06-26): shouldersurf://record only — meeting/<uuid> and project/<uuid>
# exist but take the user's own on-device id, so they're not broadcast-authorable.
# TR routes TBD (they'll send when they add any).
_DEEPLINK_ALLOWLIST: dict[str, set[str]] = {
    "shouldersurf": {"shouldersurf://record"},
}


class CampaignBody(BaseModel):
    id: str                                   # marketer-set slug, e.g. tr_crosspromo_2026_07
    name: str
    app_id: str                               # which app (X-App-ID) it targets
    status: str = "draft"
    starts_at: str | None = None
    expires_at: str | None = None
    priority: int = 0
    mutual_exclusion_group: str | None = None
    targeting: dict = {}
    frequency: dict = {}
    placements: list = []
    variants: list = []


def _campaign_from_row(row) -> dict:
    """DB row -> API object, parsing the JSON columns back to structures."""
    d = dict(row)
    for col in _CAMPAIGN_JSON_COLS:
        raw = d.get(col)
        try:
            d[col] = json.loads(raw) if raw else ({} if col in ("targeting", "frequency") else [])
        except (json.JSONDecodeError, TypeError):
            d[col] = {} if col in ("targeting", "frequency") else []
    return d


@router.get("/admin/campaigns")
async def list_campaigns(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    app: str | None = Query(default=None),
):
    """List all promo campaigns (newest first), optionally scoped to an app."""
    _verify_admin(request, x_admin_key)
    where, params = "", ()
    _apps = _apps_from_filter(app)
    if _apps:
        where = f" WHERE app_id IN ({', '.join('?' * len(_apps))})"
        params = _apps
    cur = await db.execute(
        f"SELECT * FROM promo_campaigns{where} ORDER BY updated_at DESC", params
    )
    rows = await cur.fetchall()
    return {"campaigns": [_campaign_from_row(r) for r in rows]}


@router.get("/admin/campaign/{campaign_id}")
async def get_campaign(
    campaign_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    _verify_admin(request, x_admin_key)
    cur = await db.execute("SELECT * FROM promo_campaigns WHERE id = ?", (campaign_id,))
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Campaign '{campaign_id}' not found")
    return _campaign_from_row(row)


def _validate_campaign(body: CampaignBody) -> None:
    if body.status not in _CAMPAIGN_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {sorted(_CAMPAIGN_STATUSES)}")
    # Variant weights, when present, should sum to 100 (soft check, allowed for draft).
    weights = [v.get("weight", 0) for v in body.variants if isinstance(v, dict)]
    if body.status == "active" and weights and sum(weights) != 100:
        raise HTTPException(status_code=400, detail=f"active campaign variant weights must sum to 100 (got {sum(weights)})")
    # Geo targeting shape: countries/regions/cities are lists; min_audience (the
    # privacy floor raise) is a non-negative int. Reject malformed so a campaign
    # can't ship a geo block the decision engine silently ignores.
    geo = body.targeting.get("geo")
    if geo is not None:
        if not isinstance(geo, dict):
            raise HTTPException(status_code=400, detail="targeting.geo must be an object")
        for k in ("countries", "regions", "cities"):
            if k in geo and not isinstance(geo[k], list):
                raise HTTPException(status_code=400, detail=f"targeting.geo.{k} must be a list")
    min_aud = body.targeting.get("min_audience")
    if min_aud is not None and (not isinstance(min_aud, int) or isinstance(min_aud, bool) or min_aud < 0):
        raise HTTPException(status_code=400, detail="targeting.min_audience must be a non-negative integer")
    # Placement entries. resolve honours these as of 2026-08-04, so a
    # malformed one is no longer inert: it means the campaign never appears
    # and nothing says why. A gate placement may name the feature it belongs
    # to; without one it serves at any gate.
    for e in body.placements:
        if not isinstance(e, dict) or not isinstance(e.get("placement"), str) or not e["placement"]:
            raise HTTPException(status_code=400, detail="each placement entry needs a non-empty placement string")
        if e["placement"] not in _PLACEMENTS:
            raise HTTPException(
                status_code=400,
                detail=f"placement must be one of {sorted(_PLACEMENTS)} (got {e['placement']!r})")
        if "feature" in e and (not isinstance(e["feature"], str) or not e["feature"]):
            raise HTTPException(status_code=400, detail="placement feature must be a non-empty string when present")
        if "priority" in e and (not isinstance(e["priority"], int) or isinstance(e["priority"], bool)):
            raise HTTPException(status_code=400, detail="placement priority must be an integer when present")
    # Each native CTA must declare an action.type from the locked allowlist
    # (incl. "none"); reject unknown so a payload can't ship a target the client
    # won't render. Optional per-CTA cta_id is the link-attribution key echoed
    # back on promo_click (promo_events.cta_id).
    for v in body.variants:
        if not isinstance(v, dict):
            continue
        # Capability gate: min_app_version (when present) must be a version string
        # like "1.6.0". resolve withholds the variant from clients below it, so
        # token/storekit cards only reach builds that can render them.
        mav = v.get("min_app_version")
        if mav is not None:
            parts = str(mav).split(".")
            if not (1 <= len(parts) <= 3 and all(p.isdigit() for p in parts)):
                raise HTTPException(status_code=400, detail="variant min_app_version must be a version string like 1.6.0")
        # Native render variants carry a versioned, additive native block. Reject
        # malformed so GP only authors what the client can render (same posture as
        # the deeplink allowlist).
        if v.get("render") == "native":
            nat = v.get("native")
            if not isinstance(nat, dict):
                raise HTTPException(status_code=400, detail="native render variant must carry a native block")
            if nat.get("schema_version") != 1:
                raise HTTPException(status_code=400, detail="native.schema_version must be 1")
            if not nat.get("title") or not isinstance(nat.get("title"), str):
                raise HTTPException(status_code=400, detail="native.title is required and must be a string")
            if nat.get("body") is not None and not isinstance(nat.get("body"), str):
                raise HTTPException(status_code=400, detail="native.body must be a string")
            media = nat.get("media")
            if media is not None:
                url = media.get("url") if isinstance(media, dict) else None
                if not isinstance(media, dict) or media.get("type") != "image":
                    raise HTTPException(status_code=400, detail="native.media.type must be 'image'")
                if not isinstance(url, str) or not url.startswith("https://"):
                    raise HTTPException(status_code=400, detail="native.media.url must be https")
        # Per-locale content overrides (partial native blocks). Validate the
        # shape and every override's CTAs against the same allowlist as the
        # base block — a locale variant must not smuggle an unknown action.
        locs = v.get("content_locales")
        if locs is not None:
            if not isinstance(locs, dict) or not all(
                    isinstance(k, str) and isinstance(o, dict) for k, o in locs.items()):
                raise HTTPException(
                    status_code=400,
                    detail="variant content_locales must map locale tags to override objects")
            for o in locs.values():
                if "title" in o and (not o["title"] or not isinstance(o["title"], str)):
                    raise HTTPException(status_code=400, detail="content_locales title must be a non-empty string")
                if "body" in o and o["body"] is not None and not isinstance(o["body"], str):
                    raise HTTPException(status_code=400, detail="content_locales body must be a string")
                # An html variant localizes by swapping the page; resolve
                # serves this url verbatim, and the clients only render https.
                if "html_url" in o and not (isinstance(o["html_url"], str)
                                            and o["html_url"].startswith("https://")):
                    raise HTTPException(status_code=400, detail="content_locales html_url must be an https url")
        _cta_sources = [(v.get("native") or {}).get("ctas") or []]
        for o in (locs or {}).values():
            _cta_sources.append(o.get("ctas") or [])
        for cta in [c for src_ in _cta_sources for c in src_]:
            if not isinstance(cta, dict):
                continue
            atype = (cta.get("action") or {}).get("type")
            if atype not in _CTA_ACTION_TYPES:
                raise HTTPException(
                    status_code=400,
                    detail=f"cta action.type must be one of {sorted(_CTA_ACTION_TYPES)} (got {atype!r})",
                )
            if atype == "deeplink":
                allowed = _DEEPLINK_ALLOWLIST.get(body.app_id, set())
                value = (cta.get("action") or {}).get("value")
                if value not in allowed:
                    raise HTTPException(
                        status_code=400,
                        detail=f"deeplink {value!r} not in {body.app_id} allowlist {sorted(allowed)}",
                    )
            if atype == "storekit_offer":
                # A one-time-use offer code is ONE redemption. A CTA that
                # carries a hardcoded `value` therefore hands the SAME code
                # to every person who sees the card, and the second person
                # to tap it gets a code Apple has already burned.
                #
                # That is not hypothetical. On 2026-08-29 a friend-code card
                # shipped carrying the exact code sitting in an earlier
                # campaign's CTA, already redeemed in July. GP has had a
                # reserve-once dispense pool for this since #310 and every
                # live CTA bypassed it, because nothing here ever asked.
                #
                # So: a storekit_offer CTA must either be DISPENSABLE
                # (offer_id + environment, so promo resolve draws a code
                # reserved to that actor) or say out loud that it is
                # deliberately sharing one code. The dangerous case stays
                # available and stops being the ACCIDENTAL one.
                act = cta.get("action") or {}
                dispensable = bool(act.get("offer_id")) and bool(act.get("environment"))
                if dispensable and act.get("value"):
                    raise HTTPException(
                        status_code=400,
                        detail="storekit_offer cta has offer_id AND a hardcoded "
                               "value; resolve overwrites value from the pool, so "
                               "the authored code would silently never be used",
                    )
                if not dispensable and not act.get("shared_code"):
                    raise HTTPException(
                        status_code=400,
                        detail="storekit_offer cta needs offer_id + environment to "
                               "dispense a per-user code from the pool, or "
                               "shared_code: true to acknowledge that every "
                               "recipient gets the SAME one-time-use code and only "
                               "the first tap can redeem it",
                    )
                if not dispensable and not act.get("value"):
                    raise HTTPException(
                        status_code=400,
                        detail="storekit_offer cta with shared_code needs a value",
                    )

            if atype == "paywall":
                # value = optional placement id (string); absent => default paywall.
                # plan = optional featured plan; client highlights plus|pro.
                pv = (cta.get("action") or {}).get("value")
                if pv is not None and not isinstance(pv, str):
                    raise HTTPException(status_code=400, detail="paywall action.value must be a placement-id string when present")
                plan = (cta.get("action") or {}).get("plan")
                if plan is not None and plan not in _PAYWALL_PLANS:
                    raise HTTPException(status_code=400, detail=f"paywall action.plan must be one of {sorted(_PAYWALL_PLANS)} when present")
            cid = cta.get("cta_id")
            if cid is not None and not isinstance(cid, str):
                raise HTTPException(status_code=400, detail="cta_id must be a string when present")
            # Every native CTA needs button text. GP owns the wording (title,
            # body, and the CTA label), and a label-less CTA would render an
            # empty button. Served verbatim; the client reads native.ctas[].label.
            label = cta.get("label")
            if not label or not isinstance(label, str):
                raise HTTPException(status_code=400, detail="cta label is required and must be a non-empty string")



async def _enforce_geo_floor_on_activation(db, body: CampaignBody) -> None:
    """#318 §9: a geo-targeted campaign may only go ACTIVE when its matched geo
    segment meets the enforced min-audience floor (25, raisable via
    targeting.min_audience). Draft/paused saves are allowed regardless so a
    campaign can be authored ahead of audience growth; resolve enforces the
    same floor continuously as defense in depth."""
    if body.status != "active":
        return
    from app.routers.promo import GEO_MIN_AUDIENCE_FLOOR, _geo_audience, _geo_constraint, _geo_floor

    countries, regions, cities = _geo_constraint(body.targeting)
    if not (countries or regions or cities):
        return
    floor = _geo_floor(body.targeting)
    audience = await _geo_audience(db, countries, regions, cities)
    if audience < floor:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Geo-targeted campaign cannot activate: matched audience is "
                f"{audience} devices, below the privacy floor of {floor} "
                f"(enforced minimum {GEO_MIN_AUDIENCE_FLOOR}). Broaden the geo "
                f"constraint or save as draft/paused until the segment grows."
            ),
        )

@router.post("/admin/campaigns")
async def create_campaign(
    body: CampaignBody,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Create a campaign. id is the marketer-set slug and must be unique."""
    _verify_admin(request, x_admin_key)
    _validate_campaign(body)
    await _enforce_geo_floor_on_activation(db, body)
    existing = await (await db.execute("SELECT 1 FROM promo_campaigns WHERE id = ?", (body.id,))).fetchone()
    if existing:
        raise HTTPException(status_code=409, detail=f"Campaign '{body.id}' already exists")
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        """INSERT INTO promo_campaigns
           (id, name, status, app_id, starts_at, expires_at, priority, mutual_exclusion_group,
            targeting, frequency, placements, variants, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (body.id, body.name, body.status, body.app_id, body.starts_at, body.expires_at,
         body.priority, body.mutual_exclusion_group,
         json.dumps(body.targeting), json.dumps(body.frequency),
         json.dumps(body.placements), json.dumps(body.variants), now, now),
    )
    await db.commit()
    return {"status": "created", "id": body.id}


@router.put("/admin/campaign/{campaign_id}")
async def update_campaign(
    campaign_id: str,
    body: CampaignBody,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Full update of an existing campaign (preserves created_at)."""
    _verify_admin(request, x_admin_key)
    _validate_campaign(body)
    await _enforce_geo_floor_on_activation(db, body)
    row = await (await db.execute("SELECT created_at FROM promo_campaigns WHERE id = ?", (campaign_id,))).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Campaign '{campaign_id}' not found")
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        """UPDATE promo_campaigns SET name=?, status=?, app_id=?, starts_at=?, expires_at=?,
           priority=?, mutual_exclusion_group=?, targeting=?, frequency=?, placements=?,
           variants=?, updated_at=? WHERE id=?""",
        (body.name, body.status, body.app_id, body.starts_at, body.expires_at, body.priority,
         body.mutual_exclusion_group, json.dumps(body.targeting), json.dumps(body.frequency),
         json.dumps(body.placements), json.dumps(body.variants), now, campaign_id),
    )
    await db.commit()
    return {"status": "updated", "id": campaign_id}


@router.delete("/admin/campaign/{campaign_id}")
async def delete_campaign(
    campaign_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    _verify_admin(request, x_admin_key)
    cur = await db.execute("DELETE FROM promo_campaigns WHERE id = ?", (campaign_id,))
    await db.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail=f"Campaign '{campaign_id}' not found")
    return {"status": "deleted", "id": campaign_id}


@router.get("/admin/campaign/{campaign_id}/report")
async def campaign_report(
    campaign_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Promo funnel for one campaign from promo_events: impressions, clicks
    (with per-CTA breakdown), dismisses, converts, CTR. Stand-in for the
    dashboard reporting slice — lets us read live results before that's built."""
    _verify_admin(request, x_admin_key)
    cur = await db.execute(
        "SELECT event_type, COUNT(*) AS n FROM promo_events WHERE campaign_id = ? GROUP BY event_type",
        (campaign_id,),
    )
    counts = {r["event_type"]: r["n"] for r in await cur.fetchall()}
    cur = await db.execute(
        "SELECT COALESCE(cta_id, '(none)') AS cta, COUNT(*) AS n FROM promo_events "
        "WHERE campaign_id = ? AND event_type = 'click' GROUP BY cta ORDER BY n DESC",
        (campaign_id,),
    )
    clicks_by_cta = {r["cta"]: r["n"] for r in await cur.fetchall()}
    impressions = counts.get("impression", 0)
    clicks = counts.get("click", 0)
    cur = await db.execute(
        "SELECT COUNT(DISTINCT device_id) AS n FROM promo_events WHERE campaign_id = ?",
        (campaign_id,),
    )
    reach = (await cur.fetchone())["n"]
    return {
        "campaign_id": campaign_id,
        "reach_devices": reach,
        "impressions": impressions,
        "clicks": clicks,
        "dismisses": counts.get("dismiss", 0),
        "converts": counts.get("convert", 0),
        "ctr": round(clicks / impressions, 4) if impressions else None,
        "clicks_by_cta": clicks_by_cta,
    }


@router.get("/admin/campaign/{campaign_id}/events")
async def campaign_events(
    campaign_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    limit: int = Query(default=100, ge=1, le=500),
):
    """Raw interaction timeline for one campaign: each impression/click/dismiss/
    convert with its device, user, what was clicked (cta_id), and dwell
    (visible_ms). Newest first. Enriched with readable user (email/tier) and
    device (marketing name + locale), reusing the Users-tab pattern. Powers the
    dashboard Activity view."""
    _verify_admin(request, x_admin_key)
    from app.services.device_models import to_marketing_name

    cur = await db.execute(
        "SELECT created_at, device_id, user_id, event_type, cta_id, visible_ms "
        "FROM promo_events WHERE campaign_id = ? ORDER BY created_at DESC LIMIT ?",
        (campaign_id, limit),
    )
    rows = [dict(r) for r in await cur.fetchall()]

    # Batch-resolve the opaque ids to readable info (2 queries, not N).
    user_ids = sorted({r["user_id"] for r in rows if r["user_id"]})
    device_ids = sorted({r["device_id"] for r in rows if r["device_id"]})
    users: dict[str, dict] = {}
    if user_ids:
        ph = ",".join("?" * len(user_ids))
        for u in await (await db.execute(
            f"SELECT id, email, display_name, tier FROM users WHERE id IN ({ph})", user_ids
        )).fetchall():
            users[u["id"]] = {"email": u["email"], "name": u["display_name"], "tier": u["tier"]}
    devices: dict[str, dict] = {}
    if device_ids:
        ph = ",".join("?" * len(device_ids))
        # Latest non-null device_model / app_locale per device (newest first, fill once).
        for t in await (await db.execute(
            f"SELECT device_id, device_model, app_locale FROM telemetry_events "
            f"WHERE device_id IN ({ph}) AND (device_model IS NOT NULL OR app_locale IS NOT NULL) "
            f"ORDER BY received_at DESC", device_ids
        )).fetchall():
            d = devices.setdefault(t["device_id"], {"device_model": None, "app_locale": None})
            if d["device_model"] is None and t["device_model"]:
                d["device_model"] = t["device_model"]
            if d["app_locale"] is None and t["app_locale"]:
                d["app_locale"] = t["app_locale"]

    # Inferred click dwell (Scott 2026-07-27): when a click arrives without
    # visible_ms (clients only started attaching it to clicks late), derive
    # time-to-click from the same device's most recent PRIOR impression on
    # this campaign — semantically identical to what the client measures
    # (SS: click visible_ms = time-to-click; only dismiss = total dwell).
    # Marked dwell_inferred so the UI can render it as approximate.
    def _iso_ms(s: str) -> float | None:
        try:
            return datetime.fromisoformat(s).timestamp() * 1000
        except (ValueError, TypeError):
            return None

    for r in rows:
        if r["event_type"] != "click" or r["visible_ms"] is not None:
            continue
        click_ms = _iso_ms(r["created_at"])
        if click_ms is None:
            continue
        imp = await (await db.execute(
            "SELECT created_at FROM promo_events "
            "WHERE campaign_id = ? AND device_id = ? AND event_type = 'impression' "
            "AND created_at < ? ORDER BY created_at DESC LIMIT 1",
            (campaign_id, r["device_id"], r["created_at"]),
        )).fetchone()
        imp_ms = _iso_ms(imp["created_at"]) if imp else None
        if imp_ms is not None and click_ms >= imp_ms:
            r["visible_ms"] = int(click_ms - imp_ms)
            r["dwell_inferred"] = True

    out = []
    for r in rows:
        u = users.get(r["user_id"]) or {}
        dv = devices.get(r["device_id"]) or {}
        out.append({
            **r,
            "email": u.get("email"),
            "tier": u.get("tier"),
            "device": to_marketing_name(dv.get("device_model")),
            "locale": dv.get("app_locale"),
        })
    return {"campaign_id": campaign_id, "events": out}


# --- Subscription history / bookkeeping --------------------------------------

@router.get("/admin/subscriptions")
async def subscriptions_report(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    store: str | None = Query(default=None),
):
    """Bookkeeping report: top-line summary + month-by-month tier history.

    Built from the append-only subscription_events log (users.tier is only the
    current state). Powers the dashboard Subscriptions tab.

    `store` is the dashboard's store filter (comma-separated ids, empty =
    every store). It narrows `truth`, the per-subscription block. The other
    three are replayed from account tiers, which carry no store, so they stay
    every store; `store_scoped` names what the filter reached, so the page
    can say so instead of implying all four moved."""
    _verify_admin(request, x_admin_key)
    from app.services import subscriptions as subs
    from app.services.admin_stores import parse_store_filter
    stores = parse_store_filter(store)
    return {
        "store_filter": list(stores),
        "store_scoped": ["truth"],
        "summary": await subs.summary(db),
        "monthly": await subs.monthly_aggregates(db),
        "mrr_trend": await subs.mrr_trend(db),
        # 2026-09-10: what Apple actually said, per subscription. The tab's
        # headline reads THIS; summary/mrr_trend are list-price run-rates
        # that count trials and offers until they lapse.
        "truth": await subs.subscription_truth(db, stores),
    }


@router.get("/admin/subscriptions/events")
async def subscriptions_events(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    limit: int = Query(default=200, ge=1, le=1000),
    store: str | None = Query(default=None),
):
    """Newest subscription events across all users (enriched with email/tier).
    `store` narrows to the dashboard's store filter and is echoed back."""
    _verify_admin(request, x_admin_key)
    from app.services import subscriptions as subs
    from app.services.admin_stores import parse_store_filter
    stores = parse_store_filter(store)
    return {"events": await subs.recent_events(db, limit=limit, stores=stores),
            "store_filter": list(stores)}


@router.get("/admin/portfolio")
async def admin_portfolio(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=365),
    app: str | None = Query(default=None),
    store: str | None = Query(default=None),
):
    """Money in against AI cost, per app, for one window (2026-12-08).

    Read-only and built from the tables the other cards already read; see
    app/services/admin_portfolio.py for where each figure comes from and how
    a product is attributed to an app."""
    _verify_admin(request, x_admin_key)
    from app.routers.config import load_apps
    from app.services import unlocks as _unlocks
    from app.services.admin_portfolio import attribute_products, portfolio
    from app.services.admin_stores import parse_store_filter

    reg = load_apps()
    default_app = reg.get("default_app") or next(iter(reg.get("apps") or {}), "unknown")
    tier_products: set[str] = set()
    for t in request.app.state.tier_config.tiers.values():
        tier_products.update(v for v in t.all_product_ids.values() if v)
    product_apps = attribute_products(reg, default_app, tier_products, set(_unlocks.products()))
    from app.services.admin_portfolio import store_matrix
    from app.services.admin_stores import registry_stores
    body = await portfolio(db, days=days, apps_filter=_apps_from_filter(app),
                           stores=parse_store_filter(store), reg=reg,
                           default_app=default_app, product_apps=product_apps)
    # Additive (2026-12-08): apps by stores. Its columns ARE the stores, so
    # the store filter does not narrow it; the app filter does.
    body["matrix"] = await store_matrix(
        db, days=days, apps_filter=_apps_from_filter(app), reg=reg, product_apps=product_apps,
        store_ids=[s["id"] for s in registry_stores(reg) if s["apps"]], app_rows=body["apps"])
    return body


@router.get("/admin/digest")
async def admin_digest(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    since: str | None = Query(default=None, max_length=40),
    app: str | None = Query(default=None),
):
    """What changed since `since` (the reader's last visit), else in the
    last 24 hours, against the window of the same length before it
    (2026-12-08). Read-only; app/services/admin_digest.py says what each
    sentence counts."""
    _verify_admin(request, x_admin_key)
    from app.routers.config import load_apps
    from app.services import unlocks as _unlocks
    from app.services.admin_digest import digest
    from app.services.admin_portfolio import attribute_products

    parsed = None
    if since:
        try:
            parsed = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=422, detail="since must be an ISO 8601 time")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    reg = load_apps()
    default_app = reg.get("default_app") or next(iter(reg.get("apps") or {}), "unknown")
    tier_products: set[str] = set()
    for t in request.app.state.tier_config.tiers.values():
        tier_products.update(v for v in t.all_product_ids.values() if v)
    product_apps = attribute_products(reg, default_app, tier_products, set(_unlocks.products()))
    labels = {k: (v or {}).get("display_name") or (v or {}).get("label") or k
              for k, v in (reg.get("apps") or {}).items()}
    return await digest(db, now=datetime.now(timezone.utc), since=parsed,
                        apps_filter=_apps_from_filter(app), product_apps=product_apps, labels=labels)


@router.get("/admin/subscriptions/unlocks")
async def subscriptions_unlocks(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=365, ge=1, le=3650),
    store: str | None = Query(default=None),
):
    """One-time IAP unlock purchases (the purchases table), for the
    Subscriptions tab. See app/services/unlocks.py report(). `store` narrows
    to the dashboard's store filter and is echoed back."""
    _verify_admin(request, x_admin_key)
    from app.services import unlocks
    from app.services.admin_stores import parse_store_filter
    stores = parse_store_filter(store)
    out = await unlocks.report(db, days=days, stores=stores)
    out["store_filter"] = list(stores)
    return out


@router.get("/admin/subscriptions/apple-cloud-users")
async def subscriptions_apple_cloud_users(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=30, ge=1, le=30),
):
    """Who is on Apple Cloud, and who bought it and has not used it, for the
    Subscriptions tab. See app/services/unlocks.py apple_cloud_users()."""
    _verify_admin(request, x_admin_key)
    from app.services import unlocks
    return await unlocks.apple_cloud_users(db, days=days)


@router.get("/admin/subscriptions/return-visits")
async def subscriptions_return_visits(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=60, ge=7, le=180),
):
    """New Shoulder Surf users by signup week: did they come back for a second
    meeting on a later day within 72 hours? See app/services/return_visits.py."""
    _verify_admin(request, x_admin_key)
    from app.services import return_visits
    return await return_visits.report(db, days=days)


@router.get("/admin/subscriptions/cta-purchases")
async def subscriptions_cta_purchases(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    days: int = Query(default=90, ge=7, le=365),
):
    """Shoulder Surf trials and purchases that came right after a CTA tap, and
    the per-CTA funnel. See app/services/cta_purchases.py."""
    _verify_admin(request, x_admin_key)
    from app.services import cta_purchases
    return await cta_purchases.report(db, days=days)


@router.get("/admin/subscriptions/redemptions")
async def subscriptions_redemptions(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
    offer_id: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=1000),
):
    """Redemption attribution by ASC offer pool (SS emailed offer codes).

    The client sends offer_id (StoreKit transaction.offer.id) on
    /v1/verify-receipt; this answers "which accounts redeemed from which
    offer pool". Pass ?offer_id= to narrow the row list to one pool."""
    _verify_admin(request, x_admin_key)
    from app.services import subscriptions as subs
    return await subs.redemptions_by_offer(db, offer_id=offer_id, limit=limit)


@router.get("/admin/subscriptions/export.csv")
async def subscriptions_export_csv(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Month-by-month report as CSV for spreadsheets / accounting."""
    _verify_admin(request, x_admin_key)
    from app.services import subscriptions as subs
    months = await subs.monthly_aggregates(db)
    tiers = sorted({t for m in months for t in m["active_by_tier"]})
    header = ["month", *[f"active_{t}" for t in tiers], "active_total",
              "new_subscriptions", "churns", "gross_usd", "net_usd"]
    lines = [",".join(header)]
    for m in months:
        row = [m["month"], *[str(m["active_by_tier"].get(t, 0)) for t in tiers],
               str(m["active_total"]), str(m["new_subscriptions"]),
               str(m["churns"]), f"{m['gross_usd']:.2f}", f"{m['net_usd']:.2f}"]
        lines.append(",".join(row))
    return PlainTextResponse("\n".join(lines), media_type="text/csv")


@router.get("/admin/user/{user_id}/subscription")
async def user_subscription(
    user_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """One user's subscription state + full event timeline."""
    _verify_admin(request, x_admin_key)
    from app.services import subscriptions as subs
    urow = await (await db.execute(
        "SELECT id, email, tier, ever_subscribed, first_subscribed_at, "
        "original_transaction_id, is_trial FROM users WHERE id = ?", (user_id,),
    )).fetchone()
    if not urow:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found")
    return {
        "user": {
            "id": urow["id"], "email": urow["email"], "tier": urow["tier"],
            "ever_subscribed": bool(urow["ever_subscribed"]),
            "first_subscribed_at": urow["first_subscribed_at"],
            "is_trial": bool(urow["is_trial"]),
            "linked_to_apple": bool(urow["original_transaction_id"]),
        },
        "timeline": await subs.user_timeline(db, user_id),
    }


@router.post("/admin/subscriptions/refresh-status")
async def subscriptions_refresh_status(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Pull Apple's subscription status for every subscription GP knows,
    rebuild `subscription_status`, and backfill the money fields on events
    recorded before GP captured them. Read-only against Apple; writes only
    GP's own bookkeeping. {checked, updated, backfilled_events,
    missing_at_apple} or {skipped:'not_configured'}."""
    _verify_admin(request, x_admin_key)
    from app.services import subscriptions as subs
    return await subs.refresh_status_from_apple(db)


@router.post("/admin/subscriptions/reconcile")
async def subscriptions_reconcile(
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Trigger a reconciliation sweep against Apple's App Store Server API now.

    Returns {checked, fixed, fixes}. No-op ({skipped:'not_configured'}) until
    the App Store Server API key is provisioned."""
    _verify_admin(request, x_admin_key)
    from app.services import subscription_reconcile as recon
    return await recon.sweep(db)


class MintOfferCodesRequest(BaseModel):
    """Mint a batch of one-time-use codes against a configured offer."""
    offer_code_id: str
    number_of_codes: int = 10
    expiration_date: str  # ISO-8601 date "YYYY-MM-DD"


@router.post("/admin/offer-codes/mint")
async def mint_offer_codes(
    body: MintOfferCodesRequest, request: Request, x_admin_key: str = Header(...)
):
    """Mint one-time-use subscription offer codes via the App Store Connect API
    and return the redeemable code strings.

    `offer_code_id` is the configured `subscriptionOfferCodes` resource (set up
    once by hand in App Store Connect). 400 with a clear message until the
    Connect API key is provisioned. Apple requires 10-10000 codes per batch."""
    _verify_admin(request, x_admin_key)
    from app.services import offer_codes
    try:
        return await offer_codes.mint_and_fetch(
            body.offer_code_id, body.number_of_codes, body.expiration_date
        )
    except offer_codes.OfferCodeError as e:
        raise HTTPException(status_code=400, detail=str(e))


class LoadPoolRequest(BaseModel):
    """Load a minted (or sandbox) batch's codes into the dispense pool for an
    (offer_id, environment). Idempotent — re-loading the same batch is a no-op."""
    offer_id: str                        # ASC subscriptionOfferCodes id
    environment: str                     # sandbox|production
    batch_id: str                        # ASC one-time-use batch id to pull values from
    product_id: str | None = None
    # The batch's expiry ("YYYY-MM-DD"), when the caller knows it. Otherwise
    # GP reads it off the batch in App Store Connect (QA H3, 2026-12-08).
    expiration_date: str | None = None


@router.post("/admin/offer-codes/load-pool")
async def load_offer_code_pool(
    body: LoadPoolRequest,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Pull a batch's code strings from the Connect API and load them into the
    dispense pool as 'available'. Use after minting a production batch (or with
    the existing sandbox batch id) to stock a campaign's storekit_offer CTA."""
    _verify_admin(request, x_admin_key)
    if body.environment not in ("sandbox", "production"):
        raise HTTPException(status_code=400, detail="environment must be sandbox|production")
    from app.services import offer_codes, offer_dispense
    try:
        codes = await offer_codes.fetch_code_values(body.batch_id)
    except offer_codes.OfferCodeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    expiration = body.expiration_date or await offer_codes.fetch_batch_expiration(body.batch_id)
    result = await offer_dispense.load_pool(
        db, offer_id=body.offer_id, environment=body.environment,
        codes=codes, batch_id=body.batch_id, product_id=body.product_id,
        expires_at=offer_codes.expiry_iso(expiration),
    )
    status = await offer_dispense.pool_status(
        db, offer_id=body.offer_id, environment=body.environment
    )
    return {**result, "pool": status}


@router.get("/admin/offer-codes/pool-status")
async def offer_code_pool_status(
    request: Request,
    offer_id: str,
    environment: str,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Available / reserved counts for a dispense pool — the exhaustion gauge."""
    _verify_admin(request, x_admin_key)
    from app.services import offer_dispense
    return await offer_dispense.pool_status(db, offer_id=offer_id, environment=environment)


# --- Promo creatives (hot-reloadable, no deploy) -----------------------------

# --- Force-upgrade: instant runtime flip (#force-version-gate break-glass) ----


class AppVersionOverrideRequest(BaseModel):
    """Patch a bundle/platform's force-upgrade floor at runtime. Only the
    provided fields change; omit a field to leave it as-is."""
    bundle_id: str
    platform: str = "ios"
    min_supported_version: str | None = None
    min_supported_blocking: bool | None = None
    blocked_versions: list[str] | None = None
    # Report WRITE floor (2026-08-26): a build below it gets 412
    # report_build_floor on report generation only. 0 clears the floor.
    report_write_min_build: int | None = None


def _reload_app_versions(request: Request):
    from app.services import app_version as av
    from app.config import get_settings
    request.app.state.app_versions = av.load_effective(get_settings().app_versions_path)
    return request.app.state.app_versions


@router.get("/admin/app-version")
async def get_app_version_state(request: Request, x_admin_key: str = Header(...)):
    """Effective force-upgrade registry (bundle YAML + runtime overlay) plus the
    raw overlay, so an operator can see exactly what's flipped."""
    _verify_admin(request, x_admin_key)
    from app.services import app_version as av
    return {
        "effective": getattr(request.app.state, "app_versions", {}) or {},
        "overlay": av.load_overlay(),
    }


@router.post("/admin/app-version/override")
async def app_version_override(
    body: AppVersionOverrideRequest, request: Request, x_admin_key: str = Header(...)
):
    """Break-glass: flip a build off NOW. Persists an override to the overlay and
    reloads the live registry in one shot, so the version gate enforces it on the
    very next request — no PR, no deploy. Set min_supported_blocking=true to hard
    gate below the floor, and/or blocked_versions to cut off specific builds."""
    _verify_admin(request, x_admin_key)
    from app.services import app_version as av
    overlay = av.load_overlay()
    plat = overlay.setdefault(body.bundle_id, {}).setdefault("platforms", {}).setdefault(body.platform, {})
    if body.min_supported_version is not None:
        plat["min_supported_version"] = body.min_supported_version
    if body.min_supported_blocking is not None:
        plat["min_supported_blocking"] = body.min_supported_blocking
    if body.blocked_versions is not None:
        plat["blocked_versions"] = body.blocked_versions
    if body.report_write_min_build is not None:
        plat["report_write_min_build"] = body.report_write_min_build
    av.save_overlay(overlay)
    eff = _reload_app_versions(request)
    effective_plat = (eff.get(body.bundle_id, {}).get("platforms", {}) or {}).get(body.platform, {})
    return {"status": "applied", "bundle_id": body.bundle_id, "platform": body.platform,
            "effective": effective_plat, "overlay": plat}


@router.delete("/admin/app-version/override/{bundle_id:path}")
async def app_version_override_clear(
    bundle_id: str, request: Request, platform: str = "ios", x_admin_key: str = Header(...)
):
    """Revert a bundle/platform to its YAML floor (clears the runtime override)
    and reloads live. Use this to STAND DOWN an incident cutoff."""
    _verify_admin(request, x_admin_key)
    from app.services import app_version as av
    overlay = av.load_overlay()
    changed = False
    if bundle_id in overlay:
        plats = (overlay[bundle_id].get("platforms") or {})
        if platform in plats:
            del plats[platform]
            changed = True
        if not plats:
            del overlay[bundle_id]
    av.save_overlay(overlay)
    _reload_app_versions(request)
    return {"status": "cleared" if changed else "no_override", "bundle_id": bundle_id, "platform": platform}


@router.get("/admin/promo-assets")
async def list_promo_assets(request: Request, x_admin_key: str = Header(...)):
    """List promo creatives — bundled defaults plus any live-edited store copies."""
    _verify_admin(request, x_admin_key)
    from app.services import promo_assets
    return {"assets": promo_assets.listing()}


@router.put("/admin/promo-asset/{name}")
async def upload_promo_asset(name: str, request: Request, x_admin_key: str = Header(...)):
    """Upload/replace a promo creative live (raw HTML or image body). Writes the
    store copy, which wins over the bundled default at serve time — no code deploy."""
    _verify_admin(request, x_admin_key)
    from app.services import promo_assets
    if promo_assets.safe_name(name) is None:
        raise HTTPException(status_code=400, detail="name must be a flat .html/.png/.jpg/.webp/.svg/.gif filename")
    content = await request.body()
    if not content:
        raise HTTPException(status_code=400, detail="empty body")
    if len(content) > promo_assets.MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"creative exceeds {promo_assets.MAX_BYTES} bytes")
    promo_assets.save(name, content)
    return {"status": "saved", "name": name, "bytes": len(content), "source": "store"}


@router.delete("/admin/promo-asset/{name}")
async def delete_promo_asset(name: str, request: Request, x_admin_key: str = Header(...)):
    """Remove the live store copy (serve reverts to the bundled default if any)."""
    _verify_admin(request, x_admin_key)
    from app.services import promo_assets
    if promo_assets.remove(name):
        return {"status": "deleted", "name": name}
    raise HTTPException(status_code=404, detail="no live copy (bundled default unaffected)")


# --- Transcript cleanup: original vs cleaned --------------------------------

@router.get("/admin/meeting/{meeting_id}/transcripts")
async def get_meeting_transcripts(
    meeting_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Raw (OCR) transcript and the cleaned version for one meeting, for the
    original-vs-cleaned view. `cleaned` is null until cleanup has run."""
    _verify_admin(request, x_admin_key)
    cur = await db.execute(
        "SELECT transcript, cleaned_transcript, cleaned_at FROM meeting_transcripts WHERE meeting_id = ?",
        (meeting_id,),
    )
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"No transcript for meeting '{meeting_id}'")
    raw = row["transcript"] or ""
    cleaned = row["cleaned_transcript"]
    return {
        "meeting_id": meeting_id,
        "raw": raw,
        "cleaned": cleaned,
        "cleaned_at": row["cleaned_at"],
        "raw_chars": len(raw),
        "cleaned_chars": len(cleaned) if cleaned else 0,
    }


@router.post("/admin/meeting/{meeting_id}/clean-transcript")
async def clean_meeting_transcript(
    meeting_id: str,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    x_admin_key: str = Header(...),
):
    """Run the OCR cleanup pass on a meeting's stored raw transcript on demand
    (bypasses the client transcript_source gate), persist the result, and return
    both. Lets us clean any meeting and see before/after without the client."""
    _verify_admin(request, x_admin_key)
    cur = await db.execute(
        "SELECT transcript FROM meeting_transcripts WHERE meeting_id = ?", (meeting_id,)
    )
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"No transcript for meeting '{meeting_id}'")
    raw = row["transcript"] or ""

    from app.services.transcript_cleanup import clean_transcript
    cleaned = await clean_transcript(
        request.app.state.provider_router,
        raw,
        request.app.state.remote_configs,
        "ocr_captions",
        locale="en",
        meeting_id=meeting_id,
    )
    if not cleaned:
        raise HTTPException(
            status_code=502,
            detail="cleanup produced no output (prompt missing, input empty/too large, or model failed)",
        )
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "UPDATE meeting_transcripts SET cleaned_transcript = ?, cleaned_at = ? WHERE meeting_id = ?",
        (cleaned, now, meeting_id),
    )
    await db.commit()
    return {
        "meeting_id": meeting_id,
        "raw_chars": len(raw),
        "cleaned_chars": len(cleaned),
        "cleaned_at": now,
        "raw": raw,
        "cleaned": cleaned,
    }


# --- Config registry and test audience (2026-08-03) -------------------
#
# Two questions the dashboard could not answer before: what do we actually
# serve, and who is it served to. Every served config is a live change to
# an app we cannot roll back per user, so proving one on a real device
# before the base sees it is a safety step rather than a convenience.

_CONFIG_PURPOSE = {
    "protected-prompts": "All prompt text: system template, global instructions, summary prompts, analysis guidance, follow-up instruction, OCR cleanup, quick-prompt buttons",
    "llm-providers": "Which providers and models exist, context windows, default model",
    "model-capabilities": "Per-model context slots and token reserves. promptPlacement here is DEPRECATED and ignored; the envelope owns placement",
    "client-config": "Behavioral knobs: retry counts and intervals, resumable window, post-session minimums, report thresholds, native actions, documents policy, input caps",
    "tiers": "Tier rows, plan-card copy, feature definitions, per-tier image sizing, gating",
    "entitlements": "The feature/tier state matrix (disabled | teaser | enabled)",
    "idle-tips": "Orb tips before a session starts",
    "companion": "Where the iPhone's Set up on my Mac button sends people: website DMG or Mac App Store. A destination, never a feature switch",
    "feature-highlights": "Feature highlight list",
    "canned-report": "Budget-blocked report placeholder copy",
    "report-strings": "Meeting report section labels",
    "prompt-envelope": "The recipe: which sections exist, their order, system block versus user turn",
    "model-routing": "Server-side model routing per app and call type. Never reaches a device",
}


@router.get("/admin/config-registry")
async def config_registry(
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """One row per served config: what it controls, which variants exist.

    `audiences` distinguishes what production receives from what the test
    accounts receive, which is the whole point of the tester tree: a config
    with a tester variant is mid-verification and has NOT reached the base.
    """
    _verify_admin(request, x_admin_key)
    from app.routers.config import CONFIG_DIR, TESTER_PREFIX

    rows: dict[str, dict] = {}
    for path in sorted(CONFIG_DIR.rglob("*.json")):
        slug = path.relative_to(CONFIG_DIR).with_suffix("").as_posix()
        parts = slug.split("/")
        audience = TESTER_PREFIX if parts[0] == TESTER_PREFIX else "production"
        if audience == TESTER_PREFIX:
            parts = parts[1:]
        # Build pins are the shape held back for frozen builds. Surfaced
        # separately from audience because they answer a different
        # question: not "who is trying this" but "who cannot take the
        # current one".
        pin = None
        if parts and parts[0].startswith("build-lte-"):
            pin = parts[0]
            parts = parts[1:]
        app_dir = parts[0] if len(parts) > 1 else None
        stem = parts[-1]
        base, _, loc = stem.partition(".")
        try:
            version = json.loads(path.read_text()).get("version")
        except Exception:
            version = None
        entry = rows.setdefault(base, {
            "config": base,
            "purpose": _CONFIG_PURPOSE.get(base, ""),
            "locales": set(), "apps": set(), "audiences": set(),
            "build_pins": set(), "versions": {}, "server_only": False,
        })
        entry["locales"].add(loc or "en")
        entry["audiences"].add(audience)
        if pin:
            entry["build_pins"].add(pin)
        if app_dir:
            entry["apps"].add(app_dir)
        entry["versions"][slug] = version

    live = request.app.state.remote_configs
    for base, entry in rows.items():
        entry["server_only"] = bool((live.get(base) or {}).get("server_only"))
        entry["locales"] = sorted(entry["locales"])
        entry["apps"] = sorted(entry["apps"])
        entry["audiences"] = sorted(entry["audiences"])
        entry["build_pins"] = sorted(entry["build_pins"])
        entry["under_test"] = TESTER_PREFIX in entry["audiences"]
        entry["pinned_for_old_builds"] = bool(entry["build_pins"])

    testers = [dict(r) for r in await (await db.execute(
        "SELECT user_id, label, active, added_at FROM config_testers "
        "ORDER BY added_at DESC")).fetchall()]
    return {
        "configs": sorted(rows.values(), key=lambda r: r["config"]),
        "testers": testers,
        "note": ("A config listed under the tester audience is being verified "
                 "on a real device and has not reached the base. Anything a "
                 "tester variant does not define falls through to production. "
                 "A config with a build pin is serving an older shape to "
                 "frozen builds that cannot decode the current one; an "
                 "unknown or unreadable build gets the tightest pin."),
    }


class TesterRequest(BaseModel):
    user_id: str
    label: str | None = None
    active: bool = True


@router.put("/admin/config-testers")
async def upsert_tester(
    body: TesterRequest,
    request: Request,
    x_admin_key: str = Header(...),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Add or retire a test account. Retiring sets active=0 rather than
    deleting, so the record of who was testing when something shipped
    survives."""
    _verify_admin(request, x_admin_key)
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        """INSERT INTO config_testers (user_id, label, active, added_at, added_by)
           VALUES (?,?,?,?,'admin')
           ON CONFLICT(user_id) DO UPDATE SET
             label = excluded.label, active = excluded.active""",
        (body.user_id, body.label, int(body.active), now))
    await db.commit()
    return {"status": "ok", "user_id": body.user_id, "active": body.active}
