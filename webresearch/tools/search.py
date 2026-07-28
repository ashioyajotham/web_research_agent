"""
Web search tool using Serper.dev API.
Allows the agent to search Google for information.
"""

import json
import logging
import threading
import requests
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .base import Tool

logger = logging.getLogger(__name__)

_MONTHLY_LIMIT = 2500
_usage_lock = threading.Lock()  # guards concurrent read-increment-write in parallel mode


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


class SearchTool(Tool):
    """Tool for searching the web using Serper.dev API."""

    def __init__(self, api_key: str, timeout: int = 30):
        """
        Initialize the search tool.

        Args:
            api_key: Serper.dev API key
            timeout: Request timeout in seconds
        """
        self.api_key = api_key
        self.timeout = timeout
        self.base_url = "https://google.serper.dev/search"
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
A formatted string containing search results with titles, links, and snippets.
Each result includes:
- Position number
- Title
- URL
- Snippet (brief description)

Use this tool when you need to:
- Find current information on the web
- Locate specific websites or documents
- Research topics, people, companies, or events
- Find sources for statements or facts

Example usage:
query: "Joe Biden statements on US-China relations 2023"
query: "Volkswagen greenhouse gas emissions 2023"
query: "Epoch AI dataset large-scale models"
"""

    def execute(self, query: str) -> str:
        """
        Execute a web search.

        Args:
            query: The search query string

        Returns:
            Formatted string with search results

        Raises:
            Exception: If the search fails
        """
        if not query or not query.strip():
            return "Error: Search query cannot be empty"

        try:
            logger.info(f"Searching for: {query}")

            headers = {
                "X-API-KEY": self.api_key,
                "Content-Type": "application/json",
            }

            payload = {
                "q": query,
                "num": 10,
            }

            response = requests.post(
                self.base_url,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )

            # On quota/auth errors, fall through to DDG rather than hard-failing
            if response.status_code in (400, 402, 403, 429):
                body = response.json() if response.content else {}
                logger.warning(
                    f"Serper API returned {response.status_code} "
                    f"({body.get('message', 'quota/auth error')}). "
                    f"Falling back to DuckDuckGo..."
                )
                return self._fallback_ddg_search(query)

            response.raise_for_status()
            data = response.json()

            count = _increment_usage()
            if count >= _MONTHLY_LIMIT * 0.9:
                logger.warning(f"Serper API usage at {count}/{_MONTHLY_LIMIT} ({count/_MONTHLY_LIMIT*100:.0f}%)")

            return self._format_results(data, query)

        except requests.exceptions.RequestException as e:
            logger.warning(f"Serper API network error ({e}). Falling back to DuckDuckGo...")
            return self._fallback_ddg_search(query)
        except Exception as e:
            logger.warning(f"Serper API unexpected error ({e}). Falling back to DuckDuckGo...")
            return self._fallback_ddg_search(query)

    def _fallback_ddg_search(self, query: str) -> str:
        """Fallback search using Yahoo Search HTML scraping when Serper API is unavailable."""
        try:
            from bs4 import BeautifulSoup
        except ImportError:
            return "Error: Search unavailable (Serper quota exceeded; install beautifulsoup4 for fallback)"

        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1)",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            res = requests.get(
                "https://search.yahoo.com/search",
                params={"p": query},
                headers=headers,
                timeout=self.timeout,
            )
            if res.status_code != 200:
                return f"Error: Search unavailable (Serper quota exceeded; Yahoo returned {res.status_code})"

            soup = BeautifulSoup(res.text, "html.parser")

            # Extract title+URL from compTitle divs, snippets from adjacent text
            title_divs = soup.find_all("div", class_="compTitle")
            paras = [
                p.get_text(strip=True)
                for p in soup.find_all("p")
                if len(p.get_text(strip=True)) > 40
            ]

            if not title_divs and not paras:
                return f"No search results found for: {query}"

            result_parts = [f"Search results for: {query} (via Yahoo fallback)\n", "=" * 80 + "\n"]
            count = 0
            for i, div in enumerate(title_divs[:10], 1):
                a = div.find("a")
                if not a:
                    continue
                title = a.get_text(strip=True)
                url = a.get("href", "N/A")
                snippet = paras[i - 1] if i - 1 < len(paras) else ""
                result_parts.append(f"\n[{i}] {title}")
                result_parts.append(f"URL: {url}")
                if snippet:
                    result_parts.append(f"Snippet: {snippet[:300]}")
                result_parts.append("-" * 80)
                count += 1

            if count == 0:
                # Bare paragraph fallback
                result_parts = [f"Search results for: {query} (via Yahoo fallback)\n", "=" * 80 + "\n"]
                for i, p in enumerate(paras[:10], 1):
                    result_parts.append(f"\n[{i}] {p[:300]}")
                    result_parts.append("-" * 80)

            return "\n".join(result_parts)

        except Exception as e:
            logger.error(f"Yahoo fallback search failed: {e}")
            return f"Error: All search providers unavailable ({e})"

    def _format_results(self, data: Dict[str, Any], query: str) -> str:
        """
        Format search results into a readable string.

        Args:
            data: The response data from Serper API
            query: The original search query

        Returns:
            Formatted string with search results
        """
        results = []
        results.append(f"Search results for: {query}\n")
        results.append("=" * 80 + "\n")

        # Extract organic results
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

        # Add knowledge graph if available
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

        # Add answer box if available
        answer_box = data.get("answerBox")
        if answer_box:
            results.append("\n\nANSWER BOX:")
            results.append("=" * 80)
            if "answer" in answer_box:
                results.append(f"Answer: {answer_box['answer']}")
            if "snippet" in answer_box:
                results.append(f"Snippet: {answer_box['snippet']}")

        return "\n".join(results)
