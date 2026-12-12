"""
ReAct Agent Implementation.

Implements the ReAct (Reasoning and Acting) paradigm:
1. Thought: Reason about what to do next
2. Action: Execute a tool with specific parameters
3. Observation: Receive the result
4. Repeat until the task is complete
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .llm import LLMInterface
from .tools import ToolManager

logger = logging.getLogger(__name__)

StepCallback = Callable[[int, "Step"], None]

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
_STOP_SEQUENCES = ["\nObservation:", "\nObservation :"]


def _extract_balanced_json(text: str) -> Optional[str]:
    """
    Extract the first balanced JSON object `{...}` from `text`, properly ignoring
    `{` and `}` characters that appear inside double-quoted JSON string literals.
    """
    start = text.find("{")
    if start == -1:
        return None

    brace_count = 0
    in_string = False
    escape = False

    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                brace_count += 1
            elif ch == "}":
                brace_count -= 1
                if brace_count == 0:
                    return text[start : i + 1]
    return None


def _escape_newlines_in_json_strings(raw_json: str) -> str:
    """Repair unescaped literal newlines/tabs inside JSON string values."""
    out: List[str] = []
    in_string = False
    escape = False
    for ch in raw_json:
        if in_string:
            if escape:
                out.append(ch)
                escape = False
            elif ch == "\\":
                out.append(ch)
                escape = True
            elif ch == '"':
                out.append(ch)
                in_string = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_string = True
            out.append(ch)
    return "".join(out)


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


class AgentError(Exception):
    """Raised when the agent encounters an unrecoverable error."""


class ReActAgent:
    """ReAct agent that reasons about and executes tasks using registered tools."""

    def __init__(
        self,
        llm: LLMInterface,
        tool_manager: ToolManager,
        max_iterations: int = 15,
        max_tool_output_length: int = 3000,
    ):
        self.llm = llm
        self.tool_manager = tool_manager
        self.max_iterations = max_iterations
        self.max_tool_output_length = max_tool_output_length
        self.steps: List[Step] = []
        self._action_cache: Dict[str, str] = {}

    def _call_llm(self, prompt: str, stop: Optional[List[str]] = None) -> str:
        """Invoke LLM, passing stop sequences if the interface accepts them."""
        if stop:
            try:
                return self.llm.generate(prompt, stop=stop)
            except TypeError:
                pass
        return self.llm.generate(prompt)

    def run(self, task: str, step_callback: Optional[StepCallback] = None) -> str:
        """
        Run the agent on a given task.

        Returns:
            The final answer string. Errors are prefixed with "⚠ Error:".
        """
        logger.info("Starting task: %s...", task[:100])
        self.steps = []
        self._action_cache = {}

        try:
            for iteration in range(self.max_iterations):
                logger.info("Iteration %d/%d", iteration + 1, self.max_iterations)

                prompt = self._build_prompt(task)
                t0 = time.time()
                response = self._call_llm(prompt, stop=_STOP_SEQUENCES)

                thought, action, action_input, final_answer = self._parse_response(response)
                step = Step(thought=thought, iteration=iteration + 1)

                if final_answer:
                    # Require at least one real (non-think) tool execution before accepting
                    # a Final Answer so the model cannot hallucinate purely from training data.
                    used_external_tool = any(
                        s.action and s.action != "think" for s in self.steps
                    )
                    if not used_external_tool:
                        logger.warning(
                            "Agent attempted Final Answer without any external tool use — forcing research."
                        )
                        step.observation = (
                            "You provided a Final Answer without calling any research tools. "
                            "This is not permitted — you are a research agent, not a knowledge base. "
                            "Your training data may be outdated or wrong. "
                            "You must call search or scrape at least once before answering."
                        )
                        step.elapsed_ms = (time.time() - t0) * 1000
                        self.steps.append(step)
                        if step_callback:
                            step_callback(iteration + 1, step)
                        continue

                    logger.info("Agent produced final answer")
                    step.elapsed_ms = (time.time() - t0) * 1000
                    self.steps.append(step)
                    if step_callback:
                        step_callback(iteration + 1, step)
                    return final_answer

                if action and action_input is not None:
                    step.action = action
                    step.action_input = action_input

                    observation = self._execute_action(action, action_input)
                    step.observation = observation
                    step.elapsed_ms = (time.time() - t0) * 1000
                    self.steps.append(step)
                    logger.info("Action: %s, Observation length: %d", action, len(observation))
                else:
                    step.observation = (
                        "No valid action found. Provide `Thought:`, `Action: <tool_name>`, "
                        "and `Action Input: {valid JSON}`."
                    )
                    step.elapsed_ms = (time.time() - t0) * 1000
                    self.steps.append(step)

                if step_callback:
                    step_callback(iteration + 1, step)

            logger.warning("Max iterations reached without final answer")
            best_effort = self._generate_best_effort_answer(task)
            return f"⚠ Max iterations ({self.max_iterations}) reached — answer may be incomplete.\n\n{best_effort}"

        except Exception as e:
            logger.error("Error during agent execution: %s", e)
            return f"⚠ Error: The agent encountered an error: {str(e)}"

    def _sanitize_observation(self, obs: str) -> str:
        """Strip prompt-injection patterns from scraped observations."""
        for pattern in _OBSERVATION_INJECTION_PATTERNS:
            obs = re.sub(pattern, "[FILTERED]", obs)
        return obs

    def _build_prompt(self, task: str) -> str:
        """Build the ReAct prompt with sliding-window history."""
        prompt_parts = []

        prompt_parts.append("""You are a research agent that can use tools to complete tasks. You follow the ReAct (Reasoning and Acting) paradigm.

