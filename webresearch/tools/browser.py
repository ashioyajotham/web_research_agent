"""
Browser-based scraping tool using Playwright for JavaScript-rendered pages.
Reuses a persistent thread-local headless Chromium instance across calls so
multi-page JS research avoids 3–4s browser cold-starts while respecting
Playwright sync_api's per-thread greenlet affinity.
"""

import atexit
import logging
import os
import threading
from typing import Any, Dict, List, Optional

from .base import Tool
from .scrape import ScrapeTool, validate_public_http_url

logger = logging.getLogger(__name__)

_browser_local = threading.local()
_atexit_lock = threading.Lock()
_tracked_sessions: List[Any] = []


def playwright_available() -> bool:
    """Return True if Playwright Python bindings are installed."""
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return True
    except ImportError:
        return False


class _ThreadPlaywrightSession:
    """Manages a lazy, reusable headless Chromium browser for a single OS thread."""

    def __init__(self) -> None:
        self._pw: Any = None
        self._browser: Any = None

    def get_browser(self) -> Any:
        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    return self._browser
            except Exception:
                pass
            self.close()

        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        exe_path = self._pw.chromium.executable_path
        if not exe_path or not os.path.exists(exe_path):
            self.close()
            raise FileNotFoundError(
                "Chromium browser binary not found. Run: playwright install chromium"
            )
        self._browser = self._pw.chromium.launch(headless=True)
        with _atexit_lock:
            _tracked_sessions.append(self)
        return self._browser

    def close(self) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None


def close_browser_sessions() -> None:
    """Close any open thread-local Playwright browser sessions."""
    sess = getattr(_browser_local, "session", None)
    if sess is not None:
        sess.close()
        _browser_local.session = None

    with _atexit_lock:
        while _tracked_sessions:
            s = _tracked_sessions.pop()
            s.close()


atexit.register(close_browser_sessions)


def _get_thread_browser() -> Any:
    sess = getattr(_browser_local, "session", None)
    if sess is None:
        sess = _ThreadPlaywrightSession()
        _browser_local.session = sess
    return sess.get_browser()


def fetch_with_playwright(url: str, timeout_ms: int = 30_000) -> Optional[str]:
    """
    Fetch rendered page HTML using a persistent thread-local headless Chromium browser.
    Uses `domcontentloaded` + bounded network-idle settle so ad/analytics-heavy
    pages do not hang until the full 30s timeout.
    """
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        browser = _get_thread_browser()
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        try:
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=min(3_500, timeout_ms))
            except PlaywrightTimeoutError:
                pass
            return page.content()
        finally:
            context.close()

    except ImportError:
        logger.debug("Playwright not installed")
        return None
    except FileNotFoundError:
        raise
    except Exception as e:
        logger.warning("Playwright fetch failed for %s: %s", url, e)
        return None


class BrowserScrapeTool(Tool):
    """Playwright-based scraper for JavaScript-rendered pages (`scrape_js`)."""

    def __init__(self, timeout_ms: int = 30_000, max_length: int = 10_000):
        self.timeout_ms = timeout_ms
        self._parser = ScrapeTool(max_length=max_length)
        super().__init__()

    @property
    def name(self) -> str:
        return "scrape_js"

    @property
    def description(self) -> str:
        return """Fetch and extract text from JavaScript-rendered web pages using a headless browser.

Parameters:
- url (str, required): The URL of the web page to scrape
- offset (int, optional): Character offset for reading long pages (default: 0)
- query (str, optional): Keyword/phrase to search within the rendered page

Use when basic 'scrape' returns thin, empty, or "enable JavaScript" content.
"""

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Full http/https URL of the JavaScript-rendered web page.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional character offset to paginate long rendered content.",
                },
                "query": {
                    "type": "string",
                    "description": "Optional keyword or phrase to search inside the rendered page.",
                },
            },
            "required": ["url"],
        }

    def execute(
        self,
        url: str,
        offset: int = 0,
        query: Optional[str] = None,
    ) -> str:
        if not url or not url.strip():
            return "Error: URL cannot be empty"

        url = url.strip()
        url_err = validate_public_http_url(url)
        if url_err:
            return url_err

        if not playwright_available():
            return (
                "Error: Playwright is not installed. Install it with:\n"
                "  pip install playwright && playwright install chromium\n\n"
                "Alternatively, try the basic 'scrape' tool."
            )

        logger.info("BrowserScrapeTool fetching: %s", url)
        try:
            html = fetch_with_playwright(url, self.timeout_ms)
        except FileNotFoundError as exc:
            return f"Error: {exc}"

        if html is None:
            return (
                f"Error: Headless browser failed to load {url}. "
                "Try the basic 'scrape' tool as a fallback."
            )

        try:
            offset_val = max(0, int(offset or 0))
        except (TypeError, ValueError):
            offset_val = 0

        return self._parser._parse_html(html, url, offset=offset_val, query=query)
