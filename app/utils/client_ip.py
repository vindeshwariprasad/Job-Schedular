"""The real client address, for rate limiting and the audit log.

Without a reverse proxy (TRUSTED_PROXY_COUNT=0) it is the TCP peer.

Behind N trusted proxies, each proxy APPENDS the address it received the
request from to X-Forwarded-For (nginx: ``$proxy_add_x_forwarded_for``). The
last N entries were therefore written by our own proxies, and the entry the
outermost one wrote, ``parts[-N]``, is the client as that proxy saw it.
Everything further left came from the client and can be forged, so it is
never used.

If the header has fewer than N entries, the request did not pass through
all of our proxies (e.g. an internal call); fall back to the TCP peer.
"""

import config
from starlette.requests import HTTPConnection


def client_ip(request: HTTPConnection, trusted_proxies: int | None = None) -> str | None:
    peer = request.client.host if request.client else None
    n = config.TRUSTED_PROXY_COUNT if trusted_proxies is None else trusted_proxies
    if n <= 0:
        return peer
    parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    if len(parts) < n:
        return peer
    return parts[-n]
