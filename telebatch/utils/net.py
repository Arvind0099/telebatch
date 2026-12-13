"""Outgoing HTTP with a guard against server-side request forgery.

Links come from users. Without a guard a link such as
http://169.254.169.254/… or http://localhost:8080/… would be fetched from
inside your server. The guard checks the scheme, literal IP addresses, and
every address a host name resolves to at the moment of connecting (so a
redirect or a re-binding DNS name is caught as well).
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"


class BlockedURL(Exception):
    """The link points somewhere the bot refuses to connect to."""


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_global


def check_url(url: str, allow_private: bool = False) -> str:
    """Return the url, or raise BlockedURL. Cheap: no DNS lookup."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        _ = parts.port
    except ValueError as e:
        raise BlockedURL(f"invalid link ({e})") from None
    if parts.scheme not in ("http", "https"):
        raise BlockedURL(f"unsupported link type: {parts.scheme or 'none'}")
    if not host:
        raise BlockedURL("the link has no host")
    if allow_private:
        return url
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise BlockedURL("links to private networks are not allowed")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return url  # a name: the resolver below checks it when connecting
    if not _is_public(host):
        raise BlockedURL("links to private networks are not allowed")
    return url


async def check_host(url: str, allow_private: bool = False) -> str:
    """check_url plus a DNS lookup: for programs that connect on their own
    (yt-dlp), where the guarded resolver is not in the path."""
    check_url(url, allow_private)
    if allow_private:
        return url
    host = urlsplit(url).hostname or ""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise BlockedURL(f"cannot resolve {host}: {e.strerror or e}") from None
    if any(not _is_public(info[4][0]) for info in infos):
        raise BlockedURL("links to private networks are not allowed")
    return url


class GuardedResolver(AbstractResolver):
    """Resolves names like aiohttp does, then drops non-public addresses."""

    def __init__(self) -> None:
        self._inner = aiohttp.ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        found = await self._inner.resolve(host, port, family)
        allowed = [entry for entry in found if _is_public(entry["host"])]
        if not allowed:
            raise OSError(f"{host} resolves to a private network")
        return allowed

    async def close(self) -> None:
        await self._inner.close()


def make_session(allow_private: bool = False) -> aiohttp.ClientSession:
    connector = aiohttp.TCPConnector(
        limit=64, limit_per_host=16, ttl_dns_cache=300,
        resolver=None if allow_private else GuardedResolver())
    return aiohttp.ClientSession(connector=connector, headers={"User-Agent": USER_AGENT},
                                 cookie_jar=aiohttp.DummyCookieJar())
