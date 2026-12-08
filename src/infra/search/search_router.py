"""
Tiered Search Router for Amadeus AI.

Routes search queries across free/paid providers in priority order:
1. Wikipedia API     — factual/encyclopedic queries (free, unlimited)
2. DuckDuckGo       — general web search via the ddgs lib (free, no key)
3. Tavily            — deep research (1,000 req/month free, paid after)

All HTTP calls use httpx (AsyncClient) for async, non-blocking I/O.
"""

import asyncio
import logging
from datetime import date

import httpx


logger = logging.getLogger(__name__)


def _clean_href(href: str) -> str:
    """Return an absolute http(s) URL for a search hit, or "".

    ddgs rotates between backends; some return redirect paths such as
    ``/go/v1/<token>`` or ``//duckduckgo.com/l/?uddg=<url>``. A relative or
    opaque link is useless to cite (models mangle it into fake URLs), so it is
    decoded when the target is embedded and dropped otherwise.
    """
    from urllib.parse import parse_qs, unquote, urlparse

    href = (href or "").strip()
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    target = parse_qs(parsed.query).get("uddg")
    if target:
        href = unquote(target[0])
        parsed = urlparse(href)
    if parsed.scheme in ("http", "https") and parsed.netloc and "." in parsed.netloc:
        return href
    return ""


