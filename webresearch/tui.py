"""
Rich terminal UI components for Web Research Agent (v3.0).

Renders Markdown answers natively (bold, left-aligned headings, bullets, and
aligned comparison tables) inside a left-accented editorial block, normalizes
LaTeX fragments into clean Unicode, and deduplicates trailing source lists
into a single canonical `Sources` footer.
"""

from contextlib import contextmanager
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

import pyfiglet
from rich.box import Box
from rich.console import Console
from rich.markdown import Heading, Markdown
from rich.panel import Panel
from rich.prompt import Prompt
from rich.rule import Rule
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from .config import Config
from .credentials import OPTIONAL_CREDENTIALS

THEME = "steel_blue1"
TAGLINE = "autonomous multi-step web research · native tool calling & fallback"

# Left-border-only Rich Box (`▌ ` on left edge, zero top/right/bottom border noise)
LEFT_ACCENT_BOX = Box("    \n▌   \n▌   \n▌   \n▌   \n▌   \n▌   \n    \n")

_SUBSCRIPT_MAP = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")
_SUPERSCRIPT_MAP = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")

PHRASES: Dict[str, List[str]] = {
    "search": [
        "Triangulating web sources…",
        "Sweeping search indices…",
        "Hunting primary citations…",
        "Cross-referencing leads…",
        "Probing fresh query angles…",
    ],
    "scrape_js": [
        "Spinning up headless DOM…",
        "Rendering dynamic page…",
        "Hydrating client-side content…",
        "Extracting live page text…",
    ],
    "scrape": [
        "Pulling primary document…",
        "Distilling article & tables…",
        "Reading source in full…",
        "Harvesting page evidence…",
        "Inspecting structured HTML…",
    ],
    "pdf": [
        "Scanning PDF pages & tables…",
        "Indexing report disclosures…",
        "Mining PDF figures…",
        "Parsing document layout…",
    ],
    "tabular": [
        "Slicing tabular dataset…",
        "Aggregating & sorting rows…",
        "Auditing CSV schema…",
        "Computing dataset extrema…",
    ],
    "code": [
        "Crunching numbers in Python…",
        "Verifying math in sandbox…",
        "Running isolated computation…",
        "Checking exact precision…",
    ],
    "file": [
        "Updating workspace notes…",
        "Reading workspace artifact…",
        "Persisting intermediate data…",
    ],
    "think": [
        "Weighing collected evidence…",
        "Auditing claim consistency…",
        "Checking for coverage gaps…",
        "Refining search strategy…",
    ],
    "default": [
        "Synthesizing findings…",
        "Mapping next investigation step…",
        "Connecting the dots…",
        "Validating source alignment…",
    ],
}


class CleanPrompt(Prompt):
    """Rich Prompt without attached ':' or empty '()' default markers (`❯ `)."""

    prompt_suffix = " "

    @classmethod
    def ask(cls, prompt: Any = "", **kwargs: Any) -> Any:  # type: ignore[override]
        kwargs.setdefault("show_default", False)
        return super().ask(prompt, **kwargs)


class _LeftAlignedHeading(Heading):
    """Left-aligned editorial Markdown heading (replaces Rich's centered boxed headings)."""

    def __rich_console__(self, console: Console, options: Any) -> Any:
        text = self.text
        text.justify = "left"
        if self.tag in ("h1", "h2"):
            yield Text(text.plain, style=f"bold {THEME}")
        else:
            yield Text(text.plain, style="bold white")


class EditorialMarkdown(Markdown):
    """Rich Markdown subclass with clean left-aligned headings."""

    elements = {**Markdown.elements, "heading_open": _LeftAlignedHeading}


def _read_braced(text: str, start: int) -> Tuple[str, int]:
    """Read a balanced `{...}` group starting at `start`; returns `(inner, end_index)`."""
    if start >= len(text) or text[start] != "{":
        return "", start
    depth = 0
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1 : i], i + 1
        i += 1
    return text[start + 1 :], len(text)


