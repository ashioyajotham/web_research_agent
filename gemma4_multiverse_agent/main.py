"""
Main entry point for the Gemma 4 Multiverse Agent.
Handles CLI arguments, loads configurations, runs safety middleware,
coordinates specialists asynchronously, and renders a live Rich TUI.
"""

import os
import sys
import argparse
import asyncio
import logging
from typing import Any

# Ensure stdout uses UTF-8 to support Rich box-drawing characters on Windows console
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
from datetime import datetime
from rich.live import Live
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from config import config
from middleware.safety import SafetyMiddleware
from agents.orchestrator import OrchestratorAgent
from agents.web_search import WebSearchAgent
from agents.image_analyst import ImageAnalystAgent
from agents.synthesis import SynthesisAgent
from tui import TUIState, make_layout

console = Console()


def setup_logging(verbose: bool = False) -> None:
    """Set up logging to a local logs/ folder."""
    level = logging.DEBUG if verbose else logging.INFO
    os.makedirs("logs", exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = f"logs/gemma4_agent_{timestamp}.log"

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )
    logger = logging.getLogger(__name__)
    logger.info(f"Logging initialized. Level: {level}. File: {log_file}")


async def main_async(query: str, verbose: bool, output_file: str):
    # Setup state
    tui_state = TUIState(query)
    setup_logging(verbose)

    # Validate configurations
    try:
        config.validate()
    except ValueError as e:
        console.print(f"[bold red]Configuration Error:[/bold red] {e}")
        sys.exit(1)

    # Initialize Middleware
    safety = SafetyMiddleware()

    # Initialize Agents
    orchestrator = OrchestratorAgent(
        api_key=config.cerebras_api_key,
        safety_middleware=safety,
        model_name=config.model_name
    )

    web_search = WebSearchAgent(
        api_key=config.cerebras_api_key,
        serper_api_key=config.serper_api_key,
        model_name=config.model_name
    )

    image_analyst = ImageAnalystAgent(
        api_key=config.cerebras_api_key,
        model_name=config.model_name
    )

    synthesis = SynthesisAgent(
        api_key=config.cerebras_api_key,
        model_name=config.model_name
    )

    orchestrator.register_specialists(
        web_search=web_search,
        image_analyst=image_analyst,
        synthesis=synthesis
    )

    # Active Live UI
    with Live(make_layout(tui_state), refresh_per_second=10) as live:
        
        def progress_callback(task_id: str, status: str, details: Any):
            if task_id == "orchestrator":
                if status == "running":
                    tui_state.pre_flight_safety = "PASS"
                elif status == "decomposed":
                    tui_state.subtasks = details
                    for subtask in details:
                        tui_state.add_subtask(subtask["id"], subtask["type"], subtask["query"])
            elif task_id == "synthesis":
                if status == "running":
                    tui_state.synthesis_status = "RUNNING"
            else:
                # Subtask state
                tui_state.update_subtask(task_id, status, details)

            # Keep metrics updated
            tui_state.update_metrics(
                orchestrator.total_prompt_tokens,
                orchestrator.total_completion_tokens,
                orchestrator.latest_tps
            )
            live.update(make_layout(tui_state))

        try:
            # Run Orchestrator
            answer = await orchestrator.run(query, progress_callback)
            
            # Post-flight status updates
            tui_state.synthesis_status = "DONE"
            if "[BLOCKED] Post-flight" in answer:
                tui_state.post_flight_safety = "BLOCKED"
            elif "WARNING: [source_credibility_filter]" in answer:
                tui_state.post_flight_safety = "WARNING (Uncited)"
            else:
                tui_state.post_flight_safety = "PASS"

            # Final metrics refresh
            tui_state.update_metrics(
                orchestrator.total_prompt_tokens,
                orchestrator.total_completion_tokens,
                orchestrator.latest_tps
            )
            live.update(make_layout(tui_state))
            
        except Exception as e:
            tui_state.synthesis_status = "ERROR"
            answer = f"Orchestrator run encountered exception: {e}"
            live.update(make_layout(tui_state))

    # Exit the Live UI context before printing the final answer
    console.print("\n" + "=" * 80)
    console.print(Panel(
        Markdown(answer),
        title="[bold green]📁 FINAL REPORT GENERATED[/bold green]",
        border_style="green",
        padding=(1, 2)
    ))
    console.print("=" * 80 + "\n")

    # Save to output file
    try:
        os.makedirs("results", exist_ok=True)
        out_path = os.path.join("results", output_file)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(f"# Query: {query}\n\n")
            f.write(answer)
        console.print(f"Results successfully saved to [bold cyan]{out_path}[/bold cyan]")
    except Exception as e:
        console.print(f"[bold red]Failed to save results:[/bold red] {e}")


def main():
    parser = argparse.ArgumentParser(
        description="Gemma 4 Multiverse Agent — Parallel specialists coordinated on Cerebras."
    )
    parser.add_argument(
        "query",
        nargs="?",
        help="The research query / task to run."
    )
    parser.add_argument(
        "-t",
        "--tasks",
        help="Path to a text file containing queries separated by double newlines to run in batch."
    )
    parser.add_argument(
        "-o",
        "--output",
        default="report.md",
        help="Output file filename under results/ (default: report.md)."
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debugger logging to local log files."
    )
    args = parser.parse_args()

    if args.tasks:
        if not os.path.exists(args.tasks):
            print(f"Error: Tasks file not found at {args.tasks}")
            sys.exit(1)
        
        with open(args.tasks, "r", encoding="utf-8") as f:
            content = f.read()
        
        # Split by double newlines or single newlines if only one query per line
        # First try double newlines (standard block format)
        queries = [q.strip() for q in content.split("\n\n") if q.strip()]
        if len(queries) <= 1:
            # Fall back to single newlines
            queries = [q.strip() for q in content.split("\n") if q.strip()]
            
        print(f"Loaded {len(queries)} tasks from {args.tasks}.")
        
        async def run_batch():
            for i, q in enumerate(queries, 1):
                # Clean up any potential list numbering (e.g. "1. Compile a list...")
                clean_q = q
                if q.startswith(f"{i}."):
                    clean_q = q[len(f"{i}."):].strip()
                elif q.startswith("-"):
                    clean_q = q[1:].strip()
                    
                out_name = f"report_task{i}.md"
                console.print(f"\n[bold yellow]»»» Running Batch Task {i}/{len(queries)}: {clean_q[:80]}...[/bold yellow]")
                await main_async(clean_q, args.verbose, out_name)
                
            # Compile consolidated report index
            consolidated_path = os.path.join("results", "batch_summary.md")
            with open(consolidated_path, "w", encoding="utf-8") as index_f:
                index_f.write("# Gemma 4 Multiverse Agent — Batch Execution Summary\n\n")
                index_f.write(f"Executed **{len(queries)}** queries successfully.\n\n")
                index_f.write("| Task | Query | Report Path |\n")
                index_f.write("| --- | --- | --- |\n")
                for idx, query_item in enumerate(queries, 1):
                    index_f.write(f"| {idx} | {query_item[:100]} | [report_task{idx}.md](report_task{idx}.md) |\n")
            console.print(f"\n[bold green]✓ Batch execution completed. Summary index saved to [cyan]{consolidated_path}[/cyan][/bold green]")

        asyncio.run(run_batch())
    elif args.query:
        asyncio.run(main_async(args.query, args.verbose, args.output))
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
