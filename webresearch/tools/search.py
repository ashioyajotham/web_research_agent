"""
Web search tool using Serper.dev API with graceful HTML search fallback.
Allows the agent to search the web for information.
"""

import json
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from urllib.parse import unquote

import requests

from .base import Tool

logger = logging.getLogger(__name__)

_MONTHLY_LIMIT = 2500
_usage_lock = threading.Lock()


def _get_usage_path() -> Path:
    path = Path.home() / ".webresearch" / "usage.json"
    path.parent.mkdir(exist_ok=True)
    return path


def get_monthly_usage() -> int:
    """Return the number of Serper searches made this calendar month."""
    path = _get_usage_path()
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("month") == datetime.now().strftime("%Y-%m"):
            return int(data.get("count", 0))
    except Exception:
        pass
    return 0


def _increment_usage() -> int:
    """Increment the monthly search counter and return the new total (thread-safe)."""
    with _usage_lock:
        path = _get_usage_path()
        current_month = datetime.now().strftime("%Y-%m")
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except Exception:
            data = {}

        if data.get("month") != current_month:
            data = {"month": current_month, "count": 0}

        data["count"] = data.get("count", 0) + 1
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data["count"]


def _unwrap_yahoo_redirect(href: str) -> str:
    """Extract the real destination URL from Yahoo `/RU=<encoded>/RK=` tracking links."""
    match = re.search(r"/RU=([^/]+)/RK=", href)
    if match:
        return unquote(match.group(1))
    return href


