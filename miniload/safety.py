"""Target safety verification: ownership token, SSRF/IP blocking, allowlist,
DNS pinning, and per-hop redirect validation.

Rules enforced:
1. Only http:// and https:// URLs are allowed.
2. Hostname is resolved once; every resolved IP is checked.
3. Cloud metadata (169.254.169.254, fd00:ec2::254, metadata.google.internal)
   is ALWAYS blocked—even if somehow allowlisted.
4. Private, loopback, link-local, multicast, reserved, and unspecified IPs are
   blocked UNLESS the host matches the explicit allowlist (MINILOAD_ALLOWED_HOSTS).
5. Workers connect using the validated `pinned_ip` while sending the original
   `Host` header to defeat DNS rebinding (TOCTOU between check and connect).
6. Automatic redirects are disabled; every redirect hop is re-validated here.
7. Ownership verification fetches `<origin>/.well-known/miniload-verify` (falling
   back to `/verify-ownership`) and requires an exact constant-time token match.
"""

from __future__ import annotations

import hmac
import ipaddress
import socket
from dataclasses import dataclass
from typing import Callable, Iterable
from urllib.parse import urljoin, urlparse

import aiohttp

from miniload.config import Settings, get_settings

ALWAYS_BLOCKED_HOSTNAMES = {
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
}

ALWAYS_BLOCKED_NETWORKS = [
    ipaddress.ip_network("169.254.169.254/32"),  # AWS/GCP/Azure IMDS
    ipaddress.ip_network("169.254.170.2/32"),    # AWS ECS task metadata
    ipaddress.ip_network("100.100.100.200/32"),  # Alibaba metadata
    ipaddress.ip_network("fd00:ec2::254/128"),   # AWS IPv6 IMDS
]


class SafetyError(ValueError):
    """Raised when a target URL violates safety or ownership policy."""


@dataclass(frozen=True)
class ValidatedTarget:
    original_url: str
    scheme: str
    host: str
    port: int
    pinned_ip: str
    host_header: str
    allowlisted: bool


ResolverFunc = Callable[[str, int], list[str]]


def default_resolver(host: str, port: int) -> list[str]:
    """Resolve hostname to unique IP strings."""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SafetyError(f"DNS resolution failed for '{host}': {exc}") from exc

    seen: list[str] = []
    for info in infos:
        ip_str = info[4][0]
        if ip_str not in seen:
            seen.append(ip_str)
    if not seen:
        raise SafetyError(f"DNS resolution returned no addresses for '{host}'.")
    return seen


def _is_host_allowlisted(host: str, ip_str: str, allowlist: Iterable[str]) -> bool:
    host_l = host.lower().strip("[]")
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    for entry in allowlist:
        e = entry.strip().lower()
        if not e:
            continue
        if e == host_l:
            return True
        try:
            net = ipaddress.ip_network(e, strict=False)
            if ip_obj in net:
                return True
        except ValueError:
            # Hostname wildcard or exact match already handled above
            continue
    return False


def _is_always_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return any(ip_obj in net for net in ALWAYS_BLOCKED_NETWORKS)


