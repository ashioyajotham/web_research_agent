"""
Adaptive parallel research agent (v3.0).

Implements an iterative Orchestrator–Workers–Evaluator architecture:
  1. Decompose  — Breaks the query into independent initial sub-investigations
  2. Research   — Concurrent ReAct workers sharing a thread-safe URL/search cache
  3. Evaluate   — Checks Round-1 findings for unanswered multi-hop dependencies,
                  failures, or conflicts, spawning targeted `FOLLOWUP:` workers if needed
  4. Synthesize — Produces a grounded final report integrating all rounds and sources
"""

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

from .agent import ReActAgent
from .llm import LLMInterface
from .tools import ToolManager

logger = logging.getLogger(__name__)


class ParallelResearchAgent:
    """
    Adaptive Deep Research agent with concurrent workers, shared tool cache,
    and an Evaluator follow-up pass for multi-hop gap resolution.
    """

    def __init__(
        self,
        llm: LLMInterface,
        tool_manager: ToolManager,
        max_sub_queries: int = 4,
        sub_iterations: int = 10,
        max_workers: int = 3,
        max_rounds: int = 2,
        max_tool_output_length: int = 8000,
    ):
        self.llm = llm
        self.tool_manager = tool_manager
        self.max_sub_queries = max_sub_queries
        self.sub_iterations = sub_iterations
        self.max_workers = max_workers
        self.max_rounds = max(1, max_rounds)
        self.max_tool_output_length = max_tool_output_length
        self._sub_results: List[Tuple[str, str]] = []
        self._worker_traces: List[Dict[str, Any]] = []
        self._active_shared_cache: Optional[Dict[str, str]] = None
        self._active_cache_lock: Optional[threading.Lock] = None

    def run(
        self,
        task: str,
        sub_status_callback: Optional[Callable] = None,
        context: str = "",
    ) -> str:
        """
        Run adaptive parallel deep research on `task`.

        Args:
            task: The research question.
            sub_status_callback: Optional callable(idx, state, question=None, error=None).
            context: Optional prior session context passed only to final synthesis.
        """
        logger.info("ParallelResearchAgent starting: %s", task[:80])
        self._sub_results = []
        self._worker_traces = []

        self._active_shared_cache = {}
        self._active_cache_lock = threading.Lock()
        trace_lock = threading.Lock()

        # ── Round 1: Initial decomposition & parallel fan-out ────────────────
        round1_questions = self._decompose(task)
        seen_questions = {q.strip().lower() for q in round1_questions}
        logger.info("Round 1 decomposed into %d sub-questions", len(round1_questions))

        ordered = self._execute_batch(
            questions=round1_questions,
            start_idx=0,
            trace_lock=trace_lock,
            sub_status_callback=sub_status_callback,
        )

        # ── Round 2+: Evaluator gap-check for multi-hop / unresolved facets ──
        current_round = 1
        while current_round < self.max_rounds and len(ordered) >= 1:
            follow_ups = self._evaluate_gaps(task, ordered, seen_questions)
            if not follow_ups:
                break
            current_round += 1
            logger.info(
                "Round %d Evaluator spawned %d follow-up sub-queries",
                current_round,
                len(follow_ups),
            )
            for fq in follow_ups:
                seen_questions.add(fq.strip().lower())

            more = self._execute_batch(
                questions=follow_ups,
                start_idx=len(ordered),
                trace_lock=trace_lock,
                sub_status_callback=sub_status_callback,
            )
            ordered.extend(more)

        self._sub_results = ordered
        logger.info("Synthesizing %d sub-investigation results", len(ordered))
        return self._synthesize(task, ordered, context=context)

    def _execute_batch(
        self,
        questions: List[str],
        start_idx: int,
        trace_lock: threading.Lock,
        sub_status_callback: Optional[Callable],
    ) -> List[Tuple[str, str]]:
        if sub_status_callback:
            for offset, q in enumerate(questions):
                sub_status_callback(start_idx + offset, "pending", q)

        results: Dict[int, Tuple[str, str]] = {}
        collected_traces: Dict[int, List[Dict[str, Any]]] = {}

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            future_to_local = {
                pool.submit(
                    self._research_sub_question,
                    q,
                    start_idx + offset,
                    sub_status_callback,
                ): offset
                for offset, q in enumerate(questions)
            }

            for future in as_completed(future_to_local):
                offset = future_to_local[future]
                global_idx = start_idx + offset
                q = questions[offset]
                try:
                    outcome = future.result()
                    if isinstance(outcome, tuple) and len(outcome) == 2:
                        answer, trace = outcome
                    else:
                        answer, trace = str(outcome), []
                    results[offset] = (q, answer)
                    collected_traces[offset] = trace
                    if sub_status_callback:
                        sub_status_callback(global_idx, "done")
                except Exception as e:
                    logger.error("Sub-query %d failed: %s", global_idx, e)
                    results[offset] = (q, f"Research failed: {e}")
                    collected_traces[offset] = []
                    if sub_status_callback:
                        try:
                            sub_status_callback(global_idx, "error", error=str(e))
                        except TypeError:
                            sub_status_callback(global_idx, "error")

        with trace_lock:
            for offset in range(len(questions)):
                for step in collected_traces.get(offset, []):
                    enriched = dict(step)
                    enriched["sub_query"] = start_idx + offset + 1
                    enriched["sub_question"] = questions[offset]
                    self._worker_traces.append(enriched)

        return [results[i] for i in range(len(questions))]

    def _decompose(self, task: str) -> List[str]:
        """Ask the LLM to break the task into focused initial sub-questions."""
        prompt = (
            f"You are a research planner. Break the following question into 2 to "
            f"{self.max_sub_queries} focused sub-questions that together would "
            f"answer the original question comprehensively.\n\n"
            f"RESEARCH QUESTION: {task}\n\n"
            f"DECOMPOSITION RULES:\n"
            f"1. Group by distinct subjects, primary sources, or independent facets — keep attributes "
            f"that live inside the same primary document together rather than splitting them across "
            f"separate workers. Use only as many sub-questions as there are genuinely independent tracks.\n"
            f"2. If the question has sequential multi-hop dependencies (where hop 2 depends on an entity "
            f"not yet known), focus Round 1 on discovering and verifying the primary entities/events first.\n"
            f"3. Every sub-question must be self-contained. Output ONLY a numbered list, one per line.\n"
            f"SUB-QUESTIONS:"
        )
        try:
            response = self.llm.generate(prompt)
            sub_questions = []
            for line in response.strip().splitlines():
                m = re.match(r"^\d+[.)]\s*(.+)", line.strip())
                if m:
                    sub_questions.append(m.group(1).strip())
            if len(sub_questions) >= 2:
                return sub_questions[: self.max_sub_queries]
        except Exception as e:
            logger.warning("Decomposition failed: %s, using original query", e)
        return [task]

    def _evaluate_gaps(
        self,
        task: str,
        current_results: List[Tuple[str, str]],
        seen_questions: set,
    ) -> List[str]:
        """
        Inspect Round-1 findings to determine whether targeted follow-up queries
        are required (e.g. Hop-2 entity attribute lookup or failed sub-query recovery).
        """
        summaries = []
        for i, (q, a) in enumerate(current_results, 1):
            summaries.append(f"[{i}] Q: {q}\n    Finding: {a[:1200]}")

        prompt = (
            "You are a research evaluator checking whether parallel findings fully answer "
            "the original research question, or if 1–2 targeted follow-up lookups are needed "
            "(for example, when Round 1 uncovered an intermediate entity that requires a "
            "downstream lookup, or when a sub-query failed or left a constraint unverified).\n\n"
            f"ORIGINAL QUESTION: {task}\n\n"
            "FINDINGS SO FAR:\n"
            + "\n\n".join(summaries)
            + "\n\nIf the findings are already sufficient to answer the original question, "
            "output strictly: SATISFIED\n"
            "Otherwise, output at most 2 self-contained follow-up queries, each prefixed on its "
            "own line with `FOLLOWUP: `."
        )

        try:
            response = self.llm.generate(prompt)
            if not response or "SATISFIED" in response.upper():
                return []
            follow_ups: List[str] = []
            for line in response.strip().splitlines():
                m = re.match(r"^FOLLOWUP:\s*(.+)", line.strip(), flags=re.IGNORECASE)
                if m:
                    candidate = m.group(1).strip()
                    if candidate and candidate.lower() not in seen_questions:
                        follow_ups.append(candidate)
            return follow_ups[:2]
        except Exception as e:
            logger.warning("Gap evaluation skipped due to error: %s", e)
            return []

    def _research_sub_question(
        self,
        question: str,
        idx: int,
        sub_status_callback: Optional[Callable] = None,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Run a ReAct worker for a single sub-question and return (answer, trace)."""
        if sub_status_callback:
            sub_status_callback(idx, "running")

        mini_agent = ReActAgent(
            llm=self.llm,
            tool_manager=self.tool_manager,
            max_iterations=self.sub_iterations,
            max_tool_output_length=self.max_tool_output_length,
            shared_cache=self._active_shared_cache,
            cache_lock=self._active_cache_lock,
        )
        answer = mini_agent.run(question)
        return answer, mini_agent.get_execution_trace()

    def _synthesize(
        self,
        task: str,
        sub_results: List[Tuple[str, str]],
        context: str = "",
    ) -> str:
        """Combine all sub-results across rounds into a comprehensive final answer."""
        parts = [
            f"You are a research synthesizer. Below are results from "
            f"{len(sub_results)} investigations into a research question.\n",
            f"ORIGINAL QUESTION: {task}\n",
        ]
        if context:
            parts.append(
                "SESSION CONTEXT (prior research in this session — reference "
                f"only if directly relevant to the question above):\n{context}\n"
            )
        parts.append("SUB-INVESTIGATION RESULTS:")
        for i, (q, a) in enumerate(sub_results, 1):
            preview = a[:4000] + ("…" if len(a) > 4000 else "")
            parts.append(f"\n--- Sub-query {i}: {q} ---\n{preview}")

        parts.append(
            f"\n\nUsing all the above research, write a comprehensive, "
            f"well-structured Markdown answer to: {task}\n"
            f"- Integrate findings across sub-queries (use a clean Markdown table when comparing metrics across entities) and note any methodological differences.\n"
            f"- Use plain Unicode symbols (`H₂O`, `m²`, `°C`, `±`, `×`, `→`) — NEVER use LaTeX math (`$...$` or `\\text{{...}}`).\n"
            f"- Do NOT append a trailing `### Sources` or `### References` section at the bottom (the CLI renders a verified Sources footer automatically)."
        )

        try:
            return self.llm.generate("\n".join(parts))
        except Exception as e:
            fallback = [f"[Synthesis failed: {e}]\n\nResearch findings:\n"]
            for i, (q, a) in enumerate(sub_results, 1):
                fallback.append(f"\n## {i}. {q}\n{a[:1000]}")
            return "\n".join(fallback)

    def get_execution_trace(self) -> List[Dict[str, Any]]:
        """
        Return combined worker tool steps (so citation extraction and trace logs
        capture actual visited URLs) or sub-query summaries if workers were mocked.
        """
        if self._worker_traces:
            return list(self._worker_traces)
        return [
            {
                "sub_query": i + 1,
                "question": q,
                "answer_preview": a[:200],
            }
            for i, (q, a) in enumerate(self._sub_results)
        ]