def _replace_latex_command(text: str, command: str, transform: Any) -> str:
    """Replace all occurrences of `\\command{...}` using balanced-brace parsing."""
    needle = f"\\{command}"
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        pos = text.find(needle, i)
        if pos == -1:
            out.append(text[i:])
            break
        after = pos + len(needle)
        # Ensure exact command boundary (not prefix of a longer command)
        if after < n and text[after].isalpha():
            out.append(text[i:after])
            i = after
            continue
        j = after
        while j < n and text[j] == " ":
            j += 1
        if j < n and text[j] == "{":
            out.append(text[i:pos])
            inner, end = _read_braced(text, j)
            out.append(transform(inner))
            i = end
        else:
            out.append(text[i:after])
            i = after
    return "".join(out)


def _replace_latex_frac(text: str) -> str:
    """Convert `\\frac{num}{den}` (including nested braces) into readable division."""
    needle = "\\frac"
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        pos = text.find(needle, i)
        if pos == -1:
            out.append(text[i:])
            break
        after = pos + len(needle)
        if after < n and text[after].isalpha():
            out.append(text[i:after])
            i = after
            continue
        j = after
        while j < n and text[j] == " ":
            j += 1
        if j < n and text[j] == "{":
            num, next_j = _read_braced(text, j)
            while next_j < n and text[next_j] == " ":
                next_j += 1
            if next_j < n and text[next_j] == "{":
                den, end = _read_braced(text, next_j)
                out.append(text[i:pos])
                num_clean = _latex_to_unicode(num).strip()
                den_clean = _latex_to_unicode(den).strip()
                if any(op in num_clean for op in (" + ", " - ", " × ", " / ")):
                    num_clean = f"({num_clean})"
                if any(op in den_clean for op in (" + ", " - ", " × ", " / ")):
                    den_clean = f"({den_clean})"
                out.append(f"{num_clean} / {den_clean}")
                i = end
                continue
        out.append(text[i:after])
        i = after
    return "".join(out)


_LATEX_SYMBOLS = (
    (r"\times", "×"),
    (r"\cdot", "·"),
    (r"\div", "÷"),
    (r"\pm", "±"),
    (r"\mp", "∓"),
    (r"\approx", "≈"),
    (r"\neq", "≠"),
    (r"\ne", "≠"),
    (r"\leq", "≤"),
    (r"\le", "≤"),
    (r"\geq", "≥"),
    (r"\ge", "≥"),
    (r"\equiv", "≡"),
    (r"\sim", "~"),
    (r"\Rightarrow", "⇒"),
    (r"\rightarrow", "→"),
    (r"\to", "→"),
    (r"\leftarrow", "←"),
    (r"\leftrightarrow", "↔"),
    (r"\infty", "∞"),
    (r"\sum", "∑"),
    (r"\prod", "∏"),
    (r"\Delta", "Δ"),
    (r"\delta", "δ"),
    (r"\alpha", "α"),
    (r"\beta", "β"),
    (r"\gamma", "γ"),
    (r"\mu", "μ"),
    (r"\pi", "π"),
    (r"\sigma", "σ"),
    (r"\lambda", "λ"),
    (r"\left", ""),
    (r"\right", ""),
    (r"\qquad", "  "),
    (r"\quad", " "),
    (r"\,", " "),
    (r"\;", " "),
    (r"\:", " "),
    (r"\!", ""),
    (r"\%", "%"),
)


