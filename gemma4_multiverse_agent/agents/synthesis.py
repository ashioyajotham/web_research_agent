"""
SynthesisAgent implementation.
Combines research findings from multiple specialist tasks into a final cohesive report.
"""

import logging
from typing import List, Dict, Any, Optional

from .base import BaseAgent

logger = logging.getLogger(__name__)


class SynthesisAgent(BaseAgent):
    """
    Synthesis Agent responsible for compiling a cohesive, unified report
    from fanned-out subtask findings.
    """

    def __init__(self, api_key: str, model_name: Optional[str] = None):
        super().__init__(api_key, model_name)
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.latest_tps = 0.0

    async def synthesize(
        self,
        query: str,
        subtasks: List[Dict[str, Any]],
        results: List[str]
    ) -> str:
        """
        Ask Cerebras to compile findings from all subtasks.
        """
        logger.info("SynthesisAgent compiling final report...")

        parts = [
            "You are a research synthesis specialist. Below are results from parallel investigations "
            "into different aspects of a research question. Your goal is to combine them into a single, cohesive report.\n",
            f"ORIGINAL RESEARCH QUESTION: {query}\n",
            "SUB-INVESTIGATION FINDINGS:"
        ]

        for i, (subtask, result) in enumerate(zip(subtasks, results), 1):
            sub_q = subtask.get("query", "N/A")
            sub_type = subtask.get("type", "web_search")
            parts.append(f"\n--- Sub-task {i} ({sub_type}): {sub_q} ---\n{result}\n")

        parts.append(
            f"\nUsing all the findings above, write a comprehensive, well-structured, professional final answer in Markdown "
            f"addressing the original question: {query}\n"
            f"Requirements:\n"
            f"- Integrate all factual findings.\n"
            f"- Identify and address any contradictions or discrepancies in findings.\n"
            f"- Retain and cite all verifiable URL sources and primary references.\n"
            f"- Be factual, objective, and precise.\n"
            f"- Do NOT use LaTeX math delimiters (like $...$ or $$...$$) for chemical formulas or numbers. Write them in plain text (e.g. CO2, CO2e, or % symbol) to ensure they render cleanly in console panels.\n"
            f"- Keep tables extremely simple. Use bullet lists instead of tables if columns contain long text descriptions, to prevent text squeezing on narrow console screens.\n"
            f"FINAL REPORT (in Markdown):"
        )

        prompt = "\n".join(parts)
        messages = [{"role": "user", "content": prompt}]

        response = await self.complete(messages)
        self.total_prompt_tokens += response.prompt_tokens
        self.total_completion_tokens += response.completion_tokens
        self.latest_tps = response.tokens_per_sec

        return response.text
