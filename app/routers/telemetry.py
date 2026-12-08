"""Anonymous telemetry events for app + meeting lifecycle tracking.

Wire shape (no JWT required, works pre-login):

  POST /v1/events/ping
  {
    "event_type": "app_start" | "meeting_start" | "meeting_stop",
    "device_id": "...",                  // required, iOS identifierForVendor
    "user_id":   "..." | null,           // optional, sent when logged in
    "meeting_id": "..." | null,          // optional, ties meeting_start/_stop
    "model_id":  "..." | null,           // optional, AI model used (meeting events)
    "app_version": "..." | null,         // optional
    "os_version":  "..." | null,         // optional
    "duration_seconds": int | null       // optional, computed by iOS on meeting_stop
  }
  -> 204 No Content

Storage: raw events live in `telemetry_events` with a 30-day TTL (purged at
startup; see app/database.py). Daily aggregates land in
`telemetry_daily_rollups` (kept indefinitely; computed by
app.services.telemetry_rollup).

Anti-abuse: per-IP rate limit (60 events/min/IP by default), source IP is
hashed (SHA-256) before persistence so we don't store raw IPs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.database import get_db

logger = logging.getLogger(__name__)

router = APIRouter()

_EVENT_TYPES = ("app_start", "meeting_start", "meeting_stop",
                "onboarding_completed", "config_decode_failed",
                "companion_start", "companion_linked",
                "companion_session_start", "companion_session_stop",
                "help_viewed", "tour_viewed")

# Shoulder Surf Companion (Mac + Windows), 2026-09-29, agreed with SS. These
# land in companion_events, never telemetry_events: the iPhone's
# new-installs trend and distinct_devices read that table.
_COMPANION_TYPES = frozenset({"companion_start", "companion_linked",
                              "companion_session_start", "companion_session_stop"})
_COMPANION_PLATFORMS = frozenset({"mac", "windows"})
# One CPU vocabulary across platforms, matching the download redirect's
# ?arch= (SS, 2026-09-29: the Mac reports x86_64, Windows x64).
_ARCH_ALIASES = {"x86_64": "x64", "amd64": "x64", "x64": "x64", "aarch64": "arm64", "arm64": "arm64"}

# Which block each Help or tour event carries.
_HELP_TOUR_BLOCKS = {"help_viewed": "help", "tour_viewed": "tour"}

# Unknown keys used to vanish silently (Pydantic's default), a 204 on a field
# nobody stored: the to_name shape. They are still accepted, because an old
# client sending a key we never modelled must not lose its event, but each
# new (event, app, keys) combination is logged once per process.
_UNKNOWN_KEYS_SEEN: set[tuple] = set()

# UUID v4-ish shape; iOS identifierForVendor is a UUID. Loose enough to
# accept any uppercased/lowercased UUID without being strict about version.
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Per-IP rate limit for this endpoint. 60/min is generous for normal use
# (one event every 1s for a full minute) and tight enough to bound abuse.
_PING_RPM_PER_IP = 60


class OnboardingStep(BaseModel):
    """One onboarding page and how long the user dwelled on it. `step` is a
    canonical id from the agreed vocabulary (see the wire contract). Dwell is
    measured off the pager, paused on backgrounding."""
    step: str = Field(..., min_length=1, max_length=48)
    dwell_ms: int = Field(..., ge=0, le=86_400_000)  # 24h/step sanity cap


class OnboardingPayload(BaseModel):
    """First-run onboarding funnel outcome. All behavioral, no PII: the name
    and the voice-enrollment audio never leave the device, only booleans.
    Carried on event_type='onboarding_completed', flushed on background if
    onboarding is still in progress so we capture drop-off, not just
    completers. Joined to conversion on device_id."""
    total_duration_ms: int | None = Field(default=None, ge=0, le=7 * 86_400_000)
    completed: bool                                  # completed vs abandoned
    tour_skipped: bool = False
    name_provided: bool = False
    voice_enrolled: bool = False
    auth_choice: Literal["apple", "on_device"] | None = None
    abandoned_at_step: str | None = Field(default=None, max_length=48)
    steps: list[OnboardingStep] = Field(default_factory=list, max_length=40)


# Help and tour use (Shoulder Surf 1.21, 2026-11-25). Ids are short slugs
# and every number is bounded. The one free-text field is the Help search
# text (`help.searches[].q`, owner's call the same day): it is normalized,
# length-capped and run through the drop patterns below before it is stored,
# and it is never written to an application log. What a person asked in
# Help does not travel at all, only the fact that they did.
_SLUG_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
# BCP-47 style ("pt-BR", "zh-Hans-CN"). An underscore separator is accepted
# as well because Locale.identifier writes "pt_BR"; the read side folds it
# to a hyphen. Length is capped by the field (16).
_LANGUAGE_PATTERN = r"^[A-Za-z]{2,3}([-_][A-Za-z0-9]{1,8})*$"
_DAY_MS = 86_400_000
_MAX_SLIDES = 200

# A Help search is dropped (the event is still stored) when its normalized
# text looks like personal data. Run on the lowercased, whitespace-collapsed
# form. Deliberately greedy: losing an odd legitimate query ("file.pdf")
# costs nothing, keeping somebody's address does.
#   email: anything@anything.anything
#   URL:   a scheme, a leading www., or a bare domain (label.tld, the tld
#          two or more letters)
#   phone: 7 or more digits in a row once spaces, dashes, dots and
#          parentheses are removed ("iphone 17 pro" has two)
_Q_MAX_CHARS = 100
_Q_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_Q_URL_RE = re.compile(
    r"[a-z][a-z0-9+.-]*://|\bwww\.|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b")
_Q_PHONE_STRIP_RE = re.compile(r"[\s\-.()]")
_Q_PHONE_RE = re.compile(r"\d{7,}")


def normalize_help_text(text: str) -> str:
    """The stored form of free text typed into Help (a search, or a question
    put to Ask): lowercased, runs of whitespace collapsed to one space."""
    return " ".join(text.lower().split())


def _looks_personal(q: str) -> bool:
    """True when a normalized search looks like an email address, a URL or
    a phone number. See the patterns above."""
    return bool(_Q_EMAIL_RE.search(q) or _Q_URL_RE.search(q)
                or _Q_PHONE_RE.search(_Q_PHONE_STRIP_RE.sub("", q)))


class HelpSearch(BaseModel):
    """One search typed into Help: the text, and whether an article was
    opened from its results. Exactly these two keys."""
    model_config = ConfigDict(extra="forbid")

    # The raw cap only bounds the work; the real limit is on the normalized
    # text, below.
    q: str = Field(..., max_length=1000)
    opened: bool

    @field_validator("q")
    @classmethod
    def _normalize_q(cls, v: str) -> str:
        # Checked on the text as sent: collapsing whitespace first would
        # turn a newline or a tab into a space and let it through.
        if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in v):
            raise ValueError("q must not contain control characters or newlines")
        q = normalize_help_text(v)
        if not 1 <= len(q) <= _Q_MAX_CHARS:
            raise ValueError(f"q must be 1 to {_Q_MAX_CHARS} characters after trimming")
        return q


class HelpArticleView(BaseModel):
    """One Help article opened in the visit and how long it stayed open."""
    id: str = Field(..., pattern=_SLUG_PATTERN)
    dwell_ms: int = Field(..., ge=0, le=_DAY_MS)


class HelpPayload(BaseModel):
    """One visit to the Help screen, sent once when it closes. Carried on
    event_type='help_viewed': which articles (by slug) and for how long,
    whether search, Ask and What's New were used, and the search text
    itself (normalized and screened, see HelpSearch and _clean_searches)."""
    entry: Literal["settings", "listen_mode", "other"]
    duration_ms: int = Field(..., ge=0, le=_DAY_MS)
    articles: list[HelpArticleView] = Field(default_factory=list, max_length=50)
    searched: bool
    # What they searched for. Optional; the 20 is counted on what was sent,
    # before anything is dropped or merged.
    searches: list[HelpSearch] = Field(default_factory=list, max_length=20)
    asked: bool
    whats_new_opened: bool

    @model_validator(mode="after")
    def _clean_searches(self):
        if self.searches and not self.searched:
            raise ValueError("searched must be true when searches is not empty")
        # Drop what looks personal, then one entry per text: opened if any
        # copy was. First-seen order is kept.
        kept: dict[str, HelpSearch] = {}
        for s in self.searches:
            if _looks_personal(s.q):
                continue
            if s.q in kept:
                kept[s.q].opened = kept[s.q].opened or s.opened
            else:
                kept[s.q] = s
        self.searches = list(kept.values())
        return self


class TourPayload(BaseModel):
    """One viewing of the "How Shoulder Surf Works" tour opened outside
    first-run onboarding, sent when it closes. Carried on
    event_type='tour_viewed'. The first-run tour stays on
    onboarding_completed, so entry "onboarding" is not accepted here."""
    entry: Literal["settings", "other"]
    duration_ms: int = Field(..., ge=0, le=_DAY_MS)
    slides_total: int = Field(..., ge=0, le=_MAX_SLIDES)
    slides_seen: int = Field(..., ge=0, le=_MAX_SLIDES)
    last_slide: str | None = Field(default=None, pattern=_SLUG_PATTERN)
    completed: bool
    narration_on: bool
    language: str | None = Field(default=None, max_length=16, pattern=_LANGUAGE_PATTERN)

    @model_validator(mode="after")
    def _seen_within_total(self):
        if self.slides_seen > self.slides_total:
            raise ValueError("slides_seen must not exceed slides_total")
        return self


class ConfigDecodeFailurePayload(BaseModel):
    """A served config the client could not decode.

    Carried on event_type='config_decode_failed'. The client fires it once
    per file per process: repetition across launches is the signal,
    repetition inside one launch is noise.

    `reason` is schema-only by contract on the client side (error kind,
    coding path, expected type, never a decoded value), e.g.
    "typeMismatch expected=String at=providers[0].apiFormat". We cap its
    length rather than parse it, so a future formatter change cannot turn
    this into an accidental content channel.
    """
    file: str = Field(..., min_length=1, max_length=64)
    reason: str = Field(..., min_length=1, max_length=512)
    byte_count: int | None = Field(default=None, ge=0)


_APP_VERSION_PATTERN = r"^\d{1,4}(\.\d{1,4}){0,3}( ?\(\d{1,8}\)|[-+][0-9A-Za-z.]{1,16})?$"


class PingEvent(BaseModel):
    # Allow, then REPORT: see _UNKNOWN_KEYS_SEEN.
    model_config = ConfigDict(extra="allow")

    event_type: Literal["app_start", "meeting_start", "meeting_stop",
                        "meeting_heartbeat",
                        "onboarding_completed", "config_decode_failed",
                        "companion_start", "companion_linked",
                        "companion_session_start", "companion_session_stop",
                        "help_viewed", "tour_viewed"]
    device_id: str = Field(..., min_length=1, max_length=128)
    user_id: str | None = Field(default=None, max_length=64)
    meeting_id: str | None = Field(default=None, max_length=64)
    model_id: str | None = Field(default=None, max_length=128)
    # A marketing version: digits and dots, with an optional build or
    # pre-release suffix ("1.20", "1.20.1", "1.20 (2617)", "1.21-beta2").
    # Anything else is refused with 422 (2026-12-08): this endpoint takes no
    # auth, and a value like "<img src=x onerror=...>" stored here reached
    # the admin Users tab. The page escapes it too; this keeps it out.
    app_version: str | None = Field(default=None, max_length=32, pattern=_APP_VERSION_PATTERN)
    # CFBundleVersion (numeric build string, e.g. "777"). Closes the
    # same-marketing-version blind spot (2026-07-22: builds 749 and 777
    # were both "1.14" and indistinguishable on the wire). Optional so
    # older builds still validate.
    app_build: str | None = Field(default=None, max_length=16)
    os_version: str | None = Field(default=None, max_length=32)
    duration_seconds: int | None = Field(default=None, ge=0, le=86400 * 7)
    # Meetings in progress (agreed with SS, 2026-10-09). A meeting_heartbeat
    # rides the client's existing 60 s recording timer with duration_seconds
    # on the same clock as meeting_stop; `paused` is true while the user has
    # the phone mic paused (the engine stops, and iOS may suspend the app, so
    # a silent heartbeat is "paused, suspended or dead", never just dead).
    paused: bool | None = None
    # On meeting_stop: "recovered" marks a stop the user never pressed, sent
    # on next launch for a meeting the app died in with NO warning (a crash,
    # a watchdog kill, iOS reclaiming a suspended app), with the duration of
    # its last heartbeat. "app_quit" (agreed with SS, 2026-10-12, Scott
    # approved on their side) is the user swiping the app away mid-recording:
    # iOS warns the app a few seconds ahead and it sends the stop with the
    # elapsed duration at that moment, through the same durable queue, so it
    # may land at the next launch. Absent or "user" is an ordinary stop (they
    # tapped End).
    stop_reason: Literal["user", "app_quit", "recovered"] | None = None
    # On meeting_start: crash recovery mints a NEW meeting_id and this names
    # the one it continues, so the two halves read as one meeting.
    resumed_from_meeting_id: str | None = Field(default=None, max_length=64)
    # Raw Apple sysctl `hw.machine` code (e.g. "iPhone17,3"). Server maps
    # to a marketing name at query time via app/services/device_models.py
    # so iOS doesn't need to ship a translation table.
    device_model: str | None = Field(default=None, max_length=64)
    # BCP-47ish locale string from `Locale.current.identifier` (e.g.
    # "en_US", "ja_JP"). Used for market segmentation in the dashboard.
    app_locale: str | None = Field(default=None, max_length=16)
    # Onboarding funnel outcome, present only on event_type=='onboarding_completed'.
    onboarding: OnboardingPayload | None = None
    # Help and tour use, each present only on its own event_type.
    help: HelpPayload | None = None
    tour: TourPayload | None = None
    # Distribution channel, from StoreKit 2 AppTransaction.environment
    # (Apple-signed, present for every install): "production" = App Store,
    # "sandbox" = TestFlight, "xcode" = local dev. Lets the dashboard split
    # TestFlight vs App Store usage. Optional so older builds still validate.
    distribution: str | None = Field(default=None, max_length=16)
    # Present only on event_type=='config_decode_failed'.
    config_decode: ConfigDecodeFailurePayload | None = None
    # Companion events (2026-09-29). The companion sends platform (mac|
    # windows), arch and first_run (true on an install's first launch). The
    # PHONE sends its own companion_linked with its device_id and user_id plus
    # companion_device_id / companion_platform / companion_version.
    platform: str | None = Field(default=None, max_length=16)
    arch: str | None = Field(default=None, max_length=16)
    first_run: bool | None = None
    companion_device_id: str | None = Field(default=None, max_length=128)
    companion_platform: str | None = Field(default=None, max_length=16)
    companion_version: str | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def _companion_shape(self):
        if self.event_type not in _COMPANION_TYPES:
            return self
        if self.companion_device_id is not None:
            # The phone's companion_linked.
            if self.event_type != "companion_linked":
                raise ValueError("companion_device_id is only valid on companion_linked")
            if not _UUID_RE.match(self.companion_device_id):
                raise ValueError("companion_device_id must be a UUID")
            if self.companion_platform not in _COMPANION_PLATFORMS:
                raise ValueError("companion_platform must be mac or windows")
        elif self.platform not in _COMPANION_PLATFORMS:
            raise ValueError("platform must be mac or windows on a companion event")
        return self

    @model_validator(mode="after")
    def _require_config_decode_payload(self):
        if self.event_type == "config_decode_failed" and self.config_decode is None:
            raise ValueError("config_decode payload required for config_decode_failed")
        if self.event_type != "config_decode_failed" and self.config_decode is not None:
            raise ValueError("config_decode payload only valid on config_decode_failed")
        return self

    @model_validator(mode="after")
    def _require_onboarding_payload(self):
        # The onboarding block is mandatory for its event and meaningless on
        # the lifecycle events; keep the two shapes from bleeding into each
        # other.
        if self.event_type == "onboarding_completed" and self.onboarding is None:
            raise ValueError("onboarding payload required for onboarding_completed")
        if self.event_type != "onboarding_completed" and self.onboarding is not None:
            raise ValueError("onboarding payload only valid on onboarding_completed")
        return self

    @model_validator(mode="after")
    def _require_help_and_tour_payloads(self):
        # Same rule as onboarding: each block is mandatory on its own event
        # and rejected on every other one.
        for event, block in (("help_viewed", "help"), ("tour_viewed", "tour")):
            present = getattr(self, block) is not None
            if self.event_type == event and not present:
                raise ValueError(f"{block} payload required for {event}")
            if self.event_type != event and present:
                raise ValueError(f"{block} payload only valid on {event}")
        return self


def _client_ip(request: Request) -> str:
    """Best-effort client IP. Honors X-Forwarded-For (proxy chain) then
    falls back to the socket peer. Returns empty string when neither
    yields a value (e.g., test client without scope.client).
    """
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        # First entry is the original client (proxy chain appends).
        return fwd.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return ""


def _ip_hash(ip: str) -> str:
    if not ip:
        return ""
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()


@router.post("/events/ping", status_code=204)
async def ping(
    body: PingEvent,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
) -> Response:
    """Persist a single lifecycle event. Returns 204 on success.

    No auth required by design — iOS pings before login and we want
    funnel data. Rate-limited per IP; rejects with 429 on overflow.
    """
    # Shape validation already enforced by Pydantic (Literal, length caps).
    # Extra UUID-shape check on device_id to keep the table clean.
    if not _UUID_RE.match(body.device_id):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_request",
                "message": "device_id must be a UUID",
            },
        )

    # Per-IP rate limit. Hashed IP is the bucket key so the in-memory
    # limiter and the persisted column use the same identifier.
    rate_limiter = request.app.state.rate_limiter
    ip = _client_ip(request)
    ip_h = _ip_hash(ip)
    if ip_h:
        allowed, retry_after = rate_limiter.check(f"ping:{ip_h}", _PING_RPM_PER_IP)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "rate_limited",
                    "message": f"Telemetry rate limit hit; retry in {retry_after}s",
                    "details": {"retry_after": retry_after},
                },
            )

    if body.model_extra:
        key = (body.event_type, getattr(request.state, "app_id", "unknown"),
               tuple(sorted(body.model_extra)))
        if key not in _UNKNOWN_KEYS_SEEN:
            _UNKNOWN_KEYS_SEEN.add(key)
            logger.warning("ping_unknown_fields event=%s app=%s keys=%s (accepted, NOT stored)",
                           key[0], key[1], ",".join(key[2]))

    if body.event_type in _COMPANION_TYPES:
        await _store_companion_event(db, body, request, ip, ip_h)
        return Response(status_code=204)

    # A heartbeat is one UPSERT per meeting, not an event row: a four-hour
    # meeting would otherwise add 240 rows to a table whose KPIs are COUNT(*).
    # Read by /webhooks/admin/meetings/live. A beat without a meeting_id has
    # nothing to attach to and is dropped with a 204 (never a client error).
    if body.event_type == "meeting_heartbeat":
        if body.meeting_id:
            now_iso = datetime.now(timezone.utc).isoformat()
            await db.execute(
                """INSERT INTO meeting_heartbeats
                       (meeting_id, device_id, app_id, first_at, received_at,
                        duration_seconds, paused, beats)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                   ON CONFLICT(meeting_id) DO UPDATE SET
                       received_at = excluded.received_at,
                       duration_seconds = excluded.duration_seconds,
                       paused = excluded.paused,
                       beats = beats + 1""",
                (body.meeting_id, body.device_id,
                 getattr(request.state, "app_id", "unknown"), now_iso, now_iso,
                 body.duration_seconds, 1 if body.paused else 0),
            )
            await db.commit()
        return Response(status_code=204)

    # Durable device first-seen, feeding the dashboard's new-installs
    # trend. Raw telemetry purges at 30 days; this row never does, so a
    # device quiet for a month doesn't count as "new" again. Runs before
    # the onboarding branch so every event type pins it. Anonymous
    # (device_id only), same retention standing as the daily rollups.
    now_iso = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT OR IGNORE INTO telemetry_devices (device_id, first_seen_at) "
        "VALUES (?, ?)",
        (body.device_id, now_iso),
    )

    # Onboarding funnel: a richer, distinct event that lands in its own table
    # (one row per finished-or-abandoned onboarding), keyed by device_id for
    # the conversion join. No geo needed (first-run, not geo-targeted), so
    # branch before the lookup.
    if body.event_type == "onboarding_completed":
        ob = body.onboarding
        await db.execute(
            """INSERT INTO onboarding_events
               (id, device_id, app_id, received_at, total_duration_ms,
                completed, tour_skipped, name_provided, voice_enrolled,
                auth_choice, abandoned_at_step, steps, app_version,
                os_version, device_model, app_locale, distribution)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                body.device_id,
                getattr(request.state, "app_id", "unknown"),
                now_iso,
                ob.total_duration_ms,
                int(ob.completed),
                int(ob.tour_skipped),
                int(ob.name_provided),
                int(ob.voice_enrolled),
                ob.auth_choice,
                ob.abandoned_at_step,
                json.dumps([s.model_dump() for s in ob.steps]),
                body.app_version,
                body.os_version,
                body.device_model,
                body.app_locale,
                body.distribution,
            ),
        )
        await db.commit()
        return Response(status_code=204)

    # Help and tour views: their own table, like onboarding, so the lifecycle
    # KPIs (which COUNT(*) telemetry_events) never count a Help visit as an
    # app event. `payload` is the validated block as JSON (search text in
    # its normalized form, personal-looking searches already dropped). No
    # geo and no IP hash: neither is read for these. Nothing here logs the
    # block.
    if body.event_type in _HELP_TOUR_BLOCKS:
        block = getattr(body, _HELP_TOUR_BLOCKS[body.event_type])
        await db.execute(
            """INSERT INTO help_tour_events
               (id, event_type, device_id, user_id, app_id, received_at,
                app_version, app_build, os_version, device_model, app_locale,
                distribution, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                body.event_type,
                body.device_id,
                body.user_id,
                getattr(request.state, "app_id", "unknown"),
                now_iso,
                body.app_version,
                body.app_build,
                body.os_version,
                body.device_model,
                body.app_locale,
                body.distribution,
                json.dumps(block.model_dump()),
            ),
        )
        await db.commit()
        return Response(status_code=204)

    # A served config the client could not decode. Its own table and its own
    # alert, because unlike everything else on this endpoint it is not
    # behavioral: it means a device is running the config compiled into the
    # app and will keep doing so until we fix the file. No geo (this is about
    # our payload, not the user), so branch before the lookup.
    if body.event_type == "config_decode_failed":
        cd = body.config_decode
        await db.execute(
            """INSERT INTO config_decode_failures
               (id, device_id, app_id, config_name, reason, byte_count,
                app_version, app_build, os_version, received_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                body.device_id,
                getattr(request.state, "app_id", "unknown"),
                cd.file,
                cd.reason,
                cd.byte_count,
                body.app_version,
                body.app_build,
                body.os_version,
                now_iso,
            ),
        )
        await db.commit()
        logger.warning(
            "config_decode_failed app=%s file=%s build=%s reason=%s",
            getattr(request.state, "app_id", "unknown"), cd.file,
            body.app_build, cd.reason,
        )
        # Alert immediately rather than waiting for repetition: this event is
        # proof, not inference. The subject dedups on what actually needs
        # fixing, so a whole fleet hitting one bad field is one incident.
        try:
            from app.config import get_settings
            from app.services.alerting import report_incident
            await report_incident(
                db,
                category="config_decode_loop",
                subject=f"reported:{getattr(request.state, 'app_id', 'unknown')}:"
                        f"{cd.file}:{body.app_build}:{cd.reason[:120]}",
                details={
                    "source": "client_report",
                    "app_id": getattr(request.state, "app_id", "unknown"),
                    "config": cd.file,
                    "reason": cd.reason,
                    "payload_bytes": cd.byte_count,
                    "app_version": body.app_version,
                    "app_build": body.app_build,
                    "meaning": (
                        "The client could not decode this config and is now "
                        "running the copy bundled in the app. The reason "
                        "names the coding path and expected type, so fix the "
                        "field it points at. Removing or renaming a required "
                        "field, changing a type, or restructuring a container "
                        "are what cause this; adding fields does not."
                    ),
                },
                from_addr=get_settings().alert_email_from,
            )
        except Exception:
            logger.exception("config_decode_failed: alert failed (non-fatal)")
        return Response(status_code=204)

    # Derive coarse geo from the raw IP, then it's discarded (only the hash and
    # the derived country/region/city persist; never the raw IP, no lat/long).
    # A meeting_stop is idempotent on meeting_id (SS, 2026-10-09): the client
    # queues stops and retries until a 2xx lands, so a 204 that is lost on
    # the way back makes the same stop arrive twice. Every reader sums or
    # counts stop rows, so the second copy would double that meeting's time.
    # The first one wins; the repeat is still a 204, or the client retries
    # it forever.
    if body.event_type == "meeting_stop" and body.meeting_id:
        dup = await (await db.execute(
            "SELECT 1 FROM telemetry_events WHERE event_type = 'meeting_stop' "
            "AND meeting_id = ? LIMIT 1", (body.meeting_id,))).fetchone()
        if dup:
            await db.commit()
            return Response(status_code=204)

    # City collection approved 2026-07-08 (#318 §9) — targeting on it is
    # guarded by the min-audience floor at campaign authoring and resolve.
    from app.services import geoip
    geo = geoip.lookup(ip) or {}

    await db.execute(
        """INSERT INTO telemetry_events
           (id, event_type, device_id, user_id, meeting_id, model_id,
            app_version, app_build, os_version, duration_seconds, ip_hash,
            received_at, device_model, app_locale, app_id, country, region,
            city, distribution, stop_reason, resumed_from_meeting_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(uuid.uuid4()),
            body.event_type,
            body.device_id,
            body.user_id,
            body.meeting_id,
            body.model_id,
            body.app_version,
            body.app_build,
            body.os_version,
            body.duration_seconds,
            ip_h,
            now_iso,
            body.device_model,
            body.app_locale,
            getattr(request.state, "app_id", "unknown"),
            geo.get("country"),
            geo.get("region"),
            geo.get("city"),
            body.distribution,
            body.stop_reason if body.event_type == "meeting_stop" else None,
            body.resumed_from_meeting_id if body.event_type == "meeting_start" else None,
        ),
    )
    await db.commit()
    return Response(status_code=204)


async def _store_companion_event(db: aiosqlite.Connection, body: PingEvent,
                                 request: Request, ip: str, ip_h: str) -> None:
    """One companion_events row; the companion's own events also refresh
    its companion_installs row (the phone's companion_linked does not: its
    device_id is the phone's)."""
    from app.services import geoip
    now_iso = datetime.now(timezone.utc).isoformat()
    country = (geoip.lookup(ip) or {}).get("country")
    phone_side = body.companion_device_id is not None
    arch = _ARCH_ALIASES.get((body.arch or "").lower(), body.arch)
    await db.execute(
        """INSERT INTO companion_events
           (id, event_type, device_id, user_id, app_id, platform, arch,
            first_run, app_version, app_build, os_version, app_locale,
            meeting_id, duration_seconds, companion_device_id,
            companion_platform, companion_version, ip_hash, country,
            received_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(uuid.uuid4()), body.event_type, body.device_id, body.user_id,
         getattr(request.state, "app_id", "unknown"),
         body.platform or ("ios" if phone_side else None), arch,
         None if body.first_run is None else int(body.first_run),
         body.app_version, body.app_build, body.os_version, body.app_locale,
         body.meeting_id, body.duration_seconds, body.companion_device_id,
         body.companion_platform, body.companion_version, ip_h, country,
         now_iso),
    )
    if not phone_side:
        await db.execute(
            """INSERT INTO companion_installs
               (device_id, platform, arch, first_seen_at, last_seen_at,
                last_version, last_build)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(device_id) DO UPDATE SET
                 last_seen_at = excluded.last_seen_at,
                 platform = excluded.platform,
                 arch = COALESCE(excluded.arch, companion_installs.arch),
                 last_version = COALESCE(excluded.last_version, companion_installs.last_version),
                 last_build = COALESCE(excluded.last_build, companion_installs.last_build)""",
            (body.device_id, body.platform, arch, now_iso, now_iso,
             body.app_version, body.app_build),
        )
    await db.commit()