def _latex_to_unicode(expr: str, strip: bool = True) -> str:
    """Convert a LaTeX math expression into clean terminal-friendly Unicode/Markdown."""
    inner = re.sub(r"\s+", " ", expr)
    if strip:
        inner = inner.strip()
    inner = _replace_latex_frac(inner)
    inner = _replace_latex_command(inner, "sqrt", lambda s: f"√({_latex_to_unicode(s).strip()})")
    for cmd in ("text", "mathrm", "operatorname", "mathit", "mathsf", "mathcal"):
        inner = _replace_latex_command(inner, cmd, lambda s: _latex_to_unicode(s, strip=False))
    for cmd in ("mathbf", "boldsymbol", "textbf"):
        inner = _replace_latex_command(
            inner,
            cmd,
            lambda s: f"**{_latex_to_unicode(s).strip()}**" if s.strip() else "",
        )
    # Numeric subscripts/superscripts (including e.g. Combined_{2021} -> Combined₂₀₂₁)
    inner = re.sub(r"_\{(\d+)\}", lambda m: m.group(1).translate(_SUBSCRIPT_MAP), inner)
    inner = re.sub(r"_(\d)", lambda m: m.group(1).translate(_SUBSCRIPT_MAP), inner)
    inner = re.sub(r"\^\{([\d+-]+)\}", lambda m: m.group(1).translate(_SUPERSCRIPT_MAP), inner)
    inner = re.sub(r"\^([\d+-])", lambda m: m.group(1).translate(_SUPERSCRIPT_MAP), inner)
    for latex_tok, uni in _LATEX_SYMBOLS:
        inner = inner.replace(latex_tok, uni)
    # Clean remaining braces and normalize spacing around operators
    inner = inner.replace("{", "").replace("}", "")
    inner = re.sub(r"[ \t]{2,}", " ", inner)
    return inner.strip() if strip else inner


def normalize_terminal_prose(text: str) -> str:
    """
    Convert inline (`$...$`, `\\(...\\)`) and display (`$$...$$`, `\\[...\\]`) LaTeX math
    into clean Unicode/Markdown and strip noisy horizontal rules so terminal output is crisp.
    """
    if not text:
        return ""

    # 1. Display math: `$$...$$` and `\[...\]`
    cleaned = re.sub(
        r"\$\$(.*?)\$\$",
        lambda m: _latex_to_unicode(m.group(1)),
        text,
        flags=re.DOTALL,
    )
    cleaned = re.sub(
        r"\\\[(.*?)\\\]",
        lambda m: _latex_to_unicode(m.group(1)),
        cleaned,
        flags=re.DOTALL,
    )

    # 2. Inline math: `\(...\)` and `$...$` (guard against currency like "$100 ... $200")
    cleaned = re.sub(
        r"\\\((.+?)\\\)",
        lambda m: _latex_to_unicode(m.group(1)),
        cleaned,
    )
    cleaned = re.sub(
        r"(?<!\$)\$(?!\$)([^$\n]{1,160})(?<!\$)\$(?!\$)",
        lambda m: _latex_to_unicode(m.group(1))
        if any(tok in m.group(1) for tok in ("\\", "_", "^", "="))
        else m.group(0),
        cleaned,
    )

    # Remove redundant standalone `---` markdown dividers that clutter compact blocks
    cleaned = re.sub(r"(?m)^\s*---+\s*$", "", cleaned)
    # Collapse 3+ consecutive blank lines down to a single blank line
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


_TRAILING_SOURCES_RE = re.compile(
    r"\n+(?:---\s*\n+)?(?:#{1,4}\s*)?(?:\*{1,2})?"
    r"(?:Primary\s+Source\s+References|Source\s+References|Sources?|References)"
    r"\s*:?(?:\*{1,2})?\s*:?\s*\n+"
    r"((?:[ \t]*(?:[-*•]|\d+[.)])\s+.+\n?|[ \t]*\n)+)\Z",
    flags=re.IGNORECASE,
)