class SearchRouter:
    """
    Routes search queries to the best available free or paid provider.

    Tier 1: Wikipedia (factual/encyclopedic queries — free, unlimited)
    Tier 2: DuckDuckGo text search (general queries — free, no API key)
    Tier 3: Tavily (deep research — 1,000 req/month free, API key required)
    """

    _FACTUAL_PATTERNS: tuple[str, ...] = (
        "who is",
        "who was",
        "what is",
        "what are",
        "define",
        "explain",
        "history of",
        "biography",
        "when was",
        "where is",
    )

    def __init__(
        self,
        tavily_api_key: str | None = None,
    ) -> None:
        self._tavily_key = tavily_api_key
        self._count_date: date = date.today()
        self._session: httpx.AsyncClient | None = None

    async def initialize(self) -> None:
        """Initialize shared HTTP session for search providers."""
        if self._session is None or self._session.is_closed:
            self._session = httpx.AsyncClient(follow_redirects=True)

    async def close(self) -> None:
        """Close shared HTTP session."""
        if self._session is not None and not self._session.is_closed:
            await self._session.aclose()
        self._session = None

    async def _get_session(self) -> httpx.AsyncClient:
        if self._session is None or self._session.is_closed:
            await self.initialize()
        if self._session is None:
            raise RuntimeError("search router HTTP session is unavailable")
        return self._session

    def _reset_if_new_day(self) -> None:
        today = date.today()
        if today != self._count_date:
            self._count_date = today

    def _is_factual(self, query: str) -> bool:
        """Check if query is encyclopedic (better served by Wikipedia)."""
        lower = query.lower()
        return any(p in lower for p in self._FACTUAL_PATTERNS)

    async def search(self, query: str, depth: str = "quick") -> str:
        """
        Search for information using the best available provider.

        Args:
            query: Search query string
            depth: "quick" (fast, free tier) or "deep" (Tavily, may cost)

        Returns:
            String with search result(s), or empty string if all fail
        """
        self._reset_if_new_day()

        # Tier 1: Wikipedia for factual/encyclopedic queries
        if self._is_factual(query):
            result = await self._wikipedia_search(query)
            if result and len(result) > 80:
                logger.debug("Search: Wikipedia hit for '%s...'", query[:30])
                return result

        # Tier 2: DuckDuckGo text search (free, no key required)
        ddg_result = await self._ddg_search(query)
        if ddg_result and len(ddg_result) > 60:
            logger.debug("Search: DuckDuckGo hit for '%s...'", query[:30])
            return ddg_result

        # Tier 3: Tavily for deep research OR as fallback when DDG fails
        if self._tavily_key:
            result = await self._tavily_search(query)
            if result:
                logger.debug("Search: Tavily hit for '%s...'", query[:30])
                return result

        # Fallback: return whatever DDG returned, even if short
        return ddg_result or "Search results unavailable at this time."

    async def search_results(self, query: str, max_results: int = 5) -> list[dict[str, str]]:
        """Structured multi-provider search for the Research Engine.

        Unlike :meth:`search` (which returns a pre-formatted prose blob for the
        conversational LLM), this returns a list of source dicts with keys
        ``title``, ``snippet``, ``url`` and ``provider`` so downstream stages
        can score reliability, deduplicate, and emit citations.
        """
        self._reset_if_new_day()
        results: list[dict[str, str]] = []
        seen: set[str] = set()

        def _extend(items: list[dict[str, str]]) -> None:
            for item in items:
                url = (item.get("url") or "").strip()
                key = url or item.get("title", "")
                if not key or key in seen:
                    continue
                seen.add(key)
                results.append(item)

        if self._is_factual(query):
            wiki = await self._wikipedia_result(query)
            if wiki:
                _extend([wiki])

        _extend(await self._ddg_results(query, max_results))

        if self._tavily_key and len(results) < max_results:
            _extend(await self._tavily_results(query))

        return results[:max_results]

    async def _wikipedia_result(self, query: str) -> dict[str, str] | None:
        """Structured Wikipedia summary lookup for :meth:`search_results`."""
        try:
            url = "https://en.wikipedia.org/api/rest_v1/page/summary/"
            session = await self._get_session()
            subject = (
                query.replace("who is ", "").replace("what is ", "").replace("define ", "").strip()
            )
            r = await session.get(url + subject.replace(" ", "_"), timeout=5)
            if r.status_code == 200:
                data = r.json()
                extract = data.get("extract", "")
                if extract:
                    page = data.get("content_urls", {}).get("desktop", {}).get("page", "")
                    return {
                        "title": data.get("title", subject),
                        "snippet": extract[:800],
                        "url": page or f"https://en.wikipedia.org/wiki/{subject.replace(' ', '_')}",
                        "provider": "wikipedia",
                    }
        except Exception as e:
            logger.debug("Wikipedia structured search failed: %s", type(e).__name__)
        return None

    async def _ddg_results(self, query: str, max_results: int) -> list[dict[str, str]]:
        """Structured DuckDuckGo results for :meth:`search_results`."""
        try:
            from ddgs import DDGS

            def _do_search() -> list[dict]:
                with DDGS() as ddgs:
                    return list(ddgs.text(query, max_results=max_results + 3))

            raw = await asyncio.to_thread(_do_search)
            out: list[dict[str, str]] = []
            for r in raw:
                title = r.get("title", "")
                body = r.get("body", "")
                href = _clean_href(r.get("href", ""))
                if title and href:
                    out.append(
                        {"title": title, "snippet": body, "url": href, "provider": "duckduckgo"}
                    )
            return out[:max_results]
        except ImportError:
            logger.warning("ddgs/duckduckgo-search not installed — structured DDG disabled")
            return []
        except Exception as e:
            logger.debug("DuckDuckGo structured search failed: %s", type(e).__name__)
            return []

    async def _tavily_results(self, query: str) -> list[dict[str, str]]:
        """Structured Tavily results for :meth:`search_results`."""
        try:
            url = "https://api.tavily.com/search"
            session = await self._get_session()
            payload = {
                "api_key": self._tavily_key,
                "query": query,
                "search_depth": "advanced",
                "max_results": 5,
            }
            r = await session.post(url, json=payload, timeout=15)
            if r.status_code == 200:
                data = r.json()
                out: list[dict[str, str]] = []
                for result in data.get("results", []):
                    out.append(
                        {
                            "title": result.get("title", ""),
                            "snippet": (result.get("content", "") or "")[:500],
                            "url": result.get("url", ""),
                            "provider": "tavily",
                        }
                    )
                return out
        except Exception as e:
            logger.debug("Tavily structured search failed: %s", type(e).__name__)
        return []

    async def _wikipedia_search(self, query: str) -> str:
        """Query Wikipedia REST API for a summary."""
        try:
            url = "https://en.wikipedia.org/api/rest_v1/page/summary/"
            session = await self._get_session()
            # Extract the main subject from the query for the Wikipedia title
            subject = (
                query.replace("who is ", "").replace("what is ", "").replace("define ", "").strip()
            )
            r = await session.get(url + subject.replace(" ", "_"), timeout=5)
            if r.status_code == 200:
                data = r.json()
                extract = data.get("extract", "")
                return extract[:800] if extract else ""
            if r.status_code == 404:
                return await self._wikipedia_search_fallback(subject)
            return ""
        except Exception as e:
            logger.debug("Wikipedia search failed: %s", type(e).__name__)
            return ""

    async def _wikipedia_search_fallback(self, query: str) -> str:
        """Fallback search using Wikipedia's search API for typos."""
        search_api = "https://en.wikipedia.org/w/api.php"
        params: dict[str, str | int] = {
            "action": "query",
            "list": "search",
            "srsearch": query,
            "format": "json",
            "srlimit": 1,
        }
        headers = {"User-Agent": "AmadeusAI/2.0 (https://github.com/adityatawde9699/Amadeus-AI)"}
        try:
            session = await self._get_session()
            response = await session.get(search_api, params=params, headers=headers, timeout=5)
            if response.status_code == 200:
                data = response.json()
                results = data.get("query", {}).get("search", [])
                if results:
                    title = results[0].get("title", "")
                    snippet = (
                        results[0]
                        .get("snippet", "")
                        .replace('<span class="searchmatch">', "")
                        .replace("</span>", "")
                    )
                    return f"Wikipedia result for '{query}':\n{title}: {snippet}..."
        except Exception as e:
            logger.debug("Wikipedia fallback failed: %s", type(e).__name__)
        return ""

    async def _ddg_search(self, query: str) -> str:
        """Search DuckDuckGo using the ddgs library.

        Returns a formatted string of the top 3-5 results with titles,
        snippets, and source URLs.
        """
        try:
            from ddgs import DDGS  # successor of the duckduckgo-search package

            # Run the synchronous DDGS in a thread to avoid blocking the event loop
            def _do_search() -> list[dict]:
                with DDGS() as ddgs:
                    return list(ddgs.text(query, max_results=8))

            results = await asyncio.to_thread(_do_search)

            if not results:
                return ""

            lines: list[str] = []
            for r in results:
                title = r.get("title", "")
                body = r.get("body", "")
                href = _clean_href(r.get("href", ""))
                if title and body and href:
                    lines.append(f"{len(lines) + 1}. **{title}**\n   {body}\n   Source: {href}")
                if len(lines) == 5:
                    break

            if not lines:
                return ""

            return "🔍 Search results:\n\n" + "\n\n".join(lines)

        except ImportError:
            logger.warning(
                "Neither 'ddgs' nor 'duckduckgo-search' is installed. "
                "Install with: pip install ddgs"
            )
            return ""
        except Exception as e:
            logger.debug("DuckDuckGo search failed: %s — %s", type(e).__name__, e)
            return ""

    async def _tavily_search(self, query: str) -> str:
        """Query Tavily API for deep research (1,000 req/month free)."""
        try:
            url = "https://api.tavily.com/search"
            session = await self._get_session()
            payload = {
                "api_key": self._tavily_key,
                "query": query,
                "search_depth": "advanced",
                "max_results": 3,
            }
            r = await session.post(url, json=payload, timeout=15)
            if r.status_code == 200:
                data = r.json()
                results = data.get("results", [])
                snippets = []
                for result in results[:3]:
                    title = result.get("title", "")
                    content = result.get("content", "")
                    url_str = result.get("url", "")
                    if content:
                        snippet = f"**{title}**\n{content[:300]}"
                        if url_str:
                            snippet += f"\nSource: {url_str}"
                        snippets.append(snippet)
                return "\n\n".join(snippets)
            return ""
        except Exception as e:
            logger.debug("Tavily search failed: %s", type(e).__name__)
            return ""

    def get_usage_report(self) -> dict:
        """Return current search provider usage stats."""
        return {
            "date": self._count_date.isoformat(),
            "tavily_configured": self._tavily_key is not None,
        }
