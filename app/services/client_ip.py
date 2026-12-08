"""The caller's IP, the one way every per-IP limit and lookup reads it.

Prod topology (read by the lead, 2026-12-08): DNS for the API points
straight at the VM with no CDN, and NPM is the only proxy in front of GP.
NPM sets `X-Real-IP $remote_addr` (it overwrites whatever the client sent)
and `X-Forwarded-For $proxy_add_x_forwarded_for` (it APPENDS the peer to
whatever the client sent). So:

* X-Real-IP is the real peer, and a client cannot spoof it.
* The LAST X-Forwarded-For entry is the real peer too. The FIRST entry is
  whatever the client typed. Reading the first one (as every limit here
  did until QA round 5) let one client rotate it and walk past every
  per-IP limit: anonymous token mints, support mail, Help asks, pings.

`CZ_TRUSTED_PROXY_HOPS` is how many proxies we run behind (default 1, NPM).
With N hops the client is the Nth entry from the right. 0 means GP is
reached directly, so no forwarding header is trusted at all and the
socket peer is the only answer.
"""

from starlette.requests import Request


def _trusted_hops() -> int:
    try:
        from app.config import get_settings
        return max(0, int(get_settings().trusted_proxy_hops))
    except Exception:  # noqa: BLE001 (a settings hiccup must not break a limit)
        return 1


def client_ip(request: Request) -> str:
    """X-Real-IP when present, else the right X-Forwarded-For entry for the
    trusted hop count, else the socket peer. Empty string when none."""
    hops = _trusted_hops()
    if hops > 0:
        real = (request.headers.get("x-real-ip") or "").strip()
        if real:
            return real
        entries = [e.strip() for e in (request.headers.get("x-forwarded-for") or "").split(",")]
        entries = [e for e in entries if e]
        if len(entries) >= hops:
            return entries[-hops]
    if request.client and request.client.host:
        return request.client.host
    return ""