def extract_and_deduplicate_sources(
    answer: str,
    trace_sources: List[str],
) -> Tuple[str, List[str]]:
    """
    Strip any trailing `### Sources` / `**Sources:**` bibliography block from `answer`,
    harvest any URLs inside it, and return `(clean_body, deduplicated_sources)` with
    tool-visited URLs prioritized first.
    """
    body = answer or ""
    harvested_urls: List[str] = []

    match = _TRAILING_SOURCES_RE.search(body)
    if match:
        sources_tail = match.group(1)
        for url_m in re.finditer(r'https?://[^\s\'"<>)\]]+', sources_tail):
            harvested_urls.append(url_m.group(0).rstrip(".,;"))
        body = body[: match.start()].rstrip()

    merged: List[str] = []
    seen: set = set()
    for url in list(trace_sources) + harvested_urls:
        clean_u = url.strip().rstrip(".,;")
        if clean_u and clean_u not in seen:
            seen.add(clean_u)
            merged.append(clean_u)

    return normalize_terminal_prose(body), merged


def _single_line(text: str, max_chars: int) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    if len(flat) > max_chars:
        return flat[: max_chars - 1] + "…"
    return flat


@contextmanager
def suppress_stream_logs() -> Iterator[None]:
    """Silence StreamHandlers while Rich `Live` is active to prevent cursor tearing."""
    root = logging.getLogger()
    patched: List[tuple[logging.Handler, int]] = []
    for handler in list(root.handlers):
        if isinstance(handler, logging.StreamHandler) and not isinstance(
            handler, logging.FileHandler
        ):
            patched.append((handler, handler.level))
            handler.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        for handler, prev_level in patched:
            handler.setLevel(prev_level)