def _is_restricted_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_url(
    url: str,
    allowed_hosts: Iterable[str] | None = None,
    resolver: ResolverFunc = default_resolver,
) -> ValidatedTarget:
    """Validate a target URL and return a DNS-pinned target description."""
    settings = get_settings()
    allowlist = list(allowed_hosts) if allowed_hosts is not None else settings.allowed_host_list

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SafetyError(f"Unsupported URL scheme '{parsed.scheme}'. Only http/https are allowed.")
    if not parsed.hostname:
        raise SafetyError(f"URL is missing a hostname: '{url}'.")
    if parsed.username or parsed.password:
        raise SafetyError("Embedded credentials in target URL are forbidden.")

    host = parsed.hostname.lower()
    if host in ALWAYS_BLOCKED_HOSTNAMES:
        raise SafetyError(f"Host '{host}' is a blocked cloud metadata endpoint.")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    resolved_ips = resolver(host, port)
    if not resolved_ips:
        raise SafetyError(f"Host '{host}' did not resolve to any IP address.")

    pinned_ip: str | None = None
    any_allowlisted = False

    for ip_str in resolved_ips:
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise SafetyError(f"Invalid resolved IP '{ip_str}' for host '{host}'.") from exc

        if _is_always_blocked_ip(ip_obj):
            raise SafetyError(
                f"Resolved IP '{ip_str}' for host '{host}' is a blocked cloud metadata address."
            )

        is_allowed = _is_host_allowlisted(host, ip_str, allowlist)
        if _is_restricted_ip(ip_obj) and not is_allowed:
            raise SafetyError(
                f"Blocked private/local IP '{ip_str}' for host '{host}'. "
                "Add it to MINILOAD_ALLOWED_HOSTS only if it is your own local target."
            )
        if not is_allowed:
            raise SafetyError(
                f"Host '{host}' ({ip_str}) is not in MINILOAD_ALLOWED_HOSTS. "
                "MiniLoad only targets explicitly allowlisted hosts you own."
            )
        any_allowlisted = any_allowlisted or is_allowed
        if pinned_ip is None:
            pinned_ip = ip_str

    assert pinned_ip is not None
    default_port = 443 if parsed.scheme == "https" else 80
    host_header = f"[{host}]" if ":" in host else host
    if port != default_port:
        host_header = f"{host_header}:{port}"

    return ValidatedTarget(
        original_url=url,
        scheme=parsed.scheme,
        host=host,
        port=port,
        pinned_ip=pinned_ip,
        host_header=host_header,
        allowlisted=any_allowlisted,
    )


def rewrite_url_with_pinned_ip(url: str, pinned_ip: str) -> str:
    """Replace the hostname in a URL with its pinned IP (defeats DNS rebinding)."""
    parsed = urlparse(url)
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    return parsed._replace(netloc=netloc).geturl()


def validate_redirect_hop(
    current_url: str,
    location: str,
    allowed_hosts: Iterable[str] | None = None,
    resolver: ResolverFunc = default_resolver,
) -> ValidatedTarget:
    """Resolve a redirect Location header against current_url and validate it."""
    next_url = urljoin(current_url, location)
    return validate_url(next_url, allowed_hosts=allowed_hosts, resolver=resolver)


async def verify_ownership_token(
    target: ValidatedTarget,
    settings: Settings | None = None,
) -> bool:
    """Verify target ownership by fetching the secret token from the pinned IP."""
    cfg = settings or get_settings()
    if not cfg.require_ownership_token:
        return True

    expected = cfg.ownership_token.strip()
    if not expected:
        raise SafetyError("MINILOAD_OWNERSHIP_TOKEN is empty; cannot verify target ownership.")

    paths = ("/.well-known/miniload-verify", "/verify-ownership")
    timeout = aiohttp.ClientTimeout(total=cfg.verify_timeout_sec)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        last_err: str | None = None
        for path in paths:
            origin_url = f"{target.scheme}://{target.host_header}{path}"
            pinned_url = rewrite_url_with_pinned_ip(origin_url, target.pinned_ip)
            try:
                async with session.get(
                    pinned_url,
                    headers={"Host": target.host_header},
                    allow_redirects=False,
                ) as resp:
                    if resp.status == 200:
                        body = (await resp.text(errors="replace")).strip()
                        if hmac.compare_digest(body, expected):
                            return True
                        last_err = f"Token mismatch at {path}."
                    else:
                        last_err = f"Unexpected status {resp.status} at {path}."
            except Exception as exc:
                last_err = f"Request failed at {path}: {exc}"

    raise SafetyError(
        f"Ownership verification failed for '{target.host_header}': {last_err}"
    )
