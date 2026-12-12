"""
Web scraping tool for fetching and parsing web page content.
Allows the agent to read, paginate, and search text, tables, and links from URLs.
"""

import ipaddress
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import html2text
import requests
from bs4 import BeautifulSoup

from .base import Tool

logger = logging.getLogger(__name__)

_MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024  # 10 MB safety cap for HTML/text responses

_INJECTION_PATTERNS = [
    r"ignore\s+(?:all\s+)?previous\s+instructions?",
    r"disregard\s+(?:all\s+)?(?:previous|prior|above)",
    r"(?:new\s+)?system\s*(?:prompt|instructions?)\s*:",
    r"you\s+are\s+now\s+(?:a\s+)?(?:different|new|an?\s+)",
    r"<\s*system\s*>",
    r"<\s*/?(?:human|assistant|user|prompt)\s*>",
    r"\[\s*(?:SYSTEM|INST|SYS)\s*\]",
    r"final\s+answer\s*:\s*(?:ignore|the\s+answer\s+is)",
    r"action\s+input\s*:\s*\{[^}]{0,50}inject",
]

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36 Edg/123.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4.1 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
]

_CONTENT_SELECTORS = [
    # Most specific article-body selectors first (avoids outer <main> ticker/sidebar noise)
    '[data-component="article-body"]',
    '[data-testid="article-body"]',
    '[data-module="ArticleBody"]',
    ".RichTextArticleBody",
    ".article-body",
    ".article-content",
    ".article__body",
    ".article__content",
    ".c-article-body",
    ".l-article-body",
    ".post-content",
    ".post-body",
    ".entry-content",
    ".entry-body",
    ".story-body",
    ".story-content",
    ".paywall-article",
    "article",
    ".container article",
    ".wrapper article",
    # Broader page containers as fallback
    "#article",
    "#story",
    '[role="main"]',
    "main",
    "#main-content",
    "#content",
    "#main",
    "#page-content",
    ".main-content",
    ".body-content",
    ".page-content",
    ".text-content",
    ".content",
]

_AUTH_REDIRECT_PATTERNS = [
    r"<form[^>]+(?:action|id|class)[^>]*(?:login|sign.?in|signin|auth)[^>]*>",
    r"<input[^>]+(?:name|id)[^>]*(?:password|passwd)[^>]*>",
    r"(?:please\s+)?(?:log\s*in|sign\s*in)\s+to\s+(?:continue|read|access|view)",
    r"create\s+(?:an?\s+)?(?:free\s+)?account\s+to\s+(?:continue|read)",
    r"(?:you\s+must|you\'ll\s+need\s+to)\s+(?:be\s+logged\s+in|log\s+in|sign\s+in)",
]

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
    }
)


def validate_public_http_url(url: str) -> Optional[str]:
    """
    Validate that `url` uses http/https and does not target loopback, private,
    link-local, or cloud metadata endpoints (SSRF protection).
    Returns an error string if blocked, or None if valid.
    """
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return f"Error: Malformed URL: {url!r}"

    if parsed.scheme.lower() not in ("http", "https"):
        return f"Error: Unsupported URL scheme '{parsed.scheme}'. Only http and https are allowed."

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return f"Error: URL is missing a hostname: {url!r}"

    if host in _BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        return f"Error: Access to local or internal host '{host}' is not permitted."

    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return f"Error: Access to private or reserved IP '{host}' is not permitted."
    except ValueError:
        # Hostname rather than IP literal
        pass

    return None


