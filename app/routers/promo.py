"""Promo runtime (MVP) — serve creative, resolve a campaign on launch, ingest events.

This is the thin runtime on top of the campaign store (#293) and the CTA/cta_id
contract (#306). The decision engine is intentionally minimal for the first
sanity-check slice: pick the highest-priority active campaign for the requesting
app whose targeting matches, weighted-pick a variant (stable per device), and
let the client report impression/click/dismiss/convert. App scoping is by
`app_id` (X-App-ID), so a campaign only resolves for its own app — SS today,
TR later with no code change.

See docs/design/gp-promo-decision-engine.md. Reporting funnel: GET
/webhooks/admin/campaign/{id}/report.
"""

import copy
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, model_validator

from app.database import get_db
from app.dependencies import get_current_user_optional
from app.models.user import UserRecord
from app.services import offer_dispense, promo_assets

logger = logging.getLogger(__name__)

router = APIRouter()

_PROMO_EVENT_TYPES = {"impression", "dismiss", "click", "convert"}
_CAMPAIGN_JSON_COLS = ("targeting", "frequency", "placements", "variants")


def _parse_campaign(row) -> dict:
    """DB row -> dict with the JSON columns parsed (local copy to stay decoupled
    from the admin CRUD module)."""
    d = dict(row)
    for col in _CAMPAIGN_JSON_COLS:
        raw = d.get(col)
        try:
            d[col] = json.loads(raw) if raw else ({} if col in ("targeting", "frequency") else [])
        except (json.JSONDecodeError, TypeError):
            d[col] = {} if col in ("targeting", "frequency") else []
    return d


# Targeting dims that need the server-built device profile (telemetry lookup).
_PROFILE_KEYS = {"locales", "app_version", "meetings_recorded", "active_within_days", "device_families", "geo"}


def _semver(v: str) -> tuple:
    parts = []
    for p in str(v or "").split(".")[:3]:
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _version_in_range(version: str | None, rng: dict) -> bool:
    if not version:
        return False
    v = _semver(version)
    mn, mx = rng.get("min"), rng.get("max")
    if mn and v < _semver(mn):
        return False
    if mx and v > _semver(mx):
        return False
    return True


def _request_locale(header: str | None) -> str | None:
    """Primary language subtag from Accept-Language, KEEPING an explicit
    "en". config._parse_accept_language maps en -> None because it picks
    locale FILE suffixes (en = the unsuffixed default) — but promo needs
    the header's actual language: SS sends the app's RUNNING language
    (their 2026-07-14 fix), so an explicit en must beat the telemetry
    system-locale fallback or an English UI on a Spanish-system device
    draws Spanish copy and es-targeted campaigns."""
    if not header:
        return None
    first = header.split(",")[0].strip().split(";")[0].strip()
    lang = first.split("-")[0].lower()
    return lang or None


def _locale_matches(locale: str | None, targets: list) -> bool:
    if not locale:
        return False
    loc = locale.lower().replace("-", "_")
    lang = loc.split("_")[0]
    return any(loc == str(t).lower() or lang == str(t).lower() or loc.startswith(str(t).lower()) for t in targets)


def _device_family_matches(device: str | None, families: list) -> bool:
    if not device:
        return False
    norm = "".join(device.lower().split())  # "iPhone 16 Pro Max" -> "iphone16promax"
    return any(norm.startswith("".join(str(f).lower().split())) for f in families)


def _within_days(ts: str, days: int) -> bool:
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() <= days * 86400
    except Exception:
        return False


