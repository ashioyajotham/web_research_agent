"""
Safe, pure-stdlib declarative CSV/TSV dataset inspection tool (`tabular_data`).

Allows the agent to download, cache, inspect schemas, project columns, filter rows,
sort numerically/chronologically, and compute running-maximum records over large
public tabular datasets without enabling arbitrary Python subprocess execution.
"""

import csv
import hashlib
import io
import logging
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .base import Tool
from .scrape import validate_public_http_url

logger = logging.getLogger(__name__)

_MAX_TABULAR_BYTES = 25 * 1024 * 1024  # 25 MB safety cap
_CACHE_TTL_SECONDS = 3600


def _try_parse_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if s.endswith("%"):
        s = s[:-1].strip()
    if not s or s.lower() in ("na", "n/a", "null", "none", "nan", "-"):
        return None
    try:
        val = float(s)
        if val != val:  # NaN check
            return None
        return val
    except ValueError:
        return None


def _resolve_col_name(requested: str, fieldnames: List[str]) -> Optional[str]:
    """Match a requested column name case-insensitively (exact first, then substring)."""
    req_low = requested.strip().lower()
    for col in fieldnames:
        if col.lower() == req_low:
            return col
    for col in fieldnames:
        if req_low in col.lower():
            return col
    return None


class TabularDataTool(Tool):
    """Declarative CSV/TSV analyzer using pure Python `csv` (zero arbitrary code execution)."""

    def __init__(self, timeout: int = 30, max_length: int = 8000):
        self.timeout = timeout
        self.max_length = max_length
        self._session = requests.Session()
        super().__init__()

    @property
    def name(self) -> str:
        return "tabular_data"

    @property
    def description(self) -> str:
        return """Fetch and query a remote CSV or TSV dataset safely (schema, filter, sort, column projection, running maxima).

Parameters:
- url (str, required): HTTP/HTTPS URL of the CSV or TSV file
- columns (list[str], optional): Subset of column names to display
- filter_query (str, optional): Case-insensitive substring (or `column=value`) filter
- sort_by (str, optional): Column name to sort rows by (numeric and date aware)
- descending (bool, optional): Sort descending when `sort_by` is set (default: true)
- non_empty_col (str, optional): Require this column to be non-empty
- running_max_by (str, optional): Numeric column — after sorting (e.g. ascending by date), keep only rows that set a new running maximum on this column
- limit (int, optional): Maximum rows to display (default: 40, max: 150)

Returns:
Dataset row/column summary, full column list, and a compact Markdown table of matching rows.
"""

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Full http/https URL of the CSV or TSV dataset.",
                },
                "columns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of column names to project in the output table.",
                },
                "filter_query": {
                    "type": "string",
                    "description": "Optional case-insensitive substring or `column=value` row filter.",
                },
                "sort_by": {
                    "type": "string",
                    "description": "Optional column name to sort rows by (numeric/date aware).",
                },
                "descending": {
                    "type": "boolean",
                    "description": "Sort in descending order when `sort_by` is provided (default: true).",
                },
                "non_empty_col": {
                    "type": "string",
                    "description": "Optional column name that must contain a non-null/non-empty value.",
                },
                "running_max_by": {
                    "type": "string",
                    "description": "Optional numeric column name: keeps only rows achieving a new running maximum in current row order.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of rows to return (default: 40, max: 150).",
                },
            },
            "required": ["url"],
        }

    @staticmethod
    def _cache_file_for_url(url: str) -> Path:
        cache_dir = Path(tempfile.gettempdir()) / "webresearch_tabular_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return cache_dir / f"{digest}.csv"

    def _fetch_text(self, url: str) -> str | Tuple[bool, str]:
        """Return `(True, text)` on success or `(False, error_msg)` on failure."""
        cache_file = self._cache_file_for_url(url)
        if cache_file.exists():
            age = time.time() - cache_file.stat().st_mtime
            if age < _CACHE_TTL_SECONDS and cache_file.stat().st_size > 0:
                return True, cache_file.read_text(encoding="utf-8", errors="replace")

        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; WebResearchAgent/3.0)",
            "Accept": "text/csv,text/tab-separated-values,text/plain,*/*",
        }
        with self._session.get(url, headers=headers, timeout=self.timeout, stream=True) as resp:
            redirect_err = validate_public_http_url(resp.url)
            if redirect_err:
                return False, redirect_err
            if resp.status_code in (401, 403):
                return False, f"Skipped (HTTP {resp.status_code}): {url} requires authentication or blocked access."
            resp.raise_for_status()

            content_type = resp.headers.get("Content-Type", "").lower()
            if "text/html" in content_type and not url.lower().split("?", 1)[0].endswith((".csv", ".tsv")):
                return (
                    False,
                    f"URL returned HTML rather than CSV/TSV ({url}). Scrape the page first to find the raw CSV download link.",
                )

            chunks: List[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total > _MAX_TABULAR_BYTES:
                    return False, f"Error: Dataset exceeds {_MAX_TABULAR_BYTES // (1024 * 1024)} MB cap."

            raw_bytes = b"".join(chunks)
            encoding = resp.encoding
            if not encoding or encoding.upper() in ("ISO-8859-1", "LATIN-1"):
                try:
                    text = raw_bytes.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = raw_bytes.decode("latin-1", errors="replace")
            else:
                text = raw_bytes.decode(encoding, errors="replace")

        try:
            cache_file.write_text(text, encoding="utf-8")
        except OSError:
            pass
        return True, text

    def execute(
        self,
        url: str,
        columns: Optional[List[str]] = None,
        filter_query: Optional[str] = None,
        sort_by: Optional[str] = None,
        descending: bool = True,
        non_empty_col: Optional[str] = None,
        running_max_by: Optional[str] = None,
        limit: int = 40,
    ) -> str:
        if not url or not url.strip():
            return "Error: URL cannot be empty"
        url = url.strip()
        url_err = validate_public_http_url(url)
        if url_err:
            return url_err

        try:
            ok, payload = self._fetch_text(url)
            if not ok:
                return payload
            return self._analyze_csv_text(
                payload,
                url=url,
                columns=columns,
                filter_query=filter_query,
                sort_by=sort_by,
                descending=descending,
                non_empty_col=non_empty_col,
                running_max_by=running_max_by,
                limit=limit,
            )
        except requests.exceptions.RequestException as e:
            return f"Error: Failed to download dataset {url}: {str(e)}"
        except Exception as e:
            logger.error("Unexpected tabular analysis error on %s: %s", url, e)
            return f"Error analyzing tabular dataset {url}: {str(e)}"

    def _analyze_csv_text(
        self,
        csv_text: str,
        url: str,
        columns: Optional[List[str]] = None,
        filter_query: Optional[str] = None,
        sort_by: Optional[str] = None,
        descending: bool = True,
        non_empty_col: Optional[str] = None,
        running_max_by: Optional[str] = None,
        limit: int = 40,
    ) -> str:
        cleaned_text = csv_text.lstrip("\ufeff")
        first_line = cleaned_text.splitlines()[0] if cleaned_text else ""
        delimiter = "\t" if ("\t" in first_line and first_line.count("\t") > first_line.count(",")) else ","

        reader = csv.DictReader(io.StringIO(cleaned_text), delimiter=delimiter)
        fieldnames = [f for f in (reader.fieldnames or []) if f is not None]
        if not fieldnames:
            return f"Error: Could not parse CSV/TSV column headers from {url}."

        rows: List[Dict[str, str]] = [row for row in reader]
        total_rows = len(rows)

        # 1. Optional non-empty column filter
        if non_empty_col:
            resolved_ne = _resolve_col_name(non_empty_col, fieldnames)
            if not resolved_ne:
                return f"Error: Column {non_empty_col!r} not found. Available columns: {fieldnames}"
            rows = [
                r for r in rows
                if (r.get(resolved_ne) or "").strip().lower() not in ("", "na", "n/a", "null", "none", "nan")
            ]

        # 2. Optional row filter (`col=val` or case-insensitive full-row substring)
        if filter_query and filter_query.strip():
            fq = filter_query.strip()
            eq_match = re.match(r"^([^=<>!]+)=(.+)$", fq)
            col_target = _resolve_col_name(eq_match.group(1), fieldnames) if eq_match else None
            if eq_match and col_target:
                needle = eq_match.group(2).strip().lower()
                rows = [r for r in rows if needle in (r.get(col_target) or "").lower()]
            else:
                needle = fq.lower()
                rows = [
                    r for r in rows
                    if any(needle in (str(v) if v is not None else "").lower() for v in r.values())
                ]

        # 3. Optional sort (numeric-first when column has numeric values, else lexicographic/ISO-date)
        resolved_sort = None
        if sort_by and sort_by.strip():
            resolved_sort = _resolve_col_name(sort_by, fieldnames)
            if not resolved_sort:
                return f"Error: sort_by column {sort_by!r} not found. Available columns: {fieldnames}"

            sample_non_empty = [
                (r.get(resolved_sort) or "").strip()
                for r in rows[:200]
                if (r.get(resolved_sort) or "").strip()
            ]
            numeric_hits = sum(
                1 for v in sample_non_empty if _try_parse_float(v) is not None
            )
            # Require >=80% numeric parse rate so date columns containing a few
            # year-only values (e.g. "2021" alongside "2023-03-14") stay date-sorted.
            use_numeric = bool(sample_non_empty) and (
                numeric_hits / len(sample_non_empty) >= 0.8
            )

            with_vals = []
            empty_vals = []
            for r in rows:
                raw_v = (r.get(resolved_sort) or "").strip()
                if not raw_v:
                    empty_vals.append(r)
                    continue
                if use_numeric:
                    num = _try_parse_float(raw_v)
                    if num is None:
                        empty_vals.append(r)
                    else:
                        with_vals.append((num, r))
                else:
                    with_vals.append((raw_v.lower(), r))

            with_vals.sort(key=lambda pair: pair[0], reverse=bool(descending))
            rows = [pair[1] for pair in with_vals] + empty_vals

        # 4. Optional running-maximum filter (e.g. progressive records over sorted rows)
        resolved_rmax = None
        if running_max_by and running_max_by.strip():
            resolved_rmax = _resolve_col_name(running_max_by, fieldnames)
            if not resolved_rmax:
                return f"Error: running_max_by column {running_max_by!r} not found. Available columns: {fieldnames}"
            record_rows: List[Dict[str, str]] = []
            current_max: Optional[float] = None
            for r in rows:
                val = _try_parse_float(r.get(resolved_rmax))
                if val is None:
                    continue
                if current_max is None or val > current_max:
                    current_max = val
                    record_rows.append(r)
            rows = record_rows

        # 5. Column projection
        if columns:
            projected: List[str] = []
            for req_c in columns:
                matched = _resolve_col_name(str(req_c), fieldnames)
                if matched and matched not in projected:
                    projected.append(matched)
            display_cols = projected if projected else fieldnames[:8]
        else:
            display_cols = fieldnames[:8]

        try:
            row_limit = max(1, min(150, int(limit or 40)))
        except (TypeError, ValueError):
            row_limit = 40

        shown_rows = rows[:row_limit]

        header_lines = [
            f"Dataset: {url}",
            f"Total rows: {total_rows:,}  |  Matching rows: {len(rows):,}  |  Showing: {len(shown_rows)}",
            f"All columns ({len(fieldnames)}): {', '.join(fieldnames[:30])}"
            + (f" ... (+{len(fieldnames) - 30} more)" if len(fieldnames) > 30 else ""),
        ]
        if resolved_sort:
            order_lbl = "DESC" if descending else "ASC"
            header_lines.append(f"Sorted by: {resolved_sort} ({order_lbl})")
        if resolved_rmax:
            header_lines.append(f"Filtered to progressive running-maximum records of: {resolved_rmax}")
        header_lines.append("=" * 80)

        if not shown_rows:
            return "\n".join(header_lines) + "\nNo rows matched the specified criteria."

        table_lines = [
            "| " + " | ".join(display_cols) + " |",
            "| " + " | ".join("---" for _ in display_cols) + " |",
        ]
        for r in shown_rows:
            cells = [
                re.sub(r"\s+", " ", str(r.get(c) or "")).replace("|", "\\|").strip()[:80]
                for c in display_cols
            ]
            table_lines.append("| " + " | ".join(cells) + " |")

        out = "\n".join(header_lines) + "\n\n" + "\n".join(table_lines)
        if len(out) > self.max_length:
            out = (
                out[: self.max_length]
                + f"\n\n... [Truncated output; pass `columns=[...]` or smaller `limit` to narrow view]"
            )
        return out
