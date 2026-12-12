"""
CLI controller and entry point for Web Research Agent (v3.0).

Supports:
- Headless CLI execution (`webresearch "query"`, `--deep`, `--batch`, `--json`,
  `--model`, `--max-iterations`, `--allow-code`)
- Interactive terminal UI (`webresearch`), delegating Rich views to `webresearch.tui`.
"""

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table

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
from webresearch.tui import (
    THEME,
    CleanPrompt,
    ResearchPanel,
    extract_and_deduplicate_sources,
    make_deep_status_board,
    mrow,
    print_banner,
    print_result_block,
    print_status_bar,
    print_usage_banner,
    show_menu,
    suppress_stream_logs,
    view_logs_screen,
)

console = Console()

logging.getLogger().setLevel(logging.WARNING)

_session = ConversationMemory(max_pairs=5)
_session_queries: int = 0
_session_steps: int = 0
_cli_allow_code: Optional[bool] = None
_cli_model_override: Optional[str] = None
_cli_max_iterations_override: Optional[int] = None
_session_code_approved: bool = False
_active_live: Optional[Live] = None
_approval_lock = threading.Lock()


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
    console.print(Rule("[dim]configuration[/dim]", style=THEME))
    console.print()
    mrow(console, "a", "api keys", "gemini · serper · fallback providers")
    mrow(console, "b", "agent settings", "log level · quiet fallback")
    mrow(console, "x", "back")
    console.print()

    choice = CleanPrompt.ask("[green]❯[/green]", choices=["a", "b", "x"], show_choices=False)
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
        suffix = (
            " [dim](hidden · Enter to keep existing)[/dim]"
            if existing
            else " [dim](hidden)[/dim]"
        )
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
        2,
        "Serper API Key",
        "https://serper.dev  [dim](free tier: 2,500 searches/month)[/dim]",
        "SERPER_API_KEY",
    )

    groq = _prompt_optional_key(
        3,
        "Groq API Key",
        "optional — first LLM fallback",
        "Get yours at: https://console.groq.com",
        "GROQ_API_KEY",
        cleared_keys,
    )
    if groq:
        cfg_out["GROQ_API_KEY"] = groq

    openrouter = _prompt_optional_key(
        4,
        "OpenRouter API Key",
        "optional — second LLM fallback",
        "Get yours at: https://openrouter.ai",
        "OPENROUTER_API_KEY",
        cleared_keys,
    )
    if openrouter:
        cfg_out["OPENROUTER_API_KEY"] = openrouter

    ollama = _prompt_optional_key(
        5,
        "Ollama Base URL",
        "optional — local LLM fallback",
        "Default when Ollama is running locally: http://localhost:11434/v1",
        "OLLAMA_BASE_URL",
        cleared_keys,
        mask=False,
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
            "Missing GEMINI_API_KEY or SERPER_API_KEY. Set credentials in keyring/env or run `webresearch` interactively."
        )

    console.print("[bold yellow]Configuration not found. Starting setup...[/bold yellow]\n")
    return setup_api_keys()


# ─── History & Trace Helpers ─────────────────────────────────────────────────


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


def _extract_sources(trace: list) -> List[str]:
    """Return deduplicated primary URLs visited via scrape / scrape_js / pdf_extract."""
    visited: List[str] = []
    seen: set = set()

    for step in trace:
        action = step.get("action", "")
        action_input = step.get("action_input") or {}
        if action in ("scrape", "scrape_js", "pdf_extract", "tabular_data") and "url" in action_input:
            url = str(action_input["url"]).strip()
            if url and url not in seen:
                seen.add(url)
                visited.append(url)

    if visited:
        return visited

    for step in trace:
        obs = step.get("observation", "")
        for m in re.finditer(r'https?://[^\s\'"<>)\]]+', obs):
            url = m.group(0).rstrip(".,;")
            if url not in seen:
                seen.add(url)
                visited.append(url)
    return visited


# ─── Agent Initialization ────────────────────────────────────────────────────


def _build_runtime_cfg(quiet: bool = False) -> Config:
    cfg = Config()
    if _cli_model_override:
        cfg.model_name = _cli_model_override
    if _cli_max_iterations_override is not None:
        cfg.max_iterations = _cli_max_iterations_override
    if quiet:
        cfg.quiet_fallback = True
    return cfg


def _make_callbacks(cfg: Config, emit_console: bool = True):
    def _on_switch(from_name: str, to_name: str) -> None:
        if emit_console and not cfg.quiet_fallback:
            console.print(
                f"\n[bold yellow]Rate limit reached on {from_name}. "
                f"Switching to {to_name}...[/bold yellow]\n"
            )

    def _on_warn(msg: str) -> None:
        if emit_console:
            console.print(f"[bold yellow]Warning:[/bold yellow] {msg}")

    return _on_switch, _on_warn