def status_phrase(action: Optional[str], step: int, elapsed: float = 0.0) -> str:
    key = "default"
    if action:
        low = action.lower()
        for k in ("scrape_js", "search", "scrape", "pdf", "tabular", "code", "file", "think"):
            if k in low:
                key = k
                break
    pool = PHRASES[key]
    tick = step + int(elapsed // 3.0)
    return pool[tick % len(pool)]


class ResearchPanel:
    """Fixed-height Rich renderable for live agent progress."""

    def __init__(self, query: str, max_iterations: int, start_time: float):
        self.query = _single_line(query, 64)
        self.max_iterations = max_iterations
        self.start_time = start_time
        self.iteration = 0
        self.current_thought: str = ""
        self.current_action: Optional[str] = None
        self.current_action_input: Optional[Dict] = None
        self.current_obs_len: int = 0
        self.done = False
        self._spinner = Spinner("arc", style=THEME)

    def update(self, iteration: int, step: Any) -> None:
        self.iteration = iteration
        self.current_thought = _single_line(getattr(step, "thought", "") or "", 66)
        self.current_action = getattr(step, "action", None)
        self.current_action_input = getattr(step, "action_input", None)
        self.current_obs_len = len(getattr(step, "observation", "") or "")

    def _action_preview(self) -> str:
        if not self.current_action:
            return "[dim]—[/dim]"
        tool = _single_line(self.current_action, 20)
        inp = self.current_action_input or {}
        preview = (
            inp.get("url")
            or inp.get("query")
            or inp.get("path")
            or next(iter(inp.values()), None)
        )
        if preview is not None:
            short = _single_line(str(preview), 50)
            return f"[bold yellow]{tool}[/bold yellow]  [dim]→[/dim]  {short}"
        return f"[bold yellow]{tool}[/bold yellow]"

    def __rich__(self) -> Panel:
        elapsed = time.time() - self.start_time
        phrase = status_phrase(self.current_action, self.iteration, elapsed)

        grid = Table.grid(padding=(0, 1), expand=True)
        grid.add_column(style="dim", width=11, no_wrap=True)
        grid.add_column(style="white", ratio=1, no_wrap=True, overflow="ellipsis")

        grid.add_row("query", f"[bold]{self.query}[/bold]")

        iter_str = (
            f"[bold {THEME}]{self.iteration}[/bold {THEME}]"
            f"[dim] / {self.max_iterations}[/dim]"
        )
        elapsed_str = f"[yellow]{elapsed:.0f}s[/yellow]"
        grid.add_row("iteration", f"{iter_str}    elapsed  {elapsed_str}")

        if self.done:
            grid.add_row("[bold green]✓[/bold green]", "[bold green]✓ complete[/bold green]")
            grid.add_row(
                "thought",
                f"[white]{self.current_thought}[/white]"
                if self.current_thought
                else "[dim]done[/dim]",
            )
            grid.add_row("action", self._action_preview())
            grid.add_row("status", "[dim green]finished[/dim green]")
        else:
            spin_text = self._spinner.render(time.time())
            grid.add_row(spin_text, f"[dim italic]{phrase}[/dim italic]")
            grid.add_row(
                "thought",
                f"[white]{self.current_thought}[/white]"
                if self.current_thought
                else "[dim]…[/dim]",
            )
            grid.add_row("action", self._action_preview())
            status_txt = (
                f"[dim]received {self.current_obs_len:,} chars[/dim]"
                if self.current_obs_len
                else f"[dim {THEME}]starting…[/dim {THEME}]"
            )
            grid.add_row("status", status_txt)

        return Panel(
            grid,
            title="[dim]research in progress[/dim]",
            border_style=THEME,
            padding=(0, 1),
        )


def make_deep_status_board(sub_status: Dict[int, Dict[str, Any]]) -> Table:
    t = Table(
        title=f"[bold {THEME}]Deep Research — Adaptive Parallel Investigation[/bold {THEME}]",
        border_style=THEME,
        expand=True,
    )
    t.add_column("#", style=THEME, width=4, justify="center", no_wrap=True)
    t.add_column("Sub-query", style="white", ratio=4, no_wrap=True, overflow="ellipsis")
    t.add_column("Status", width=16, no_wrap=True)
    for idx in sorted(sub_status):
        s = sub_status[idx]
        state = s["state"]
        icons = {
            "pending": "○ pending",
            "running": "⟳ running",
            "done": "✓ done",
            "error": "✗ error",
        }
        styles = {
            "pending": "dim",
            "running": "bold cyan",
            "done": "bold green",
            "error": "bold red",
        }
        label = icons.get(state, state)
        style = styles.get(state, "white")
        t.add_row(
            str(idx + 1),
            _single_line(s.get("question", "…"), 72),
            f"[{style}]{label}[/{style}]",
        )
    return t


def print_banner(console: Console) -> None:
    try:
        raw = pyfiglet.figlet_format("WEB RESEARCH", font="small_slant")
    except pyfiglet.FontNotFound:
        raw = pyfiglet.figlet_format("WEB RESEARCH", font="slant")
    lines = [ln for ln in raw.split("\n") if ln.strip()]
    console.print()
    for line in lines:
        console.print(line, style=f"bold {THEME}")
    console.print(Text(TAGLINE, style=f"italic dim {THEME}"), justify="center")
    console.print()


def print_status_bar(console: Console, cfg_dict: dict, version: str) -> None:
    model = Config().model_name
    extras = [
        k.lower().replace("_api_key", "").replace("_base_url", "")
        for k in OPTIONAL_CREDENTIALS
        if cfg_dict.get(k)
    ]

    dot = "  ·  "
    line = Text()
    line.append("  ✓  config loaded", style="green")
    line.append(dot, style="dim")
    line.append(model, style=f"bold {THEME}")
    line.append(dot, style="dim")
    line.append("serper", style="green")
    for extra in extras:
        line.append(dot, style="dim")
        line.append(extra, style="dim")
    line.append(dot, style="dim")
    line.append(f"v{version}", style="dim")

    console.print(line)
    console.print(Rule(style=THEME))
    console.print()


def mrow(console: Console, key: str, label: str, desc: str = "") -> None:
    t = Text()
    t.append(f"  [{key}]", style=f"bold {THEME}")
    t.append(f"  {label:<24}", style="white")
    if desc:
        t.append(f"  {desc}", style="dim")
    console.print(t)


def show_menu(console: Console, history_count: int, session_len: int) -> None:
    console.print(Rule("[dim]research[/dim]", style="dim"))
    mrow(console, "1", "run query", "or type your question directly at ❯")
    mrow(console, "2", "run deep research", "adaptive fan-out  ·  shared cache & follow-ups")
    mrow(console, "3", "process task file", "batch mode")
    console.print()
    console.print(Rule("[dim]session[/dim]", style="dim"))
    mrow(console, "4", "query history", f"{history_count} recorded" if history_count else "")
    mrow(console, "5", "execution logs")
    console.print()
    console.print(Rule("[dim]system[/dim]", style="dim"))
    mrow(console, "6", "configuration", "api keys · agent settings")
    mrow(
        console,
        "7",
        "clear session memory",
        f"{session_len} pair(s) in context" if session_len > 0 else "",
    )
    mrow(console, "q", "exit")
    console.print()


def print_usage_banner(console: Console) -> None:
    try:
        from .tools.search import _MONTHLY_LIMIT, get_monthly_usage
        count = get_monthly_usage()
        pct = count / _MONTHLY_LIMIT * 100
        if pct < 70:
            style, icon = "dim green", "●"
        elif pct < 90:
            style, icon = "bold yellow", "⚠"
        else:
            style, icon = "bold red", "⛔"
        console.print(
            f"[{style}]{icon} Serper API: {count}/{_MONTHLY_LIMIT} searches this month "
            f"({pct:.0f}%)[/{style}]"
        )
    except Exception:
        pass


def _short_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        parts = host.split(".")
        if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "gov", "ac", "edu") and len(parts[-1]) == 2:
            return ".".join(parts[-3:])
        if len(parts) >= 3:
            return ".".join(parts[-2:])
        return host
    except Exception:
        return ""


