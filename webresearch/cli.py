"""
CLI and interactive TUI for Web Research Agent.

Supports both headless command-line execution (`webresearch "query"`,
`webresearch --deep "query"`, `webresearch --batch tasks.txt`) and the
interactive terminal UI (`webresearch`).
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pyfiglet
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.rule import Rule
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

try:
    import questionary
    _HAS_QUESTIONARY = True
except ImportError:
    _HAS_QUESTIONARY = False

from webresearch import __version__ as VERSION
from webresearch.config import Config
from webresearch.credentials import (
    OPTIONAL_CREDENTIALS,
    delete_credential,
    get_credential,
    keyring_available,
    save_fallback_config,
    set_credential,
)
from webresearch.main import (
    initialize_agent as _factory_initialize_agent,
    initialize_parallel_agent as _factory_initialize_parallel_agent,
    read_tasks,
    write_results,
)
from webresearch.memory import ConversationMemory

console = Console()

THEME = "steel_blue1"
TAGLINE = "autonomous multi-step web research · ReAct loop with model fallback"

PHRASES: Dict[str, List[str]] = {
    "search": ["Searching web index...", "Querying search results...", "Scanning sources..."],
    "scrape_js": ["Rendering page in headless browser...", "Extracting dynamic DOM..."],
    "scrape": ["Fetching page content...", "Extracting article & tables...", "Parsing source HTML..."],
    "pdf": ["Extracting PDF pages & tables...", "Parsing PDF document..."],
    "code": ["Executing Python snippet...", "Running calculation..."],
    "file": ["Reading/writing workspace file...", "Updating workspace artifact..."],
    "think": ["Evaluating evidence & planning next step...", "Verifying entity constraints..."],
    "default": ["Reasoning...", "Processing observation..."],
}

logging.getLogger().setLevel(logging.WARNING)

_session = ConversationMemory(max_pairs=5)
_session_queries: int = 0
_session_steps: int = 0
_cli_allow_code: Optional[bool] = None


def _phrase(action: Optional[str], step: int) -> str:
    """Pick a stable status phrase keyed to the current tool action and step index."""
    key = "default"
    if action:
        low = action.lower()
        for k in ("scrape_js", "search", "scrape", "pdf", "code", "file", "think"):
            if k in low:
                key = k
                break
    pool = PHRASES[key]
    return pool[step % len(pool)]


class ResearchPanel:
    """Dynamic Rich renderable for live ReAct loop — spinner, elapsed, thought/action."""

    def __init__(self, query: str, max_iterations: int, start_time: float):
        self.query = query
        self.max_iterations = max_iterations
        self.start_time = start_time
        self.iteration = 0
        self.current_thought: Optional[str] = None
        self.current_action: Optional[str] = None
        self.current_action_input: Optional[Dict] = None
        self.current_obs_len: int = 0
        self.done = False
        self._spinner = Spinner("arc", style=THEME)

    def update(self, iteration: int, step: Any) -> None:
        self.iteration = iteration
        self.current_thought = step.thought
        self.current_action = step.action
        self.current_action_input = step.action_input
        self.current_obs_len = len(step.observation or "")

    def _action_preview(self) -> str:
        if not self.current_action:
            return "—"
        tool = self.current_action
        inp = self.current_action_input or {}
        preview = (
            inp.get("url")
            or inp.get("query")
            or inp.get("path")
            or next(iter(inp.values()), None)
        )
        if preview and isinstance(preview, str):
            short = (preview[:50] + "…") if len(preview) > 50 else preview
            return f"[bold yellow]{tool}[/bold yellow]  [dim]→[/dim]  {short}"
        return f"[bold yellow]{tool}[/bold yellow]"

    def __rich__(self) -> Panel:
        elapsed = time.time() - self.start_time
        phrase = _phrase(self.current_action, self.iteration)

        grid = Table.grid(padding=(0, 1))
        grid.add_column(style="dim", min_width=11, max_width=11)
        grid.add_column(style="white", ratio=1)

        q = (self.query[:62] + "…") if len(self.query) > 62 else self.query
        grid.add_row("query", f"[bold]{q}[/bold]")

        iter_str = f"[bold {THEME}]{self.iteration}[/bold {THEME}][dim] / {self.max_iterations}[/dim]"
        elapsed_str = f"[yellow]{elapsed:.0f}s[/yellow]"
        grid.add_row("iteration", f"{iter_str}    elapsed  {elapsed_str}")
        grid.add_row("", "")

        if self.done:
            grid.add_row("[bold green]✓[/bold green]", "[bold green]complete[/bold green]")
        else:
            spin_frame = self._spinner.render(time.time())
            grid.add_row(spin_frame, f"[dim italic]{phrase}[/dim italic]")

        grid.add_row("", "")

        if self.current_thought:
            t = (
                self.current_thought[:64] + "…"
                if len(self.current_thought) > 64
                else self.current_thought
            )
            grid.add_row("thought", f"[white]{t}[/white]")

        grid.add_row("action", self._action_preview())

        if self.current_obs_len:
            grid.add_row("status", f"[dim]received {self.current_obs_len:,} chars[/dim]")
        elif self.iteration > 0 and not self.done:
            grid.add_row("status", f"[dim {THEME}]running…[/dim {THEME}]")

        return Panel(
            grid,
            title="[dim]─── research in progress[/dim]",
            border_style=THEME,
            padding=(0, 1),
        )


# ─── Banner & Status ─────────────────────────────────────────────────────────


def print_banner() -> None:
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


def print_status_bar(cfg_dict: dict) -> None:
    """One-line config summary: ✓ config loaded · model · serper · vX.Y.Z"""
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
    line.append(f"v{VERSION}", style="dim")

    console.print(line)
    console.print(Rule(style=THEME))
    console.print()


# ─── Configuration & Credentials ─────────────────────────────────────────────


def agent_settings() -> None:
    """Interactive sub-screen for toggling LOG_LEVEL and QUIET_FALLBACK."""
    console.print(Rule("[dim]agent settings[/dim]", style=THEME))
    console.print()

    current_level = os.environ.get("LOG_LEVEL", "WARNING").upper()
    console.print("[bold yellow]1. Log level[/bold yellow]")
    console.print("   Controls how much internal reasoning is printed to the terminal.")
    console.print(f"   [dim]Current: [{THEME}]{current_level}[/{THEME}][/dim]")
    console.print("   [dim]Options: DEBUG  INFO  WARNING  ERROR[/dim]")
    val = Prompt.ask("   [green]New log level[/green] (Enter to keep)", default="").strip().upper()
    if val and val in ("DEBUG", "INFO", "WARNING", "ERROR"):
        os.environ["LOG_LEVEL"] = val
        logging.basicConfig(level=getattr(logging, val, logging.WARNING), force=True)
        console.print(f"   [bold green]Log level set to {val}[/bold green]")
    elif val:
        console.print("   [dim yellow]Unrecognised level — keeping current value.[/dim yellow]")

    console.print()
    current_quiet = os.environ.get("QUIET_FALLBACK", "false").lower() == "true"
    console.print("[bold yellow]2. Quiet fallback[/bold yellow]")
    console.print("   Suppress the 'Rate limit reached... Switching to...' banner.")
    console.print(f"   [dim]Current: [{THEME}]{'on' if current_quiet else 'off'}[/{THEME}][/dim]")
    val = Prompt.ask("   [green]Enable quiet fallback?[/green] (y/n, Enter to keep)", default="").strip().lower()
    if val in ("y", "yes", "true", "1"):
        os.environ["QUIET_FALLBACK"] = "true"
        console.print("   [bold green]Quiet fallback enabled.[/bold green]")
    elif val in ("n", "no", "false", "0"):
        os.environ["QUIET_FALLBACK"] = "false"
        console.print("   [bold green]Quiet fallback disabled.[/bold green]")

    console.print()
    console.print(
        f"[dim]Settings apply for this session. To persist across restarts, add them to your "
        f"[{THEME}].env[/{THEME}] file.[/dim]\n"
    )


def configure() -> dict:
    """Configuration hub — routes to API key setup or agent settings."""
    console.print(Rule("[dim]configuration[/dim]", style=THEME))
    console.print()
    _mrow("a", "api keys", "gemini · serper · fallback providers")
    _mrow("b", "agent settings", "log level · quiet fallback")
    _mrow("x", "back")
    console.print()

    choice = Prompt.ask("[green]❯[/green]", choices=["a", "b", "x"], show_choices=False)
    console.print()
    if choice == "a":
        return setup_api_keys()
    if choice == "b":
        agent_settings()
    return {}


def _mask_secret(secret: str) -> str:
    """Return a masked preview of an API key without exposing short values."""
    if len(secret) <= 8:
        return "•" * 8
    return f"{'•' * 8}{secret[-4:]}"


def _prompt_required_key(idx: int, title: str, url_hint: str, env_key: str) -> str:
    console.print(f"[bold yellow]{idx}. {title}[/bold yellow]  [red](required)[/red]")
    console.print(f"   Get yours at: {url_hint}")
    existing = get_credential(env_key)
    if existing:
        console.print(f"   [dim]Current value: {_mask_secret(existing)}[/dim]")
    while True:
        suffix = " [dim](hidden · Enter to keep existing)[/dim]" if existing else " [dim](hidden)[/dim]"
        val = Prompt.ask(
            f"   [green]Enter {title}[/green]{suffix}",
            default="",
            password=True,
            show_default=False,
        ).strip()
        if val:
            console.print(f"   [dim green]✓ Captured ({_mask_secret(val)})[/dim green]")
            return val
        if existing:
            return existing
        console.print(f"   [bold red]{title} is required and cannot be skipped.[/bold red]")


def _prompt_optional_key(
    idx: int,
    title: str,
    subtitle: str,
    url_hint: str,
    env_key: str,
    cleared_keys: List[str],
    mask: bool = True,
) -> Optional[str]:
    console.print(f"\n[bold yellow]{idx}. {title}[/bold yellow]  [dim]({subtitle})[/dim]")
    console.print(f"   {url_hint}")
    existing = get_credential(env_key)
    hidden_tag = " [dim](hidden)[/dim]" if mask else ""
    if existing:
        shown = _mask_secret(existing) if mask else existing
        console.print(f"   [dim]Current value: {shown}  (Enter to keep, 'clear' to remove)[/dim]")
        val = Prompt.ask(
            f"   [green]Enter {title}[/green]{hidden_tag}",
            default="",
            password=mask,
            show_default=False,
        ).strip()
        if val.lower() == "clear":
            cleared_keys.append(env_key)
            console.print("   [dim yellow]✓ Marked for removal[/dim yellow]")
            return None
        if val:
            preview = _mask_secret(val) if mask else val
            console.print(f"   [dim green]✓ Captured ({preview})[/dim green]")
            return val
        return existing

    skip_hint = " [dim](hidden · Enter to skip)[/dim]" if mask else " (or Enter to skip)"
    val = Prompt.ask(
        f"   [green]Enter {title}[/green]{skip_hint}",
        default="",
        password=mask,
        show_default=False,
    ).strip()
    if val:
        preview = _mask_secret(val) if mask else val
        console.print(f"   [dim green]✓ Captured ({preview})[/dim green]")
        return val
    return None


def setup_api_keys() -> dict:
    storage_method = "system keyring" if keyring_available() else "~/.webresearch/config.env"
    console.print(
        Panel.fit(
            f"[bold {THEME}]API Key Setup[/bold {THEME}]\n"
            f"Credentials will be stored in: [green]{storage_method}[/green]\n"
            "[dim]API key input is hidden for security — paste your key and press Enter.[/dim]",
            border_style=THEME,
        )
    )
    console.print()

    cfg_out: Dict[str, str] = {}
    cleared_keys: List[str] = []

    cfg_out["GEMINI_API_KEY"] = _prompt_required_key(
        1, "Gemini API Key", "https://aistudio.google.com/app/apikey", "GEMINI_API_KEY"
    )
    console.print()
    cfg_out["SERPER_API_KEY"] = _prompt_required_key(
        2, "Serper API Key", "https://serper.dev  [dim](free tier: 2,500 searches/month)[/dim]", "SERPER_API_KEY"
    )

    groq = _prompt_optional_key(
        3, "Groq API Key", "optional — first LLM fallback",
        "Get yours at: https://console.groq.com", "GROQ_API_KEY", cleared_keys
    )
    if groq:
        cfg_out["GROQ_API_KEY"] = groq

    openrouter = _prompt_optional_key(
        4, "OpenRouter API Key", "optional — second LLM fallback",
        "Get yours at: https://openrouter.ai", "OPENROUTER_API_KEY", cleared_keys
    )
    if openrouter:
        cfg_out["OPENROUTER_API_KEY"] = openrouter

    ollama = _prompt_optional_key(
        5, "Ollama Base URL", "optional — local LLM fallback",
        "Default when Ollama is running locally: http://localhost:11434/v1",
        "OLLAMA_BASE_URL", cleared_keys, mask=False
    )
    if ollama:
        cfg_out["OLLAMA_BASE_URL"] = ollama

    console.print()

    for key in cleared_keys:
        delete_credential(key)
        os.environ.pop(key, None)

    has_fallback_keys = any(k in cfg_out for k in ("GROQ_API_KEY", "OPENROUTER_API_KEY"))
    if has_fallback_keys:
        from webresearch.llm_compat import openai_available
        if not openai_available():
            console.print(
                f"[bold yellow]Note:[/bold yellow] Groq/OpenRouter keys saved, but the "
                f"[{THEME}]openai[/{THEME}] package is required to use them.\n"
                '  Install it now: [green]pip install "web-research-agent[providers]"[/green]\n'
            )

    stored_in_keyring = 0
    if keyring_available():
        for key, value in cfg_out.items():
            if set_credential(key, value):
                stored_in_keyring += 1

    if stored_in_keyring == len(cfg_out) and stored_in_keyring > 0:
        console.print(
            f"[bold green]Stored {stored_in_keyring} credential(s) in system keyring.[/bold green]\n"
        )
    else:
        path = save_fallback_config(cfg_out)
        console.print(f"[bold green]✓ Configuration saved to {path}[/bold green]\n")

    return cfg_out


def check_config(interactive: bool = True) -> dict:
    if os.path.exists(".env"):
        from dotenv import load_dotenv
        load_dotenv()

    gemini = get_credential("GEMINI_API_KEY")
    serper = get_credential("SERPER_API_KEY")

    if gemini and serper:
        cfg_dict: dict = {"GEMINI_API_KEY": gemini, "SERPER_API_KEY": serper}
        for key in OPTIONAL_CREDENTIALS:
            val = get_credential(key)
            if val:
                cfg_dict[key] = val
        return cfg_dict

    if not interactive:
        raise ValueError(
            "Missing GEMINI_API_KEY or SERPER_API_KEY. Set environment variables or run `webresearch` interactively to configure."
        )

    console.print("[bold yellow]Configuration not found. Starting setup...[/bold yellow]\n")
    return setup_api_keys()


# ─── History ─────────────────────────────────────────────────────────────────


def get_history_path() -> Path:
    history_dir = Path.home() / ".webresearch"
    history_dir.mkdir(exist_ok=True)
    return history_dir / "history.json"


def load_history() -> List[Dict]:
    path = get_history_path()
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_to_history(query: str, answer: str, steps: int, duration: float) -> None:
    history = load_history()
    history.insert(
        0,
        {
            "timestamp": datetime.now().isoformat(),
            "query": query,
            "answer_preview": answer[:200],
            "steps": steps,
            "duration": round(duration, 2),
        },
    )
    path = get_history_path()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(history[:50], f, indent=2)


def view_history() -> None:
    history = load_history()
    if not history:
        console.print("  no query history yet.", style="dim yellow")
        return

    console.print(Rule("[dim]query history[/dim]", style=THEME))
    console.print()
    shown = history[:15]

    table = Table(show_header=True, border_style="dim", show_lines=False)
    table.add_column("#", style=THEME, width=4, justify="right")
    table.add_column("query", style="white", no_wrap=True, max_width=54)
    table.add_column("iter", style="yellow", width=5, justify="right")
    table.add_column("time", style="dim", width=7, justify="right")
    table.add_column("date", style="dim", width=16)

    for i, entry in enumerate(shown, 1):
        ts = entry.get("timestamp", "")[:16].replace("T", " ")
        q = entry["query"]
        flag = (
            " [bold yellow]⚠[/bold yellow]"
            if str(entry.get("answer_preview", "")).startswith("⚠")
            else ""
        )
        table.add_row(
            str(i),
            (q[:53] + "…") if len(q) > 53 else q,
            str(entry.get("steps", "?")),
            f"{entry.get('duration', 0):.1f}s",
            ts + flag,
        )

    console.print(table)
    console.print()

    if _HAS_QUESTIONARY:
        choices = [
            questionary.Choice(title=f"  [{i+1:2d}]  {e['query'][:60]}", value=e["query"])
            for i, e in enumerate(shown)
        ]
        choices.append(questionary.Choice(title="  back", value=""))
        selected = questionary.select("re-run a query:", choices=choices).ask()
        if selected:
            _run_query(selected)
    else:
        choice = Prompt.ask("[green]❯[/green] enter number to re-run (Enter to go back)", default="")
        if choice.isdigit() and 1 <= int(choice) <= len(shown):
            _run_query(shown[int(choice) - 1]["query"])


# ─── Agent Initialization Wrappers ───────────────────────────────────────────


def _make_callbacks(cfg: Config):
    def _on_switch(from_name: str, to_name: str) -> None:
        if not cfg.quiet_fallback:
            console.print(
                f"\n[bold yellow]Rate limit reached on {from_name}. "
                f"Switching to {to_name}...[/bold yellow]\n"
            )

    def _on_warn(msg: str) -> None:
        console.print(f"[bold yellow]Warning:[/bold yellow] {msg}")

    return _on_switch, _on_warn


def initialize_agent(allow_code: Optional[bool] = None):
    """Initialize the sequential ReAct agent via the shared package factory."""
    cfg = Config()
    on_switch, on_warn = _make_callbacks(cfg)
    effective_allow_code = _cli_allow_code if allow_code is None else allow_code
    return _factory_initialize_agent(
        allow_code=effective_allow_code,
        switch_callback=on_switch,
        warn_callback=on_warn,
        cfg=cfg,
    )


def initialize_parallel_agent(allow_code: Optional[bool] = None):
    """Initialize the parallel fan-out research agent via the shared package factory."""
    cfg = Config()
    on_switch, on_warn = _make_callbacks(cfg)
    effective_allow_code = _cli_allow_code if allow_code is None else allow_code
    return _factory_initialize_parallel_agent(
        allow_code=effective_allow_code,
        switch_callback=on_switch,
        warn_callback=on_warn,
        cfg=cfg,
    )


# ─── Trace & Result Helpers ──────────────────────────────────────────────────


def _save_trace(query: str, answer: str, trace: list, duration: float, mode: str = "query") -> None:
    try:
        logs_dir = Path.home() / ".webresearch" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = logs_dir / f"trace_{ts}_{mode}.json"
        payload = {
            "query": query,
            "answer": answer,
            "mode": mode,
            "duration_s": round(duration, 2),
            "steps": len(trace),
            "trace": trace,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)
    except Exception:
        pass


def _extract_sources(trace: list) -> list:
    """Return deduplicated primary URLs visited via scrape / scrape_js / pdf_extract."""
    visited: List[str] = []
    seen: set = set()

    for step in trace:
        action = step.get("action", "")
        action_input = step.get("action_input") or {}
        if action in ("scrape", "scrape_js", "pdf_extract") and "url" in action_input:
            url = str(action_input["url"]).strip()
            if url and url not in seen:
                seen.add(url)
                visited.append(url)

    if visited:
        return visited

    # Fallback only if no URL was directly scraped (e.g. answered from search knowledge graph)
    for step in trace:
        obs = step.get("observation", "")
        for m in re.finditer(r'https?://[^\s\'"<>)\]]+', obs):
            url = m.group(0).rstrip(".,;")
            if url not in seen:
                seen.add(url)
                visited.append(url)
    return visited


def _print_usage_banner() -> None:
    try:
        from webresearch.tools.search import _MONTHLY_LIMIT, get_monthly_usage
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


def _print_result_block(
    query: str,
    answer: str,
    trace: list,
    duration: float,
    n_steps: int,
) -> None:
    console.print()
    for i, ln in enumerate(query.strip().splitlines()):
        prefix = f"[{THEME}]>[/{THEME}]" if i == 0 else " "
        console.print(f"  {prefix} {ln}")
    console.print()

    accent = (
        "red"
        if answer.startswith("⚠ Error:")
        else "yellow"
        if answer.startswith("⚠")
        else "green"
    )
    for ln in answer.splitlines():
        t = Text()
        t.append("▌ ", style=f"bold {accent}")
        t.append(ln)
        console.print(t, soft_wrap=True)
    console.print()

    sources = _extract_sources(trace)
    if sources:
        console.print("  [dim]Sources[/dim]")
        for i, url in enumerate(sources[:8], 1):
            console.print(f"  [dim][{i}] {url}[/dim]")
        console.print()

    step_word = "step" if n_steps == 1 else "steps"
    stats = [f"{duration:.1f}s", f"{n_steps} {step_word}"]
    try:
        from webresearch.tools.search import _MONTHLY_LIMIT, get_monthly_usage
        count = get_monthly_usage()
        stats.append(f"{count}/{_MONTHLY_LIMIT} searches")
    except Exception:
        pass
    console.print("  [dim]" + "  ·  ".join(stats) + "[/dim]\n")


# ─── Query Runners ───────────────────────────────────────────────────────────


def _run_query(query: str, interactive: bool = True) -> Optional[str]:
    try:
        agent = initialize_agent()
    except Exception as e:
        console.print(f"✗ Error initializing agent: {str(e)}", style="bold red")
        if interactive:
            console.print("Tip: Reconfigure API keys with option 6.", style="yellow")
        return None

    task = _session.build_task_with_memory(query)
    if len(_session) > 0 and interactive:
        console.print(f"[dim]↑ Using {len(_session)} previous Q&A pair(s) as context[/dim]\n")

    wall_start = time.time()
    panel = ResearchPanel(query, Config().max_iterations, wall_start)
    n_steps = 0

    with Live(panel, console=console, refresh_per_second=12) as live:
        def step_callback(iteration: int, step: Any) -> None:
            nonlocal n_steps
            n_steps = iteration
            panel.update(iteration, step)
            live.update(panel)

        answer = agent.run(task, step_callback=step_callback)
        panel.done = True
        live.update(panel)

    duration = time.time() - wall_start
    global _session_queries, _session_steps
    _session_queries += 1
    _session_steps += n_steps

    trace = agent.get_execution_trace()
    _print_result_block(query, answer, trace, duration, n_steps)
    _save_trace(query, answer, trace, duration)

    if not answer.startswith("⚠"):
        _session.add(query, answer)
    save_to_history(query, answer, n_steps, duration)

    if interactive and Confirm.ask("Save result to file?", default=False):
        filename = Prompt.ask("Filename", default="result.txt")
        with open(filename, "w", encoding="utf-8") as f:
            f.write(f"Query: {query}\n{'=' * 80}\n\n{answer}\n\n")
            f.write(f"{'─' * 80}\nExecution time: {duration:.2f}s | Steps: {n_steps}\n")
        console.print(f"✓ Saved to [{THEME}]{filename}[/{THEME}]", style="bold green")

    return answer


def _run_deep_research(query: str, interactive: bool = True) -> Optional[str]:
    try:
        agent = initialize_parallel_agent()
    except Exception as e:
        console.print(f"✗ Error initializing agent: {str(e)}", style="bold red")
        if interactive:
            console.print("Tip: Reconfigure API keys with option 6.", style="yellow")
        return None

    context = _session.get_context() if len(_session) > 0 else ""
    if context and interactive:
        console.print(f"[dim]↑ Using {len(_session)} previous Q&A pair(s) as context[/dim]\n")

    start_time = datetime.now()
    sub_status: Dict[int, Dict[str, Any]] = {}

    def make_status_board() -> Table:
        t = Table(
            title=f"[bold {THEME}]Deep Research — Parallel Fan-out[/bold {THEME}]",
            border_style=THEME,
            expand=True,
        )
        t.add_column("#", style=THEME, width=4, justify="center")
        t.add_column("Sub-query", style="white", ratio=4)
        t.add_column("Status", width=16)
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
                s.get("question", "…")[:70],
                f"[{style}]{label}[/{style}]",
            )
        return t

    with Live(make_status_board(), console=console, refresh_per_second=4) as live:
        def cb(
            idx: int,
            state: str,
            question: Optional[str] = None,
            error: Optional[str] = None,
        ) -> None:
            if idx not in sub_status:
                sub_status[idx] = {"question": question or "…", "state": state, "error": error}
            else:
                sub_status[idx]["state"] = state
                if question:
                    sub_status[idx]["question"] = question
                if error:
                    sub_status[idx]["error"] = error
            live.update(make_status_board())

        answer = agent.run(query, sub_status_callback=cb, context=context)

    duration = (datetime.now() - start_time).total_seconds()
    n_sub = len(sub_status)
    trace = agent.get_execution_trace()

    _print_result_block(query, answer, trace, duration, n_sub)
    _save_trace(query, answer, trace, duration, mode="deep")
    if not answer.startswith("⚠"):
        _session.add(query, answer)
    save_to_history(query, answer, n_sub, duration)

    if interactive and Confirm.ask("Save result to file?", default=False):
        filename = Prompt.ask("Filename", default="result.txt")
        with open(filename, "w", encoding="utf-8") as f:
            f.write(f"Query: {query}\n{'=' * 80}\n\n{answer}\n\n")
            f.write(f"{'─' * 80}\nExecution time: {duration:.2f}s | Sub-queries: {n_sub}\n")
        console.print(f"✓ Saved to [{THEME}]{filename}[/{THEME}]", style="bold green")

    return answer


# ─── Menu & Interactive Actions ──────────────────────────────────────────────


def _mrow(key: str, label: str, desc: str = "") -> None:
    t = Text()
    t.append(f"  [{key}]", style=f"bold {THEME}")
    t.append(f"  {label:<24}", style="white")
    if desc:
        t.append(f"  {desc}", style="dim")
    console.print(t)


def show_menu() -> None:
    history_count = len(load_history())

    console.print(Rule("[dim]research[/dim]", style="dim"))
    _mrow("1", "run query", "ask anything  ·  sources included")
    _mrow("2", "run deep research", "parallel fan-out  ·  4 sub-queries")
    _mrow("3", "process task file", "batch mode")
    console.print()
    console.print(Rule("[dim]session[/dim]", style="dim"))
    _mrow("4", "query history", f"{history_count} recorded" if history_count else "")
    _mrow("5", "execution logs")
    console.print()
    console.print(Rule("[dim]system[/dim]", style="dim"))
    _mrow("6", "configuration", "api keys · agent settings")
    _mrow(
        "7",
        "clear session memory",
        f"{len(_session)} pair(s) in context" if len(_session) > 0 else "",
    )
    _mrow("q", "exit")
    console.print()


def _read_query(prompt_text: str) -> str:
    """
    Prompt for a research question with automatic multiline support.
    First line ending with ':' enters continuation mode until a blank line.
    """
    first = Prompt.ask(f"[green]❯[/green] {prompt_text}")
    if not first or first.lower() == "back":
        return first or ""

    if not first.rstrip().endswith(":"):
        return first

    console.print("[dim]  (continuing — press Enter on a blank line to finish)[/dim]")
    lines = [first]
    try:
        while True:
            line = input()
            if not line:
                break
            lines.append(line)
    except (EOFError, KeyboardInterrupt):
        pass
    return "\n".join(lines)


def run_interactive_query() -> None:
    console.print(Rule("[dim]run query[/dim]", style=THEME))
    console.print()
    query = _read_query("Research question (or 'back')")
    if not query or query.lower() == "back":
        return
    console.print()
    _run_query(query)


def run_interactive_deep_query() -> None:
    console.print(Rule("[dim]run deep research[/dim]", style=THEME))
    console.print()
    query = _read_query("Research question (or 'back')")
    if not query or query.lower() == "back":
        return
    console.print()
    _run_deep_research(query)


def _execute_batch_file(filepath: str, output_file: str) -> int:
    if not os.path.exists(filepath):
        console.print(f"✗ File not found: {filepath}", style="bold red")
        return 1
    if not os.path.isfile(filepath):
        console.print(f"✗ That path is a directory, not a file: {filepath}", style="bold red")
        return 1

    try:
        tasks = read_tasks(filepath)
        if not tasks:
            console.print("✗ No tasks found in task file.", style="bold red")
            return 1

        agent = initialize_agent()
        results = []

        for i, task in enumerate(tasks, 1):
            console.print(f"[{THEME}][Task {i}/{len(tasks)}][/{THEME}] {task[:60]}…")
            start_time = datetime.now()
            try:
                answer = agent.run(task)
                duration = (datetime.now() - start_time).total_seconds()
                results.append(
                    {
                        "task": task,
                        "answer": answer,
                        "execution_time": round(duration, 2),
                        "num_steps": len(agent.get_execution_trace()),
                    }
                )
                console.print(f"[green]✓ Completed in {duration:.2f}s[/green]\n")
            except Exception as e:
                console.print(f"[red]✗ Error: {str(e)}[/red]\n")
                results.append(
                    {"task": task, "answer": "Error during processing", "error": str(e)}
                )

        write_results(output_file, results)
        console.print(f"[green]✓ All tasks completed! Results saved to {output_file}[/green]\n")
        _print_usage_banner()
        return 0
    except Exception as e:
        console.print(f"[red]✗ Error: {str(e)}[/red]\n")
        return 1


def run_tasks_from_file() -> None:
    console.print(Rule("[dim]process task file[/dim]", style=THEME))
    console.print()

    filepath = Prompt.ask("[green]❯[/green] Path to tasks file (or 'back' to return)")
    if not filepath or filepath.lower() == "back":
        return

    output_file = Prompt.ask("Output file", default="results.txt")
    console.print(f"\n[yellow]Processing tasks from:[/yellow] {filepath}")
    console.print(f"[yellow]Results will be saved to:[/yellow] {output_file}\n")
    _execute_batch_file(filepath, output_file)


def view_logs() -> None:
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
                d.get("query", "")[:60],
                str(d.get("steps", "?")),
                f"{d.get('duration_s', 0):.1f}s",
                status,
                when,
            )
        except Exception:
            table.add_row(str(i), tf.name, "?", "?", "?", "?")

    console.print(table)
    console.print()

    choice = Prompt.ask("[green]Enter number to inspect[/green] (or press Enter to skip)", default="")
    if choice.isdigit() and 1 <= int(choice) <= len(recent):
        tf = recent[int(choice) - 1]
        with open(tf, encoding="utf-8") as f:
            d = json.load(f)

        console.print()
        console.rule(f"[bold {THEME}]{d.get('query', '')[:80]}[/bold {THEME}]", style=THEME)
        console.print(
            f"[dim]Mode: {d.get('mode')}  ·  {d.get('steps')} steps  ·  {d.get('duration_s')}s[/dim]\n"
        )

        for step in d.get("trace", []):
            console.print(
                f"[bold {THEME}]Step {step['step']}[/bold {THEME}]  "
                f"[dim]{(step.get('elapsed_ms') or 0)/1000:.1f}s[/dim]"
            )
            if step.get("thought"):
                console.print(f"  [yellow]Thought:[/yellow] {step['thought'][:200]}")
            if step.get("action"):
                inp = step.get("action_input") or {}
                inp_preview = str(list(inp.values())[0])[:80] if inp else ""
                console.print(f"  [green]Action:[/green]  {step['action']} → {inp_preview}")
            if step.get("observation"):
                console.print(f"  [dim]Obs:[/dim]     {step['observation'][:200]}")
            console.print()

        answer = d.get("answer", "")
        border = "red" if answer.startswith("⚠") else "green"
        console.print(
            Panel(
                answer[:600] + ("..." if len(answer) > 600 else ""),
                title="Answer",
                border_style=border,
            )
        )
        console.print()
        console.rule(style=THEME)
        console.print()


# ─── Entry Point ─────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="webresearch",
        description="Autonomous ReAct web research agent (launches interactive TUI when called without a query or --batch).",
    )
    parser.add_argument(
        "query",
        nargs="?",
        help="Optional single research query to execute directly and exit",
    )
    parser.add_argument(
        "--deep",
        action="store_true",
        help="Run query in parallel Deep Research mode",
    )
    parser.add_argument(
        "--batch",
        metavar="TASK_FILE",
        help="Process a blank-line-separated task file and exit",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="results.txt",
        help="Output file path for --batch mode (default: results.txt)",
    )
    parser.add_argument(
        "--allow-code",
        action="store_true",
        help="Enable opt-in Python subprocess execution tool (`execute_code`)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"web-research-agent {VERSION}",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> None:
    global _cli_allow_code
    args = _build_parser().parse_args(argv)
    if args.allow_code:
        _cli_allow_code = True

    boot_cfg = Config()
    log_level = logging.DEBUG if args.verbose else getattr(logging, boot_cfg.log_level, logging.WARNING)
    logging.basicConfig(level=log_level)
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    logging.getLogger("pdfminer").setLevel(logging.ERROR)

    # Headless CLI modes (`webresearch "query"` or `webresearch --batch tasks.txt`)
    if args.batch:
        try:
            check_config(interactive=False)
        except ValueError as exc:
            console.print(f"✗ {exc}", style="bold red")
            sys.exit(1)
        sys.exit(_execute_batch_file(args.batch, args.output))

    if args.query:
        try:
            check_config(interactive=False)
        except ValueError as exc:
            console.print(f"✗ {exc}", style="bold red")
            sys.exit(1)
        ans = (
            _run_deep_research(args.query, interactive=False)
            if args.deep
            else _run_query(args.query, interactive=False)
        )
        sys.exit(0 if ans and not ans.startswith("⚠ Error:") else 1)

    # Interactive TUI mode
    print_banner()
    cfg_dict = check_config(interactive=True)
    print_status_bar(cfg_dict)

    while True:
        show_menu()
        choice = Prompt.ask(
            "[green]❯[/green]",
            choices=["1", "2", "3", "4", "5", "6", "7", "q"],
            show_choices=False,
        )
        console.print()

        if choice == "1":
            run_interactive_query()
        elif choice == "2":
            run_interactive_deep_query()
        elif choice == "3":
            run_tasks_from_file()
        elif choice == "4":
            view_history()
        elif choice == "5":
            view_logs()
        elif choice == "6":
            configure()
        elif choice == "7":
            _session.clear()
            console.print("✓ Session memory cleared.\n", style="bold green")
        elif choice == "q":
            console.print(
                f"  [dim]session closed ({_session_queries} queries, {_session_steps} steps)[/dim]\n"
            )
            sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n  [dim]interrupted.[/dim]\n")
        sys.exit(0)