For each step, you should:
1. Think about what you need to do next (Thought)
2. Decide on an action to take using one of the available tools (Action)
3. Specify the parameters for the action (Action Input)
4. Wait for the Observation (NEVER generate `Observation:` yourself)

When you have verified enough information to answer the task, provide your final answer.

FORMAT:
You must use this exact format:

Thought: [your reasoning about what to do next]
Action: [the tool name to use]
Action Input: [the parameters as a single valid JSON object]

OR, when you have the final answer:

Thought: [your reasoning about why you have enough verified information]
Final Answer: [your complete answer to the task, citing source URLs]

IMPORTANT RULES:
- Always start with "Thought:" to explain your reasoning
- Never write "Observation:" yourself — stop immediately after "Action Input: {...}"
- Use "Action Input:" with valid JSON — escape quotes (\\") and newlines (\\n) inside strings
- You must call at least one research tool (search, scrape, etc.) before providing a Final Answer.
  Do NOT answer from training knowledge alone.
- Always cite primary source URLs in your Final Answer

SEARCH VS SCRAPE — know the difference:
- search: returns 10 results with title, URL, and ~20-word snippet teasers.
- scrape: fetches full page text, markdown tables, and relevant links from a URL.
  Use scrape immediately after search when a URL looks promising instead of re-searching.

THINK TOOL — when to use it:
Use think only at genuine decision points, not before every action:
1. Task start (multi-hop queries): decompose intermediate facts you need to discover first.
2. Entity verification: verify an entity found in search results truly matches every constraint in the prompt before pivoting to it.
3. When stuck: if two consecutive searches or scrapes fail, re-evaluate your search strategy.
Do NOT call think between routine consecutive actions.

WORKED EXAMPLE:
Task: "Find the COO of the organization that mediated secret US-China AI talks in Geneva in 2023."

Thought: Multi-hop task — I need to identify the mediating organization first, then find its COO.
Action: think
Action Input: {"thought": "Do not guess WEF or UN just because of Geneva. Search specifically for the mediated US-China AI company talks first."}

Thought: Search for the specific Geneva event mediator.
Action: search
Action Input: {"query": "secret US China AI companies talks Geneva 2023 mediator organizer"}

Thought: Results identify [Org X] and link to [URL]. I will scrape [URL] to confirm and find the COO.
Action: scrape
Action Input: {"url": "[URL]"}

Thought: Scraped page confirms [Org X] brokered the talks and names [Name] as COO.
Final Answer: The COO of [Org X] is [Name]. Source: [URL]
""")

        prompt_parts.append("\n" + self.tool_manager.get_tool_descriptions())
        prompt_parts.append(f"\n\nTASK:\n{task}")

        if self.steps:
            earlier = (
                self.steps[:-_FULL_HISTORY_WINDOW]
                if len(self.steps) > _FULL_HISTORY_WINDOW
                else []
            )
            recent = self.steps[-_FULL_HISTORY_WINDOW:]

            if earlier:
                prompt_parts.append(
                    f"\n\n[{len(earlier)} earlier steps — summarised to save context]:"
                )
                for i, step in enumerate(earlier, 1):
                    summary = f"\nStep {i}: Thought: {step.thought}"
                    if step.action:
                        summary += f" → Action: {step.action}"
                    prompt_parts.append(summary)

            prompt_parts.append(
                "\n\nPREVIOUS STEPS (full detail):" if earlier else "\n\nPREVIOUS STEPS:"
            )
            offset = len(earlier)
            for i, step in enumerate(recent, offset + 1):
                prompt_parts.append(f"\nStep {i}:")
                prompt_parts.append(f"Thought: {step.thought}")

                if step.action:
                    prompt_parts.append(f"Action: {step.action}")
                    prompt_parts.append(
                        f"Action Input: {self._format_action_input(step.action_input)}"
                    )

                if step.observation:
                    obs = step.observation
                    if len(obs) > self.max_tool_output_length:
                        obs = (
                            obs[: self.max_tool_output_length]
                            + f"\n... [truncated from {len(step.observation)} chars]"
                        )
                    prompt_parts.append(
                        f"Observation: {self._sanitize_observation(obs)}"
                    )

        prompt_parts.append("\n\nWhat is your next step?")
        return "\n".join(prompt_parts)

    def _parse_response(
        self, response: str
    ) -> Tuple[str, Optional[str], Optional[Dict], Optional[str]]:
        """Parse the LLM response to extract thought, action, parameters, or final answer."""
        if not response:
            return "", None, None, None

        # Strip any hallucinated Observation block if the model ignored stop sequences
        obs_split = re.split(r"\nObservation\s*:", response, maxsplit=1, flags=re.IGNORECASE)
        clean_response = obs_split[0]

        thought = ""
        thought_match = re.search(
            r"Thought:\s*(.+?)(?=\n(?:Action|Final Answer):|$)",
            clean_response,
            re.DOTALL | re.IGNORECASE,
        )
        if thought_match:
            thought = thought_match.group(1).strip()

        action_match = re.search(r"(?:^|\n)Action:\s*(\w+)", clean_response, re.IGNORECASE)
        final_answer_match = re.search(
            r"(?:^|\n)Final Answer:\s*(.+?)(?=\n\n(?:Thought|Action):|\Z)",
            clean_response,
            re.DOTALL | re.IGNORECASE,
        )

        # If Final Answer appears and NO earlier Action precedes it, return Final Answer.
        # If an Action precedes Final Answer in the same turn, execute the Action first!
        if final_answer_match and (
            not action_match or final_answer_match.start() < action_match.start()
        ):
            final_answer = final_answer_match.group(1).strip()
            return thought, None, None, final_answer

        action = action_match.group(1).strip() if action_match else None
        action_input = None

        action_input_match = re.search(
            r"Action Input:\s*(\{.*)", clean_response, re.DOTALL | re.IGNORECASE
        )
        if action_input_match:
            tail = action_input_match.group(1).strip()
            extracted = _extract_balanced_json(tail) or tail
            try:
                action_input = json.loads(extracted)
            except json.JSONDecodeError:
                try:
                    repaired = _escape_newlines_in_json_strings(extracted)
                    action_input = json.loads(repaired)
                except json.JSONDecodeError as e:
                    logger.warning("Failed to parse action input as JSON: %s", e)
                    action_input = self._parse_action_input_fallback(extracted)

        return thought, action, action_input, None

    def _parse_action_input_fallback(self, action_input_str: str) -> Dict[str, Any]:
        """Fallback key-value parser; surfaces raw input on total failure."""
        params: Dict[str, Any] = {}
        patterns = [
            r'"(\w+)":\s*"((?:\\.|[^"\\])*)"',
            r"'(\w+)':\s*'((?:\\.|[^'\\])*)'",
            r'(\w+):\s*"((?:\\.|[^"\\])*)"',
            r"(\w+)=([^,}\s]+)",
        ]

        for pattern in patterns:
            for match in re.finditer(pattern, action_input_str):
                key, value = match.groups()
                if key not in params:
                    params[key] = value.replace('\\"', '"').replace("\\n", "\n")

        if not params:
            logger.warning(
                "Action input fallback parser found no key-value pairs in: %r",
                action_input_str,
            )
            params = {"_raw_input": action_input_str, "_parse_error": "JSON parse failed"}

        return params

    def _format_action_input(self, action_input: Optional[Dict]) -> str:
        if not action_input:
            return "{}"
        try:
            return json.dumps(action_input, indent=2)
        except (TypeError, ValueError):
            return str(action_input)

    def _execute_action(self, action: str, action_input: Dict[str, Any]) -> str:
        """Execute a tool action, returning cached output on exact duplicate calls."""
        try:
            cache_key = f"{action}:{json.dumps(action_input, sort_keys=True)}"
        except (TypeError, ValueError):
            cache_key = f"{action}:{str(action_input)}"

        if cache_key in self._action_cache:
            logger.info("Cache hit for action '%s' — returning cached result", action)
            return self._action_cache[cache_key]

        try:
            result = self.tool_manager.execute_tool(action, **action_input)
            self._action_cache[cache_key] = result
            return result
        except Exception as e:
            logger.error("Error executing action %s: %s", action, e)
            return f"Error executing action: {str(e)}"

    def _generate_best_effort_answer(self, task: str) -> str:
        """Generate a best-effort answer using a proportional observation budget."""
        n_steps = max(1, len(self.steps))
        per_step_budget = max(200, self.max_tool_output_length // n_steps)

        prompt = (
            "The agent reached the maximum number of iterations while working on this task:\n\n"
            f"TASK:\n{task}\n\n"
            "Based on the information gathered in these steps, provide the best possible answer:\n\n"
        )
        for i, step in enumerate(self.steps, 1):
            prompt += f"\nStep {i}:\nThought: {step.thought}\n"
            if step.observation:
                obs = step.observation[:per_step_budget]
                prompt += f"Observation: {obs}{'...' if len(step.observation) > per_step_budget else ''}\n"

        prompt += "\n\nProvide a final answer based on the information gathered:"

        try:
            return self._call_llm(prompt)
        except Exception:
            last_thought = (
                self.steps[-1].thought if self.steps and self.steps[-1].thought else "N/A"
            )
            return (
                f"Unable to complete the task within {self.max_iterations} iterations. "
                f"Last thought: {last_thought}"
            )

    def get_execution_trace(self) -> List[Dict[str, Any]]:
        """Get the execution trace of all steps, including timing metadata."""
        trace = []
        for i, step in enumerate(self.steps, 1):
            step_dict: Dict[str, Any] = {
                "step": i,
                "iteration": step.iteration,
                "thought": step.thought,
                "timestamp": step.timestamp,
                "elapsed_ms": step.elapsed_ms,
            }
            if step.action:
                step_dict["action"] = step.action
                step_dict["action_input"] = step.action_input
            if step.observation:
                step_dict["observation"] = (
                    step.observation[:500] + "..."
                    if len(step.observation) > 500
                    else step.observation
                )
            trace.append(step_dict)
        return trace