def print_result_block(
    console: Console,
    query: str,
    answer: str,
    sources: List[str],
    duration: float,
    n_steps: int,
    n_sub_queries: Optional[int] = None,
    code_execution_blocked: bool = False,
) -> None:
    clean_body, merged_sources = extract_and_deduplicate_sources(answer, sources)

    console.print()
    for i, ln in enumerate(query.strip().splitlines()):
        prefix = f"[bold {THEME}]❯[/bold {THEME}]" if i == 0 else " "
        console.print(f"  {prefix} [bold]{ln}[/bold]")

    accent = (
        "red"
        if answer.startswith("⚠ Error:")
        else "yellow"
        if answer.startswith("⚠")
        else "green"
    )

    md_renderable = EditorialMarkdown(clean_body or answer, hyperlinks=True)
    panel = Panel(
        md_renderable,
        box=LEFT_ACCENT_BOX,
        border_style=f"bold {accent}",
        padding=(0, 1),
    )
    console.print(panel)

    if merged_sources:
        console.print(f"  [bold {THEME}]Sources[/bold {THEME}]")
        domains = [_short_domain(u) for u in merged_sources[:8]]
        pad_w = min(26, max((len(d) for d in domains if d), default=0))
        for i, (dom, url) in enumerate(zip(domains, merged_sources[:8]), 1):
            line = Text("  ")
            line.append(f"[{i}] ", style=f"bold {THEME}")
            if pad_w:
                line.append(f"{dom[:26]:<{pad_w}}  ", style="white")
            line.append(url, style="dim")
            console.print(line, soft_wrap=True, overflow="ignore", crop=False)
        console.print()

    stats = [f"{duration:.1f}s"]
    if n_sub_queries is not None:
        sq_word = "sub-query" if n_sub_queries == 1 else "sub-queries"
        stats.append(f"{n_sub_queries} {sq_word}")
    step_word = "tool step" if n_steps == 1 else "tool steps"
    stats.append(f"{n_steps} {step_word}")

    try:
        from .tools.search import _MONTHLY_LIMIT, get_monthly_usage
        count = get_monthly_usage()
        stats.append(f"{count}/{_MONTHLY_LIMIT} searches")
    except Exception:
        pass
    if code_execution_blocked:
        console.print(
            "  [yellow]ℹ[/yellow] [dim]Python execution was skipped in headless mode — "
            "re-run with [bold]--allow-code[/bold] to enable[/dim]"
        )
    console.print("  [dim]" + "  ·  ".join(stats) + "[/dim]\n")


