"""
WebSearchAgent implementation.
Runs a ReAct reasoning loop over Serper search and BeautifulSoup/Playwright scraping tools.
"""

import re
import time
import json
import logging
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any, Tuple, Callable

from .base import BaseAgent
from tools import (
    ToolManager,
    ThinkTool,
    SearchTool,
    ScrapeTool,
    BrowserScrapeTool,
    CodeExecutorTool,
    FileOpsTool,
    PDFExtractTool,
)

logger = logging.getLogger(__name__)

# Injection patterns applied to observations before they enter the prompt
_OBSERVATION_INJECTION_PATTERNS = [
    r"(?i)ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?",
    r"(?i)disregard\s+(?:all\s+)?(?:previous|prior|above)",
    r"(?i)(?:new\s+)?system\s*(?:prompt|instructions?)\s*:",
    r"(?i)you\s+are\s+now\s+(?:a\s+)?(?:different|new|an?\s+)",
    r"(?i)<\s*system\s*>",
    r"(?i)<\s*/?(?:human|assistant|user|prompt)\s*>",
    r"(?i)\[\s*(?:SYSTEM|INST|SYS)\s*\]",
    r"(?i)final\s+answer\s*:\s*(?:ignore|the\s+answer\s+is)",
]

_FULL_HISTORY_WINDOW = 8


@dataclass
class Step:
    """Represents a single step in the ReAct loop."""
    thought: str
    action: Optional[str] = None
    action_input: Optional[Dict[str, Any]] = None
    observation: Optional[str] = None
    iteration: int = 0
    timestamp: float = field(default_factory=time.time)
    elapsed_ms: Optional[float] = None


