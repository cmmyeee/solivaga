"""Shared URL safety checks for web_read, plugins and inbound previews.

Two layers are exposed:

* :func:`is_public_url_syntax` is a pure syntax/host check and never performs DNS.
  It is safe to use while filtering display-only links or validating saved config.
* :func:`is_public_http_url` additionally resolves every address and requires
  ``ip.is_global``; it must be used before any outbound HTTP request.

Note: the DNS check and httpx's own connection-time resolution are separate,
so a DNS-rebinding TOCTOU window remains for generic fetches. Callers that
automate previews should also restrict destinations to an explicit allowlist.
"""
from __future__ import annotations

import ipaddress
import socket
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from app.guard.content_firewall import ContentFirewall


_LOCAL_HOSTS = {"localhost", "ip6-localhost", "ip6-loopback"}
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in value)


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    # inet_aton also recognizes legacy IPv4 shorthand ("127.1", "0x7f.0.0.1")
    # without performing any DNS lookup.
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        return False


def url_syntax_issue(url: str, *, reject_short_hosts: bool = True) -> str:
    """Return a reason code when *url* fails the no-DNS URL syntax policy.

    ``reject_short_hosts`` rejects single-label hosts (for example ``intranet``)
    in addition to localhost/.local/.internal.  Saved bookmarks only require the
    D12 checks and may pass ``False``; every fetch path keeps the default.
    """
    if not isinstance(url, str) or not url:
        return "malformed_url"
    if url != url.strip() or _has_control_chars(url):
        return "malformed_url"
    try:
        parsed = urlparse(url)
    except Exception:
        return "malformed_url"
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return "unsupported_scheme"
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return "embedded_credentials"
    if "\\" in parsed.netloc:
        return "malformed_url"
    try:
        _ = parsed.port
    except ValueError:
        return "malformed_url"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "empty_host"
    if any(ch.isspace() for ch in host):
        return "malformed_url"
    if host in _LOCAL_HOSTS or host.endswith(".localhost"):
        return "loopback_host"
    if host.endswith(_LOCAL_SUFFIXES):
        return "local_or_internal_host"
    if _is_ip_literal(host):
        return "direct_ip_url"
    if reject_short_hosts and "." not in host:
        return "short_host"
    return ""


def is_public_url_syntax(url: str, firewall: ContentFirewall | None = None) -> tuple[bool, str]:
    """Check URL syntax and host policy without any DNS resolution.

    When a firewall is supplied its existing suspicious-URL policy (scheme,
    credentials, IP literals, short-link domains, blocked file extensions) is
    applied first, matching the historical ``surf_tools`` behavior.
    """
    if firewall is not None:
        try:
            bad, reason = firewall.is_suspicious_url(url)
        except Exception:
            return False, "malformed_url"
        if bad:
            return False, reason
    reason = url_syntax_issue(url)
    if reason:
        return False, reason
    return True, ""


def is_valid_favorite_site(url: str) -> bool:
    """D12 bookmark validation: no DNS, no credentials/IP/local/internal hosts."""
    return url_syntax_issue(url, reject_short_hosts=False) == ""


def is_public_http_url(url: str, firewall: ContentFirewall) -> tuple[bool, str]:
    """Check that *url* is HTTP(S), passes the firewall, and resolves only to global IPs."""
    ok, reason = is_public_url_syntax(url, firewall)
    if not ok:
        return False, reason
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False, "dns_failed"
    if not infos:
        return False, "dns_failed"
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except Exception:
            return False, "dns_failed"
        if not ip.is_global:
            return False, "private_or_internal_ip"
    return True, ""
