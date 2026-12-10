"""Bounded outbound requests. Endpoints come only from operator configuration."""
import ipaddress
import json
import socket
from time import monotonic
from urllib.parse import urlsplit

import httpx


class ExternalError(Exception):
    def __init__(self, code="external_error", retryable=True, retry_after=60):
        self.code = code
        self.retryable = retryable
        self.retry_after = min(3600, max(1, retry_after))
        super().__init__(code)


def public_endpoint(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443) or parsed.fragment:
        raise ExternalError("invalid_endpoint", False)
    try:
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ExternalError("dns_unavailable") from None
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ExternalError("private_endpoint", False)


def request(url, *, payload=None, headers=None, max_bytes=2_000_000, budget=20):
    public_endpoint(url)
    started = monotonic()
    try:
        with httpx.Client(timeout=httpx.Timeout(min(18, budget), connect=min(3, budget)), follow_redirects=False, trust_env=False) as client:
            with client.stream("POST" if payload is not None else "GET", url, json=payload,
                               headers={"User-Agent": "ZarukaOrdersBot/0.1", **(headers or {})}) as response:
                if not 200 <= response.status_code < 300:
                    delay = response.headers.get("retry-after", "60")
                    raise ExternalError("http_" + str(response.status_code), response.status_code in {408, 429} or response.status_code >= 500,
                                        int(delay) if delay.isdigit() else 60)
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        raise ExternalError("response_too_large", False)
                    if monotonic() - started > budget:
                        raise ExternalError("response_deadline")
                return bytes(content)
    except httpx.TimeoutException:
        raise ExternalError("network_timeout") from None
    except httpx.HTTPError:
        raise ExternalError("network_unavailable") from None


def request_json(url, **kwargs):
    try:
        return json.loads(request(url, **kwargs))
    except (ValueError, RecursionError):
        raise ExternalError("invalid_json", False) from None