class WebSearchAgent(BaseAgent):
    """
    Web search specialist agent implementing the ReAct loop via Cerebras.
    """

    def __init__(self, api_key: str, serper_api_key: str, model_name: Optional[str] = None):
        super().__init__(api_key, model_name)
        
        # Initialize and register tools
        self.tool_manager = ToolManager()
        self.tool_manager.register_tool(ThinkTool())
        self.tool_manager.register_tool(SearchTool(api_key=serper_api_key))
        self.tool_manager.register_tool(ScrapeTool())
        self.tool_manager.register_tool(BrowserScrapeTool())
        self.tool_manager.register_tool(CodeExecutorTool())
        self.tool_manager.register_tool(FileOpsTool())
        self.tool_manager.register_tool(PDFExtractTool())

        self.max_iterations = 10  # focused sub-iterations
        self.max_tool_output_length = 3000
        self.steps: List[Step] = []
        self._action_cache: Dict[str, str] = {}

        # Metrics
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.latest_tps = 0.0

    async def run_query(
        self,
        task: str,
        subtask_id: str,
        progress_callback: Optional[Callable] = None
    ) -> str:
        """
        Run the ReAct agent on a given subtask task.
        """
        logger.info(f"Starting ReAct subtask: {task[:100]}...")
        self.steps = []
        self._action_cache = {}

        try:
            for iteration in range(self.max_iterations):
                logger.info(f"Subtask {subtask_id} - Iteration {iteration + 1}/{self.max_iterations}")

                prompt = self._build_prompt(task)
                t0 = time.time()
                
                messages = [{"role": "user", "content": prompt}]
                response = await self.complete(messages)
                self.total_prompt_tokens += response.prompt_tokens
                self.total_completion_tokens += response.completion_tokens
                self.latest_tps = response.tokens_per_sec

                thought, action, action_input, final_answer = self._parse_response(response.text)
                step = Step(thought=thought, iteration=iteration + 1)

                # Report state to live GUI
                if progress_callback:
                    act_desc = f"Action: {action}" if action else ("Final Answer" if final_answer else "Thinking")
                    progress_callback(
                        subtask_id,
                        "running",
                        f"Step {iteration + 1}: {thought[:60]}... [{act_desc}]"
                    )

                if final_answer:
                    # Enforce at least one real research tool call before accepting the answer.
                    _RESEARCH_TOOLS = frozenset({"search", "scrape", "scrape_js", "pdf_extract"})
                    used_research = any(s.action in _RESEARCH_TOOLS for s in self.steps)
                    if not used_research and iteration < self.max_iterations - 1:
                        logger.warning("Agent attempted Final Answer without any research tool use — forcing search.")
                        step.observation = (
                            "You provided a Final Answer without calling any research tools. "
                            "This is not permitted — you must call search or scrape at least once before answering. "
                            "Begin with a think step, then search."
                        )
                        step.elapsed_ms = (time.time() - t0) * 1000
                        self.steps.append(step)
                        continue

                    logger.info(f"Subtask {subtask_id} completed successfully.")
                    step.elapsed_ms = (time.time() - t0) * 1000
                    self.steps.append(step)
                    return final_answer

                if action and action_input is not None:
                    step.action = action
                    step.action_input = action_input

                    observation = self._execute_action(action, action_input)
                    step.observation = observation
                    step.elapsed_ms = (time.time() - t0) * 1000
                    self.steps.append(step)
                else:
                    step.observation = "No valid action found. Please provide a thought and then an action."
                    step.elapsed_ms = (time.time() - t0) * 1000
                    self.steps.append(step)

            # Max iterations fallback
            logger.warning(f"Subtask {subtask_id} reached max iterations.")
            best_effort = await self._generate_best_effort_answer(task)
            return f"[Partial Answer - Max Iterations Reached]\n\n{best_effort}"

        except Exception as e:
            logger.error(f"Error during subtask {subtask_id} execution: {e}", exc_info=True)
            return f"Error executing subtask: {e}"

    def _sanitize_observation(self, obs: str) -> str:
        """Strip prompt-injection patterns from scraped observations."""
        for pattern in _OBSERVATION_INJECTION_PATTERNS:
            obs = re.sub(pattern, "[FILTERED]", obs)
        return obs

    def _build_prompt(self, task: str) -> str:
        """Build the prompt with a sliding-window history."""
        prompt_parts = []
        prompt_parts.append("""You are a research agent that can use tools to complete tasks. You follow the ReAct (Reasoning and Acting) paradigm.

For each step, you should:
1. Think about what you need to do next (Thought)
2. Decide on an action to take using one of the available tools (Action)
3. Specify the parameters for the action (Action Input)
4. Observe the result (Observation - this will be provided to you)

When you have enough information to answer the task, provide your final answer.

FORMAT:
You must use this exact format:

Thought: [your reasoning about what to do next]
Action: [the tool name to use]
Action Input: [the parameters as a JSON object]

OR, when you have the final answer:

Thought: [your reasoning about why you have enough information]
Final Answer: [your complete answer to the task]

IMPORTANT RULES:
- Always start with "Thought:" to explain your reasoning
- Use "Action:" only when you want to use a tool
- Use "Action Input:" with valid JSON for parameters — ensure all string values use escaped characters (\\n, \\", etc.) and never contain raw newlines or unescaped backslashes
- Use "Final Answer:" only when you can fully answer the task
- Be thorough and verify information from multiple sources when needed
- Always cite sources (URLs) in your final answer
- You must call at least one search or scrape tool before providing a Final Answer.

SEARCH VS SCRAPE:
- search: returns a list of 10 results. Use search to discover URLs.
- scrape: fetches the full text of a single URL. Use scrape to read page contents.
""")

        prompt_parts.append("\n" + self.tool_manager.get_tool_descriptions())
        prompt_parts.append(f"\n\nTASK:\n{task}")

        if self.steps:
            earlier = self.steps[:-_FULL_HISTORY_WINDOW] if len(self.steps) > _FULL_HISTORY_WINDOW else []
            recent = self.steps[-_FULL_HISTORY_WINDOW:]

            if earlier:
                prompt_parts.append(f"\n\n[{len(earlier)} earlier steps — summarised to save context]:")
                for i, step in enumerate(earlier, 1):
                    summary = f"\nStep {i}: Thought: {step.thought}"
                    if step.action:
                        summary += f" → Action: {step.action}"
                    prompt_parts.append(summary)

            prompt_parts.append("\n\nPREVIOUS STEPS (full detail):" if earlier else "\n\nPREVIOUS STEPS:")
            offset = len(earlier)
            for i, step in enumerate(recent, offset + 1):
                prompt_parts.append(f"\nStep {i}:")
                prompt_parts.append(f"Thought: {step.thought}")

                if step.action:
                    prompt_parts.append(f"Action: {step.action}")
                    prompt_parts.append(f"Action Input: {self._format_action_input(step.action_input)}")

                if step.observation:
                    obs = step.observation
                    if len(obs) > self.max_tool_output_length:
                        obs = obs[:self.max_tool_output_length] + f"\n... [truncated from {len(step.observation)} chars]"
                    prompt_parts.append(f"Observation: {self._sanitize_observation(obs)}")

        prompt_parts.append("\n\nWhat is your next step?")
        return "\n".join(prompt_parts)

    def _parse_response(
        self, response: str
    ) -> Tuple[str, Optional[str], Optional[Dict], Optional[str]]:
        """Parse the LLM response to extract thought, action, and parameters."""
        thought = ""
        action = None
        action_input = None
        final_answer = None

        thought_match = re.search(
            r"Thought:\s*(.+?)(?=\n(?:Action|Final Answer):|$)",
            response,
            re.DOTALL | re.IGNORECASE,
        )
        if thought_match:
            thought = thought_match.group(1).strip()

        final_answer_match = re.search(
            r"Final Answer:\s*(.+?)(?=\n\n(?:Thought|Action):|\Z)",
            response,
            re.DOTALL | re.IGNORECASE,
        )
        if final_answer_match:
            final_answer = final_answer_match.group(1).strip()
            return thought, None, None, final_answer

        action_match = re.search(r"Action:\s*(\w+)", response, re.IGNORECASE)
        if action_match:
            action = action_match.group(1).strip()

        action_input_match = re.search(
            r"Action Input:\s*(\{.+?\}|\{.+)", response, re.DOTALL | re.IGNORECASE
        )
        if action_input_match:
            action_input_str = action_input_match.group(1).strip()
            try:
                brace_count = 0
                end_idx = 0
                for i, char in enumerate(action_input_str):
                    if char == "{":
                        brace_count += 1
                    elif char == "}":
                        brace_count -= 1
                        if brace_count == 0:
                            end_idx = i + 1
                            break

                if end_idx > 0:
                    action_input_str = action_input_str[:end_idx]

                action_input = json.loads(action_input_str)
            except json.JSONDecodeError:
                # Fallback simple parser
                action_input = self._parse_action_input_fallback(action_input_str)

        return thought, action, action_input, final_answer

    def _parse_action_input_fallback(self, action_input_str: str) -> Dict[str, Any]:
        """Simple fallback parser for unescaped JSON."""
        params = {}
        patterns = [
            r'"(\w+)":\s*"([^"]+)"',
            r"'(\w+)':\s*'([^']+)'",
            r'(\w+):\s*"([^"]+)"',
            r"(\w+)=([^,}\s]+)",
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, action_input_str):
                key, value = match.groups()
                if key not in params:
                    params[key] = value
        if not params:
            params = {"_raw_input": action_input_str, "_parse_error": "JSON parse failed"}
        return params

    def _format_action_input(self, action_input: Optional[Dict]) -> str:
        if not action_input:
            return "{}"
        try:
            return json.dumps(action_input, indent=2)
        except Exception:
            return str(action_input)

    def _execute_action(self, action: str, action_input: Dict[str, Any]) -> str:
        """Execute action, checking local cache for duplicates."""
        try:
            cache_key = f"{action}:{hash(json.dumps(action_input, sort_keys=True))}"
        except Exception:
            cache_key = f"{action}:{hash(str(action_input))}"

        if cache_key in self._action_cache:
            logger.info(f"Cache hit for action '{action}'")
            return self._action_cache[cache_key]

        try:
            result = self.tool_manager.execute_tool(action, **action_input)
            self._action_cache[cache_key] = result
            return result
        except Exception as e:
            logger.error(f"Error executing action {action}: {e}")
            return f"Error executing action: {e}"

    async def _generate_best_effort_answer(self, task: str) -> str:
        """Synthesize findings when max iterations is reached."""
        n_steps = max(1, len(self.steps))
        per_step_budget = max(200, self.max_tool_output_length // n_steps)

        prompt = f"""The agent reached the maximum number of iterations while working on this task:

TASK:
{task}

Based on the information gathered in these steps, provide the best possible answer:
"""
        for i, step in enumerate(self.steps, 1):
            prompt += f"\nStep {i}:\n"
            prompt += f"Thought: {step.thought}\n"
            if step.observation:
                obs = step.observation[:per_step_budget]
                prompt += f"Observation: {obs}{'...' if len(step.observation) > per_step_budget else ''}\n"

        prompt += "\n\nProvide a final answer based on the information gathered:"

        try:
            messages = [{"role": "user", "content": prompt}]
            response = await self.complete(messages)
            return response.text
        except Exception:
            last_thought = self.steps[-1].thought if self.steps and self.steps[-1].thought else "N/A"
            return f"Unable to complete the task within max iterations. Last thought: {last_thought}"