async def _device_profile(db: aiosqlite.Connection, device_id: str, user: UserRecord | None) -> dict:
    """Build the device targeting profile from telemetry — no client change.
    Latest locale / app_version / device family, lifetime meeting count, and
    last-active recency; tier / signed-in from the optional bearer user."""
    from app.services.device_models import to_marketing_name
    prof = {
        "locale": None, "app_version": None, "device": None,
        "meetings_recorded": 0, "last_active": None,
        "country": None, "region": None, "city": None,
        "tier": user.tier if user else None, "signed_in": user is not None,
        "ever_subscribed": user.ever_subscribed if user else None,
    }
    latest = await (await db.execute(
        "SELECT app_locale, app_version, device_model, received_at, country, region, city "
        "FROM telemetry_events WHERE device_id = ? ORDER BY received_at DESC LIMIT 1", (device_id,)
    )).fetchone()
    if latest:
        prof["locale"] = latest["app_locale"]
        prof["app_version"] = latest["app_version"]
        prof["device"] = to_marketing_name(latest["device_model"])
        prof["last_active"] = latest["received_at"]
        prof["country"] = latest["country"]
        prof["region"] = latest["region"]
        prof["city"] = latest["city"]
    agg = await (await db.execute(
        "SELECT SUM(CASE WHEN event_type = 'meeting_start' THEN 1 ELSE 0 END) AS meetings, "
        "MAX(received_at) AS last_active FROM telemetry_events WHERE device_id = ?", (device_id,)
    )).fetchone()
    if agg:
        prof["meetings_recorded"] = agg["meetings"] or 0
        prof["last_active"] = agg["last_active"] or prof["last_active"]
    return prof


# Anti-deanonymization floor for geo-targeted campaigns (#318 §9 approved):
# a campaign with ANY geo constraint is withheld while its matched geo segment
# is below this many distinct devices. targeting.min_audience can only RAISE
# the floor, never lower it. Enforced here at resolve and at campaign
# authoring (activation) in the admin CRUD.
GEO_MIN_AUDIENCE_FLOOR = 25


def _geo_floor(targeting: dict) -> int:
    return max(GEO_MIN_AUDIENCE_FLOOR, int(targeting.get("min_audience") or 0))


def _geo_constraint(targeting: dict) -> tuple[list, list, list]:
    """(countries, regions, cities) the campaign's geo block constrains on. Any
    may be empty (no constraint on that level). Absent geo block => all empty."""
    g = targeting.get("geo") or {}
    return (
        list(g.get("countries") or []),
        list(g.get("regions") or []),
        list(g.get("cities") or []),
    )


async def _geo_audience(db: aiosqlite.Connection, countries: list, regions: list, cities: list) -> int:
    """Distinct devices seen (within telemetry retention) whose stored geo matches
    the constraint — the privacy floor input. Levels are ANDed when several are
    present, matching _targeting_matches. City compares case-insensitively."""
    clauses, params = [], []
    if countries:
        clauses.append(f"country IN ({','.join('?' * len(countries))})")
        params += [str(c) for c in countries]
    if regions:
        clauses.append(f"region IN ({','.join('?' * len(regions))})")
        params += [str(r) for r in regions]
    if cities:
        clauses.append(f"LOWER(city) IN ({','.join('?' * len(cities))})")
        params += [str(c).lower() for c in cities]
    if not clauses:
        return 0
    row = await (await db.execute(
        f"SELECT COUNT(DISTINCT device_id) AS n FROM telemetry_events "
        f"WHERE {' AND '.join(clauses)}", params,
    )).fetchone()
    return (row["n"] if row else 0) or 0


