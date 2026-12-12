"""
Agent initialization factories and batch CLI entry point for Web Research Agent.
Provides a single source of truth for wiring LLM fallback chains and tools
across the Python API, interactive TUI, batch mode, and benchmarks.
"""

import argparse
import logging
import os
import sys
from datetime import datetime
from typing import Callable, List, Optional

from .agent import ReActAgent
from .config import Config
from .llm import LLMInterface
from .llm_chain import ModelFallbackChain
from .llm_compat import PROVIDERS, OpenAICompatibleLLMInterface, openai_available
from .parallel import ParallelResearchAgent
from .tools import (
    BrowserScrapeTool,
    CodeExecutorTool,
    FileOpsTool,
    PDFExtractTool,
    ScrapeTool,
    SearchTool,
    TabularDataTool,
    ThinkTool,
    ToolManager,
    pdf_available,
    playwright_available,
)


def setup_logging(verbose: bool = False) -> None:
    """Set up file and stdout logging configuration for batch runs."""
    level = logging.DEBUG if verbose else logging.INFO
    os.makedirs("logs", exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = f"logs/agent_{timestamp}.log"

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    logging.getLogger(__name__).info("Logging to: %s", log_file)


def read_tasks(task_file: str) -> List[str]:
    """Read tasks separated by blank lines from a UTF-8 text file."""
    tasks: List[str] = []
    current_task: List[str] = []

    with open(task_file, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.rstrip()
            if not line:
                if current_task:
                    tasks.append("\n".join(current_task))
                    current_task = []
            else:
                current_task.append(line)
        if current_task:
            tasks.append("\n".join(current_task))

    logging.getLogger(__name__).info("Read %d tasks from %s", len(tasks), task_file)
    return tasks


def _markdown_to_plain_text(md: str) -> str:
    """Convert normalized Markdown into clean plain text for `.txt` output files."""
    import re

    text = md or ""
    # Convert markdown links `[label](url)` -> `label (url)` (avoid double-printing bare URLs)
    text = re.sub(
        r"\[([^\]]+)\]\((https?://[^)]+)\)",
        lambda m: m.group(2) if m.group(1).strip() == m.group(2).strip() else f"{m.group(1)} ({m.group(2)})",
        text,
    )
    # Strip heading hashes `### Title` -> `Title`
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    # Strip bold/italic emphasis markers outside code fences
    parts = re.split(r"(```[\s\S]*?```)", text)
    for idx in range(0, len(parts), 2):
        seg = parts[idx]
        seg = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", seg)
        seg = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", seg)
        seg = re.sub(r"`([^`\n]+)`", r"\1", seg)
        parts[idx] = seg
    return "".join(parts).strip()


def write_results(output_file: str, results: List[dict]) -> None:
    """Write batch execution results formatted cleanly by file extension (.md, .json, or .txt)."""
    import json
    from .tui import extract_and_deduplicate_sources

    logger = logging.getLogger(__name__)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lower = output_file.lower()

    if lower.endswith(".json"):
        cleaned_results = []
        for r in results:
            clean_body, merged_sources = extract_and_deduplicate_sources(
                r.get("answer", ""), r.get("sources", [])
            )
            cleaned_results.append(
                {
                    **r,
                    "answer": clean_body or r.get("answer", ""),
                    "sources": merged_sources,
                }
            )
        payload = {
            "generated_at": generated_at,
            "total_tasks": len(cleaned_results),
            "results": cleaned_results,
        }
        with open(output_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        logger.info("Results written to: %s", output_file)
        return

    if lower.endswith(".md"):
        with open(output_file, "w", encoding="utf-8") as f:
            f.write("# Web Research Agent Results\n\n")
            f.write(f"*Generated: {generated_at} · {len(results)} task(s)*\n\n")
            for i, result in enumerate(results, 1):
                clean_body, merged_sources = extract_and_deduplicate_sources(
                    result.get("answer", ""), result.get("sources", [])
                )
                f.write("---\n\n")
                f.write(f"## Task {i}\n\n")
                for line in str(result.get("task", "")).splitlines():
                    f.write(f"> {line}\n")
                f.write("\n")
                f.write(f"{clean_body or result.get('answer', '')}\n\n")
                if result.get("error"):
                    f.write(f"> **Error:** {result['error']}\n\n")
                if merged_sources:
                    f.write("### Sources\n\n")
                    for idx_s, url in enumerate(merged_sources, 1):
                        f.write(f"{idx_s}. <{url}>\n")
                    f.write("\n")
                f.write(
                    f"*Execution time: {result.get('execution_time', 'N/A')}s · "
                    f"Tool steps: {result.get('num_steps', 'N/A')}*\n\n"
                )
        logger.info("Results written to: %s", output_file)
        return

    with open(output_file, "w", encoding="utf-8") as f:
        f.write("=" * 80 + "\n")
        f.write("WEB RESEARCH AGENT RESULTS\n")
        f.write(f"Generated: {generated_at}\n")
        f.write("=" * 80 + "\n\n")

        for i, result in enumerate(results, 1):
            clean_body, merged_sources = extract_and_deduplicate_sources(
                result.get("answer", ""), result.get("sources", [])
            )
            plain_answer = _markdown_to_plain_text(clean_body or result.get("answer", ""))
            f.write(f"TASK {i}\n")
            f.write("-" * 80 + "\n")
            f.write(f"{result['task']}\n\n")
            f.write("ANSWER:\n")
            f.write(f"{plain_answer}\n\n")
            if result.get("error"):
                f.write(f"ERROR: {result['error']}\n\n")
            if merged_sources:
                f.write("SOURCES:\n")
                for idx_s, url in enumerate(merged_sources, 1):
                    f.write(f"  [{idx_s}] {url}\n")
                f.write("\n")
            f.write(
                f"Execution time: {result.get('execution_time', 'N/A')}s | "
                f"Tool steps: {result.get('num_steps', 'N/A')}\n"
            )
            f.write("=" * 80 + "\n\n")

    logger.info("Results written to: %s", output_file)


def build_tool_manager(
    cfg: Config,
    allow_code: Optional[bool] = None,
    code_approval_callback: Optional[Callable[[str], bool]] = None,
) -> ToolManager:
    """Build a ToolManager wired with configured timeouts, output limits, and safety flags."""
    use_code = cfg.allow_code_execution if allow_code is None else allow_code

    tool_manager = ToolManager()
    tool_manager.register_tool(ThinkTool())
    tool_manager.register_tool(
        SearchTool(
            api_key=cfg.serper_api_key or "",
            timeout=cfg.web_request_timeout,
        )
    )
    tool_manager.register_tool(
        ScrapeTool(
            timeout=cfg.web_request_timeout,
            max_length=cfg.max_tool_output_length,
        )
    )
    if playwright_available():
        tool_manager.register_tool(
            BrowserScrapeTool(
                timeout_ms=cfg.web_request_timeout * 1000,
                max_length=cfg.max_tool_output_length,
            )
        )
    if pdf_available():
        tool_manager.register_tool(
            PDFExtractTool(
                timeout=cfg.web_request_timeout,
                max_length=cfg.max_tool_output_length,
            )
        )
    tool_manager.register_tool(
        TabularDataTool(
            timeout=cfg.web_request_timeout,
            max_length=cfg.max_tool_output_length,
        )
    )
    if use_code or code_approval_callback is not None:
        tool_manager.register_tool(
            CodeExecutorTool(
                timeout=cfg.code_execution_timeout,
                max_output_length=cfg.max_tool_output_length,
                approval_callback=None if use_code else code_approval_callback,
            )
        )
    tool_manager.register_tool(
        FileOpsTool(max_read_length=cfg.max_tool_output_length)
    )
    return tool_manager


def build_llm_chain(
    cfg: Config,
    switch_callback: Optional[Callable[[str, str], None]] = None,
    warn_callback: Optional[Callable[[str], None]] = None,
) -> ModelFallbackChain:
    """
    Build a ModelFallbackChain from configured provider credentials.

    Chain order:
      1. Gemini (primary — always present)
      2. Groq / llama-3.3-70b-versatile (if GROQ_API_KEY set)
      3. OpenRouter / llama-3.3-70b-instruct:free (if OPENROUTER_API_KEY set)
      4. Ollama local (if OLLAMA_BASE_URL set)
    """
    interfaces = []

    gemini = LLMInterface(
        api_key=cfg.gemini_api_key or "",
        model_name=cfg.model_name,
        temperature=cfg.temperature,
    )
    gemini.provider_name = f"Gemini ({cfg.model_name})"
    interfaces.append(gemini)

    has_optional_keys = any(
        [cfg.groq_api_key, cfg.openrouter_api_key, cfg.ollama_base_url]
    )
    if not openai_available() and has_optional_keys and warn_callback:
        warn_callback(
            "Groq/OpenRouter/Ollama keys are configured, but the 'openai' package "
            'is not installed. Install with: pip install "web-research-agent[providers]"'
        )

    if openai_available():
        if cfg.groq_api_key:
            base_url, _, model = PROVIDERS["groq"]
            interfaces.append(
                OpenAICompatibleLLMInterface(
                    api_key=cfg.groq_api_key,
                    model_name=model,
                    base_url=base_url,
                    provider_name=f"Groq ({model})",
                    temperature=cfg.temperature,
                )
            )
        if cfg.openrouter_api_key:
            base_url, _, model = PROVIDERS["openrouter"]
            interfaces.append(
                OpenAICompatibleLLMInterface(
                    api_key=cfg.openrouter_api_key,
                    model_name=model,
                    base_url=base_url,
                    provider_name=f"OpenRouter ({model})",
                    temperature=cfg.temperature,
                )
            )
        if cfg.ollama_base_url:
            _, _, model = PROVIDERS["ollama"]
            interfaces.append(
                OpenAICompatibleLLMInterface(
                    api_key="ollama",
                    model_name=model,
                    base_url=cfg.ollama_base_url,
                    provider_name=f"Ollama ({model})",
                    temperature=cfg.temperature,
                )
            )

    return ModelFallbackChain(interfaces=interfaces, switch_callback=switch_callback)


def _configure_package_loggers(cfg: Config, verbose: bool) -> None:
    level = logging.DEBUG if verbose else getattr(logging, cfg.log_level, logging.WARNING)
    for mod in ("webresearch.agent", "webresearch.llm", "webresearch.llm_chain", "webresearch.tools"):
        logging.getLogger(mod).setLevel(level)


def initialize_agent(
    verbose: bool = False,
    allow_code: Optional[bool] = None,
    switch_callback: Optional[Callable[[str, str], None]] = None,
    warn_callback: Optional[Callable[[str], None]] = None,
    cfg: Optional[Config] = None,
    code_approval_callback: Optional[Callable[[str], bool]] = None,
) -> ReActAgent:
    """
    Initialize the sequential ReAct agent with LLM fallback chain and configured tools.

    Args:
        verbose: Enable debug logging on package loggers.
        allow_code: Enable local subprocess CodeExecutorTool (defaults to ALLOW_CODE_EXECUTION).
        switch_callback: Optional callback(from_provider, to_provider) on fallback switch.
        warn_callback: Optional callback(warning_msg) if optional provider deps are missing.
        cfg: Optional Config override.

    Raises:
        ValueError: If required GEMINI_API_KEY or SERPER_API_KEY credentials are missing.
    """
    active_cfg = cfg or Config()
    _configure_package_loggers(active_cfg, verbose)
    active_cfg.validate()

    return ReActAgent(
        llm=build_llm_chain(
            active_cfg,
            switch_callback=switch_callback,
            warn_callback=warn_callback,
        ),
        tool_manager=build_tool_manager(
            active_cfg,
            allow_code=allow_code,
            code_approval_callback=code_approval_callback,
        ),
        max_iterations=active_cfg.max_iterations,
        max_tool_output_length=active_cfg.max_tool_output_length,
    )


def initialize_parallel_agent(
    verbose: bool = False,
    allow_code: Optional[bool] = None,
    switch_callback: Optional[Callable[[str, str], None]] = None,
    warn_callback: Optional[Callable[[str], None]] = None,
    cfg: Optional[Config] = None,
    code_approval_callback: Optional[Callable[[str], bool]] = None,
) -> ParallelResearchAgent:
    """Initialize the parallel fan-out research agent with LLM fallback chain and configured tools."""
    active_cfg = cfg or Config()
    _configure_package_loggers(active_cfg, verbose)
    active_cfg.validate()

    return ParallelResearchAgent(
        llm=build_llm_chain(
            active_cfg,
            switch_callback=switch_callback,
            warn_callback=warn_callback,
        ),
        tool_manager=build_tool_manager(
            active_cfg,
            allow_code=allow_code,
            code_approval_callback=code_approval_callback,
        ),
        sub_iterations=active_cfg.sub_iterations,
        max_tool_output_length=active_cfg.max_tool_output_length,
    )


def main() -> None:
    """Batch CLI entry point (`python -m webresearch.main tasks.txt`)."""
    parser = argparse.ArgumentParser(
        description="Web Research Agent - Run batch tasks using ReAct methodology"
    )
    parser.add_argument(
        "task_file",
        help="Path to file containing tasks (separated by blank lines)",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="results.txt",
        help="Output file for results (default: results.txt)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )
    parser.add_argument(
        "--allow-code",
        action="store_true",
        help="Enable the execute_code Python subprocess tool (opt-in)",
    )

    args = parser.parse_args()
    setup_logging(args.verbose)
    logger = logging.getLogger(__name__)

    try:
        tasks = read_tasks(args.task_file)
    except FileNotFoundError:
        logger.error("Task file not found: %s", args.task_file)
        sys.exit(1)
    except Exception as exc:
        logger.error("Error reading task file: %s", exc)
        sys.exit(1)

    if not tasks:
        logger.error("No tasks found in task file")
        sys.exit(1)

    try:
        agent = initialize_agent(
            verbose=args.verbose,
            allow_code=True if args.allow_code else None,
        )
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    results = []
    for i, task in enumerate(tasks, 1):
        logger.info("PROCESSING TASK %d/%d: %s...", i, len(tasks), task[:100])
        start_time = datetime.now()
        try:
            answer = agent.run(task)
            execution_time = (datetime.now() - start_time).total_seconds()
            trace = agent.get_execution_trace()
            result = {
                "task": task,
                "answer": answer,
                "execution_time": round(execution_time, 2),
                "num_steps": len(trace),
                "trace": trace,
            }
        except Exception as exc:
            logger.error("Error processing task: %s", exc, exc_info=True)
            answer = "Error occurred during processing"
            result = {
                "task": task,
                "answer": answer,
                "error": str(exc),
                "execution_time": round((datetime.now() - start_time).total_seconds(), 2),
                "num_steps": 0,
            }

        results.append(result)
        print("\n" + "=" * 80)
        print(f"TASK {i} ANSWER:")
        print("=" * 80)
        print(answer)
        print("=" * 80 + "\n")

    write_results(args.output, results)


if __name__ == "__main__":
    main()