def _request_code_approval(code: str) -> bool:
    """
    Interactive human-in-the-loop approval gate for `execute_code` in TUI mode.
    Pauses any active Rich Live spinner, displays the exact Python snippet,
    and prompts [y]es / [n]o / [a]lways this session.
    """
    global _session_code_approved
    with _approval_lock:
        if _cli_allow_code or _session_code_approved or Config().allow_code_execution:
            return True

        live = _active_live
        if live is not None:
            live.stop()
        try:
            console.print()
            console.print(
                Panel(
                    Syntax(code.strip(), "python", theme="monokai", line_numbers=True),
                    title="[bold yellow]Agent requests Python execution[/bold yellow]",
                    border_style="yellow",
                    padding=(0, 1),
                )
            )
            try:
                ans = CleanPrompt.ask(
                    "[yellow]Run this snippet?[/yellow] [dim]([bold]y[/bold]es / [bold]n[/bold]o / [bold]a[/bold]lways this session)[/dim]",
                    choices=["y", "n", "a", "yes", "no", "always"],
                    default="n",
                    show_choices=False,
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = "n"
            console.print()

            if ans in ("a", "always"):
                _session_code_approved = True
                return True
            return ans in ("y", "yes")
        finally:
            if live is not None:
                live.start()


def _make_headless_code_guard() -> Tuple[Callable[[str], Any], List[str]]:
    """Return a non-blocking approval callback that records blocked Python requests in headless mode."""
    blocked: List[str] = []

    def _decline(code: str) -> str:
        with _approval_lock:
            blocked.append(code)
        return (
            "Code execution is disabled in headless mode without --allow-code. "
            "Do not retry execute_code; complete the answer analytically or with tabular_data."
        )

    return _decline, blocked


def initialize_agent(
    allow_code: Optional[bool] = None,
    quiet: bool = False,
    interactive_approval: bool = False,
    code_approval_callback: Optional[Callable[[str], Any]] = None,
):
    cfg = _build_runtime_cfg(quiet=quiet)
    on_switch, on_warn = _make_callbacks(cfg, emit_console=not quiet)
    effective_allow_code = _cli_allow_code if allow_code is None else allow_code
    if effective_allow_code or cfg.allow_code_execution:
        approval_cb = None
    elif code_approval_callback is not None:
        approval_cb = code_approval_callback
    elif interactive_approval:
        approval_cb = _request_code_approval
    else:
        approval_cb = None
    return _factory_initialize_agent(
        allow_code=effective_allow_code,
        switch_callback=on_switch,
        warn_callback=on_warn,
        cfg=cfg,
        code_approval_callback=approval_cb,
    )


def initialize_parallel_agent(
    allow_code: Optional[bool] = None,
    quiet: bool = False,
    interactive_approval: bool = False,
    code_approval_callback: Optional[Callable[[str], Any]] = None,
):
    cfg = _build_runtime_cfg(quiet=quiet)
    on_switch, on_warn = _make_callbacks(cfg, emit_console=not quiet)
    effective_allow_code = _cli_allow_code if allow_code is None else allow_code
    if effective_allow_code or cfg.allow_code_execution:
        approval_cb = None
    elif code_approval_callback is not None:
        approval_cb = code_approval_callback
    elif interactive_approval:
        approval_cb = _request_code_approval
    else:
        approval_cb = None
    return _factory_initialize_parallel_agent(
        allow_code=effective_allow_code,
        switch_callback=on_switch,
        warn_callback=on_warn,
        cfg=cfg,
        code_approval_callback=approval_cb,
    )


# ─── Query Runners ───────────────────────────────────────────────────────────


def _save_output_file(
    filename: str,
    query: str,
    answer: str,
    sources: List[str],
    duration: float,
    steps: int,
    mode: str = "single",
    sub_queries: Optional[int] = None,
) -> None:
    """Save result respecting file extension (.json, .md, or plain text)."""
    clean_body, merged_sources = extract_and_deduplicate_sources(answer, sources)
    lower = filename.lower()

    if lower.endswith(".json"):
        payload: Dict[str, Any] = {
            "query": query,
            "mode": mode,
            "answer": clean_body or answer,
            "sources": merged_sources,
            "steps": steps,
            "duration_s": round(duration, 2),
        }
        if sub_queries is not None:
            payload["sub_queries"] = sub_queries
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    elif lower.endswith(".md"):
        with open(filename, "w", encoding="utf-8") as f:
            f.write(f"# {query}\n\n{clean_body or answer}\n")
            if merged_sources:
                f.write("\n## Sources\n")
                for i, u in enumerate(merged_sources, 1):
                    f.write(f"{i}. {u}\n")
            f.write(f"\n---\n*Execution time: {duration:.2f}s · Tool steps: {steps}*\n")
    else:
        with open(filename, "w", encoding="utf-8") as f:
            f.write(f"Query: {query}\n{'=' * 80}\n\n{clean_body or answer}\n\n")
            if merged_sources:
                f.write("Sources:\n")
                for i, u in enumerate(merged_sources, 1):
                    f.write(f"  [{i}] {u}\n")
                f.write("\n")
            f.write(f"{'─' * 80}\nExecution time: {duration:.2f}s | Tool steps: {steps}\n")


def _run_query(query: str, interactive: bool = True, as_json: bool = False) -> Optional[str]:
    global _active_live
    headless_cb, blocked_code = (
        _make_headless_code_guard() if (not interactive or as_json) else (None, [])
    )
    try:
        try:
            agent = initialize_agent(
                quiet=as_json,
                interactive_approval=interactive and not as_json,
                code_approval_callback=headless_cb,
            )
        except TypeError:
            agent = initialize_agent(quiet=as_json)
    except Exception as e:
        if as_json:
            print(json.dumps({"query": query, "error": True, "answer": str(e), "sources": []}, indent=2))
        else:
            console.print(f"✗ Error initializing agent: {str(e)}", style="bold red")
            if interactive:
                console.print("Tip: Reconfigure API keys with option 6.", style="yellow")
        return None

    task = _session.build_task_with_memory(query)
    if len(_session) > 0 and interactive and not as_json:
        console.print(f"[dim]↑ Using {len(_session)} previous Q&A pair(s) as context[/dim]\n")

    wall_start = time.time()
    n_steps = 0

    if as_json:
        def silent_cb(iteration: int, _step: Any) -> None:
            nonlocal n_steps
            n_steps = iteration

        answer = agent.run(task, step_callback=silent_cb)
    else:
        panel = ResearchPanel(query, _build_runtime_cfg().max_iterations, wall_start)
        with suppress_stream_logs(), Live(
            panel,
            console=console,
            refresh_per_second=8,
            transient=True,
        ) as live:
            _active_live = live
            try:
                def step_callback(iteration: int, step: Any) -> None:
                    nonlocal n_steps
                    n_steps = iteration
                    panel.update(iteration, step)
                    live.update(panel)

                answer = agent.run(task, step_callback=step_callback)
                panel.done = True
                live.update(panel)
            finally:
                _active_live = None

    duration = time.time() - wall_start
    global _session_queries, _session_steps
    _session_queries += 1
    _session_steps += n_steps

    trace = agent.get_execution_trace()
    raw_sources = _extract_sources(trace)
    clean_body, sources = extract_and_deduplicate_sources(answer, raw_sources)
    total_steps = len(trace) or n_steps
    _save_trace(query, answer, trace, duration)

    if not answer.startswith("⚠"):
        _session.add(query, clean_body or answer)
    save_to_history(query, clean_body or answer, total_steps, duration)

    code_blocked = len(blocked_code) > 0

    if as_json:
        payload = {
            "query": query,
            "mode": "single",
            "answer": clean_body or answer,
            "error": answer.startswith("⚠ Error:"),
            "sources": sources,
            "steps": total_steps,
            "duration_s": round(duration, 2),
            "code_execution_blocked": code_blocked,
            "trace": trace,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return answer

    print_result_block(
        console,
        query,
        answer,
        sources,
        duration,
        total_steps,
        code_execution_blocked=code_blocked,
    )

    if interactive and Confirm.ask("Save result to file?", default=False):
        filename = Prompt.ask("Filename", default="result.md")
        _save_output_file(
            filename,
            query,
            answer,
            sources,
            duration,
            steps=total_steps,
            mode="single",
        )
        console.print(f"✓ Saved to [{THEME}]{filename}[/{THEME}]", style="bold green")

    return answer


def _run_deep_research(query: str, interactive: bool = True, as_json: bool = False) -> Optional[str]:
    global _active_live
    headless_cb, blocked_code = (
        _make_headless_code_guard() if (not interactive or as_json) else (None, [])
    )
    try:
        try:
            agent = initialize_parallel_agent(
                quiet=as_json,
                interactive_approval=interactive and not as_json,
                code_approval_callback=headless_cb,
            )
        except TypeError:
            agent = initialize_parallel_agent(quiet=as_json)
    except Exception as e:
        if as_json:
            print(json.dumps({"query": query, "error": True, "answer": str(e), "sources": []}, indent=2))
        else:
            console.print(f"✗ Error initializing agent: {str(e)}", style="bold red")
            if interactive:
                console.print("Tip: Reconfigure API keys with option 6.", style="yellow")
        return None

    context = _session.get_context() if len(_session) > 0 else ""
    if context and interactive and not as_json:
        console.print(f"[dim]↑ Using {len(_session)} previous Q&A pair(s) as context[/dim]\n")

    start_time = datetime.now()
    sub_status: Dict[int, Dict[str, Any]] = {}

    if as_json:
        def silent_sub_cb(
            idx: int,
            state: str,
            question: Optional[str] = None,
            error: Optional[str] = None,
        ) -> None:
            sub_status.setdefault(idx, {"question": question or "…", "state": state})["state"] = state

        answer = agent.run(query, sub_status_callback=silent_sub_cb, context=context)
    else:
        with suppress_stream_logs(), Live(
            make_deep_status_board(sub_status),
            console=console,
            refresh_per_second=4,
            transient=True,
        ) as live:
            _active_live = live
            try:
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
                    live.update(make_deep_status_board(sub_status))

                answer = agent.run(query, sub_status_callback=cb, context=context)
            finally:
                _active_live = None

    duration = (datetime.now() - start_time).total_seconds()
    n_sub = len(sub_status)
    trace = agent.get_execution_trace()
    tool_steps = sum(1 for s in trace if s.get("action"))
    raw_sources = _extract_sources(trace)
    clean_body, sources = extract_and_deduplicate_sources(answer, raw_sources)

    global _session_queries, _session_steps
    _session_queries += 1
    _session_steps += tool_steps or n_sub

    _save_trace(query, answer, trace, duration, mode="deep")
    if not answer.startswith("⚠"):
        _session.add(query, clean_body or answer)
    save_to_history(query, clean_body or answer, tool_steps or n_sub, duration)

    code_blocked = len(blocked_code) > 0

    if as_json:
        payload = {
            "query": query,
            "mode": "deep",
            "answer": clean_body or answer,
            "error": answer.startswith("⚠ Error:"),
            "sources": sources,
            "sub_queries": n_sub,
            "steps": tool_steps or len(trace),
            "duration_s": round(duration, 2),
            "code_execution_blocked": code_blocked,
            "trace": trace,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return answer

    print_result_block(
        console,
        query,
        answer,
        sources,
        duration,
        n_steps=tool_steps or len(trace),
        n_sub_queries=n_sub,
        code_execution_blocked=code_blocked,
    )

    if interactive and Confirm.ask("Save result to file?", default=False):
        filename = Prompt.ask("Filename", default="result.md")
        _save_output_file(
            filename,
            query,
            answer,
            sources,
            duration,
            steps=tool_steps or len(trace),
            mode="deep",
            sub_queries=n_sub,
        )
        console.print(f"✓ Saved to [{THEME}]{filename}[/{THEME}]", style="bold green")

    return answer


# ─── Interactive Menu Helpers ────────────────────────────────────────────────


def _read_query(prompt_text: str) -> str:
    """Prompt for a research question with multiline continuation on trailing ':'."""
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


def _execute_batch_file(filepath: str, output_file: str, as_json: bool = False) -> int:
    if not os.path.exists(filepath) or not os.path.isfile(filepath):
        msg = f"Invalid task file path: {filepath}"
        if as_json:
            print(json.dumps({"error": True, "message": msg}))
        else:
            console.print(f"✗ {msg}", style="bold red")
        return 1

    try:
        tasks = read_tasks(filepath)
        if not tasks:
            if as_json:
                print(json.dumps({"error": True, "message": "No tasks found in task file"}))
            else:
                console.print("✗ No tasks found in task file.", style="bold red")
            return 1

        headless_cb, blocked_code = _make_headless_code_guard()
        try:
            agent = initialize_agent(quiet=as_json, code_approval_callback=headless_cb)
        except TypeError:
            agent = initialize_agent(quiet=as_json)
        results = []

        for i, task in enumerate(tasks, 1):
            blocked_code.clear()
            if not as_json:
                console.print(f"[{THEME}][Task {i}/{len(tasks)}][/{THEME}] {task[:60]}…")
            start_time = datetime.now()
            try:
                answer = agent.run(task)
                duration = (datetime.now() - start_time).total_seconds()
                trace = agent.get_execution_trace()
                code_blocked = len(blocked_code) > 0
                results.append(
                    {
                        "task": task,
                        "answer": answer,
                        "sources": _extract_sources(trace),
                        "execution_time": round(duration, 2),
                        "num_steps": len(trace),
                        "code_execution_blocked": code_blocked,
                    }
                )
                if not as_json:
                    if code_blocked:
                        console.print(
                            "  [yellow]ℹ[/yellow] [dim]Python execution skipped — re-run with [bold]--allow-code[/bold] to enable[/dim]"
                        )
                    console.print(f"[green]✓ Completed in {duration:.2f}s[/green]\n")
            except Exception as e:
                if not as_json:
                    console.print(f"[red]✗ Error: {str(e)}[/red]\n")
                results.append(
                    {"task": task, "answer": "Error during processing", "error": str(e)}
                )

        if as_json:
            payload = {"total_tasks": len(tasks), "results": results}
            if output_file and output_file != "results.txt":
                with open(output_file, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2, ensure_ascii=False)
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            write_results(output_file, results)
            console.print(f"[green]✓ All tasks completed! Results saved to {output_file}[/green]\n")
            print_usage_banner(console)
        return 0
    except Exception as e:
        if as_json:
            print(json.dumps({"error": True, "message": str(e)}))
        else:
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
        help="Run query in adaptive parallel Deep Research mode",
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
        "--json",
        action="store_true",
        help="Emit structured JSON output to stdout (suppresses TUI spinners)",
    )
    parser.add_argument(
        "--model",
        metavar="MODEL_NAME",
        help="Override primary Gemini model name (default: gemini-2.5-flash)",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        metavar="N",
        help="Override maximum reasoning iterations per query (default: 20)",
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
    global _cli_allow_code, _cli_model_override, _cli_max_iterations_override
    args = _build_parser().parse_args(argv)
    if args.allow_code:
        _cli_allow_code = True
    if args.model:
        _cli_model_override = args.model
    if args.max_iterations is not None:
        _cli_max_iterations_override = args.max_iterations

    boot_cfg = Config()
    log_level = logging.DEBUG if args.verbose else getattr(logging, boot_cfg.log_level, logging.WARNING)
    logging.basicConfig(level=log_level)
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    logging.getLogger("pdfminer").setLevel(logging.ERROR)

    if args.batch:
        try:
            check_config(interactive=False)
        except ValueError as exc:
            if args.json:
                print(json.dumps({"error": True, "message": str(exc)}))
            else:
                console.print(f"✗ {exc}", style="bold red")
            sys.exit(1)
        sys.exit(_execute_batch_file(args.batch, args.output, as_json=args.json))

    if args.query:
        try:
            check_config(interactive=False)
        except ValueError as exc:
            if args.json:
                print(json.dumps({"error": True, "message": str(exc)}))
            else:
                console.print(f"✗ {exc}", style="bold red")
            sys.exit(1)
        ans = (
            _run_deep_research(args.query, interactive=False, as_json=args.json)
            if args.deep
            else _run_query(args.query, interactive=False, as_json=args.json)
        )
        sys.exit(0 if ans and not ans.startswith("⚠ Error:") else 1)

    print_banner(console)
    cfg_dict = check_config(interactive=True)
    print_status_bar(console, cfg_dict, VERSION)

    while True:
        show_menu(console, len(load_history()), len(_session))
        try:
            raw_choice = CleanPrompt.ask("[green]❯[/green]", default="").strip()
        except EOFError:
            console.print(
                f"\n  [dim]session closed ({_session_queries} queries, {_session_steps} steps)[/dim]\n"
            )
            sys.exit(0)

        console.print()
        if not raw_choice:
            continue

        choice = raw_choice.lower()
        if choice == "1":
            run_interactive_query()
        elif choice == "2":
            run_interactive_deep_query()
        elif choice == "3":
            run_tasks_from_file()
        elif choice == "4":
            view_history()
        elif choice == "5":
            view_logs_screen(console)
        elif choice == "6":
            configure()
        elif choice == "7":
            _session.clear()
            console.print("✓ Session memory cleared.\n", style="bold green")
        elif choice in ("q", "quit", "exit"):
            console.print(
                f"  [dim]session closed ({_session_queries} queries, {_session_steps} steps)[/dim]\n"
            )
            sys.exit(0)
        elif len(raw_choice) > 2:
            # Allow typing or pasting a research question directly at the main ❯ prompt!
            _run_query(raw_choice)
        else:
            console.print("  [yellow]Select 1–7, q to exit, or type a research question directly.[/yellow]\n")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        console.print("\n  [dim]session closed.[/dim]\n")
        sys.exit(0)
