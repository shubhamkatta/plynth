"""One place that decides "what IP is this request from?".

Rate limiting, audit `actor_ip`, login-failure logs and service-token IP
checks all used to read `request.client.host` (or, in the limiter, the first
`X-Forwarded-For` entry) independently. Behind a reverse proxy the former is
the proxy's address and the latter is whatever the client chose to send, so
neither is right. Everything now goes through `client_ip()`.

Trust model — safe by default:

* `TRUSTED_PROXY_COUNT=0` (default): `X-Forwarded-For` is ignored; the answer
  is the TCP peer. Nothing a client sends can change it.
* `TRUSTED_PROXY_COUNT=N`: exactly N reverse proxies sit between the client
  and this app (the one that opened our TCP connection counts as one). Each
  honest proxy appends the address it received the request from, so the
  trustworthy part of the header is its *right* end. We build the chain
  `X-Forwarded-For entries + [TCP peer]` and take the entry N positions from
  the end, i.e. the right-most address that no trusted proxy vouched for.
  Anything a client prepends sits further left and is never read.
* A chain too short for N, or an entry that is not a literal IP, falls back
  to the TCP peer rather than to attacker-influenced text.
"""

import ipaddress

from starlette.requests import Request

from app.core.config import settings


def client_ip(request: Request) -> str | None:
    peer = request.client.host if request.client else None
    trusted = settings.trusted_proxy_count
    if trusted <= 0:
        return peer
    raw = request.headers.get("x-forwarded-for")
    if not raw:
        return peer
    chain = [e.strip() for e in raw.split(",") if e.strip()]
    if peer:
        chain.append(peer)
    if len(chain) <= trusted:
        return peer
    candidate = chain[-(trusted + 1)]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return peer
