"""Request-scoped context available outside the request object.

`current_app_id` carries the caller's X-App-ID (as set on
`request.state.app_id` by the request-logging middleware) into code that
has no `request` in scope: service-layer helpers and `asyncio.create_task`
background work, which copies the contextvar context at creation time.

Consumers treat it as a fallback only — an explicitly passed app_id always
wins. Outside a request (startup, cron) it reads None, which downstream
resolves to the default identity.
"""

from contextvars import ContextVar

current_app_id: ContextVar[str | None] = ContextVar("current_app_id", default=None)
# The request id the logging middleware minted, mirrored the same way and
# for the same reason (a set in pure ASGI reaches handlers and their
# background tasks): service-layer log lines can pair with SS Diagnostics,
# which carry the same id from the x-request-id header.
current_request_id: ContextVar[str | None] = ContextVar("current_request_id", default=None)


def normalize_app_id(raw: str | None) -> str:
    """The one spelling of an X-App-ID every consumer sees.

    Strips whitespace and folds case, then maps onto the id apps.yml
    registers (matched case-insensitively, so a registered id keeps its own
    spelling). Missing or blank is "unknown", the value the middleware has
    always used for a header-less request.

    Why at the edge (QA D4, 2026-12-08): the per-app gates compared the raw
    header (`app_id == "techrehearsal"`, the N-400 flat cap keyed on the raw
    string) while metering and config lookup already folded case, so
    `TechRehearsal` skipped the TR cap, `N400 ` got a fresh N-400 bucket,
    and both left the shared meter because the metering side DID recognise
    them. One normalised value removes the disagreement instead of patching
    each comparison.
    """
    folded = (raw or "").strip().lower()
    if not folded:
        return "unknown"
    try:
        from app.routers.config import load_apps
        for registered in (load_apps().get("apps") or {}):
            if isinstance(registered, str) and registered.strip().lower() == folded:
                return registered
    except Exception:  # noqa: BLE001 (identity must never fail a request)
        pass
    return folded
