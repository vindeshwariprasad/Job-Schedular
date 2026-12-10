"""Outbound HTTP safety: never let a user-supplied URL reach internal networks.

Job ``api_call`` URLs and webhook URLs are chosen by users but fetched by our
servers, from inside our network. Without a guard, a user could make the worker
call Redis, Postgres, internal-only endpoints or the cloud metadata service
(server-side request forgery, SSRF).

Three layers, all in this module:

1. ``check_url_static`` - fast text-only check, used when a job is created so
   obvious mistakes get a clear 400 (no DNS lookup in the API request path).
2. ``resolve_public`` - at send time, resolve DNS and refuse if *any* address is
   not public. Catches public-looking names that point inside.
3. ``safe_request`` - connect to the exact IP that was checked (keeping the
   original Host header and TLS hostname), so DNS can't change between check
   and connect (DNS rebinding). Redirects are never followed.

Deliberate internal targets can be allowed with OUTBOUND_ALLOWED_HOSTS.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlsplit

import config
import httpx
from logging_config import get_logger
from metrics.prometheus import outbound_blocked_total

logger = get_logger("outbound")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# Names that only resolve inside a private network.
_INTERNAL_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".intranet", ".lan", ".home.arpa", ".corp")
# Hosts made only of numbers / hex parts (e.g. "2130706433", "0x7f.1", "127.1")
# are IPv4 addresses in non-standard notation that many resolvers accept.
_NUMERIC_HOST_RE = re.compile(r"^(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+))*$", re.IGNORECASE)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

_PRIVATE_MESSAGE = "must not point to a private or internal address"


class BlockedDestinationError(ValueError):
    """The destination is not allowed. Permanent: retrying can't succeed."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _allowlist() -> tuple[frozenset[str], tuple[IPNetwork, ...]]:
    hosts: set[str] = set()
    nets: list[IPNetwork] = []
    for raw in config.OUTBOUND_ALLOWED_HOSTS.split(","):
        entry = raw.strip().lower().rstrip(".")
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            hosts.add(entry)
    return frozenset(hosts), tuple(nets)


def is_public_ip(ip: IPAddress) -> bool:
    """True only for globally routable unicast addresses.

    IPv6 forms that embed an IPv4 address (mapped, 6to4, NAT64) are judged by
    the embedded address, so ``::ffff:127.0.0.1`` is not public.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            return is_public_ip(ip.sixtofour)
        if ip.teredo is not None:
            return False
        if ip in _NAT64:
            return is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return ip.is_global and not ip.is_multicast


def _ip_literal(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _allowed_ip(ip: IPAddress, nets: tuple[IPNetwork, ...]) -> bool:
    return is_public_ip(ip) or any(ip.version == n.version and ip in n for n in nets)


def check_url_static(url: str) -> str:
    """Validate the URL text; return its normalised host.

    Raises BlockedDestinationError (a ValueError) with a user-facing message.
    Does no DNS lookup - see resolve_public for the send-time check.
    """
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise BlockedDestinationError("invalid_url", "is not a valid URL") from None
    if parts.scheme not in ("http", "https"):
        raise BlockedDestinationError("invalid_scheme", "must use http or https")
    if parts.username is not None or parts.password is not None:
        raise BlockedDestinationError("credentials_in_url", "must not contain a username or password")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise BlockedDestinationError("missing_host", "must have a valid host")

    allowed_hosts, allowed_nets = _allowlist()
    if host in allowed_hosts:
        return host

    ip = _ip_literal(host)
    if ip is not None:
        if not _allowed_ip(ip, allowed_nets):
            raise BlockedDestinationError("private_address", _PRIVATE_MESSAGE)
        return host
    if _NUMERIC_HOST_RE.match(host):
        raise BlockedDestinationError("non_standard_ip", "must not use a non-standard IP address notation")
    # Single-label names ("redis", "postgres", "api") only resolve inside a
    # private network (container DNS, search domains); public hosts have a dot.
    if "." not in host or host in _INTERNAL_NAMES or host.endswith(_INTERNAL_SUFFIXES):
        raise BlockedDestinationError("internal_hostname", _PRIVATE_MESSAGE)
    return host


def resolve_public(host: str, port: int) -> list[IPAddress]:
    """Resolve ``host``; return its addresses only if every one is allowed.

    Refusing when *any* address is private stops a name that returns a mix
    of public and private records. A DNS failure is a connection error
    (retryable), not a block.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:
        raise httpx.ConnectError(f"DNS lookup failed for {host}") from e
    ips: list[IPAddress] = []
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise httpx.ConnectError(f"DNS lookup returned no addresses for {host}")
    _, allowed_nets = _allowlist()
    if any(not _allowed_ip(ip, allowed_nets) for ip in ips):
        raise BlockedDestinationError("private_address", _PRIVATE_MESSAGE)
    return ips


def safe_request(
    method: str,
    url: str,
    *,
    source: str,
    timeout: float,
    headers: dict[str, str] | None = None,
    json: Any = None,
    content: str | bytes | None = None,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Response:
    """Send one HTTP request to a user-supplied URL, refusing internal targets.

    ``source`` ("job" or "webhook") labels the blocked-request metric.
    Raises BlockedDestinationError, or the usual httpx errors.
    """
    url_obj = httpx.URL(url)
    request_headers = httpx.Headers(headers or {})
    extensions: dict[str, Any] = {}
    targets = [url_obj]
    try:
        host = check_url_static(url)
        allowed_hosts, _ = _allowlist()
        if host not in allowed_hosts and _ip_literal(host) is None:
            name = url_obj.raw_host.decode("ascii")  # IDNA-encoded
            port = url_obj.port or (443 if url_obj.scheme == "https" else 80)
            vetted = resolve_public(name, port)
            # Connect only to vetted IPs; the server still sees the real
            # name (Host header) and TLS still verifies the certificate
            # against it (SNI / server_hostname).
            request_headers["Host"] = url_obj.netloc.decode("ascii")
            if url_obj.scheme == "https":
                extensions["sni_hostname"] = name
            targets = [url_obj.copy_with(host=str(ip)) for ip in vetted]
    except BlockedDestinationError as e:
        outbound_blocked_total.labels(source=source, reason=e.reason).inc()
        logger.warning("Outbound %s request blocked: %s", source, e.reason)
        raise BlockedDestinationError(e.reason, f"Destination blocked: URL {e}") from None

    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False, transport=transport) as client:
        # Like a normal client, fall back to the next address if one is
        # unreachable (e.g. IPv6 inside a container) - all were vetted.
        for i, target in enumerate(targets):
            try:
                return client.request(
                    method, target, headers=request_headers, json=json, content=content, extensions=extensions,
                )
            except httpx.ConnectError:
                if i == len(targets) - 1:
                    raise
    raise AssertionError("unreachable")  # pragma: no cover