def view_logs_screen(console: Console) -> None:
    logs_dir = Path.home() / ".webresearch" / "logs"
    trace_files = (
        sorted(logs_dir.glob("trace_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
        if logs_dir.exists()
        else []
    )

    if not trace_files:
        console.print("No execution traces found. Run a query first.", style="bold yellow")
        return

    console.print(Rule("[dim]execution logs[/dim]", style=THEME))
    console.print()

    table = Table(show_header=True, box=None)
    table.add_column("#", style=THEME, width=4)
    table.add_column("Query", style="white", ratio=3)
    table.add_column("Steps", style="yellow", justify="right", width=6)
    table.add_column("Duration", style="yellow", justify="right", width=10)
    table.add_column("Status", width=8)
    table.add_column("When", style="dim", width=18)

    recent = trace_files[:10]
    for i, tf in enumerate(recent, 1):
        try:
            with open(tf, encoding="utf-8") as f:
                d = json.load(f)
            status = (
                "[bold red]ERROR[/bold red]"
                if str(d.get("answer", "")).startswith("⚠")
                else "[bold green]OK[/bold green]"
            )
            ts = tf.stem.split("_", 1)[1].rsplit("_", 1)[0]
            when = datetime.strptime(ts, "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M")
            table.add_row(
                str(i),
                _single_line(d.get("query", ""), 60),
                str(d.get("steps", "?")),
                f"{d.get('duration_s', 0):.1f}s",
                status,
                when,
            )
        except Exception:
            table.add_row(str(i), tf.name, "?", "?", "?", "?")

    console.print(table)
    console.print()

    choice = CleanPrompt.ask("[green]Enter number to inspect[/green] (or Enter to skip)", default="")
    if choice.isdigit() and 1 <= int(choice) <= len(recent):
        tf = recent[int(choice) - 1]
        with open(tf, encoding="utf-8") as f:
            d = json.load(f)

        console.print()
        console.rule(f"[bold {THEME}]{_single_line(d.get('query', ''), 80)}[/bold {THEME}]", style=THEME)
        console.print(
            f"[dim]Mode: {d.get('mode')}  ·  {d.get('steps')} steps  ·  {d.get('duration_s')}s[/dim]\n"
        )

        for step in d.get("trace", []):
            sub_tag = f" [dim](sub-query #{step['sub_query']})[/dim]" if step.get("sub_query") else ""
            console.print(
                f"[bold {THEME}]Step {step.get('step', '?')}[/bold {THEME}]{sub_tag}  "
                f"[dim]{(step.get('elapsed_ms') or 0)/1000:.1f}s[/dim]"
            )
            if step.get("thought"):
                console.print(f"  [yellow]Thought:[/yellow] {_single_line(step['thought'], 200)}")
            if step.get("action"):
                inp = step.get("action_input") or {}
                inp_preview = _single_line(str(list(inp.values())[0]), 80) if inp else ""
                console.print(f"  [green]Action:[/green]  {step['action']} → {inp_preview}")
            if step.get("observation"):
                console.print(f"  [dim]Obs:[/dim]     {_single_line(step['observation'], 200)}")
            console.print()

        answer = d.get("answer", "")
        border = "red" if answer.startswith("⚠") else "green"
        console.print(
            Panel(
                EditorialMarkdown(normalize_terminal_prose(answer[:1200])),
                title="Answer",
                border_style=border,
            )
        )
        console.print()
        console.rule(style=THEME)
        console.print()
