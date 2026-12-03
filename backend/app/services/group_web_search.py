"""Discover canonical Telegram usernames through a configured web search provider.

Only direct public `t.me` result URLs are accepted. Titles and snippets are never
read, so a third-party page that merely mentions Telegram cannot introduce a candidate.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Sequence
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from app.services.group_discovery import ExtractedLink, extract_links
from app.services.group_sources import SearchSource

_CALL_LIMIT = 3
_TIMEOUT_SECONDS = 4.0
_RESULT_LIMIT = 10
_LINK_LIMIT = 8
_SERPER_URL = "https://google.serper.dev/search"
_BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
_PUBLIC_LINK = re.compile(
    r"https?://(?:www\.)?t\.me/(?:s/)?([a-z][a-z0-9_]{3,31})(?:/[0-9]+)?/?",
    re.IGNORECASE | re.ASCII,
)
_NON_USERNAME_ROUTES = {
    "addemoji", "boost", "confirmphone", "contact", "giftcode", "invoice", "premium_multigift", "setcolors",
}


@dataclass(frozen=True)
class WebQueryResult:
    source: SearchSource
    query: str
    raw_count: int = 0
    links: list[ExtractedLink] = field(default_factory=list)
    error: str = ""


def _direct_links(urls: Sequence[str]) -> list[ExtractedLink]:
    accepted: list[str] = []
    for raw in urls:
        direct = re.split(r"[?#]", raw.strip(), maxsplit=1)[0]
        match = _PUBLIC_LINK.fullmatch(direct)
        if match and match[1].lower() not in _NON_USERNAME_ROUTES:
            accepted.append(f"https://t.me/{match[1]}")
    return extract_links(accepted, limit=_LINK_LIMIT)


async def _serper_urls(client: httpx.AsyncClient, token: str, base_url: str, query: str) -> list[str]:
    response = await client.post(
        base_url or _SERPER_URL,
        headers={"X-API-KEY": token, "Content-Type": "application/json"},
        json={"q": query, "num": _RESULT_LIMIT},
        timeout=_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    body = response.json()
    organic = body.get("organic") if isinstance(body, dict) else None
    if not isinstance(organic, list):
        raise ValueError("Unexpected Serper response")
    return [str(item.get("link") or "") for item in organic if isinstance(item, dict)]


async def _brave_urls(client: httpx.AsyncClient, token: str, base_url: str, query: str) -> list[str]:
    response = await client.get(
        base_url or _BRAVE_URL,
        params={"q": query, "count": _RESULT_LIMIT},
        headers={"Accept": "application/json", "X-Subscription-Token": token},
        timeout=_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    body = response.json()
    web = body.get("web") if isinstance(body, dict) else None
    if not isinstance(web, dict) or not isinstance(web.get("results"), list):
        raise ValueError("Unexpected Brave response")
    return [str(item.get("url") or "") for item in web["results"] if isinstance(item, dict)]


_SEARCHERS: dict[str, Callable[..., Awaitable[list[str]]]] = {
    "serper": _serper_urls,
    "brave": _brave_urls,
}


def _base_url(value: str) -> str:
    """Empty selects the provider default. A configured non-https URL is rejected, never downgraded."""
    raw = value.strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("base_url must be https")
    return raw


async def _search(
    client: httpx.AsyncClient, searcher: Callable[..., Awaitable[list[str]]],
    token: str, base_url: str, query: str,
) -> WebQueryResult:
    source = SearchSource.EXTERNAL_WEB
    try:
        urls = await asyncio.wait_for(
            searcher(client, token, base_url, query), timeout=_TIMEOUT_SECONDS
        )
    except httpx.HTTPStatusError as exc:
        return WebQueryResult(source, query, error=f"HTTP {exc.response.status_code}")
    except (httpx.HTTPError, TimeoutError, ValueError, AttributeError) as exc:
        return WebQueryResult(source, query, error=type(exc).__name__)
    return WebQueryResult(source, query, len(urls), _direct_links(urls))


async def search_web_links(
    keywords: Sequence[str],
    *,
    enabled: bool,
    provider: str,
    api_key: SecretStr,
    base_url: str = "",
    http_client: httpx.AsyncClient | None = None,
) -> list[WebQueryResult]:
    """Return per-query evidence from at most three searches restricted to t.me."""
    name = provider.strip().lower()
    token = api_key.get_secret_value().strip()
    if not enabled:
        return []
    if not name or not token:
        return [WebQueryResult(SearchSource.EXTERNAL_WEB, "", error="provider or api_key missing")]
    searcher = _SEARCHERS.get(name)
    if searcher is None:
        return [WebQueryResult(SearchSource.EXTERNAL_WEB, "", error=f"unsupported provider={name}")]
    try:
        endpoint = _base_url(base_url)
    except ValueError as exc:
        return [WebQueryResult(SearchSource.EXTERNAL_WEB, "", error=str(exc))]
    terms: dict[str, str] = {}
    for keyword in keywords:
        # Keep user input inside the quoted phrase, not in the provider's operator syntax.
        term = " ".join(keyword[:64].replace('"', " ").replace("\\", " ").split())
        if term:
            terms.setdefault(term.casefold(), term)
    if not terms:
        return []
    queries = [f'"{term}" Telegram group site:t.me' for term in list(terms.values())[:_CALL_LIMIT]]

    async def run(client: httpx.AsyncClient) -> list[WebQueryResult]:
        return [await _search(client, searcher, token, endpoint, query) for query in queries]

    if http_client is not None:
        return await run(http_client)
    async with httpx.AsyncClient(trust_env=False) as client:
        return await run(client)