def _targeting_matches(targeting: dict, user: UserRecord | None, profile: dict | None,
                       header_locale: str | None = None) -> bool:
    """Targeting. `user` is None for the unsigned base (BYOK / on-device), the
    prime cross-promo audience — a campaign with no constraint reaches them.
    Identity dims (users/tiers/signed_in) apply only when signed in. Profile dims
    (locales / app_version / meetings_recorded / active_within_days /
    device_families) use the server-built device profile; a dim we can't verify
    (no telemetry) does not match. Absent rule = no constraint on that dimension.
    Exception: the locales dim prefers `header_locale` (the client's EFFECTIVE
    app language from Accept-Language, sent by SS since their 2026-07-14 fix)
    over the profile's system locale — eligibility and content localization
    must read the same signal, or a system-en device running the UI in es is
    skipped by an es-targeted campaign whose copy would have served in Spanish.
    """
    p = profile or {}
    signed_in = targeting.get("signed_in")
    if signed_in is True and user is None:
        return False
    if signed_in is False and user is not None:
        return False
    users = targeting.get("users")
    if users:
        if user is None:
            return False
        identity = {user.id}
        if user.email:
            identity.add(user.email)
        if not identity.intersection(users):
            return False
    tiers = targeting.get("tiers")
    if tiers and (user is None or user.tier not in tiers):
        return False
    # Subscription history (e.g. offer-code "never subscribed" eligibility).
    # Anonymous = no record on our side = treated as never-subscribed: this
    # maximizes reach for never-subscribed campaigns, and Apple enforces the
    # real offer-code eligibility at redemption anyway. A known subscriber is
    # only matched by ever_subscribed:true.
    sub = targeting.get("subscription")
    if sub and "ever_subscribed" in sub:
        want = bool(sub["ever_subscribed"])
        have = bool(user.ever_subscribed) if user is not None else False
        if have != want:
            return False
    locales = targeting.get("locales")
    if locales and not _locale_matches(header_locale or p.get("locale"), locales):
        return False
    av = targeting.get("app_version")
    if av and not _version_in_range(p.get("app_version"), av):
        return False
    mr = targeting.get("meetings_recorded")
    if mr:
        n = p.get("meetings_recorded", 0) or 0
        if mr.get("min") is not None and n < mr["min"]:
            return False
        if mr.get("max") is not None and n > mr["max"]:
            return False
    awd = targeting.get("active_within_days")
    if awd:
        la = p.get("last_active")
        if not la or not _within_days(la, awd):
            return False
    fams = targeting.get("device_families")
    if fams and not _device_family_matches(p.get("device"), fams):
        return False
    countries, regions, cities = _geo_constraint(targeting)
    if countries and p.get("country") not in countries:
        return False
    if regions and p.get("region") not in regions:
        return False
    if cities:
        city = (p.get("city") or "").lower()
        if not city or city not in {str(c).lower() for c in cities}:
            return False
    return True


def _variant_renderable(variant: dict, profile: dict | None) -> bool:
    """Capability gate. A variant with min_app_version only renders on clients at
    or above that version. Fail closed: an unknown app_version (no telemetry)
    can't be confirmed capable, so a gated variant is withheld — this is what
    keeps a personalization token or a storekit_offer card off a build that
    can't substitute the token or redeem the code. Ungated variants serve to all.
    """
    mav = variant.get("min_app_version")
    if not mav:
        return True
    return _version_in_range((profile or {}).get("app_version"), {"min": mav})


def _campaign_capability_gated(c: dict) -> bool:
    return any(isinstance(v, dict) and v.get("min_app_version") for v in (c.get("variants") or []))


def _primary_subtag(locale: str | None) -> str | None:
    if not locale:
        return None
    return locale.lower().replace("-", "_").split("_")[0] or None


def _localize_variant(variant: dict, locale_tag: str | None) -> dict:
    """Apply the variant's per-locale content override and strip the
    authoring-side content_locales map from the wire. Overrides are PARTIAL:
    only the native fields a locale provides are replaced (title / body /
    ctas / media — ctas wholesale, so labels and actions stay paired).
    Unknown locale or no override -> the authored default, unchanged.

    An html variant localizes by `html_url` (2026-10-09, the I-765 card in
    N-400 Helper): the override swaps the page, so the language follows the
    app's Accept-Language, which the client sends as its EFFECTIVE language,
    instead of the device locale the webview would guess from."""
    served = {k: v for k, v in variant.items() if k != "content_locales"}
    override = (variant.get("content_locales") or {}).get(locale_tag or "")
    if not isinstance(override, dict):
        return served
    if isinstance(override.get("html_url"), str) and override["html_url"]:
        served["html_url"] = override["html_url"]
    native = dict(served.get("native") or {})
    for k in ("title", "body", "ctas", "media"):
        if k in override:
            native[k] = override[k]
    if native:
        served["native"] = native
    return served


