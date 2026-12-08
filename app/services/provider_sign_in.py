"""One GP account per (provider, subject), for providers other than Sign in
with Apple (2026-12-08: Google for Android, Login with Amazon for Fire TV).

The subject is stored in users.apple_sub namespaced by provider
("google:<sub>", "amazon:<user_id>"). That column is UNIQUE NOT NULL and
every account lookup already uses it, so the namespace is what keeps a
Google subject from ever naming an Apple account or an anonymous one, and
users.auth_provider says which provider made the row.

Same contract as /auth/apple: the same GP JWT and refresh token, and an
`anonymous_token` either converts the anonymous account (new subject) or
merges into the existing one (`merge`, `merge_reason`, `plan_conflict`).
Account linking across providers is NOT done here; see
docs/proposals/account-linking.md. Two providers are two accounts.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import aiosqlite
from fastapi import HTTPException, Request

from app.services import app_registry


def namespaced_subject(provider: str, subject: str) -> str:
    return f"{provider}:{subject}"


def client_ids_or_403(request: Request, provider: str) -> tuple[str, ...]:
    """The app's client ids for this provider. None configured means the app
    does not offer it: 403, before any token is looked at or any call made."""
    app_id = getattr(request.state, "app_id", None)
    ids = app_registry.sign_in_client_ids(app_id, provider)
    if not ids:
        raise HTTPException(status_code=403, detail={
            "code": "sign_in_not_offered",
            "message": f"{provider} sign-in is not offered for this app."})
    return ids


async def sign_in(db: aiosqlite.Connection, request: Request, *, provider: str,
                  subject: str, email: str | None, display_name: str | None,
                  anonymous_token: str | None):
    from app.routers.auth import _anonymous_from_token, _build_auth_response
    jwt_service = request.app.state.jwt_service
    sub = namespaced_subject(provider, subject)
    anon, merge_reason = None, None
    if anonymous_token:
        anon, merge_reason = await _anonymous_from_token(db, jwt_service, anonymous_token)
    merge, plan_conflict = "none", None
    now = datetime.now(timezone.utc).isoformat()
    row = await (await db.execute("SELECT * FROM users WHERE apple_sub = ?", (sub,))).fetchone()
    if row:
        if not row["is_active"]:
            raise HTTPException(status_code=403, detail={
                "code": "account_closed", "message": "This account is closed."})
        user_id, tier = row["id"], row["tier"]
        display_name = display_name or row["display_name"]
        await db.execute(
            "UPDATE users SET email = COALESCE(?, email), display_name = ?, updated_at = ? "
            "WHERE id = ?", (email, display_name, now, user_id))
        await db.commit()
        if anon is not None:
            from app.services.anonymous_merge import merge_into
            result = await merge_into(db, anon, dict(row))
            merge, plan_conflict = "merged", result["plan_conflict"]
            tier = (await (await db.execute(
                "SELECT tier FROM users WHERE id = ?", (user_id,))).fetchone())["tier"]
    elif anon is not None:
        user_id, tier = anon["id"], anon["tier"]
        await db.execute(
            "UPDATE users SET apple_sub = ?, auth_provider = ?, email = ?, display_name = ?, "
            "updated_at = ? WHERE id = ?",
            (sub, provider, email, display_name, now, user_id))
        await db.commit()
        merge = "converted"
    else:
        from app.services import new_user_push
        test_build = new_user_push.is_test_build(request.headers.get("X-App-Distribution"))
        user_id, tier = str(uuid.uuid4()), "free"
        await db.execute(
            """INSERT INTO users (id, apple_sub, auth_provider, email, display_name, tier,
                                  created_at, updated_at, exclude_from_stats)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, sub, provider, email, display_name, tier, now, now, int(test_build)))
        await db.commit()
        if not test_build:
            new_user_push.schedule(user_id, provider, getattr(request.state, "app_id", None),
                                   request.app.state.settings)
    resp = await _build_auth_response(
        db, jwt_service, user_id, tier, email,
        app_id=getattr(request.state, "app_id", None), display_name=display_name)
    resp.merge, resp.merge_reason, resp.plan_conflict = merge, merge_reason, plan_conflict
    return resp
