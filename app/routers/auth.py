import asyncio
import hashlib
import sqlite3
import uuid
from datetime import datetime, timezone

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request

from app.database import get_db
from app.models.user import (
    ANONYMOUS_SUB_PREFIX,
    AnonymousAuthRequest,
    AmazonAuthRequest,
    AppleAuthRequest,
    AuthResponse,
    GoogleAuthRequest,
    RefreshRequest,
    UserPublic,
)
from app.routers.telemetry import _ip_hash, _UUID_RE
from app.services.client_ip import client_ip
from app.services.jwt_service import JWTService

router = APIRouter()


async def _build_auth_response(
    db: aiosqlite.Connection,
    jwt_service: JWTService,
    user_id: str,
    tier: str,
    email: str | None,
    app_id: str | None = None,
    display_name: str | None = None,
    is_anonymous: bool = False,
    claim_app: str | None | object = ...,
) -> AuthResponse:
    """Create access + refresh tokens and return AuthResponse.

    `app_id` (the caller's X-App-ID) is stamped on the session row and
    recorded in `user_apps`. Both feed per-app account deletion: accounts
    are shared across apps because Apple's subject identifier is issued
    per developer team, so the purge needs to know which app a session
    and an account membership belong to. A missing/unknown header leaves
    the session unattributed, which the purge treats as deletable by any
    app rather than surviving a delete.

    The access token's `app` claim is `claim_app` when the caller passes one
    (refresh decides it from the stored session, see refresh_token), else the
    same scoped app the session row gets.
    """
    from app.services.app_claim import mint_claim
    scoped_app = app_id if app_id and app_id != "unknown" else None
    access_token = jwt_service.create_access_token(
        user_id, mint_claim(scoped_app) if claim_app is ... else claim_app)
    raw_refresh, refresh_hash, refresh_expires = jwt_service.create_refresh_token()

    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        """INSERT INTO refresh_tokens (id, user_id, token_hash, expires_at, created_at, app_id)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (str(uuid.uuid4()), user_id, refresh_hash, refresh_expires.isoformat(),
         now, scoped_app),
    )
    if scoped_app:
        await db.execute(
            """INSERT INTO user_apps (user_id, app_id, first_seen_at, last_seen_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, app_id) DO UPDATE SET last_seen_at = excluded.last_seen_at""",
            (user_id, scoped_app, now, now),
        )
    await db.commit()

    return AuthResponse(
        access_token=access_token,
        refresh_token=raw_refresh,
        expires_in=jwt_service.access_expire.total_seconds(),
        user=UserPublic(id=user_id, tier=tier, email=email, display_name=display_name,
                        is_anonymous=is_anonymous),
    )


@router.post("/apple", response_model=AuthResponse)
async def apple_auth(
    body: AppleAuthRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Exchange an Apple identity token for GhostPour access + refresh tokens."""
    apple_verifier = request.app.state.apple_verifier
    jwt_service = request.app.state.jwt_service

    try:
        # Off the event loop: a key fetch must never stall GP (QA r5).
        claims = await asyncio.to_thread(
            apple_verifier.verify_identity_token, body.identity_token)
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Invalid Apple token: {e}")

    apple_sub = claims["sub"]
    email = claims.get("email")

    # A signed-out buyer signing in: the anonymous account it came from.
    anon, merge_reason = None, None
    if body.anonymous_token:
        anon, merge_reason = await _anonymous_from_token(db, jwt_service, body.anonymous_token)
    merge, plan_conflict = "none", None
    # Apple sends full_name only on first sign-in; iOS app forwards it
    display_name = body.full_name

    # Upsert user
    cursor = await db.execute(
        "SELECT * FROM users WHERE apple_sub = ?", (apple_sub,)
    )
    row = await cursor.fetchone()

    now = datetime.now(timezone.utc).isoformat()

    if row:
        user_id = row["id"]
        tier = row["tier"]
        # The stored name survives sign-ins that carry none (Apple only
        # sends fullName the first time); a fresh non-null one wins.
        stored_name = row["display_name"] if "display_name" in row.keys() else None
        if not display_name:
            display_name = stored_name
        # Update email and display_name when available (idempotent)
        updates = []
        params = []
        if email:
            updates.append("email = ?")
            params.append(email)
        if display_name:
            updates.append("display_name = ?")
            params.append(display_name)
        if updates:
            updates.append("updated_at = ?")
            params.append(now)
            params.append(user_id)
            await db.execute(
                f"UPDATE users SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            await db.commit()
        if anon is not None:
            # An existing Apple account: it wins (Scott, 2026-09-26).
            from app.services.anonymous_merge import merge_into
            result = await merge_into(db, anon, dict(row))
            merge, plan_conflict = "merged", result["plan_conflict"]
            tier = (await (await db.execute(
                "SELECT tier FROM users WHERE id = ?", (user_id,))).fetchone())["tier"]
    elif anon is not None:
        # A new Apple ID: the anonymous account becomes it, in place. Its id,
        # plan and history stay put, and nothing else has to move.
        user_id, tier = anon["id"], anon["tier"]
        now_c = datetime.now(timezone.utc).isoformat()
        await db.execute(
            "UPDATE users SET apple_sub = ?, email = ?, display_name = ?, updated_at = ? WHERE id = ?",
            (apple_sub, email, display_name, now_c, user_id))
        await db.commit()
        merge = "converted"
    else:
        from app.services import new_user_push
        test_build = new_user_push.is_test_build(request.headers.get("X-App-Distribution"))
        user_id = str(uuid.uuid4())
        tier = "free"
        # A TestFlight or Xcode install is ours, not a new person: born out
        # of the stats and no push to Scott's phone (2026-10-14).
        await db.execute(
            """INSERT INTO users (id, apple_sub, email, display_name, tier, created_at, updated_at,
                                  exclude_from_stats)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, apple_sub, email, display_name, tier, now, now, int(test_build)),
        )
        await db.commit()
        if not test_build:
            new_user_push.schedule(user_id, "apple", getattr(request.state, "app_id", None),
                                   request.app.state.settings)

    resp = await _build_auth_response(
        db, jwt_service, user_id, tier, email,
        app_id=getattr(request.state, "app_id", None),
        display_name=display_name,
    )
    resp.merge, resp.merge_reason, resp.plan_conflict = merge, merge_reason, plan_conflict
    return resp


@router.post("/google", response_model=AuthResponse)
async def google_auth(
    body: GoogleAuthRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Exchange a Google ID token for GP tokens (Android, 2026-12-08). Dark
    per app until `sign_in.google.client_ids` is set in apps.yml; see
    app/services/google_auth.py for the checks and the docs they follow."""
    from app.services import google_auth as _google, provider_sign_in
    client_ids = provider_sign_in.client_ids_or_403(request, "google")
    try:
        claims = await _google.averify_id_token(body.id_token, client_ids)
    except Exception as e:  # noqa: BLE001: any failure is a refused token
        raise HTTPException(status_code=401, detail={
            "code": "invalid_google_token", "message": type(e).__name__})
    email = claims.get("email") if claims.get("email_verified") is True else None
    return await provider_sign_in.sign_in(
        db, request, provider="google", subject=str(claims["sub"]), email=email,
        display_name=body.full_name or claims.get("name"),
        anonymous_token=body.anonymous_token)


@router.post("/amazon", response_model=AuthResponse)
async def amazon_auth(
    body: AmazonAuthRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Exchange a Login with Amazon access token for GP tokens (Fire TV,
    2026-12-08). Dark per app until `sign_in.amazon.client_ids` is set in
    apps.yml; see app/services/amazon_auth.py for the checks."""
    from app.services import amazon_auth as _amazon, provider_sign_in
    client_ids = provider_sign_in.client_ids_or_403(request, "amazon")
    try:
        who = await _amazon.verify_access_token(body.access_token, client_ids)
    except _amazon.AmazonTokenError as e:
        raise HTTPException(status_code=401, detail={
            "code": "invalid_amazon_token", "message": str(e)})
    return await provider_sign_in.sign_in(
        db, request, provider="amazon", subject=who["user_id"], email=who["email"],
        display_name=body.full_name or who["name"], anonymous_token=body.anonymous_token)


async def _anonymous_from_token(db, jwt_service, token: str) -> tuple[dict | None, str | None]:
    """(the anonymous account row, None) or (None, why it cannot merge)."""
    import jwt as pyjwt
    try:
        payload = jwt_service.verify_access_token(token)
    except pyjwt.ExpiredSignatureError:
        return None, "anonymous_token_expired"
    except pyjwt.InvalidTokenError:
        return None, "anonymous_token_invalid"
    if payload.get("type") != "access":
        return None, "anonymous_token_invalid"
    row = await (await db.execute("SELECT * FROM users WHERE id = ?", (payload.get("sub"),))).fetchone()
    if row is None:
        return None, "anonymous_token_invalid"
    if not str(row["apple_sub"]).startswith(ANONYMOUS_SUB_PREFIX):
        return None, "not_anonymous"
    if not row["is_active"]:
        return None, "anonymous_account_closed"
    return dict(row), None


# Anonymous purchase accounts (2026-09-26). Apple rejected iOS 1.18 three times
# under 5.1.1(v): buying a plan may not require registration, and the inline
# Sign in with Apple counted as registration. A signed-out plan tap now gets a
# silent account holding no personal data, the purchase binds to it through
# appAccountToken, and Sign in with Apple stays optional. ShoulderSurf only:
# it is the app Apple rejected, and no other app has been designed for this.
# The anonymous app list is apps.yml `anonymous_accounts`, read per call
# through app_registry.anonymous_apps().
# Per client IP, per minute. The client calls this at purchase time only.
_ANONYMOUS_RPM_PER_IP = 5
# Anonymous mints in these apps send no new-account push to Scott's phones.
# techrehearsal (2026-11-30) mints one at every first launch, so a push per
# mint would be a push per download. A Sign in with Apple still pushes.
# The list is apps.yml `quiet_anonymous_mints` since 2026-12-08, read per
# call through app_registry.quiet_anonymous_mint_apps().


def anonymous_sub(install_id: str, app_id: str | None = None) -> str:
    """The `apple_sub` of the anonymous account for this install. Lowercased
    first: Swift's uuidString is uppercase and must not mint a second account.

    Namespaced by app for every app after ShoulderSurf (2026-10-05, N-400),
    so the same install id sent to two apps names two accounts: an N-400 mint
    can never return a ShoulderSurf account holding a paid plan, and a
    ShoulderSurf merge (which closes the anonymous row) can never close an
    N-400 one. ShoulderSurf keeps the un-namespaced form its existing
    accounts were minted under."""
    from app.services.app_registry import legacy_unnamespaced_app_id
    legacy = legacy_unnamespaced_app_id()
    app_id = app_id or legacy
    norm = install_id.strip().lower()
    key = norm if app_id == legacy else f"{app_id}:{norm}"
    return ANONYMOUS_SUB_PREFIX + hashlib.sha256(key.encode()).hexdigest()


@router.post("/anonymous", response_model=AuthResponse)
async def anonymous_auth(
    body: AnonymousAuthRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Tokens for this install's anonymous account, creating it on first call.

    Idempotent per install id. The account has the free tier's NAME but no
    allowance until a verified purchase binds a plan (app/services/allowance.py).
    An account closed by a merge into an Apple account answers 410, so the
    client offers Sign in with Apple instead of silently making a new one.
    """
    app_id = getattr(request.state, "app_id", None)
    # Read from the registry per call, not the import-time ANONYMOUS_APPS,
    # so the door follows apps.yml as loaded (an app added to apps.yml is
    # one edit, 2026-12-08). Same list in production, where apps.yml only
    # changes with a deploy.
    from app.services.app_registry import anonymous_apps
    if app_id not in anonymous_apps():
        raise HTTPException(status_code=403, detail={
            "code": "anonymous_not_offered",
            "message": "Anonymous accounts are not offered for this app."})
    if not _UUID_RE.match(body.install_id.strip()):
        raise HTTPException(status_code=400, detail={
            "code": "invalid_request", "message": "install_id must be a UUID"})

    ip_h = _ip_hash(client_ip(request))
    if ip_h:
        allowed, retry_after = request.app.state.rate_limiter.check(
            f"anonymous:{ip_h}", _ANONYMOUS_RPM_PER_IP)
        if not allowed:
            raise HTTPException(status_code=429, detail={
                "code": "rate_limited",
                "message": f"Too many requests; retry in {retry_after}s",
                "details": {"retry_after": retry_after}})

    sub = anonymous_sub(body.install_id, app_id)
    row = await (await db.execute(
        "SELECT id, tier, is_active FROM users WHERE apple_sub = ?", (sub,))).fetchone()
    if row is None:
        now = datetime.now(timezone.utc).isoformat()
        new_id = str(uuid.uuid4())
        from app.services import new_user_push
        test_build = new_user_push.is_test_build(request.headers.get("X-App-Distribution"))
        try:
            await db.execute(
                """INSERT INTO users (id, apple_sub, email, display_name, tier, created_at, updated_at,
                                      exclude_from_stats)
                   VALUES (?, ?, NULL, NULL, 'free', ?, ?, ?)""",
                (new_id, sub, now, now, int(test_build)))
            await db.commit()
            # N-400 installs are not pushed (2026-10-05): every install mints
            # one, so a push per mint is a push per download, or per scripted
            # mint. They stay countable in users and usage_log. TestFlight and
            # Xcode installs are not pushed or counted (2026-10-14).
            from app.services.app_registry import quiet_anonymous_mint_apps
            if app_id not in quiet_anonymous_mint_apps() and not test_build:
                new_user_push.schedule(new_id, "anonymous", app_id, request.app.state.settings)
        except sqlite3.IntegrityError:
            # A concurrent first call for the same install won the insert.
            await db.rollback()
        row = await (await db.execute(
            "SELECT id, tier, is_active FROM users WHERE apple_sub = ?", (sub,))).fetchone()
    if not row["is_active"]:
        raise HTTPException(status_code=410, detail={
            "code": "anonymous_account_closed",
            "message": "This purchase moved to your Apple account. Sign in with Apple."})

    return await _build_auth_response(
        db, request.app.state.jwt_service, row["id"], row["tier"], None,
        app_id=app_id, is_anonymous=True)


@router.post("/refresh", response_model=AuthResponse)
async def refresh_token(
    body: RefreshRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """Exchange a refresh token for a new access + refresh token pair."""
    jwt_service = request.app.state.jwt_service

    token_hash = JWTService.hash_token(body.refresh_token)
    now = datetime.now(timezone.utc).isoformat()

    cursor = await db.execute(
        """SELECT rt.*, u.tier, u.email, u.is_active, u.display_name, u.apple_sub
           FROM refresh_tokens rt
           JOIN users u ON rt.user_id = u.id
           WHERE rt.token_hash = ? AND rt.revoked = 0 AND rt.expires_at > ?""",
        (token_hash, now),
    )
    row = await cursor.fetchone()

    if not row:
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")

    if not row["is_active"]:
        raise HTTPException(status_code=403, detail="Account disabled")

    # Revoke old refresh token
    await db.execute(
        "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = ?",
        (token_hash,),
    )
    await db.commit()

    # Prefer the live header, but inherit the rotated-out session's app_id
    # when the client sends no usable one, so a long-lived session keeps
    # its app attribution instead of decaying to unattributed on refresh.
    # The token's app claim follows the STORED session wherever a strict app
    # is involved, so a header cannot move a session into N-400
    # (app/services/app_claim.py).
    from app.services.app_claim import known, refresh_scope
    _header = known(getattr(request.state, "app_id", None))
    _member = False
    if _header and not row["app_id"]:
        _member = await (await db.execute(
            "SELECT 1 FROM user_apps WHERE user_id = ? AND app_id = ?",
            (row["user_id"], _header))).fetchone() is not None
    session_app, claim = refresh_scope(row["app_id"], _header, _member)

    return await _build_auth_response(
        db, jwt_service, row["user_id"], row["tier"], row["email"],
        app_id=session_app, display_name=row["display_name"],
        is_anonymous=str(row["apple_sub"]).startswith(ANONYMOUS_SUB_PREFIX),
        claim_app=claim,
    )
