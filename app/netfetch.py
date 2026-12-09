"""Outbound HTTP that cannot be pointed at the server's own network.

Everything the server fetches on somebody's behalf (feeds, artwork,
enclosures) goes through here, under one of two rules:

* public-only, the default. The connection itself resolves the host, refuses
  it unless every address is public, and connects to an address it just
  checked. A name therefore cannot pass the check and then answer with an
  internal address (DNS rebinding). Redirect hops go through the same path.
* allow_private: any http(s) host. Only for what an admin chose: the
  subscription URL of their own podcast, and what that podcast names when the
  podcast itself was fetched from a private address (one hosted on their LAN).

Known limit: with an HTTP proxy configured through the environment the proxy
makes the connection, so only the up-front name check applies.
"""
import ipaddress
import logging
import os
import socket
from typing import Optional
from urllib.parse import urlparse

import httpcore
import httpx

log = logging.getLogger(__name__)

# Ad-supported podcasts often bounce an episode through several tracking
# services before the audio. Every hop is checked like the first request, so
# the limit only stops a link that redirects forever.
MAX_REDIRECTS = int(os.environ.get("CASTCHARM_MAX_REDIRECTS", "20"))


class UnsafeURL(ValueError):
    pass


def _is_public(ip: ipaddress._BaseAddress) -> bool:
    # is_global is False for every special-purpose range, including the ones
    # is_private misses: carrier-grade NAT 100.64.0.0/10 (also Tailscale's
    # addresses) and NAT64 64:ff9b::/96.
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return _is_public(ip.ipv4_mapped)
    return bool(ip.is_global) and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _addresses(host: str, port: int) -> list[str]:
    host = host.strip("[]")
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise UnsafeURL(f"Could not resolve host '{host}'") from e
    return list(dict.fromkeys(info[4][0] for info in infos))


def _public_addresses(host: str, port: int) -> list[str]:
    """Every address *host* resolves to, or UnsafeURL if any is not public."""
    if host.lower().rstrip(".") == "localhost" or host.lower().rstrip(".").endswith(".localhost"):
        raise UnsafeURL("URL points at this server")
    addrs = _addresses(host, port)
    if not all(_is_public(ipaddress.ip_address(a)) for a in addrs):
        raise UnsafeURL(f"URL host '{host}' resolves to a non-public address and was refused")
    return addrs


def assert_allowed_host(url: str, allow_private: bool = False) -> None:
    """Raise UnsafeURL unless *url* is http(s) and, unless *allow_private*,
    its host resolves only to public addresses. The early, readable answer;
    the connection makes the binding check again (see _GuardedBackend)."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeURL(f"URL scheme '{parts.scheme}' is not permitted; only http and https are allowed")
    if not parts.hostname:
        raise UnsafeURL("URL has no host")
    if not allow_private:
        _public_addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))


class _GuardedBackend(httpcore.SyncBackend):
    """Connects only to addresses it has just checked (public-only rule)."""

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        error = None
        for addr in _public_addresses(host, port):
            try:
                return super().connect_tcp(addr, port, timeout, local_address, socket_options)
            except httpcore.ConnectError as e:
                error = e
        raise error


def safe_client(allow_private: bool = False, **kwargs) -> httpx.Client:
    """An httpx.Client under the given rule, redirects included. Takes the
    same keyword arguments as httpx.Client."""
    def _guard_request(request: httpx.Request) -> None:
        assert_allowed_host(str(request.url), allow_private)
    hooks = kwargs.pop("event_hooks", {}) or {}
    hooks.setdefault("request", []).append(_guard_request)
    kwargs.setdefault("follow_redirects", True)
    kwargs.setdefault("max_redirects", MAX_REDIRECTS)
    if not allow_private:
        transport = httpx.HTTPTransport()
        transport._pool._network_backend = _GuardedBackend()   # httpx has no public hook for this
        kwargs["transport"] = transport
    return httpx.Client(event_hooks=hooks, **kwargs)


def from_private_address(response: httpx.Response) -> bool:
    """Whether *response* came from a non-public address (the peer actually
    connected to, not what a later lookup of the name says). Ask before
    reading the body: a server that closes the connection after it leaves
    no socket to ask. An address that can't be read counts as public, which
    is the stricter answer."""
    stream = response.extensions.get("network_stream")
    try:
        peer = stream.get_extra_info("server_addr") if stream is not None else None
    except OSError:
        return False
    return bool(peer) and not _is_public(ipaddress.ip_address(peer[0]))


def fetch_bytes(url: str, *, allow_private: bool = False, timeout: float = 20.0,
                max_bytes: int = 50 * 1024 * 1024,
                user_agent: str = "CastCharm/1.0") -> tuple[bytes, dict, bool]:
    """GET *url* under the given rule, with a size cap. Returns (body,
    headers, whether it came from a private address)."""
    assert_allowed_host(url, allow_private)
    with safe_client(allow_private, timeout=httpx.Timeout(10, read=timeout),
                     headers={"User-Agent": user_agent}) as client:
        with client.stream("GET", url) as r:
            r.raise_for_status()
            private = from_private_address(r)
            chunks, size = [], 0
            for chunk in r.iter_bytes(64 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError(f"Response larger than {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks), dict(r.headers), private


def fetch_image_bytes(url: str, *, allow_private: bool = False,
                      max_bytes: int = 10 * 1024 * 1024) -> Optional[bytes]:
    """Fetch artwork: the host check, a 10 MB cap, and the bytes must decode as
    an image. Anything else — an HTML page from a router, a JSON blob from a
    metadata service — returns None, so a URL that is really a probe of the
    server's network can never be read back through a cover file or an ID3
    frame. Never raises."""
    try:
        body, _, _ = fetch_bytes(url, allow_private=allow_private, max_bytes=max_bytes,
                              user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"))
    except Exception as e:
        log.warning("Could not fetch image %s: %s", url, e)
        return None
    if not looks_like_image(body):
        log.warning("Image URL %s did not return an image; discarded", url)
        return None
    return body


def looks_like_image(data: bytes) -> bool:
    import io
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        return True
    except Exception:
        return False


def owner_may_use_private(feed, db) -> bool:
    """Whether the subscription URL of *feed* may point at a private address:
    yes when the podcast belongs to an admin, who typed it."""
    from app.models import User
    owner = db.get(User, feed.owner_id) if feed is not None and feed.owner_id is not None else None
    return bool(owner and owner.role == "admin")


def discovered_may_use_private(feed, db) -> bool:
    """Whether URLs the podcast's RSS names (enclosures, artwork) may point at
    private addresses. Only for an admin's podcast that was itself fetched
    from a private address: a public podcast must not be able to steer the
    server at its own LAN, whatever its DNS says."""
    if feed is None or not owner_may_use_private(feed, db):
        return False
    if feed.on_private_network is not None:
        return feed.on_private_network
    # Not fetched since this was recorded (an upgraded install): judge by the
    # name for now, and only when it has no public address at all.
    parts = urlparse(feed.url or "")
    if not parts.hostname:
        return False
    try:
        addrs = _addresses(parts.hostname or "", parts.port or 80)
    except UnsafeURL:
        return False
    return not any(_is_public(ipaddress.ip_address(a)) for a in addrs)


def art_policy(feed, db, custom: bool) -> bool:
    """allow_private for artwork on *feed*. A custom URL somebody typed is
    public-only for everyone; one the RSS named follows the discovered rule."""
    return False if custom else discovered_may_use_private(feed, db)
