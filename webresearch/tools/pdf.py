"""
PDF extraction tool for fetching and parsing PDF documents.
Caches downloaded PDFs locally across page-range calls and stops parsing early
once the character budget is reached instead of eagerly parsing hundreds of pages.
"""

import hashlib
import io
import logging
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from .base import Tool
from .scrape import validate_public_http_url

logger = logging.getLogger(__name__)

_MAX_PDF_BYTES = 25 * 1024 * 1024  # 25 MB safety cap
_CACHE_TTL_SECONDS = 3600

try:
    import pdfplumber
    pdfplumber_available = True
except ImportError:
    pdfplumber_available = False


def pdf_available() -> bool:
    return pdfplumber_available


class PDFExtractTool(Tool):
    """Tool for extracting text and tables from PDF documents."""

    def __init__(self, timeout: int = 30, max_length: int = 12000):
        self.timeout = timeout
        self.max_length = max_length
        self._session = requests.Session()
        super().__init__()

    @property
    def name(self) -> str:
        return "pdf_extract"

    @property
    def description(self) -> str:
        return """Download and extract text and tables from a PDF document.

Parameters:
- url (str, required): The URL of the PDF file
- pages (str, optional): Page range to extract, e.g. "1-5" or "12,14" or "all" (default: "all")
- query (str, optional): Keyword/phrase (e.g. "balance sheet", "methodology") to scan the PDF and extract ONLY matching pages/tables in one call

Returns:
Extracted text and tables with page numbers and total page count in the header.
Tip: On large PDFs (>15 pages), pass `query="target term"` to jump straight to the exact pages containing that table instead of guessing page ranges.
"""

    @staticmethod
    def _cache_file_for_url(url: str) -> Path:
        cache_dir = Path(tempfile.gettempdir()) / "webresearch_pdf_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return cache_dir / f"{digest}.pdf"

    def _fetch_pdf_bytes(self, url: str) -> bytes | str:
        cache_file = self._cache_file_for_url(url)
        if cache_file.exists():
            age = time.time() - cache_file.stat().st_mtime
            if age < _CACHE_TTL_SECONDS and cache_file.stat().st_size > 0:
                logger.info("Using cached PDF for %s", url)
                return cache_file.read_bytes()

        logger.info("Downloading PDF: %s", url)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/pdf,*/*",
        }
        with self._session.get(url, headers=headers, timeout=self.timeout, stream=True) as response:
            redirect_err = validate_public_http_url(response.url)
            if redirect_err:
                return redirect_err

            if response.status_code in (401, 403):
                return (
                    f"Skipped (requires login): {url} returned {response.status_code}. "
                    "This PDF is behind a paywall or requires authentication."
                )
            if response.status_code == 429:
                return f"Skipped (rate limited): {url} returned 429. Try a different source."

            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").lower()
            if "text/html" in content_type:
                return (
                    f"URL returned HTML instead of PDF: {url}. "
                    "The PDF may be behind a login page. Use the scrape tool instead."
                )

            chunks: List[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total > _MAX_PDF_BYTES:
                    return (
                        f"Error: PDF at {url} exceeds {_MAX_PDF_BYTES // (1024 * 1024)} MB safety limit."
                    )

            data = b"".join(chunks)

        try:
            cache_file.write_bytes(data)
        except OSError:
            pass
        return data

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Full http/https URL of the PDF document.",
                },
                "pages": {
                    "type": "string",
                    "description": 'Page selection such as "1-5", "12,14", or "all" (default: "all").',
                },
                "query": {
                    "type": "string",
                    "description": 'Optional keyword or phrase (e.g. "operating income") to scan the PDF and extract only pages containing matches.',
                },
            },
            "required": ["url"],
        }

    def execute(self, url: str, pages: str = "all", query: Optional[str] = None) -> str:
        if not pdfplumber_available:
            return "Error: pdfplumber is not installed. Install it with: pip install pdfplumber"

        if not url or not url.strip():
            return "Error: URL cannot be empty"

        url = url.strip()
        url_err = validate_public_http_url(url)
        if url_err:
            return url_err

        try:
            fetched = self._fetch_pdf_bytes(url)
            if isinstance(fetched, str):
                return fetched
            return self._extract(io.BytesIO(fetched), url, pages, query=query)
        except requests.exceptions.Timeout:
            return f"Error: Request timed out after {self.timeout}s for: {url}"
        except requests.exceptions.RequestException as e:
            return f"Error: Failed to fetch PDF {url}: {str(e)}"
        except Exception as e:
            logger.error("Unexpected error extracting PDF %s: %s", url, e)
            return f"Error: Unexpected error reading PDF {url}: {str(e)}"

    def _parse_page_range(self, pages_str: str, total_pages: int) -> List[int]:
        if total_pages <= 0:
            return []
        if not pages_str or pages_str.strip().lower() == "all":
            return list(range(total_pages))

        indices: List[int] = []
        for part in pages_str.strip().split(","):
            part = part.strip()
            if "-" in part:
                start, end = part.split("-", 1)
                try:
                    s = max(0, int(start.strip()) - 1)
                    e = min(total_pages, int(end.strip()))
                    indices.extend(range(s, e))
                except ValueError:
                    pass
            else:
                try:
                    idx = int(part) - 1
                    if 0 <= idx < total_pages:
                        indices.append(idx)
                except ValueError:
                    pass

        return indices if indices else list(range(total_pages))

    def _format_table(self, table) -> str:
        """Format a pdfplumber table as a compact markdown table."""
        if not table:
            return ""

        rows = []
        for row in table:
            cleaned_row = [
                " ".join(str(cell).split()).replace("|", "\\|") if cell is not None else ""
                for cell in row
            ]
            if any(cleaned_row):
                rows.append(cleaned_row)

        if not rows:
            return ""

        n_cols = max(len(r) for r in rows)
        rows = [r + [""] * (n_cols - len(r)) for r in rows]

        lines = [
            "| " + " | ".join(rows[0]) + " |",
            "| " + " | ".join("---" for _ in range(n_cols)) + " |",
        ]
        for r in rows[1:]:
            lines.append("| " + " | ".join(r) + " |")
        return "\n".join(lines)

    def _extract(
        self,
        pdf_bytes: io.BytesIO,
        url: str,
        pages_str: str,
        query: Optional[str] = None,
    ) -> str:
        with pdfplumber.open(pdf_bytes) as pdf:
            total = len(pdf.pages)
            if total == 0:
                return f"PDF: {url}\nTotal pages: 0 (empty PDF)"

            page_indices = self._parse_page_range(pages_str, total)
            query_clean = (query or "").strip()
            matched_page_nums: List[int] = []

            if query_clean:
                terms = [t.lower() for t in query_clean.split() if len(t) >= 2] or [
                    query_clean.lower()
                ]
                all_term_hits: List[int] = []
                any_term_hits: List[int] = []
                for idx in page_indices:
                    raw_txt = (pdf.pages[idx].extract_text() or "").lower()
                    if not raw_txt:
                        continue
                    if query_clean.lower() in raw_txt or all(t in raw_txt for t in terms):
                        all_term_hits.append(idx)
                    elif any(t in raw_txt for t in terms):
                        any_term_hits.append(idx)

                selected = all_term_hits if all_term_hits else any_term_hits
                if not selected:
                    return (
                        f"PDF: {url}\nTotal pages: {total}\n"
                        f"No pages matched query {query_clean!r} in the requested range. "
                        'Try a broader single keyword (e.g. "emissions" or "Scope") or inspect TOC pages="1-5".'
                    )
                page_indices = selected
                matched_page_nums = [i + 1 for i in selected]

            sections: List[str] = []
            char_count = 0
            last_page_extracted = page_indices[0] + 1
            stopped_early = False

            for idx in page_indices:
                page = pdf.pages[idx]
                page_parts = [f"\n--- Page {idx + 1} ---"]

                tables = page.extract_tables()
                if tables:
                    for t_idx, table in enumerate(tables):
                        if table and any(any(cell for cell in row) for row in table):
                            page_parts.append(f"\n[Table {t_idx + 1}]")
                            page_parts.append(self._format_table(table))

                try:
                    table_bboxes = [t.bbox for t in page.find_tables()]
                    if table_bboxes:
                        remaining_text = page.filter(
                            lambda obj: not any(
                                obj["x0"] >= bbox[0]
                                and obj["top"] >= bbox[1]
                                and obj["x1"] <= bbox[2]
                                and obj["bottom"] <= bbox[3]
                                for bbox in table_bboxes
                            )
                        ).extract_text()
                    else:
                        remaining_text = page.extract_text()
                except Exception:
                    remaining_text = page.extract_text()

                if remaining_text and remaining_text.strip():
                    cleaned = _clean_text(remaining_text)
                    if cleaned:
                        page_parts.append(cleaned)

                page_block = "\n".join(page_parts)
                sections.append(page_block)
                char_count += len(page_block)
                last_page_extracted = idx + 1

                # Early-stop instead of parsing all remaining pages beyond max_length
                if char_count >= self.max_length and idx != page_indices[-1]:
                    stopped_early = True
                    break

            match_info = (
                f"  |  Query {query_clean!r} matched {len(matched_page_nums)} page(s): {matched_page_nums[:15]}"
                if matched_page_nums
                else ""
            )
            header = (
                f"PDF: {url}\n"
                f"Total pages: {total}  |  Extracted through page {last_page_extracted} of {total}{match_info}\n"
                + "=" * 80
            )
            result = header + "\n" + "\n".join(sections)
            total_extracted = len(result)

            if total_extracted > self.max_length or stopped_early:
                next_start = min(last_page_extracted + 1, total)
                next_end = min(next_start + 5, total)
                result = result[: self.max_length]
                result += (
                    f"\n\n... [Truncated at page {last_page_extracted}/{total} "
                    f"({total_extracted:,} chars extracted). "
                    f'Request specific pages next, e.g. pages="{next_start}-{next_end}"]'
                )

            return result


def _clean_text(text: str) -> str:
    """Strip leading/trailing whitespace per line; collapse consecutive blank lines."""
    result = []
    blank_count = 0
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            blank_count += 1
            if blank_count <= 1:
                result.append("")
        else:
            blank_count = 0
            result.append(line)
    return "\n".join(result)
