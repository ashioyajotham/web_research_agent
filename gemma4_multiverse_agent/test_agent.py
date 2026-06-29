"""
Smoke test with Mock Cerebras client to verify Orchestration, Multi-Agent Flow, and TUI rendering.
Allows verifying the entire hackathon system offline.
"""

import sys
import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch
from dataclasses import dataclass
from agents.orchestrator import OrchestratorAgent
from agents.web_search import WebSearchAgent
from agents.image_analyst import ImageAnalystAgent
from agents.synthesis import SynthesisAgent
from middleware.safety import SafetyMiddleware
from tui import TUIState, make_layout
from rich.live import Live

# Set terminal stdout encoding to UTF-8 to prevent encoding errors on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# Pre-defined mock responses
DECOMPOSITION_JSON = """{
  "subtasks": [
    {
      "id": "task1",
      "type": "web_search",
      "query": "Find Volkswagen Scope 1 and 2 emissions for 2021",
      "rationale": "Obtain baseline GHG emissions."
    },
    {
      "id": "task2",
      "type": "image_analysis",
      "query": "Extract 2023 emissions from the chart on https://www.volkswagenag.com/emissions-chart.png",
      "rationale": "Visual extraction of target year emissions."
    }
  ]
}"""

REACT_THOUGHT = """Thought: I need to search for Volkswagen Scope 1 and 2 emissions for 2021.
Action: search
Action Input: {"query": "Volkswagen Scope 1 2 greenhouse gas emissions 2021"}"""

REACT_FINAL = """Thought: I have the source data confirming Volkswagen 2021 emissions were 10.5 million metric tons.
Final Answer: Volkswagen's combined Scope 1 and Scope 2 emissions in 2021 were 10.5 million metric tons. Source: https://www.volkswagenag.com/sustainability-report-2021"""

VISION_RESPONSE = """Based on the screenshot of the emissions chart at https://www.volkswagenag.com/emissions-chart.png, Volkswagen's combined Scope 1 and Scope 2 greenhouse gas emissions in 2023 were 8.4 million metric tons.
This represents a visible reduction in the main bar graph under the 'GHG Footprint' section."""

SYNTHESIS_REPORT = """# Volkswagen GHG Emissions Reduction Analysis (2021 vs 2023)

Based on parallel web research and visual chart extraction, we compile the following emissions comparison:

## Findings
* **2021 Emissions (Baseline):** 10.5 million metric tons (Source: [2021 Sustainability Report](https://www.volkswagenag.com/sustainability-report-2021))
* **2023 Emissions:** 8.4 million metric tons (Source: [Visual Chart Page](https://www.volkswagenag.com/emissions-chart.png))

## Calculation
* Absolute Reduction = 10.5 - 8.4 = 2.1 million metric tons
* Percentage Change = (2.1 / 10.5) * 100 = 20.00%

## Conclusion
Volkswagen reduced the sum of their Scope 1 and Scope 2 greenhouse gas emissions by **20.00%** in 2023 compared to 2021.
"""

@dataclass
class MockCerebrasResponse:
    text: str
    prompt_tokens: int = 150
    completion_tokens: int = 250
    tokens_per_sec: float = 1845.0

async def mock_complete(self, messages, schema=None, temperature=0.1):
    content = ""
    for msg in messages:
        content += str(msg.get("content", ""))
    
    # Route responses based on call stack / query contents
    if "planner" in content or "Decompose this query" in content:
        return MockCerebrasResponse(text=DECOMPOSITION_JSON)
    elif "Volkswagen Scope 1 and 2 emissions for 2021" in content:
        # Check if we have past step history (Step 1 is only rendered when steps exist)
        if "Step 1:" in content:
            return MockCerebrasResponse(text=REACT_FINAL)
        else:
            return MockCerebrasResponse(text=REACT_THOUGHT)
    elif "multimodal research specialist" in content or "emissions-chart.png" in content:
        return MockCerebrasResponse(text=VISION_RESPONSE)
    elif "research synthesis specialist" in content:
        return MockCerebrasResponse(text=SYNTHESIS_REPORT)
    
    return MockCerebrasResponse(text="Mock response generic.")

