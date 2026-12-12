"""
Browser-based scraping tool using Playwright for JavaScript-rendered pages.
Gracefully unavailable when Playwright is not installed.
"""

import logging
import os
from typing import Optional

from .base import Tool
from .scrape import ScrapeTool, validate_public_http_url

logger = logging.getLogger(__name__)


def playwright_available() -> bool:
    """Return True if Playwright Python bindings are installed."""
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return True
    except ImportError:
        return False


def fetch_with_playwright(url: str, timeout_ms: int = 30_000) -> Optional[str]:
    """
    Fetch rendered page HTML using headless Chromium.
    Uses `domcontentloaded` + brief network-idle settle so analytics/streaming
    pages do not hang until the full 30s timeout.
    """
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

        with sync_playwright() as p:
            exe_path = p.chromium.executable_path
            if not exe_path or not os.path.exists(exe_path):
                raise FileNotFoundError(
                    "Chromium browser binary not found. Run: playwright install chromium"
                )
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    )
                )
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=min(3_500, timeout_ms))
                except PlaywrightTimeoutError:
                    pass
                html = page.content()
            finally:
                browser.close()
        return html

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
