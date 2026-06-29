"""
OrchestratorAgent implementation.
Decomposes a query into subtasks via structured outputs and coordinates specialists concurrently.
"""

import re
import asyncio
import json
import logging
from typing import List, Dict, Any, Optional, Callable

from .base import BaseAgent
from middleware.safety import SafetyMiddleware

logger = logging.getLogger(__name__)

SUBTASK_SCHEMA = {
    "type": "object",
    "properties": {
        "subtasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "type": {"type": "string", "enum": ["web_search", "image_analysis"]},
                    "query": {"type": "string"},
                    "rationale": {"type": "string"},
                    "target_url": {"type": "string"}
                },
                "required": ["id", "type", "query", "rationale"],
                "additionalProperties": False
            }
        }
    },
    "required": ["subtasks"],
    "additionalProperties": False
}


class OrchestratorAgent(BaseAgent):
    """
    Orchestrator agent using Cerebras to decompose queries and coordinate sub-agents concurrently.
    """

    def __init__(
        self,
        api_key: str,
        safety_middleware: SafetyMiddleware,
        model_name: Optional[str] = None,
    ):
        super().__init__(api_key, model_name)
        self.safety = safety_middleware
        self.web_search_agent = None
        self.image_analyst_agent = None
        self.synthesis_agent = None
        # Metric tracking
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.latest_tps = 0.0

    def register_specialists(self, web_search, image_analyst, synthesis):
        self.web_search_agent = web_search
        self.image_analyst_agent = image_analyst
        self.synthesis_agent = synthesis

    async def decompose(self, query: str) -> List[Dict[str, Any]]:
        """Decompose query into structured subtasks."""
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a research planner. Break down the user research query into up to 3 focused, self-contained subtasks. "
                    "Determine if each subtask requires standard 'web_search' or multimodal visual 'image_analysis'. "
                    "If the query involves extracting data from screenshots, charts, figures, local images, or visual pages, "
                    "route it to 'image_analysis', populate the 'target_url' property with the target URL or local file path, and "
                    "describe what to extract in the query string."
                )
            },
            {
                "role": "user",
                "content": f"Decompose this query: {query}"
            }
        ]

        response = await self.complete(messages, schema=SUBTASK_SCHEMA)
        self.total_prompt_tokens += response.prompt_tokens
        self.total_completion_tokens += response.completion_tokens
        self.latest_tps = response.tokens_per_sec

        try:
            data = json.loads(response.text)
            return data.get("subtasks", [])
        except Exception as e:
            logger.error(f"Failed to parse orchestrator structured output: {e}, text: {response.text}")
            # Fallback to single web search subtask
            return [{
                "id": "task1",
                "type": "web_search",
                "query": query,
                "rationale": "Fallback decomposition due to schema parsing error."
            }]

    async def dispatch(self, subtask: Dict[str, Any], progress_callback: Optional[Callable] = None) -> str:
        """Run a single subtask by routing to the appropriate agent."""
        subtask_id = subtask.get("id", "subtask")
        subtask_type = subtask.get("type", "web_search")
        query = subtask.get("query", "")

        if progress_callback:
            progress_callback(subtask_id, "running", f"Routing {subtask_id} to {subtask_type}...")

        try:
            if subtask_type == "image_analysis":
                # Extract URL or local path from structured field, falling back to regex
                url = subtask.get("target_url") or subtask.get("url")
                if not url:
                    # Match standard URL or file path/relative path with common file extensions
                    url_match = re.search(r"https?://[^\s]+|[^\s]+\.(?:png|jpg|jpeg|webp|gif|pdf|html|xls|xlsx)", query)
                    if url_match:
                        url = url_match.group(0)
                        
                if url:
                    # Clean up query/question
                    question = query.replace(url, "").strip() if url in query else query
                    if not question:
                        question = f"Analyze the contents: {url}"
                    
                    if self.image_analyst_agent:
                        result = await self.image_analyst_agent.analyse(
                            url, question, subtask_id=subtask_id, progress_callback=progress_callback
                        )
                    else:
                        result = "Error: Image Analyst Agent is not registered."
                else:
                    # Fallback to web search if no URL or path was found
                    logger.warning(f"Image analysis requested but no URL/path found: {query}. Falling back to web search.")
                    if self.web_search_agent:
                        result = await self.web_search_agent.run_query(query, subtask_id, progress_callback)
                    else:
                        result = "Error: Web Search Agent is not registered."
            else:
                # Web search ReAct loop
                if self.web_search_agent:
                    result = await self.web_search_agent.run_query(query, subtask_id, progress_callback)
                else:
                    result = "Error: Web Search Agent is not registered."

            if progress_callback:
                progress_callback(subtask_id, "done", f"Done: {subtask_id}")
            return result

        except Exception as e:
            logger.error(f"Error executing subtask {subtask_id}: {e}", exc_info=True)
            if progress_callback:
                progress_callback(subtask_id, "error", f"Error: {e}")
            return f"Error executing subtask: {e}"

    async def run(self, query: str, progress_callback: Optional[Callable] = None) -> str:
        """
        Main runner: Pre-flight checks -> Decompose -> fanout concurrently -> Synthesize -> Post-flight checks.
        """
        # 1. Pre-flight check
        ok, reason = await self.safety.pre(query)
        if not ok:
            return f"[BLOCKED] Pre-flight security check failed:\n{reason}"

        # 2. Decompose
        if progress_callback:
            progress_callback("orchestrator", "running", "Decomposing query...")
        
        subtasks = await self.decompose(query)
        
        if progress_callback:
            progress_callback("orchestrator", "decomposed", subtasks)

        # 3. Fan out concurrently via asyncio.gather
        tasks = [self.dispatch(subtask, progress_callback) for subtask in subtasks]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Handle exceptions in gathered results
        formatted_results = []
        for r in results:
            if isinstance(r, Exception):
                formatted_results.append(f"Subtask failed with exception: {r}")
            else:
                formatted_results.append(r)

        # 4. Synthesize
        if progress_callback:
            progress_callback("synthesis", "running", "Synthesizing final report...")
        
        if self.synthesis_agent:
            synthesis = await self.synthesis_agent.synthesize(query, subtasks, formatted_results)
        else:
            synthesis = f"Synthesis Agent not available. Raw results:\n\n" + "\n\n".join(formatted_results)

        # Add orchestrator metrics to overall agent usage
        if self.synthesis_agent:
            self.total_prompt_tokens += self.synthesis_agent.total_prompt_tokens
            self.total_completion_tokens += self.synthesis_agent.total_completion_tokens
            self.latest_tps = self.synthesis_agent.latest_tps

        # 5. Post-flight check
        post_ok, post_reason = await self.safety.post(synthesis)
        if not post_ok:
            return f"[BLOCKED] Post-flight security check failed:\n{post_reason}"
        elif post_reason:
            # It's a warning, prefix the report with the warning
            return f"{post_reason}\n\n{synthesis}"

        return synthesis