class SearchTool(Tool):
    """Tool for searching the web using Serper.dev API with Yahoo HTML fallback."""

    def __init__(self, api_key: str, timeout: int = 30):
        self.api_key = api_key
        self.timeout = timeout
        self.base_url = "https://google.serper.dev/search"
        self._session = requests.Session()
        super().__init__()

    @property
    def name(self) -> str:
        return "search"

    @property
    def description(self) -> str:
        return """Search Google for information on the web.

Parameters:
- query (str, required): The search query string

Returns:
A formatted string containing search results with titles, URLs, and snippets.
"""

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Focused web search query string (keywords, entities, dates).",
                }
            },
            "required": ["query"],
        }

    def execute(
        self,
        query: Any = "",
        queries: Optional[Union[str, List[str]]] = None,
    ) -> str:
        raw_queries: List[str] = []
        if isinstance(query, (list, tuple)):
            raw_queries.extend(str(q).strip() for q in query if str(q).strip())
        elif isinstance(query, str) and query.strip():
            raw_queries.append(query.strip())

        if isinstance(queries, (list, tuple)):
            raw_queries.extend(str(q).strip() for q in queries if str(q).strip())
        elif isinstance(queries, str) and queries.strip():
            raw_queries.append(queries.strip())

        # Deduplicate while preserving order; cap batch alias to 3 queries per call
        deduped: List[str] = []
        seen: set = set()
        for q in raw_queries:
            if q not in seen:
                seen.add(q)
                deduped.append(q)
        deduped = deduped[:3]

        if not deduped:
            return "Error: Search query cannot be empty"

        if len(deduped) == 1:
            return self._execute_single(deduped[0])

        sections = [self._execute_single(q) for q in deduped]
        return "\n\n---\n\n".join(sections)

    def _execute_single(self, query: str) -> str:
        if not query or not query.strip():
            return "Error: Search query cannot be empty"

        try:
            logger.info("Searching for: %s", query)

            headers = {
                "X-API-KEY": self.api_key,
                "Content-Type": "application/json",
            }
            payload = {"q": query, "num": 10}

            response = self._session.post(
                self.base_url,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )

            if response.status_code in (400, 402, 403, 429):
                try:
                    body = response.json() if response.content else {}
                except ValueError:
                    body = {}
                msg = body.get("message", "quota/auth error") if isinstance(body, dict) else "quota/auth error"
                logger.warning(
                    "Serper API returned %s (%s). Falling back to Yahoo HTML search...",
                    response.status_code,
                    msg,
                )
                return self._fallback_web_search(query)

            response.raise_for_status()
            data = response.json()

            # If exact-phrase quotes caused 0 organic hits, automatically retry once without quotes
            # so the agent does not burn iterations on over-constrained boolean queries.
            if not data.get("organic") and ('"' in query or "“" in query or "”" in query):
                relaxed_q = re.sub(r'\s+', ' ', re.sub(r'["“”]', "", query)).strip()
                relaxed_q = re.sub(r"\bOR\b", "", relaxed_q).strip()
                relaxed_q = re.sub(r"\s{2,}", " ", relaxed_q)
                if relaxed_q and relaxed_q != query:
                    logger.info("0 hits on quoted query; retrying unquoted: %s", relaxed_q)
                    retry_resp = self._session.post(
                        self.base_url,
                        headers=headers,
                        json={"q": relaxed_q, "num": 10},
                        timeout=self.timeout,
                    )
                    if retry_resp.status_code == 200:
                        retry_data = retry_resp.json()
                        _increment_usage()
                        if retry_data.get("organic"):
                            formatted = self._format_results(retry_data, relaxed_q)
                            return (
                                f"(Note: Exact quoted query returned 0 hits; broadened to unquoted keywords: {relaxed_q})\n"
                                + formatted
                            )

            count = _increment_usage()
            if count >= _MONTHLY_LIMIT * 0.9:
                logger.warning(
                    "Serper API usage at %d/%d (%.0f%%)",
                    count,
                    _MONTHLY_LIMIT,
                    count / _MONTHLY_LIMIT * 100,
                )

            return self._format_results(data, query)

        except requests.exceptions.RequestException as e:
            logger.warning("Serper API network error (%s). Falling back to Yahoo HTML search...", e)
            return self._fallback_web_search(query)
        except Exception as e:
            logger.warning("Serper API unexpected error (%s). Falling back to Yahoo HTML search...", e)
            return self._fallback_web_search(query)

    def _fallback_web_search(self, query: str) -> str:
        """Fallback search using Yahoo Search HTML scraping when Serper API is unavailable."""
        try:
            from bs4 import BeautifulSoup
        except ImportError:
            return "Error: Search unavailable (Serper quota exceeded; install beautifulsoup4 for fallback)"

        try:
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            res = self._session.get(
                "https://search.yahoo.com/search",
                params={"p": query},
                headers=headers,
                timeout=self.timeout,
            )
            if res.status_code != 200:
                return f"Error: Search unavailable (Serper quota exceeded; Yahoo returned {res.status_code})"

            soup = BeautifulSoup(res.text, "html.parser")
            title_divs = soup.find_all("div", class_="compTitle")
            if not title_divs:
                return f"No search results found for: {query}"

            result_parts = [f"Search results for: {query} (via Yahoo fallback)\n", "=" * 80 + "\n"]
            count = 0
            for div in title_divs:
                a = div.find("a", href=True)
                if not a:
                    continue
                url = _unwrap_yahoo_redirect(a["href"])
                if not url.startswith(("http://", "https://")) or "yahoo.com" in url:
                    continue
                title = a.get_text(" ", strip=True)
                card = div.parent
                snippet_el = card.find("div", class_="compText") if card else None
                snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""

                count += 1
                result_parts.append(f"\n[{count}] {title}")
                result_parts.append(f"URL: {url}")
                if snippet:
                    result_parts.append(f"Snippet: {snippet[:300]}")
                result_parts.append("-" * 80)
                if count >= 10:
                    break

            if count == 0:
                return f"No search results found for: {query}"
            return "\n".join(result_parts)

        except Exception as e:
            logger.error("Yahoo fallback search failed: %s", e)
            return f"Error: All search providers unavailable ({e})"

    # Backwards-compatible alias
    _fallback_ddg_search = _fallback_web_search

    def _format_results(self, data: Dict[str, Any], query: str) -> str:
        results = [f"Search results for: {query}\n", "=" * 80 + "\n"]
        organic_results = data.get("organic", [])

        if not organic_results:
            return f"No search results found for: {query}"

        for idx, result in enumerate(organic_results, 1):
            title = result.get("title", "No title")
            link = result.get("link", "No link")
            snippet = result.get("snippet", "No description available")

            results.append(f"\n[{idx}] {title}")
            results.append(f"URL: {link}")
            results.append(f"Snippet: {snippet}")
            results.append("-" * 80)

        knowledge_graph = data.get("knowledgeGraph")
        if knowledge_graph:
            results.append("\n\nKNOWLEDGE GRAPH:")
            results.append("=" * 80)
            if "title" in knowledge_graph:
                results.append(f"Title: {knowledge_graph['title']}")
            if "description" in knowledge_graph:
                results.append(f"Description: {knowledge_graph['description']}")
            if "attributes" in knowledge_graph:
                results.append("Attributes:")
                for key, value in knowledge_graph["attributes"].items():
                    results.append(f"  - {key}: {value}")

        answer_box = data.get("answerBox")
        if answer_box:
            results.append("\n\nANSWER BOX:")
            results.append("=" * 80)
            if "answer" in answer_box:
                results.append(f"Answer: {answer_box['answer']}")
            if "snippet" in answer_box:
                results.append(f"Snippet: {answer_box['snippet']}")

        return "\n".join(results)
