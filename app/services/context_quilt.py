"""
Context Quilt integration for GhostPour.

Handles two flows:
  1. Recall: Before sending a query to the LLM, fetch relevant context from CQ
  2. Capture: After the LLM responds, send query+response to CQ for learning

Both flows are controlled by the `context_quilt: true` flag in ChatRequest.

Auth: If CQ_CLIENT_SECRET is set, uses JWT bearer tokens (auto-refreshing).
Otherwise falls back to X-App-ID header (legacy, for backwards compat).
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings
from app.services.cq_subject import subject_for

logger = logging.getLogger(__name__)

# Ring size for the recall debug dumps (see _debug_dump_recall).
_RECALL_DUMP_KEEP = 5


def _debug_dump_recall(body: dict, result: dict) -> None:
    """Persist the exact outbound /v1/recall body and CQ's exact response
    to a small ring of files beside the DB (same volume convention as the
    version-gate overlay). Lane verification against CQ needs both ends
    byte-exact: the outbound metadata proves what GP forwarded
    (memory_signals passthrough), and the returned block diffs line for
    line against CQ's reference render (recall output is byte-stable
    within a UTC day). The only other copy of the block lives inside
    usage_log raw_request, already wrapped for the LLM. Never allowed to
    break recall."""
    try:
        from app import database
        base = (
            Path(database._db_path).parent
            if getattr(database, "_db_path", None)
            else Path("data")
        )
        dump_dir = base / "cq_recall_debug"
        dump_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%f")
        (dump_dir / f"recall-{ts}.json").write_text(
            json.dumps({"sent": body, "received": result}, ensure_ascii=False, indent=2)
        )
        for old in sorted(dump_dir.glob("recall-*.json"))[:-_RECALL_DUMP_KEEP]:
            old.unlink(missing_ok=True)   # a concurrent dump may have pruned it
    except Exception as e:  # noqa: BLE001
        logger.warning("cq_recall_debug_dump_failed", extra={"error": str(e)})

# In-flight recall dumps, held so they are not garbage collected mid-write.
_DUMP_TASKS: set = set()

# Shared HTTP client (created on first use)
_client: httpx.AsyncClient | None = None

# JWT token cache, keyed by CQ app_id — per-app identities each cache their own.
_tokens: dict[str, tuple[str, float]] = {}  # cq_app_id -> (token, expires_at)

# How long to stop asking after CQ rejects a credential. Long enough that a
# wrong secret cannot hammer their pbkdf2 token endpoint at one hash per
# request, short enough that fixing the secret takes effect without a
# restart. A rejected credential is permanent until a human intervenes, so
# there is nothing to gain from asking sooner.
AUTH_FAILURE_COOLDOWN_SECONDS = 60.0
_auth_failures: dict[str, float] = {}  # cq_app_id -> retry_after (epoch)

# CQ's token endpoint rate-limits FAILURES: 10 per 900s keyed on client_id,
# then 429 with Retry-After (confirmed on their prod 2026-09-18). A 429 is a
# THIRD thing, distinct from both arms below it. It is not a wrong credential,
# so it must not push us toward the permanent-rejection cooldown or log as one;
# and it is not an instant-retry transient, so it must not be hammered. We back
# off exactly as long as CQ tells us to. The read gate at _get_auth_headers
# reuses _auth_failures for this, because "return X-App-ID until this epoch" is
# the same behaviour whichever reason set it; only the duration and the
# strike-accounting differ.
#
# ⚠ In normal operation we cannot reach a 429: the limiter counts only
# failures and a success clears the bucket, so valid credentials never
# accumulate, and a WRONG credential trips our own two-strike cooldown at
# strike 2, long before CQ's tenth failure. This arm is belt-and-braces for
# the case where those assumptions stop holding (a shared bucket, a limiter
# reconfigured to count attempts), not a live gap. CQ said as much; we handle
# it anyway because an unhandled 429 falls through to the transient arm and
# gets retried with no back-off at all, which is the one response a rate limit
# specifically forbids.
RATE_LIMIT_MAX_BACKOFF_SECONDS = 900.0  # CQ's window; no point waiting longer


def _parse_retry_after(value: str | None, *, now: float) -> float:
    """Seconds to wait, from a Retry-After header. Accepts the two forms RFC
    9110 allows (a delay in seconds, or an HTTP-date) and neither: a missing or
    unparseable header falls back to the ordinary cooldown rather than to zero,
    because zero would turn a 429 into an instant retry, the exact thing the
    header exists to prevent. Clamped to [1, window]: never a busy-spin, never
    a wait longer than the bucket that set it."""
    fallback = AUTH_FAILURE_COOLDOWN_SECONDS
    if not value:
        return fallback
    value = value.strip()
    secs: float
    if value.isdigit():
        secs = float(value)
    else:
        try:
            from email.utils import parsedate_to_datetime
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return fallback
        if when is None:
            return fallback
        # A naive date from the header is interpreted as UTC, matching how
        # HTTP dates are defined; datetime.timestamp() then gives epoch.
        if when.tzinfo is None:
            from datetime import timezone as _tz
            when = when.replace(tzinfo=_tz.utc)
        secs = when.timestamp() - now
    return max(1.0, min(secs, RATE_LIMIT_MAX_BACKOFF_SECONDS))


# One rejection is not enough to stop asking, and this is a joint problem
# rather than a hypothetical (CQ, 2026-08-07).
#
# CQ's token endpoint has an outer arm that turns ANY failure into a
# credential error, so a database outage on their side presents as
# "Incorrect client_id or client_secret". They deliberately deferred fixing
# that status code because a behaviour change on a live auth path during
# GP's cutover week is the wrong trade. Reasonable in isolation.
#
# Then we shipped the cooldown, and the two compose badly: a brief blip on
# their side now reads to us as a permanently wrong credential and we stop
# talking to them for a minute. Before the cooldown we would have retried
# and recovered instantly. Neither side could see that from its own code.
#
# So: a credential does not spontaneously become wrong. If we HELD a working
# token for this identity, a rejection now is far more likely to be their
# outage than our secret changing under us, and it earns a retry. Two in a
# row with no success between them is a real rejection.
_auth_strikes: dict[str, int] = {}  # cq_app_id -> consecutive rejections


def _reset_auth_failure(cq_app: str) -> None:
    """Forget a rejection. Called on a successful mint so a fixed secret
    recovers immediately rather than serving out the rest of the cooldown,
    and so a later blip starts from a clean slate rather than inheriting a
    strike from an unrelated failure minutes earlier."""
    _auth_failures.pop(cq_app, None)
    _auth_strikes.pop(cq_app, None)


# Connection-establishment retries on every ContextQuilt client, shared so
# the three construction sites (here and two in cq_proxy.py) cannot drift.
#
# WHY (2026-09-09, from Bifrost's edge logs, not inferred): on the public
# hostname nginx re-proxied a failed upstream connect for up to ~49s, which
# quietly absorbed every CQ container swap (113 hairpin 502s in three weeks,
# none of which reached a phone). GhostPour had NO retry of its own. Moving
# to the internal container network removes the edge from the hop, so a CQ
# deploy would surface instantly as connection refused.
#
# httpx retries ONLY connection establishment (refused, reset, connect
# timeout), never a request that was actually sent, so it is safe on POST:
# a retried request is one CQ never received. Backoff is 0, 0.5, 1, 2s, so
# three retries cover roughly a container swap and nothing longer; a real
# outage should reach cq_recall_degraded rather than be held at the client.
CQ_CONNECT_RETRIES = 3


def connect_retry_transport() -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(retries=CQ_CONNECT_RETRIES)


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        settings = get_settings()
        _client = httpx.AsyncClient(
            base_url=settings.cq_base_url,
            timeout=httpx.Timeout(5.0),  # General timeout; recall uses its own
            transport=connect_retry_transport(),
        )
    return _client


def _cq_identity(app_id: str | None) -> tuple[str, str]:
    """The (cq_app_id, cq_client_secret) GP authenticates to CQ with for a given
    GP app. Per-app identities (apps.yml apps.<id>.cq) let a second CQ app (Tech
    Rehearsal, its own CQ app_id) ride GP under its own identity so CQ loads the
    right schema. Falls back to the default (ShoulderSurf / ghostpour) identity."""
    settings = get_settings()
    default = (settings.cq_app_id, settings.cq_client_secret)
    if not app_id:
        return default
    try:
        from app.routers.config import load_apps
        entry = (load_apps().get("apps", {}).get(app_id.strip().lower()) or {}).get("cq") or {}
    except Exception:
        return default
    cq_app = entry.get("app_id")
    if not cq_app:
        return default
    secret = getattr(settings, entry.get("secret_setting") or "", "") or ""
    return (cq_app, secret)


async def _get_auth_headers(app_id: str | None = None) -> dict[str, str]:
    """Auth headers for CQ requests, for the CQ identity of `app_id`. When the
    caller doesn't pass one, fall back to the requesting app from the
    contextvar — before that fallback existed, every call site that omitted
    the argument silently authenticated as the default identity, which made
    per-app identity look wired while never actually being used on the wire.
    JWT bearer when a secret is configured, else X-App-ID."""
    if app_id is None:
        from app.request_context import current_app_id
        app_id = current_app_id.get()
    cq_app, cq_secret = _cq_identity(app_id)

    if not cq_secret:
        # Legacy / not-yet-provisioned: forward the app tag (CQ may accept it).
        return {"X-App-ID": cq_app}

    # JWT auth, cached per CQ app: refresh if expired or within the 30s buffer.
    cached = _tokens.get(cq_app)
    if cached and time.time() < cached[1] - 30:
        # Refresh AHEAD, off the turn (QA, 2026-12-08). Since the recall
        # budget became a wall clock, the hourly mint (one pbkdf2 hash at
        # CQ) ran inside some unlucky turn's 1.5 s. In the last few minutes
        # of the token's life the turn keeps using the still-valid token and
        # a background mint (the same single flight) replaces it, so no turn
        # waits on a mint except the very first one after a restart, or one
        # after a gap longer than the token's whole lifetime.
        # The window is capped at half the token's lifetime (QA): a CQ
        # that issued tokens shorter than the window would otherwise put
        # every turn inside it and start a mint on each one.
        _ahead = min(_REFRESH_AHEAD_SECONDS,
                     _token_lifetimes.get(cq_app, 3600.0) / 2)
        if time.time() >= cached[1] - _ahead:
            failed_until = _auth_failures.get(cq_app)
            if not (failed_until and time.time() < failed_until):
                _start_mint(cq_app, cq_secret)
        return {"Authorization": f"Bearer {cached[0]}"}

    # A REJECTED credential is remembered too, and this half matters more
    # than the success cache (CQ, 2026-08-07).
    #
    # Success was cached and failure was not, so with a wrong secret every
    # proxied request minted a fresh token. CQ's /v1/auth/token verifies with
    # pbkdf2_sha256, deliberately CPU costly, and has no rate limiting. So a
    # bad credential did not merely fail, it generated sustained load on the
    # one endpoint designed to be slow, at one hash per request.
    #
    # CQ framed this as our 401-to-502 translation inviting client retries.
    # It is worse than that: no retrying client is required. Ordinary traffic
    # was the load.
    #
    # A wrong credential is PERMANENT. Retrying it sooner than a human can
    # fix it has no upside, so we stop asking for a cooldown and fail fast
    # locally. Transient failures (timeout, 5xx, unreachable) are NOT
    # cooled down: those genuinely may succeed on the next call.
    failed_until = _auth_failures.get(cq_app)
    if failed_until and time.time() < failed_until:
        return {"X-App-ID": cq_app}

    # Single flight, and shielded. Every request that finds the token
    # expired used to mint its own (CQ hashes each one with pbkdf2 on
    # purpose), and a recall that runs out of budget mid-mint would cancel
    # the mint, so the token never got cached and the next turn paid again.
    # Now one mint per CQ app runs at a time, the callers share it, and a
    # caller that gives up leaves it running to completion for the next one.
    return await asyncio.shield(_start_mint(cq_app, cq_secret))


# cq_app -> the token mint in flight for it (see _get_auth_headers).
_mint_inflight: dict[str, "asyncio.Task"] = {}

# How long before expiry a turn starts a background refresh. CQ's tokens
# live an hour (expires_in 3600); five minutes is room for a slow mint
# and still one refresh per hour.
_REFRESH_AHEAD_SECONDS = 300

# cq_app -> the lifetime (expires_in) CQ gave its current token.
_token_lifetimes: dict[str, float] = {}


async def prewarm_tokens() -> int:
    """Mint a token for every configured CQ identity, once, at startup.

    Run as a background task from the app lifespan, never awaited by it, so
    a slow or unreachable CQ cannot hold boot or /health. Its job is the one
    mint the background refresh cannot cover: the first turn after a
    restart, which would otherwise pay for the pbkdf2 hash inside its recall
    budget. Uses the same single flight, so a turn arriving mid-prewarm
    shares the mint instead of starting a second. Returns how many
    identities it minted for (the tests read it)."""
    identities = {_cq_identity(None)}
    try:
        from app.routers.config import load_apps
        for gp_app in (load_apps().get("apps") or {}):
            identities.add(_cq_identity(gp_app))
    except Exception:  # noqa: BLE001 (the default identity is still worth warming)
        logger.warning("cq_token_prewarm could not read apps.yml; default identity only")
    tasks = [_start_mint(cq_app, secret) for cq_app, secret in sorted(identities)
             if cq_app and secret]
    if tasks:
        # Shielded: cancelling the prewarm (shutdown) must not cancel a
        # mint a turn is waiting on through the same single flight.
        await asyncio.gather(*(asyncio.shield(t) for t in tasks),
                             return_exceptions=True)
    logger.info("cq_token_prewarm identities=%d", len(tasks))
    return len(tasks)


def _start_mint(cq_app: str, cq_secret: str) -> "asyncio.Task":
    """The mint in flight for this CQ app, starting one if there is none."""
    loop = asyncio.get_running_loop()
    task = _mint_inflight.get(cq_app)
    if task is None or task.done() or task.get_loop() is not loop:
        task = loop.create_task(_mint_token(cq_app, cq_secret))
        # A background refresh nobody awaits must not log "exception was
        # never retrieved"; _mint_token handles its own errors, this is
        # the belt for anything it does not.
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        _mint_inflight[cq_app] = task
    return task


async def _mint_token(cq_app: str, cq_secret: str) -> dict[str, str]:
    """POST /v1/auth/token once, cache the result, and return the headers."""
    try:
        client = _get_client()
        resp = await client.post(
            "/v1/auth/token",
            data={"username": cq_app, "password": cq_secret},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        resp.raise_for_status()
        token_data = resp.json()
        token = token_data["access_token"]
        _lifetime = float(token_data.get("expires_in", 3600))
        _tokens[cq_app] = (token, time.time() + _lifetime)
        _token_lifetimes[cq_app] = _lifetime
        _reset_auth_failure(cq_app)
        logger.info("cq_token_refreshed", extra={"cq_app": cq_app, "expires_in": token_data.get("expires_in")})
        return {"Authorization": f"Bearer {token}"}

    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        if status == 429:
            # Rate limited, not rejected. Back off exactly as long as CQ asks,
            # and do NOT touch _auth_strikes: a 429 is not evidence the secret
            # is wrong, so it must not count toward the permanent-rejection
            # cooldown, and a later success must still start from a clean slate.
            backoff = _parse_retry_after(e.response.headers.get("Retry-After"),
                                         now=time.time())
            _auth_failures[cq_app] = time.time() + backoff
            logger.warning(
                "cq_token_rate_limited",
                extra={"cq_app": cq_app, "status": status, "backoff_s": round(backoff, 1),
                       "retry_after_raw": e.response.headers.get("Retry-After")},
            )
        elif status in (400, 401, 403):
            # The credential itself is wrong: unknown app id, or a secret
            # that did not travel intact. Nothing changes until a human
            # changes it, so stop asking for a while.
            strikes = _auth_strikes.get(cq_app, 0) + 1
            _auth_strikes[cq_app] = strikes
            if strikes >= 2:
                _auth_failures[cq_app] = time.time() + AUTH_FAILURE_COOLDOWN_SECONDS
                logger.error(
                    "cq_token_rejected",
                    extra={"cq_app": cq_app, "status": status, "strikes": strikes,
                           "cooldown_s": AUTH_FAILURE_COOLDOWN_SECONDS},
                )
            else:
                # Logged at WARNING, not ERROR: a single rejection against a
                # backend that reports outages as credential errors is not
                # yet evidence of a bad credential.
                logger.warning(
                    "cq_token_rejected_once",
                    extra={"cq_app": cq_app, "status": status, "strikes": strikes},
                )
        else:
            logger.warning("cq_token_error",
                           extra={"error": str(e), "error_type": type(e).__name__,
                                  "cq_app": cq_app, "status": status})
        return {"X-App-ID": cq_app}
    except Exception as e:
        # Timeout, connection refused, malformed body. Possibly transient, so
        # no cooldown: cooling these down would extend a blip into a minute of
        # degraded auth for no reason.
        # error_type too: an httpx timeout stringifies to "", so the
        # message alone logged `error=` with nothing after it (QA on #1302).
        logger.warning("cq_token_error", extra={"error": str(e),
                                                "error_type": type(e).__name__,
                                                "cq_app": cq_app})
        return {"X-App-ID": cq_app}


async def recall(
    user_id: str,
    text: str,
    metadata: dict | None = None,
    subscription_tier: str | None = None,
    app_id: str | None = None,
    timeout_ms: int | None = None,
) -> dict:
    """
    Fetch relevant context from Context Quilt's graph memory.

    Returns:
        {
            "context": "formatted text block",
            "matched_entities": ["entity names"],
            "patch_count": int
        }
    Returns empty result on timeout, error, or if CQ is not configured.
    """
    settings = get_settings()
    if not settings.cq_base_url:
        return {"context": "", "matched_entities": [], "patch_count": 0}

    # The budget is resolved by the caller from the served dial (chat.py,
    # beside the recall-window read) so this stays the one place that spends
    # it. None means nobody resolved one: fall back to settings rather than
    # inventing a number.
    budget_ms = int(timeout_ms) if isinstance(timeout_ms, int) and not isinstance(timeout_ms, bool) \
        and timeout_ms > 0 else settings.cq_recall_timeout_ms
    timeout_sec = budget_ms / 1000.0
    import time as _time
    _t0 = _time.monotonic()

    def _elapsed_ms() -> int:
        return int((_time.monotonic() - _t0) * 1000)

    body: dict[str, Any] = {
        # The per-app subject, not the raw GP user id. SS resolves to the
        # bare id so nothing it has written moves; a second app gets its
        # own space. See app/services/cq_subject.py for why this exists.
        "user_id": subject_for(app_id, user_id),
        "text": text,
    }
    merged_metadata = dict(metadata) if metadata else {}
    if subscription_tier:
        merged_metadata["subscription_tier"] = subscription_tier
    if merged_metadata:
        body["metadata"] = merged_metadata

    try:
        # The budget is a WALL CLOCK over everything the turn waits on here
        # (2026-12-08). httpx's timeout is per operation, so the token mint
        # (its own 5 s client default) and the transport's connect retries
        # (backoff 0.5, 1, 2 s) all sat outside it: measured locally, a
        # 1,500 ms budget against an unreachable CQ held turns for 1.5 to
        # 2.9 s, and the worst case is several times that. recall_tuning
        # promises this number is "a hold on every chat turn"; now it is.
        async with asyncio.timeout(timeout_sec):
            client = _get_client()
            auth_headers = await _get_auth_headers(app_id)
            resp = await client.post(
                "/v1/recall",
                json=body,
                headers=auth_headers,
                timeout=httpx.Timeout(timeout_sec),
            )
            resp.raise_for_status()
            result = resp.json()
        logger.info(
            "cq_recall_ok",
            extra={
                "matched": len(result.get("matched_entities", [])),
                "patch_count": result.get("patch_count", 0),
                # Contract v1 lane check: what GP actually forwarded, so a
                # device-side flip is verifiable from this one log line.
                "memory_signals": merged_metadata.get("memory_signals", "absent"),
                # Free-lane volume tripwire, the recall twin of the
                # 500-free-captures-per-30d capture watch. Free users
                # generated ZERO recall calls before the people lane, so
                # scoped volume is a brand-new load shape; this field
                # makes it one log query at the edge, and CQ can count
                # the same lane from the metadata it receives
                # (recall_scope and subscription_tier ride the body).
                # Absent key means the full render, hence the default.
                "recall_scope": merged_metadata.get("recall_scope", "full"),
            },
        )
        # Off the event loop (2026-12-08): the dump is a mkdir, a write, a
        # glob, a sort and up to N unlinks, all synchronous, and it ran on
        # the loop on every successful recall, stalling every other request
        # in the process for as long as the disk took. Now it runs on a
        # worker thread and the turn does not wait for it. Shallow copies,
        # because `result` is stamped below while the thread may still be
        # serialising it.
        _dump_task = asyncio.get_running_loop().run_in_executor(
            None, _debug_dump_recall, dict(body),
            dict(result) if isinstance(result, dict) else result)
        _DUMP_TASKS.add(_dump_task)
        _dump_task.add_done_callback(_DUMP_TASKS.discard)
        # Stamped so the chat route can heal the per-scope incident on a
        # healthy recall (the degrade branches below stamp it too).
        if isinstance(result, dict):
            result.setdefault("recall_scope", merged_metadata.get("recall_scope", "full"))
            # How long it actually took, and the budget it ran under, so
            # "did raising the timeout help" is answerable from the stored
            # rows alone rather than from a container log that dies on the
            # next deploy.
            result["duration_ms"] = _elapsed_ms()
            result["timeout_ms"] = budget_ms
        return result

    # Degrades are ERROR, not WARNING: the turn still answers, but WITHOUT
    # its memory block, and the user can't tell (2026-07-18: a 200ms
    # timeout silently ate the contract-test turn and was only caught
    # forensically). Context fields make the lost turn identifiable
    # without a dump.
    # A degraded result carries `degraded` (reason) and `recall_scope` so
    # the chat route can raise an incident: a silent degrade hid eleven
    # days of Free-lane 500s (2026-08-24). Never raises past here.
    except (httpx.TimeoutException, TimeoutError):
        logger.error(
            "cq_recall_degraded reason=timeout — turn proceeds WITHOUT memory block",
            extra={
                "timeout_ms": budget_ms,
                "duration_ms": _elapsed_ms(),
                "project": merged_metadata.get("project"),
                "memory_signals": merged_metadata.get("memory_signals", "absent"),
                "recall_scope": merged_metadata.get("recall_scope", "full"),
            },
        )
        return {"context": "", "matched_entities": [], "patch_count": 0,
                "degraded": "timeout", "recall_scope": merged_metadata.get("recall_scope", "full"),
                "duration_ms": _elapsed_ms(), "timeout_ms": budget_ms}
    except Exception as e:
        logger.error(
            "cq_recall_degraded reason=error — turn proceeds WITHOUT memory block",
            extra={
                "error": str(e),
                "timeout_ms": budget_ms,
                "duration_ms": _elapsed_ms(),
                "project": merged_metadata.get("project"),
                "memory_signals": merged_metadata.get("memory_signals", "absent"),
                "recall_scope": merged_metadata.get("recall_scope", "full"),
            },
        )
        return {"context": "", "matched_entities": [], "patch_count": 0,
                "degraded": "error", "degraded_error": str(e)[:200],
                "recall_scope": merged_metadata.get("recall_scope", "full"),
                "duration_ms": _elapsed_ms(), "timeout_ms": budget_ms}


# Client-supplied metadata keys forwarded verbatim on capture. One
# auditable list, so adding a key is one edit here rather than three
# across two files, and so what we forward can be reviewed at a glance.
# Server-derived identity and entitlement fields are NOT here: they are
# explicit parameters, because a client must not be able to set them by
# putting them in a request body.
CAPTURE_METADATA_ALLOWLIST = frozenset({
    "user_identified",
    "user_label",
    "identification_source",
    "language",
    "call_type",
    "prompt_mode",
    "scenario",
    "scenario_kind",
    "transcript_source",
    # When the RECORDING started, ISO 8601 with a real UTC offset
    # ("2026-08-21T23:30:00-07:00"), added 2026-08-22.
    #
    # Until now the capture body carried no timestamp of any kind, which is
    # why no end of this lane has ever known when a meeting happened: CQ
    # spends the ingest clock resolving relative deadlines and drops it, so
    # every timestamp they serve is the clock of when the importer ran, and
    # we were never sending them anything better. SS's MeetingStore is
    # currently the only place in the system where a real meeting date
    # exists.
    #
    # Named for what it IS, on SS's insistence and they are right. They do
    # not hold a meeting start: MeetingRecord.date is when the recording
    # began, after however long someone spent opening the app. They
    # sometimes hold a calendar event start, but only when the prep matcher
    # made a confident match, and putting that into this field when it
    # exists would make one field mean two things depending on whether a
    # match happened. If the calendar start is ever wanted it is a second,
    # separately nullable field with its own honest name.
    #
    # Note that ReportRequest.meeting_start_iso is fed from the same
    # MeetingRecord.date and is therefore misnamed. The precise name and
    # the sloppy one now coexist; this comment is so the next person knows
    # which is which rather than assuming they are different quantities.
    #
    # The OFFSET is load bearing and not a formatting preference. A UTC
    # normalisation of the same instant names a different DAY for anything
    # near midnight, which is the only thing a date on a meeting is for.
    # SS shipped exactly that bug on the report path and it survived
    # because it can only appear near midnight, never in a fixture written
    # at a round hour.
    "recording_started_at",
    # Who each diarized label actually is, answered at LIVE label time by
    # the client from its cached roster, because that is the only hop that
    # can ask "which Christina?" while anyone is still there to answer.
    # Added 2026-08-23 for CQ #318 (their main 3dcd5d6, contract
    # docs/architecture/16-people.md 5.17): their ingest reads the map and
    # rewrites `[label]` to the canonical name BEFORE extraction runs, so
    # a dropped entry does not degrade a name, it silently reverts a
    # user's explicit answer to guesswork.
    #
    # Shape, forwarded verbatim and never inspected here: a list of
    # objects, each with `label`, and exactly one of `entity_id` or
    # (`create_new` + `name`). GP models none of that on purpose. CQ owns
    # the shape, and a schema here would be a second place to update and a
    # new way to drop a field they add later.
    #
    # Absent and empty are the same state on CQ's side (both fall back to
    # their existing matching), so the allowlist's None-drop costs nothing.
    # A populated array going missing is the `to_name` shape again, which
    # is why the receipt for this is a request-side test rather than a
    # response-side one.
    "speaker_identities",
    # What KIND of material this recording is, so CQ can stop treating a
    # podcast as a meeting. Two lowercase values, `meeting` and
    # `listening`. Added 2026-09-02 for CQ doc 22 option C (their prod
    # 2122234), on Scott's ruling.
    #
    # ⚠ CQ resolves ABSENT and UNRECOGNISED to `meeting` alike, on purpose:
    # a client sending a kind they do not know must not lose its meeting.
    # The cost of that kindness is that a MISSPELLING (`listenting`) is
    # silently a meeting and looks EXACTLY like the flag never arriving.
    # Neither end can tell those apart from the outcome, so the receipt has
    # to be a request-side test asserting the EXACT VALUE crosses this hop
    # unmodified, not merely that the key is present. See
    # tests/test_capture_material_kind.py.
    #
    # GP does not validate the value. CQ owns the vocabulary, and a check
    # here would be a second place to update and a new way to drop a kind
    # they add later, which is the `to_name` shape.
    "material_kind",
    # How the diarizer split this recording, so CQ knows when a transcript's
    # speaker labels are not worth trusting (one label holding nearly all of
    # the talk is a merged cluster, and every "who said it" claim taken from
    # it is a guess). Added 2026-11-30, keys agreed between CQ and SS; SS
    # ships it in 1.21 and CQ tolerates it being absent.
    #
    # Shape, forwarded verbatim and never inspected here: an object with
    # `label_count` (int), `dominant_label` (str), `dominant_label_share`
    # (0..1), `self_share` (0..1, or null when no owner is enrolled) and
    # `basis` ("talk_time" | "chars"). CQ owns it. A null INSIDE the object
    # crosses as null: the None-drop below only looks at the top-level value.
    "diarization",
    # Other names the person holding the phone goes by, besides `user_label`:
    # the onboarding name and the like. An array of strings, forwarded
    # verbatim, so CQ can match "self" when the label is a nickname. Same
    # date and agreement as `diarization`.
    "owner_aliases",
})

# Keys already reported by the warning in capture(). Process-wide and never
# cleared: one line per key per container life says a client is sending
# something this hop does not forward, and a line per capture would bury it.
_reported_dropped_keys: set[str] = set()


async def capture(
    user_id: str,
    interaction_type: str,
    content: str,
    app_id: str | None = None,
    response: str | None = None,
    origin_id: str | None = None,
    origin_type: str | None = None,
    meeting_id: str | None = None,  # DEPRECATED — use origin_id + origin_type
    project: str | None = None,
    project_id: str | None = None,
    call_type: str | None = None,
    prompt_mode: str | None = None,
    display_name: str | None = None,
    email: str | None = None,
    user_identified: bool | None = None,
    user_label: str | None = None,
    identification_source: str | None = None,
    subscription_tier: str | None = None,
    language: str | None = None,
    context_block: str | None = None,
    passthrough: dict[str, Any] | None = None,
    recovery_source: str | None = None,
):
    """
    Send query+response to Context Quilt for learning. Fire-and-forget (async).

    Returns CQ's 200 body as a dict, or None on any failure. Only the
    word-correction capture awaits it; see capture_transcript.

    This runs in the background after the LLM response is returned to the user.
    Never blocks the response.

    Origin scoping: CQ v1 replaced meeting_id with (origin_id, origin_type).
    Callers should pass origin_id + origin_type directly. The meeting_id arg
    is retained as a deprecated alias — when supplied, it's forwarded as
    origin_id with origin_type="meeting".
    """
    settings = get_settings()
    if not settings.cq_base_url:
        return

    body: dict[str, Any] = {
        # Per-app subject, same as recall. This is the one that MATTERS:
        # capture is what creates memory, so an unnamespaced write here is
        # what would actually commingle two apps for a shared user.
        "user_id": subject_for(app_id, user_id),
        "interaction_type": interaction_type,
        "content": content,
    }
    if response:
        body["response"] = response
    if context_block:
        # Correction lane (contract item 9): the recall block that was on
        # the user's screen — CQ builds its contradicted-patch candidate
        # set from these lines first, scoped matching second.
        body["context_block"] = context_block

    # Normalize origin: prefer explicit origin_id/origin_type; fall back to
    # translating the deprecated meeting_id alias.
    if origin_id is None and meeting_id is not None:
        origin_id = meeting_id
        origin_type = origin_type or "meeting"

    # Client-supplied metadata rides an auditable allowlist, the same
    # extension point recall uses. Before this, every key was enumerated by
    # hand in TWO places (get_meta in the route, then a named parameter and
    # a conditional here), so adding one cost three edits across two files
    # and missing any of them produced a key that was accepted by pydantic,
    # present in the request object, and read by nothing. `language` is the
    # precedent: it had to be threaded through all three.
    #
    # Server-derived fields stay explicit parameters below, because they
    # come from the user record rather than the client and must not be
    # spoofable by putting them in a request body.
    metadata: dict[str, Any] = {
        k: v for k, v in (passthrough or {}).items()
        if k in CAPTURE_METADATA_ALLOWLIST and v is not None
    }
    # Make the drop audible. A key a client sends that is not on the list is
    # accepted by the route, present in the request, and gone here, and
    # neither end can see that: the client saw a 200 and CQ saw a complete
    # body that simply lacked it (the `to_name` shape). The key NAME only,
    # never the value, which is the client's data.
    _dropped = sorted(
        str(k) for k in (passthrough or {})
        if k not in CAPTURE_METADATA_ALLOWLIST and str(k) not in _reported_dropped_keys)
    if _dropped:
        _reported_dropped_keys.update(_dropped)
        logger.warning(
            "cq_capture_metadata_dropped keys=%s app=%s (not on "
            "CAPTURE_METADATA_ALLOWLIST, so CQ never sees them)",
            ",".join(_dropped), app_id)
    if origin_id:
        metadata["origin_id"] = origin_id
    if origin_type:
        metadata["origin_type"] = origin_type
    if project:
        metadata["project"] = project
    if project_id:
        metadata["project_id"] = project_id
    if call_type:
        metadata["call_type"] = call_type
    if prompt_mode:
        metadata["prompt_mode"] = prompt_mode
    if display_name:
        metadata["display_name"] = display_name
    if email:
        metadata["email"] = email
    if user_identified is not None:
        metadata["user_identified"] = user_identified
    if user_label:
        metadata["user_label"] = user_label
    if identification_source:
        metadata["identification_source"] = identification_source
    if subscription_tier:
        metadata["subscription_tier"] = subscription_tier
    # BCP-47 tag (full tags fine, e.g. "es-US"). CQ writes extracted memory
    # text in this language; when absent it infers from the speaker's words,
    # which guesses wrong in mixed-language meetings.
    if language:
        metadata["language"] = language
    if metadata:
        body["metadata"] = metadata

    try:
        client = _get_client()
        headers = dict(await _get_auth_headers(app_id))
        # X-CZ-Recovery is set by the SS client on a capture that is a REPLAY
        # of one that never landed (pending-ingest sweep, report-404 replay).
        # Until 2026-09-09 GP read it, logged it, and dropped it here, so CQ
        # could not tell a replayed ingest from a fresh duplicate: the
        # to_name shape, additive at the sender, invisible at the reader,
        # dead on the middle hop. Forwarded verbatim; CQ decides what to do
        # with it, and until they read it this is inert.
        if recovery_source:
            headers["X-CZ-Recovery"] = recovery_source
        resp = await client.post(
            "/v1/memory",
            json=body,
            headers=headers,
        )
        resp.raise_for_status()
        logger.info("cq_capture_ok", extra={"type": interaction_type})
        # Returned for the one caller that waits (a word-correction capture
        # echoes CQ's `replaced`); every other caller fires and forgets.
        try:
            out = resp.json()
        except Exception:
            return None
        return out if isinstance(out, dict) else None
    except Exception as e:
        logger.warning("cq_capture_error", extra={"error": str(e)})
        return None


async def notify_tier_change(
    user_id: str,
    old_tier: str,
    new_tier: str,
    event_type: str,
    occurred_at: str | None = None,
    offer_id: str | None = None,
    app_id: str | None = None,
    environment: str | None = None,
):
    """Notify Context Quilt of a subscription tier transition.

    Fire-and-forget. CQ uses these events to drive retention/soft-delete
    policy without GP having to encode the policy on its side.

    event_type values: "upgrade", "downgrade", "cancellation", "refund",
    "expire", "trial_start", "trial_to_paid", "account_deleted"
    (new_tier "deleted"; CQ's cue to purge everything it holds for the
    user — wired 2026-07-25 for App Review 5.1.1(v)). Idempotent on
    (user_id, occurred_at) on the CQ side.

    `app_id` selects the CQ identity the signal rides under (apps with
    their own CQ app each hold a separate quilt). Account deletion is
    scoped per app, so the purge cue must reach only the deleting app's
    quilt; None keeps the default identity, which is what every
    subscription-driven caller wants since tier is account-wide.
    """
    # Purchase ops alert (2026-07-27): every tier transition already
    # funnels through here from all seven call sites, so this is the one
    # chokepoint. Must run BEFORE the cq_base_url early-return — the
    # operator wants the email even when CQ is unreachable/unconfigured.
    # No-ops for non-paid event types; never raises.
    # offer_id (ASC offer reference name, when the purchase redeemed an
    # offer code) feeds ONLY the ops email — it is not part of the CQ
    # wire shape below.
    from app.services.subscription_alerts import notify_purchase
    await notify_purchase(user_id, old_tier, new_tier, event_type,
                          offer_id=offer_id, environment=environment)

    # Subscriber welcome letter: queued ~1h out on the first paid event,
    # never for offer-code gifts. Best-effort like everything else here.
    from app.services.welcome_email import enqueue as welcome_enqueue
    await welcome_enqueue(user_id, new_tier, event_type, offer_id=offer_id)

    settings = get_settings()
    if not settings.cq_base_url:
        return

    from datetime import datetime, timezone
    body = {
        "old_tier": old_tier,
        "new_tier": new_tier,
        "event_type": event_type,
        "occurred_at": occurred_at or datetime.now(timezone.utc).isoformat(),
    }

    try:
        client = _get_client()
        auth_headers = await _get_auth_headers(app_id)
        resp = await client.post(
            f"/v1/users/{user_id}/tier-change",
            json=body,
            headers=auth_headers,
        )
        resp.raise_for_status()
        logger.info(
            "cq_tier_change_ok",
            extra={"user_id": user_id, "old": old_tier, "new": new_tier, "event": event_type},
        )
    except Exception as e:
        logger.warning(
            "cq_tier_change_error",
            extra={"user_id": user_id, "event": event_type, "error": str(e)},
        )


# --- Rundown routing (Context Flow Contract v1, item 3) ---
#
# Recall is a ranked injection block by design; inventory-style questions
# ("give me everything across all meetings") need the whole project
# dossier. GP detects those deterministically on the question portion,
# fails open to normal recall, and injects the meeting-grouped quilt
# instead of the recall block.

_RUNDOWN_HINTS = (
    # en
    "everything you have", "everything you know", "everything you remember",
    "everything from memory", "everything in memory", "all memories",
    "all the memories", "all your memories", "complete rundown",
    "full rundown", "complete summary across", "complete history",
    "brain dump", "as much information as you can",
    "all commitments and blockers across",
    # es
    "todo lo que sabes", "todo lo que tienes", "todas las memorias",
    "resumen completo de todo",
    # ja
    "すべての記憶", "全ての記憶", "覚えていることをすべて",
)

DOSSIER_LIMIT = 150  # CQ suggested 100-150; tune after the three-way test


def is_rundown_ask(question: str) -> bool:
    """Deterministic, conservative: misses fall open to normal recall
    (the contract's design), so the list optimizes precision."""
    q = (question or "").lower()
    return any(h in q for h in _RUNDOWN_HINTS)


async def quilt_dossier(user_id: str, project_id: str | None,
                        app_id: str | None = None,
                        limit: int | None = DOSSIER_LIMIT,
                        max_age_days: int | None = None) -> dict | None:
    """GET /v1/quilt/{user_id}?project_id&group_by=origin&limit — the
    complete scoped memory, meeting-grouped, newest first. None on any
    failure (caller falls back to recall).

    `limit=None` OMITS the parameter, which is how CQ returns everything:
    their cap is caller-supplied and absent by default. That is the right
    call for an artifact whose job is COUNTING, where a truncated input
    produces a confidently wrong number in a cell. Measured 2026-08-17:
    Scott's own quilt reports `total_available` 2136 against the 500 we
    were asking for, so the counting artifact was seeing under a quarter
    of the material and had no way to say so.
    """
    settings = get_settings()
    if not settings.cq_base_url:
        return None
    try:
        # A WALL CLOCK over the token mint and the GET together, the way
        # #1283 bounded recall (QA r6, 2026-12-08). httpx's timeout is per
        # operation, so a stalled mint (its own 5 s client default) sat
        # OUTSIDE the dossier budget: with CQ stalled the rundown turn held
        # 10 s before it even began its recall fallback. Same 5 s dial, now
        # the whole hold.
        async with asyncio.timeout(settings.cq_dossier_timeout_ms / 1000.0):
            client = _get_client()
            resp = await client.get(
                f"/v1/quilt/{user_id}",
                # project_id is a FILTER, not the boundary (CQ, 2026-08-15):
                # omitting it returns the user-scoped sync and group_by=origin
                # still yields the meetings array. That is what lets a chat
                # turn with no project still compute recurrence, at the cost
                # of pulling every project at once, so the cap matters MORE
                # there rather than less.
                params={**({"project_id": project_id} if project_id else {}),
                        "group_by": "origin",
                        # Omitted entirely when None: CQ defaults to no cap,
                        # and sending one is what makes them truncate.
                        **({"limit": limit} if limit is not None else {}),
                        # Plus recall window (CQ #297, second commit): same
                        # predicate as /v1/recall, applied before the count so
                        # total_available is the windowed population. Absent =
                        # untouched; 0 is a 422 on their side, never a sentinel.
                        **({"max_age_days": max_age_days}
                           if isinstance(max_age_days, int) and not isinstance(max_age_days, bool)
                           and max_age_days >= 1 else {})},
                headers=await _get_auth_headers(app_id),
                timeout=httpx.Timeout(settings.cq_dossier_timeout_ms / 1000.0),
            )
            resp.raise_for_status()
            data = resp.json()
            logger.info(
                "cq_dossier_ok project=%s meetings=%d flat_facts=%d actions=%d",
                project_id, len(data.get("meetings") or []),
                len(data.get("facts") or []), len(data.get("action_items") or []),
            )
        return data
    except Exception as e:
        logger.warning("cq_dossier_failed project=%s: %s %s — falling back to recall",
                       project_id, type(e).__name__, e)
        return None


def _format_patch(p: dict) -> str:
    bits = [f"[{p.get('patch_type') or p.get('category') or 'fact'}] {p.get('fact', '')}".rstrip()]
    if p.get("owner"):
        bits.append(f"(owner: {p['owner']})")
    if p.get("deadline_date") or p.get("deadline"):
        bits.append(f"(deadline: {p.get('deadline_date') or p.get('deadline')})")
    return " ".join(bits)


def _is_shelved(patch: dict) -> bool:
    """Did the user set this one aside?

    CQ stamps `shelved_at` and deliberately leaves the patch ACTIVE: it
    keeps flowing through /v1/quilt and their recall still finds it, so
    the assistant can still answer "did Vijay ever owe me the hardware
    POC?". That is the right call for a question ABOUT the past and the
    wrong one for this block, which is a list of what is still owed. A
    user who taps "Let it go" and then hears the assistant chase the
    item anyway does not experience a subtle distinction between a
    to-do list and a memory; they experience the button not working.

    Verified on the wire 2026-08-19 rather than read off a design note:
    `shelved_at` is a TOP-LEVEL key on every patch row CQ returns (86 of
    86 on a real account, null on all of them today, because prod has
    zero shelved items so far). It is deliberately not read out of
    `metadata` -- that nesting is real for our capture REQUEST shape and
    is not how their response rows are built.

    This filter covers this block only. Their recall path is a separate
    query that intentionally still surfaces shelved items, so it is not
    fixed here and was never ours to fix.
    """
    return bool(patch.get("shelved_at"))


def format_dossier(data: dict, limit: int | None = DOSSIER_LIMIT) -> str:
    """The injection block. Meeting-grouped, newest first (CQ's ordering);
    origin-less patches (user-scoped) follow in flat sections. server_time
    is never rendered — the block must stay byte-stable within CQ's
    stability window (contract item 6) for prompt caching."""
    lines: list[str] = []
    seen: set = set()
    total = 0
    shelved = 0
    meetings = data.get("meetings") or []
    for i, m in enumerate(meetings, 1):
        rendered = []
        for p in (m.get("patches") or []):
            if p.get("patch_id") in seen:
                continue
            seen.add(p.get("patch_id"))
            if _is_shelved(p):
                shelved += 1
                continue
            rendered.append(p)
        # A meeting with nothing left to show gets no heading. Previously
        # this could only happen through dedup; shelving makes it likely,
        # and a bare "## Meeting 3 of 5" with no patches under it is a
        # confusing thing to put in a prompt.
        if not rendered:
            continue
        # NOT the date of the meeting, and the heading must not imply it
        # is. CQ never persists a meeting date: one arrives at ingest, is
        # spent resolving relative deadlines, and is dropped, so every
        # timestamp CQ serves is an ingest clock (CQ, 2026-08-22). GP
        # cannot supply one either, because the capture body we POST to
        # /v1/memory carries no timestamp field at all, only user_id,
        # interaction_type, content and the metadata allowlist.
        #
        # This heading used to read "## Meeting 1 of 5 (2026-08-11)",
        # which the model reads as the day the meeting happened. Live
        # capture usually runs minutes after the meeting so it was usually
        # right by accident, and on any backfill or delayed send every
        # meeting collapses onto the importer's date and the model
        # confidently narrates a week that never happened. Saying what the
        # stamp actually is keeps the recency signal, which is worth
        # having, without asserting a fact nobody on this hop knows.
        # SS caught the same shape in CQ's own sparkline design before it
        # shipped; this is that bug wearing GP's colours.
        stamp = (rendered[0].get("created_at") or "")[:10]
        lines.append(f"## Meeting {i} of {len(meetings)}"
                     + (f" (added to memory on {stamp})" if stamp else ""))
        for p in rendered:
            lines.append(_format_patch(p))
            total += 1
        lines.append("")
    flat = []
    for key in ("action_items", "facts"):
        for p in (data.get(key) or []):
            if p.get("patch_id") in seen:
                continue
            if _is_shelved(p):
                seen.add(p.get("patch_id"))
                shelved += 1
                continue
            flat.append(p)
    if flat:
        lines.append("## Not tied to a specific meeting")
        for p in flat:
            seen.add(p.get("patch_id"))
            lines.append(_format_patch(p))
            total += 1
        lines.append("")
    # NO completeness claim. The block holds what it holds, and the count
    # is the count of what is rendered. "complete stored memory" was the
    # word that turned an omission into a lie: once shelved patches are
    # filtered out the block is NOT complete stored memory, so the claim
    # was false and the footnote existed only to repair it (CQ, 19.6).
    # Describing the contents needs no footnote.
    header = (f"[PROJECT MEMORY DOSSIER: "
              f"{total} patches across {len(meetings)} meetings]")
    # The shelved count goes to the log, NOT into the block. The counting
    # artifact is code and can be told out of band; the model is the one
    # consumer that must not be told, because telling it hands it
    # something to say. A line reading "1 shelved patch omitted, do not
    # chase it" is a fact plus an instruction about that fact, and the
    # failure is the assistant announcing "there is one thing you set
    # aside" to the user whose whole request was that it stop coming up.
    # The disclosure meant to prevent a leak becomes the leak.
    if shelved:
        logger.info("cq_dossier_shelved_omitted count=%d rendered=%d",
                    shelved, total)
    # Prefer CQ's own disclosure over inferring one. They now return
    # `truncated` and `total_available`, and the total is counted BEFORE
    # the cap, so it is the real denominator rather than a guess. The old
    # `total >= limit` test could only ever say "possibly", and said it
    # wrongly whenever the count landed on the cap by coincidence.
    if data.get("truncated"):
        _avail = data.get("total_available")
        header += ("\n(dossier truncated: showing " + str(total) + " of "
                   + (str(_avail) if _avail is not None else "more")
                   + " stored patches, so counts here are a FLOOR)")
    elif limit is not None and total >= limit:
        header += f"\n(dossier capped at the {limit} most recent patches)"
    return header + "\n\n" + "\n".join(lines).strip()


# --- Correction lane (Context Flow Contract item 9) ---
#
# A user who spots a wrong memory in a chat answer corrects it in place
# ("set the record straight, Robin owns that"). GP detects it
# deterministically and captures interaction_type="correction" carrying
# the user's words (NEVER the model's response) plus scope and the
# recall block that was in context. CQ extracts the corrected fact as a
# declared patch, matches the contradicted patch (in-context candidates
# first), archives it, connects with role "replaces". Unmatched
# corrections land as regular declared patches — never dropped — so
# this list optimizes PRECISION: a false positive creates a junk patch.

_CORRECTION_HINTS = (
    # en
    "set the record straight", "correct the record", "correct that memory",
    "correction:", "for the record,", "update the record",
    "update your memory", "fix the memory", "fix that memory",
    "that memory is wrong", "the record should say",
    "your memory is wrong about", "remember it as",
    # es
    "corrige el registro", "para que conste,", "corrige esa memoria",
    # ja
    "記録を訂正", "記憶を修正",
)


def is_correction_ask(question: str) -> bool:
    q = (question or "").lower()
    return any(h in q for h in _CORRECTION_HINTS)


# --- Completion lane (Context Flow Contract item 10) ---
#
# "That blocker is done" said in chat actually closes it — same pipe as
# tap-to-complete, flowing the completed array through delta sync. The
# stakes are HIGHER than corrections: a false-positive correction makes
# a junk patch; a false-positive completion closes a real commitment.
# The hint list is therefore even tighter — explicit done/resolved
# statements only, never questions or futures.

_COMPLETION_HINTS = (
    # en — declarative completion statements
    "mark that as done", "mark it as done", "mark that complete",
    "mark it complete", "that blocker is done", "that blocker is resolved",
    "that task is done", "that's done now", "that is done now",
    "we finished that", "consider it done", "that commitment is complete",
    "close that out", "you can close that",
    # es
    "marca eso como hecho", "eso ya está resuelto", "ciérralo",
    # ja
    "完了にして", "それは完了した",
)


def is_completion_ask(question: str) -> bool:
    q = (question or "").lower()
    return any(h in q for h in _COMPLETION_HINTS)