def _pick_variant(variants: list, device_id: str, campaign_id: str) -> dict | None:
    """Weighted pick, stable per device so a user sees the same variant across
    launches (clean A/B buckets)."""
    weighted = [(v, max(int(v.get("weight", 0)), 0)) for v in variants if isinstance(v, dict)]
    total = sum(w for _, w in weighted)
    if total <= 0:
        return weighted[0][0] if weighted else None
    bucket = int(hashlib.sha256(f"{campaign_id}:{device_id}".encode()).hexdigest(), 16) % total
    acc = 0
    for variant, weight in weighted:
        acc += weight
        if bucket < acc:
            return variant
    return weighted[-1][0]


@router.get("/promo/assets/{name}")
async def serve_promo_asset(name: str):
    """Public: serve a promo creative — an HTML card (a variant's html_url) or an
    image a native card references (media.url). The live store wins over the
    bundled default, so creatives hot-reload without a deploy. Short cache so
    updates propagate fast."""
    path = promo_assets.resolve_path(name)
    if path is None:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(
        path, media_type=promo_assets.media_type_for(name),
        headers={"Cache-Control": "public, max-age=60"},
    )


def _placement_priority(campaign: dict, placement: str | None, feature: str | None):
    """Does this campaign want THIS moment, and at what priority?

    Returns the effective priority, or None when the campaign does not
    belong at the asked-for moment.

    Until 2026-08-04 resolve ignored `placements` completely: it returned
    the highest-priority matching campaign for the app whatever moment the
    client was asking about. That was harmless while "launch" was the only
    moment anyone rendered, and stops being harmless the instant a second
    one exists — a gate would have served the launch card, and the launch
    ping would have served gate copy with no gate around it.

    A campaign that declares no placements keeps the old behaviour and
    matches anything, so nothing already live changes shape.

    `feature` qualifies a gate placement. A placement entry may name one:

        {"placement": "feature_locked", "feature": "context_quilt"}

    An entry that names a feature serves only that gate. An entry that
    names none serves any gate, which is how you write copy like "Plus
    unlocks this" that reads correctly wherever it lands. A request that
    asks for no feature never matches an entry that names one, because
    the campaign was authored for a specific gate and we cannot tell
    which gate is on screen.
    """
    entries = campaign.get("placements") or []
    if not entries:
        return campaign.get("priority", 0)
    if placement is None:
        # A client that names no moment is a build from before placements
        # existed, and every one of them renders what it gets as a launch
        # card. So "no placement" is not "any placement": it is launch.
        #
        # Read literally, the compatibility rule leaked every gate campaign
        # to build 803 as a launch card, which is the failure the placement
        # work exists to prevent, arriving through the door held open for
        # backward compatibility. Caught on the wire in prod.
        launch = [e for e in entries
                  if isinstance(e, dict) and e.get("placement") == "launch"]
        if not launch:
            return None
        return max(e.get("priority", campaign.get("priority", 0)) for e in launch)
    best = None
    for e in entries:
        if not isinstance(e, dict) or e.get("placement") != placement:
            continue
        want = e.get("feature")
        if want is not None and want != feature:
            continue
        pri = e.get("priority", campaign.get("priority", 0))
        if best is None or pri > best:
            best = pri
    return best


# Offer-code dispenses per IP per minute (QA H3, defense in depth behind the
# signed-in-only rule). Scoped to the code-bearing CTA only: the plain promo
# card is never capped, so users behind one carrier NAT keep their cards.
_DISPENSE_RPM_PER_IP = 30