async def run_mock_tui():
    query = "By what percentage did Volkswagen reduce Scope 1 and Scope 2 greenhouse gas emissions in 2023 compared to 2021?"
    tui_state = TUIState(query)

    safety = SafetyMiddleware()
    
    # Apply Mock complete logic
    with patch("agents.base.BaseAgent.complete", mock_complete):
        # Mock Playwright screenshot method to avoid actual navigation during mock test
        with patch("agents.image_analyst.screenshot_to_base64", AsyncMock(return_value=("dummy_b64", "image/png"))):
            orchestrator = OrchestratorAgent(api_key="mock_key", safety_middleware=safety)
            web_search = WebSearchAgent(api_key="mock_key", serper_api_key="mock_key")
            image_analyst = ImageAnalystAgent(api_key="mock_key")
            synthesis = SynthesisAgent(api_key="mock_key")

            # Mock search tool execution so it doesn't query Serper
            web_search.tool_manager.get_tool("search").execute = lambda query: "Search results: Volkswagen emissions 2021 was 10.5 million tons. https://www.volkswagenag.com/sustainability-report-2021"

            orchestrator.register_specialists(
                web_search=web_search,
                image_analyst=image_analyst,
                synthesis=synthesis
            )

            print("Starting Mock Live TUI rendering test...")
            await asyncio.sleep(2)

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
                        tui_state.update_subtask(task_id, status, details)

                    # Accumulate token metrics
                    tui_state.update_metrics(
                        orchestrator.total_prompt_tokens + web_search.total_prompt_tokens + image_analyst.total_prompt_tokens,
                        orchestrator.total_completion_tokens + web_search.total_completion_tokens + image_analyst.total_completion_tokens,
                        1845.2  # Simulate high-speed Cerebras generation rate
                    )
                    live.update(make_layout(tui_state))

                # Step 1: Pre-flight & decomposition
                progress_callback("orchestrator", "running", "Pre-flight pass...")
                await asyncio.sleep(1.5)
                
                subtasks = await orchestrator.decompose(query)
                progress_callback("orchestrator", "decomposed", subtasks)
                await asyncio.sleep(1.5)

                # Step 2: Concurrently execute subtasks with visual staggered delays
                progress_callback("task1", "running", "Searching for Volkswagen 2021 GHG details...")
                await asyncio.sleep(1)
                progress_callback("task2", "running", "Capturing Playwright page screenshot...")
                await asyncio.sleep(1.5)

                task1_res = await web_search.run_query(subtasks[0]["query"], "task1", progress_callback)
                progress_callback("task1", "done", "Completed Scope 1/2 research.")
                
                progress_callback("task2", "running", "Analysing screenshot via Gemma 4 vision model...")
                await asyncio.sleep(1.5)
                task2_res = await image_analyst.analyse("https://www.volkswagenag.com/emissions-chart.png", "Extract 2023 emissions")
                progress_callback("task2", "done", "Completed multimodal chart extraction.")
                await asyncio.sleep(1)

                # Step 3: Synthesis
                progress_callback("synthesis", "running", "Synthesizing answers...")
                await asyncio.sleep(1.5)
                
                final_answer = await synthesis.synthesize(query, subtasks, [task1_res, task2_res])
                tui_state.synthesis_status = "DONE"
                tui_state.post_flight_safety = "PASS"
                
                # Final render refresh
                live.update(make_layout(tui_state))
                await asyncio.sleep(1.5)

            print("\n" + "=" * 80)
            print("MOCK FINAL REPORT:")
            print("=" * 80 + "\n")
            print(final_answer)

if __name__ == "__main__":
    asyncio.run(run_mock_tui())
