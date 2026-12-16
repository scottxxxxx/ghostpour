"""SonidoTV usage tab: admin-only reads of SonidoTV's stats API (2026-12-16).

GP hosts the page; SonidoTV (AmazonDev) owns the data. GP calls
``{sonidotv_stats_url}/internal/stats...`` over the proxy-tier network with a
shared Bearer token, on page view only. Nothing is stored, cached or logged:
the body goes straight back to the admin page. The edge 404s ``/internal/``
publicly (Bifrost, NPM host 17), so this hop is container to container.

Contract (agreed with AmazonDev 2026-12-15, extended 2026-12-16, both
schema_version 1, every added field optional):

- ``GET /internal/stats?from&to&tz_offset_min``: totals, daily, modes, plans,
  plus features, features_by_plan, meter, funnel, retention, hour_of_week,
  jukebox, sources, platforms, app_versions.
- ``GET /internal/stats/users?...``: one row per pseudonymous user.
- ``GET /internal/stats/users/{user}/sessions?...``: that user's sessions,
  30 days at most.

A field SonidoTV can't fill yet is left OUT, never sent as 0, so the page
shows "not reported yet" rather than a zero that reads as a finding.

Every answer from these routes says where it came from:
``{"connected": true, "data": {...}}`` for a live read,
``{"connected": false, "reason": "..."}`` when GP could not read one, and
``{"connected": true, "demo": true, "data": {...}}`` for the sample the page
uses until SonidoTV's route exists. Demo data is only ever served when the
page asks for it with ``demo=1``, so a real read can never be mistaken for it.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from pathlib import Path

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Request

from app.routers.webhooks import _verify_admin

logger = logging.getLogger("ghostpour.sonidotv_stats")

router = APIRouter()

# SonidoTV derives the pseudonym (an HMAC prefix of the account id); GP only
# forwards it, and refuses anything that isn't plain hex so it can never
# carry a path or a query into the upstream URL.
_USER_RE = re.compile(r"^[0-9a-f]{6,32}$")
_DEMO_FILE = Path(__file__).resolve().parent / "sonidotv_demo.json"
_TIMEOUT = 8.0


def _params(from_: date, to: date, tz_offset_min: int) -> dict:
    if to < from_:
        raise HTTPException(status_code=422, detail="to is before from")
    if (to - from_).days > 400:
        raise HTTPException(status_code=422, detail="range over 400 days")
    return {"from": from_.isoformat(), "to": to.isoformat(), "tz_offset_min": tz_offset_min}


async def _fetch(request: Request, path: str, params: dict) -> dict:
    settings = request.app.state.settings
    token = settings.sonidotv_stats_token
    if not token:
        return {"connected": False, "reason": "token_not_set"}
    try:
        async with httpx.AsyncClient(base_url=settings.sonidotv_stats_url, timeout=_TIMEOUT) as client:
            resp = await client.get(path, params=params, headers={"Authorization": f"Bearer {token}"})
    except httpx.TimeoutException:
        logger.warning("sonidotv_stats timeout path=%s", path)
        return {"connected": False, "reason": "timeout"}
    except httpx.HTTPError as e:
        # The error class only: never the URL with its query, never a body.
        logger.warning("sonidotv_stats unreachable path=%s err=%s", path, type(e).__name__)
        return {"connected": False, "reason": "unreachable"}
    if resp.status_code == 401:
        return {"connected": False, "reason": "token_rejected"}
    if resp.status_code == 404:
        return {"connected": False, "reason": "route_not_live"}
    if resp.status_code != 200:
        logger.warning("sonidotv_stats status=%s path=%s", resp.status_code, path)
        return {"connected": False, "reason": f"upstream_{resp.status_code}"}
    try:
        data = resp.json()
    except ValueError:
        return {"connected": False, "reason": "bad_json"}
    if not isinstance(data, dict):
        return {"connected": False, "reason": "bad_json"}
    if data.get("schema_version") != 1:
        # A newer contract than this page was built for: say so rather than
        # draw it with the wrong meaning.
        return {"connected": False, "reason": "schema_mismatch",
                "schema_version": data.get("schema_version")}
    return {"connected": True, "data": data}


def _demo(section: str, user: str | None = None) -> dict:
    doc = json.loads(_DEMO_FILE.read_text())
    if section == "sessions":
        data = doc["sessions"].get(user or "", {"schema_version": 1, "sessions": []})
    else:
        data = doc[section]
    return {"connected": True, "demo": True, "data": data}


@router.get("/admin/sonidotv/stats")
async def sonidotv_stats(
    request: Request,
    x_admin_key: str = Header(...),
    from_: date = Query(alias="from"),
    to: date = Query(),
    tz_offset_min: int = Query(default=0, ge=-840, le=840),
    demo: bool = Query(default=False),
):
    _verify_admin(request, x_admin_key)
    params = _params(from_, to, tz_offset_min)
    if demo:
        return _demo("stats")
    return await _fetch(request, "/internal/stats", params)


@router.get("/admin/sonidotv/users")
async def sonidotv_users(
    request: Request,
    x_admin_key: str = Header(...),
    from_: date = Query(alias="from"),
    to: date = Query(),
    tz_offset_min: int = Query(default=0, ge=-840, le=840),
    demo: bool = Query(default=False),
    limit: int = Query(default=1000, ge=1, le=1000),
):
    _verify_admin(request, x_admin_key)
    params = {**_params(from_, to, tz_offset_min), "limit": limit}
    if demo:
        return _demo("users")
    return await _fetch(request, "/internal/stats/users", params)


@router.get("/admin/sonidotv/users/{user}/sessions")
async def sonidotv_user_sessions(
    request: Request,
    user: str,
    x_admin_key: str = Header(...),
    from_: date = Query(alias="from"),
    to: date = Query(),
    tz_offset_min: int = Query(default=0, ge=-840, le=840),
    demo: bool = Query(default=False),
):
    _verify_admin(request, x_admin_key)
    if not _USER_RE.match(user):
        raise HTTPException(status_code=422, detail="bad user id")
    params = _params(from_, to, tz_offset_min)
    if demo:
        return _demo("sessions", user)
    return await _fetch(request, f"/internal/stats/users/{user}/sessions", params)