@router.get("/promo/resolve")
async def resolve_promo(
    request: Request,
    device_id: str = Query(..., min_length=1),
    placement: str | None = Query(None),
    feature: str | None = Query(None),
    user: UserRecord | None = Depends(get_current_user_optional),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Return the promo to show for this app/device/moment, or {}.

    Unauthenticated — anchored on device_id so the whole install base is
    reachable (signed-in, BYOK, on-device). A bearer token is optional
    enrichment: when present it unlocks user/tier/signed_in targeting.
    App-scoped by X-App-ID. Highest priority active in-window campaign whose
    targeting matches and whose per-device frequency cap isn't spent.

    `placement` is the moment ("launch", "feature_locked"). `feature` is the
    gate that is on screen, and only means anything for a gate placement.
    A client that sends neither gets the pre-2026-08-04 behaviour.
    """
    app_id = getattr(request.state, "app_id", "unknown")
    now = datetime.now(timezone.utc).isoformat()
    cur = await db.execute(
        "SELECT * FROM promo_campaigns WHERE app_id = ? AND status = 'active' "
        "ORDER BY priority DESC, updated_at DESC",
        (app_id,),
    )
    rows = await cur.fetchall()
    campaigns = [_parse_campaign(r) for r in rows]
    # Build the device profile (telemetry lookup) only if some active campaign
    # targets a profile dim OR capability-gates a variant on app_version — keeps
    # the common path (no profile targeting, no gate) cheap.
    # Content locale: the request's Accept-Language wins (the client's
    # EFFECTIVE app language when SS sends it); telemetry app_locale is the
    # fallback signal (system locale — the two can differ, seen live). The
    # promo-local parser keeps an explicit "en" (unlike the config-file
    # parser) so an English UI never inherits the system locale.
    header_locale = _request_locale(request.headers.get("Accept-Language"))
    needs_locale_profile = header_locale is None and any(
        isinstance(v, dict) and v.get("content_locales")
        for c in campaigns for v in (c.get("variants") or [])
    )
    needs_profile = needs_locale_profile or any(
        (_PROFILE_KEYS & set((c.get("targeting") or {}).keys())) or _campaign_capability_gated(c)
        for c in campaigns
    )
    profile = await _device_profile(db, device_id, user) if needs_profile else None
    locale_tag = _primary_subtag(header_locale or (profile or {}).get("locale"))
    # Filter to the campaigns that want THIS moment, then re-sort: a
    # per-placement priority is a statement about that moment and has to
    # outrank the campaign-wide one, or a loud launch card wins every gate.
    scoped = []
    for c in campaigns:
        pri = _placement_priority(c, placement, feature)
        if pri is None:
            continue
        scoped.append((pri, c))
    scoped.sort(key=lambda t: -t[0])
    campaigns = [c for _, c in scoped]
    for c in campaigns:
        if c.get("starts_at") and now < c["starts_at"]:
            continue
        if c.get("expires_at") and now > c["expires_at"]:
            continue
        tgt = c.get("targeting") or {}
        if not _targeting_matches(tgt, user, profile,
                                  header_locale=header_locale):
            continue
        # Privacy floor (#318 §9): EVERY geo-targeted campaign is withheld
        # while its targeted geo segment is below the enforced floor —
        # min(25) with targeting.min_audience able to raise it. Non-geo
        # campaigns are unaffected (the segment is the whole app).
        countries, regions, cities = _geo_constraint(tgt)
        if countries or regions or cities:
            if await _geo_audience(db, countries, regions, cities) < _geo_floor(tgt):
                continue
        # Per-device presentation state: impression-frequency cap + convert
        # suppression. The client reports `convert` (subscribe within 24h of a
        # paywall/storekit_offer CTA tap) but does NOT self-suppress, so by
        # default we stop showing a campaign once this device has converted on
        # it. A campaign can opt back in with frequency.repeat_after_convert.
        freq = c.get("frequency") or {}
        max_impressions = freq.get("max_impressions")
        repeat_after_convert = bool(freq.get("repeat_after_convert"))
        if max_impressions or not repeat_after_convert:
            pres = await (await db.execute(
                "SELECT shown_count, converted_at FROM promo_presentations "
                "WHERE device_id = ? AND campaign_id = ?",
                (device_id, c["id"]),
            )).fetchone()
            if pres:
                if pres["converted_at"] and not repeat_after_convert:
                    continue
                if max_impressions and pres["shown_count"] >= max_impressions:
                    continue
        # Capability gate: drop variants this client can't render, then weighted-
        # pick among the rest. If none are renderable (e.g. all gated above this
        # build), the campaign yields nothing for this device and we fall through.
        capable = [v for v in (c.get("variants") or []) if isinstance(v, dict) and _variant_renderable(v, profile)]
        variant = _pick_variant(capable, device_id, c["id"])
        if not variant:
            continue
        variant = _localize_variant(variant, locale_tag)
        variant = await _inject_storekit_offer_codes(db, variant, user, device_id, request)
        out = {"campaign_id": c["id"], "variant": variant}
        # Echo the moment we answered for (SS ask, 2026-08-04). Without it a
        # correctly-targeted answer and a server that ignored the question
        # look identical on screen, which is the bug we shipped: resolve
        # ignored `placements` for months and every response still looked
        # right. SS's client requires the echo for every placement except
        # launch and stays dark without it, because dark falls through to
        # served copy (a correct answer) while a gate wearing launch copy is
        # not. Absent when the client asked for no placement, so 803 is
        # unaffected.
        if placement is not None:
            out["placement"] = placement
        if feature is not None:
            out["feature"] = feature
        return out
    return {}


def _is_dispensable_offer_cta(cta) -> bool:
    """A storekit_offer CTA GP fills at resolve time carries both an `offer_id`
    and an `environment` (which pool to draw from). A CTA with a hardcoded
    `value` and no offer_id is left exactly as authored."""
    action = cta.get("action") if isinstance(cta, dict) else None
    return (
        isinstance(action, dict)
        and action.get("type") == "storekit_offer"
        and bool(action.get("offer_id"))
        and bool(action.get("environment"))
    )


def _dispense_allowed(request) -> bool:
    """False when this IP has used up its offer-code dispenses this minute."""
    if request is None:
        return True
    from app.routers.telemetry import _ip_hash
    from app.services.client_ip import client_ip
    ip_h = _ip_hash(client_ip(request))
    if not ip_h:
        return True
    allowed, _retry = request.app.state.rate_limiter.check(
        f"offer_dispense:{ip_h}", _DISPENSE_RPM_PER_IP)
    if not allowed:
        logger.warning("offer dispense: per-IP cap hit (%s/min)", _DISPENSE_RPM_PER_IP)
    return allowed


async def _inject_storekit_offer_codes(db, variant, user, device_id, request=None):
    """Fill each dispensable storekit_offer CTA's `action.value` with a code
    reserved for this actor; DROP the CTA when its pool is exhausted (rather than
    ship an empty value). Returns the (possibly rewritten) variant, mutating only
    a local copy so the DB-parsed campaign is never touched."""
    native = variant.get("native") if isinstance(variant, dict) else None
    ctas = native.get("ctas") if isinstance(native, dict) else None
    if not isinstance(ctas, list) or not any(_is_dispensable_offer_cta(c) for c in ctas):
        return variant

    v = copy.deepcopy(variant)
    # Signed-in only (QA H3): an anonymous purchase account is minted by any
    # install, so it is no more an identity than a device id is.
    user_id = user.id if user and not user.is_anonymous else None
    # Only a caller who could get a code counts against the cap; over it,
    # the offer CTA is dropped exactly as on exhaustion and the card stays.
    if user_id and not _dispense_allowed(request):
        user_id = None
    kept = []
    for cta in v["native"]["ctas"]:
        if _is_dispensable_offer_cta(cta):
            action = cta["action"]
            code = await offer_dispense.dispense(
                db,
                offer_id=action["offer_id"],
                environment=action["environment"],
                user_id=user_id,
                device_id=device_id,
            )
            if not code:
                continue  # pool exhausted → suppress this CTA
            cta = {**cta, "action": {**action, "value": code}}
        kept.append(cta)
    v["native"]["ctas"] = kept
    return v


class PromoEventBody(BaseModel):
    event_type: str                 # impression | dismiss | click | convert
    device_id: str
    # Optional as of 2026-08-04. A feature-gate CTA has no campaign behind
    # it, and campaign_id is the conflict key for the frequency-cap row, so
    # requiring it meant gate events had nothing to write against.
    campaign_id: str | None = None
    variant_id: str | None = None
    cta_id: str | None = None       # which CTA was tapped (click)
    visible_ms: int | None = None   # impression/dismiss dwell
    # Feature-gate events. `surface` is where the ask rendered. Sent WITH
    # campaign_id when a campaign supplied the copy, so the campaign arm
    # and the baseline arm are comparable on the same key.
    #
    # `feature` is NOT validated against the entitlement keys, on purpose.
    # Not every block is an entitlement: a zero-credit user stopped at the
    # first orb tap is a budget block, and there is no entitlement key for
    # "asked the AI". Validating here would make those gates dark, which
    # is the opposite of the point. The key to send is the one our own
    # block response already names in `feature_state.feature` ("chat",
    # "project_chat", "meeting_report", "search", ...), so the two sides
    # stay in step with no vocabulary to agree on. An unrecognized value
    # is recorded rather than rejected.
    feature: str | None = None
    surface: str | None = None
    # Why the user was blocked, so the arms land in the right denominator.
    #   signed_out — no account yet (People today)
    #   tier       — the plan does not include it (Project Chat on Free)
    #   quota      — the plan includes it, this period is spent (Memory)
    # Deliberately a plain string rather than an enum: widening a vocabulary
    # is safe for every shipped build, retyping a field is not, and we would
    # rather add a reason later than version the shape.
    block_reason: str | None = None

    @model_validator(mode="after")
    def _needs_a_subject(self):
        # An event about nothing is worse than no event: it inflates a
        # denominator and cannot be attributed to anything.
        if not self.campaign_id and not self.feature:
            raise ValueError("campaign_id or feature is required")
        return self


@router.post("/promo/events", status_code=204)
async def ingest_promo_event(
    body: PromoEventBody,
    request: Request,
    user: UserRecord | None = Depends(get_current_user_optional),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Client-reported promo telemetry. Writes promo_events and advances the
    per-device presentations row (frequency / cooldown / convert state).
    Unauthenticated — device_id anchors it; user_id is recorded when signed in."""
    if body.event_type not in _PROMO_EVENT_TYPES:
        raise HTTPException(status_code=400, detail=f"event_type must be one of {sorted(_PROMO_EVENT_TYPES)}")
    app_id = getattr(request.state, "app_id", "unknown")
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        """INSERT INTO promo_events
           (id, created_at, device_id, user_id, campaign_id, variant_id, app_id,
            event_type, visible_ms, cta_id, feature, surface, block_reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (uuid.uuid4().hex, now, body.device_id, user.id if user else None, body.campaign_id,
         body.variant_id, app_id, body.event_type, body.visible_ms, body.cta_id,
         body.feature, body.surface, body.block_reason),
    )
    # Frequency capping is a campaign concept: it answers "have we shown
    # this card enough". A gate event has no card and no cap, so a
    # campaign-less event records and stops here.
    if not body.campaign_id:
        await db.commit()
        return Response(status_code=204)
    if body.event_type == "impression":
        await db.execute(
            """INSERT INTO promo_presentations
               (device_id, campaign_id, variant_id, app_id, shown_count, first_shown_at, last_shown_at)
               VALUES (?, ?, ?, ?, 1, ?, ?)
               ON CONFLICT(device_id, campaign_id) DO UPDATE SET
                 shown_count = shown_count + 1,
                 last_shown_at = excluded.last_shown_at,
                 variant_id = excluded.variant_id""",
            (body.device_id, body.campaign_id, body.variant_id, app_id, now, now),
        )
    else:
        col = {"click": "last_clicked_at", "dismiss": "last_dismissed_at", "convert": "converted_at"}[body.event_type]
        await db.execute(
            f"UPDATE promo_presentations SET {col} = ? WHERE device_id = ? AND campaign_id = ?",
            (now, body.device_id, body.campaign_id),
        )
    await db.commit()
    return Response(status_code=204)