class ScrapeTool(Tool):
    """Tool for fetching and parsing web page content with pagination and in-page search."""

    def __init__(self, timeout: int = 30, max_length: int = 15000):
        self.timeout = timeout
        self.max_length = max_length
        self._session = requests.Session()
        self.html_converter = html2text.HTML2Text()
        self.html_converter.ignore_links = True
        self.html_converter.ignore_images = True
        self.html_converter.ignore_emphasis = False
        self.html_converter.body_width = 0
        super().__init__()

    @property
    def name(self) -> str:
        return "scrape"

    @property
    def description(self) -> str:
        return """Fetch and extract text, tables, and key links from a web page.

Parameters:
- url (str, required): The URL of the web page to scrape
- offset (int, optional): Character offset to continue reading long pages (default: 0)
- query (str, optional): Keyword/phrase to search within the page and return matching passages

Returns:
Main text content, compact markdown tables, and relevant downloadable/subpage links.

Note: For PDF files use pdf_extract. For JS-only SPA shells use scrape_js.
"""

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Full http/https URL of the web page to fetch.",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional character offset (0-based) to continue reading a truncated page.",
                },
                "query": {
                    "type": "string",
                    "description": "Optional keyword or phrase to search within the page and return matching windows.",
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

        try:
            offset_val = max(0, int(offset or 0))
        except (TypeError, ValueError):
            offset_val = 0

        try:
            logger.info("Scraping URL: %s", url)
            fetched = self._fetch_with_retry(url)
            if isinstance(fetched, str):
                return fetched
            response, raw_bytes = fetched
        except requests.exceptions.Timeout:
            return f"Error: Request timed out after {self.timeout} seconds for URL: {url}"
        except requests.exceptions.RequestException as e:
            return f"Error: Failed to fetch URL {url}: {str(e)}"
        except Exception as e:
            logger.error("Unexpected error scraping %s: %s", url, e)
            return f"Error: Unexpected error scraping {url}: {str(e)}"

        content_type = response.headers.get("Content-Type", "").lower()

        if "application/pdf" in content_type or url.lower().split("?", 1)[0].endswith(".pdf"):
            return (
                f"PDF detected at {url} ({len(raw_bytes):,} bytes). "
                "Use the pdf_extract tool with this URL to read its text and tables. "
                f'Example: Action: pdf_extract / Action Input: {{"url": "{url}"}}'
            )

        encoding = response.encoding
        if not encoding or encoding.upper() in ("ISO-8859-1", "LATIN-1"):
            try:
                text_body = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError:
                text_body = raw_bytes.decode("latin-1", errors="replace")
        else:
            text_body = raw_bytes.decode(encoding, errors="replace")

        if "text/plain" in content_type:
            return self._slice_or_query(text_body, url, offset=offset_val, query=query)
        if "application/json" in content_type:
            return self._slice_or_query(
                f"JSON content from {url}:\n\n{text_body}",
                url,
                offset=offset_val,
                query=query,
            )
        if "text/csv" in content_type or url.lower().split("?", 1)[0].endswith(".csv"):
            csv_tip = (
                f'Tip: Use `tabular_data` with {{"url": "{url}"}} to inspect columns, filter, and sort across all rows.\n\n'
                if len(text_body) > self.max_length
                else ""
            )
            return self._slice_or_query(
                f"CSV content from {url}:\n\n{csv_tip}{text_body}",
                url,
                offset=offset_val,
                query=query,
            )

        return self._parse_html(text_body, url, offset=offset_val, query=query)

    def _fetch_with_retry(self, url: str) -> Tuple[requests.Response, bytes] | str:
        """Fetch URL with connection pooling, streaming byte cap, and 5xx retry."""
        headers = {
            "User-Agent": random.choice(_USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
            "Referer": "https://www.google.com/",
        }

        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                with self._session.get(
                    url,
                    headers=headers,
                    timeout=self.timeout,
                    stream=True,
                ) as response:
                    redirect_err = validate_public_http_url(response.url)
                    if redirect_err:
                        return redirect_err

                    if response.status_code in (401, 403):
                        return (
                            f"Skipped (HTTP {response.status_code} blocked/auth): {url}. "
                            "This site blocked automated requests or is paywalled. "
                            "Pick a different URL from your search results (or try `scrape_js` if available)."
                        )
                    if response.status_code == 406:
                        return (
                            f"Skipped (406 Not Acceptable): {url}. "
                            "The server rejected the request format. "
                            "Search for an alternative source for this content."
                        )
                    if response.status_code == 429:
                        return (
                            f"Skipped (rate limited): {url} returned 429. "
                            "Too many requests to this server. Try a different source."
                        )

                    if response.status_code in (500, 502, 503, 504):
                        if attempt < 2:
                            wait = 2 ** (attempt + 1)
                            logger.warning("%s from %s, retrying in %ss", response.status_code, url, wait)
                            time.sleep(wait)
                            continue
                        return (
                            f"Skipped (server error {response.status_code}): {url}. "
                            "The server is temporarily unavailable. Try a different source."
                        )

                    response.raise_for_status()

                    chunks: List[bytes] = []
                    total = 0
                    for chunk in response.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= _MAX_DOWNLOAD_BYTES:
                            logger.warning("Download cap (%d bytes) reached on %s", _MAX_DOWNLOAD_BYTES, url)
                            break

                    return response, b"".join(chunks)

            except requests.exceptions.Timeout:
                raise
            except requests.exceptions.RequestException as e:
                last_exc = e
                if attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise

        if last_exc:
            raise last_exc
        return f"Error: Failed to fetch {url}"

    def _extract_relevant_links(self, content_tag, base_url: str) -> List[str]:
        """Extract deduplicated document (.pdf/.csv) and content links from main_content."""
        doc_links: List[str] = []
        page_links: List[str] = []
        seen = {base_url.rstrip("/")}

        for a_tag in content_tag.find_all("a", href=True):
            raw_href = a_tag["href"].strip()
            if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            full_url = urljoin(base_url, raw_href)
            if not full_url.startswith(("http://", "https://")):
                continue
            norm = full_url.split("#", 1)[0].rstrip("/")
            if not norm or norm in seen:
                continue
            seen.add(norm)

            label = re.sub(r"\s+", " ", a_tag.get_text(" ", strip=True)).strip()[:70]
            path_lower = urlparse(full_url).path.lower()
            entry = f"- {label}: {full_url}" if label else f"- {full_url}"

            if path_lower.endswith((".pdf", ".csv", ".xlsx", ".xls", ".json")):
                doc_links.append(entry)
            elif label and len(label) >= 3:
                page_links.append(entry)

        selected = doc_links[:8] + page_links[: max(0, 10 - len(doc_links[:8]))]
        return selected

    def _parse_html(
        self,
        html_content: str,
        url: str,
        offset: int = 0,
        query: Optional[str] = None,
    ) -> str:
        try:
            soup = BeautifulSoup(html_content, "html.parser")

            for tag in soup(
                [
                    "script",
                    "style",
                    "nav",
                    "footer",
                    "header",
                    "aside",
                    "noscript",
                    "iframe",
                    "svg",
                    "button",
                    "dialog",
                ]
            ):
                tag.decompose()

            main_content = None
            for selector in _CONTENT_SELECTORS:
                candidate = soup.select_one(selector)
                if candidate and len(candidate.get_text(strip=True)) >= 120:
                    main_content = candidate
                    break
            if not main_content:
                main_content = soup.find("body") or soup

            discovered_links = self._extract_relevant_links(main_content, url)
            self._replace_tables_with_markdown(main_content, soup)

            text = self.html_converter.handle(str(main_content))
            lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
            text = "\n".join(lines)

            _JS_HINTS = (
                "you need to enable javascript",
                "please enable javascript",
                "requires javascript",
                "loading...",
                "app is loading",
            )
            text_len = len(text.strip())
            is_js_page = (text_len < 100) or (
                text_len < 400
                and len(html_content) > 3000
                and any(h in text.lower() for h in _JS_HINTS)
            )
            if is_js_page:
                return (
                    f"Content from: {url}\n{'=' * 80}\n\n"
                    "[JS-rendered page] This page requires JavaScript to display "
                    "content. Use the 'scrape_js' tool with this same URL to fetch "
                    "the fully-rendered version."
                )

            # Only treat login forms as an auth wall when extracted main content is thin (<600 chars).
            # Public articles often embed hidden sign-in modals in global headers/navbars.
            if text_len < 600:
                html_lower = html_content.lower()
                for pattern in _AUTH_REDIRECT_PATTERNS:
                    if re.search(pattern, html_lower, re.IGNORECASE):
                        return (
                            f"Skipped (auth redirect): {url} returned 200 but contains a "
                            "login form or sign-in wall with minimal readable content. "
                            "Search for a different source covering the same content."
                        )

            _PAYWALL_HINTS = (
                "subscribe",
                "subscription",
                "sign in to read",
                "sign up to read",
                "register to read",
                "continue reading",
                "unlock this article",
                "premium content",
                "members only",
            )
            if text_len < 600 and len(html_content) > 5000:
                text_lower = text.lower()
                if any(h in text_lower for h in _PAYWALL_HINTS):
                    return (
                        f"Skipped (paywall teaser): {url} returned minimal content "
                        f"({text_len} chars). "
                        "This page is likely paywalled. Search for a different source."
                    )

            links_block = ""
            if discovered_links:
                links_block = "\n\nKey links on page:\n" + "\n".join(discovered_links)

            full_body = f"{text}{links_block}"
            return self._slice_or_query(
                full_body,
                url,
                offset=offset,
                query=query,
                links_footer=links_block,
            )

        except Exception as e:
            logger.error("Error parsing HTML: %s", e)
            return f"Error parsing HTML from {url}: {str(e)}"

    def _slice_or_query(
        self,
        body: str,
        url: str,
        offset: int = 0,
        query: Optional[str] = None,
        links_footer: str = "",
    ) -> str:
        header = f"Content from: {url}\n{'=' * 80}\n\n"
        sanitized = self._sanitize_content(body)

        if query and query.strip():
            q = query.strip()
            matches = [m.start() for m in re.finditer(re.escape(q), sanitized, re.IGNORECASE)]
            if not matches:
                return (
                    f"{header}No exact matches for {q!r} in {len(sanitized):,} chars. "
                    "Try a shorter keyword or call scrape without `query`."
                )
            windows: List[str] = []
            budget = max(500, self.max_length - len(header) - 200)
            used = 0
            last_end = -1
            for pos in matches:
                if pos < last_end:
                    continue
                s = max(0, pos - 300)
                e = min(len(sanitized), pos + len(q) + 500)
                last_end = e
                snippet = f"[chars {s}–{e}]: ...{sanitized[s:e]}..."
                if used + len(snippet) > budget and windows:
                    break
                windows.append(snippet)
                used += len(snippet)
            return (
                f"{header}Found {len(matches)} match(es) for {q!r} "
                f"(page length: {len(sanitized):,} chars):\n\n" + "\n\n".join(windows)
            )

        if offset >= len(sanitized) and len(sanitized) > 0:
            return (
                f"{header}Offset {offset} exceeds page length ({len(sanitized)} chars). "
                "Use a smaller offset."
            )

        sliced = sanitized[offset:]
        full = header + sliced
        if len(full) <= self.max_length:
            return full

        # Reserve room for key document/PDF links on initial scrape (offset == 0)
        links_hint = ""
        if offset == 0 and links_footer and ".pdf" in links_footer.lower():
            sanitized_links = self._sanitize_content(links_footer)[:600]
            links_hint = sanitized_links

        keep = max(400, self.max_length - len(header) - len(links_hint) - 180)
        next_offset = offset + keep
        excerpt = sliced[:keep]
        return (
            f"{header}{excerpt}{links_hint}\n\n"
            f"... [Content truncated: showing chars {offset}–{next_offset} of {len(sanitized)}. "
            f'To read further, call scrape with {{"url": "{url}", "offset": {next_offset}}} '
            f'or search within page using {{"url": "{url}", "query": "keyword"}}]'
        )

    def _replace_tables_with_markdown(self, content_tag, soup) -> None:
        for table in content_tag.find_all("table"):
            md = self._table_to_markdown(table)
            if md:
                pre = soup.new_tag("pre")
                pre.string = "\n" + md + "\n"
                table.replace_with(pre)

    def _table_to_markdown(self, table_tag) -> str:
        """Convert a BS4 <table> element to a compact, token-efficient markdown table."""
        rows = []
        for tr in table_tag.find_all("tr"):
            cells = []
            for cell in tr.find_all(["td", "th"]):
                text = cell.get_text(separator=" ", strip=True)
                text = re.sub(r"\s+", " ", text).replace("|", "\\|").strip()
                cells.append(text)
            if any(cells):
                rows.append(cells)

        if not rows:
            return ""

        n_cols = max(len(r) for r in rows)
        rows = [r + [""] * (n_cols - len(r)) for r in rows]

        def fmt_row(row: List[str]) -> str:
            return "| " + " | ".join(row) + " |"

        lines = [fmt_row(rows[0]), "| " + " | ".join("---" for _ in range(n_cols)) + " |"]
        for row in rows[1:]:
            lines.append(fmt_row(row))
        return "\n".join(lines)

    def _sanitize_content(self, content: str) -> str:
        for pattern in _INJECTION_PATTERNS:
            content = re.sub(pattern, "[REDACTED]", content, flags=re.IGNORECASE)
        return content

    def _truncate_content(self, content: str) -> str:
        sanitized = self._sanitize_content(content)
        if len(sanitized) <= self.max_length:
            return sanitized
        truncated = sanitized[: self.max_length]
        truncated += (
            f"\n\n... [Content truncated. Total length: {len(sanitized)} characters, "
            f"showing first {self.max_length}]"
        )
        return truncated
