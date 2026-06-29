# Gemma 4 Multiverse Agent — Hackathon Implementation Proposal
**Cerebras × Google DeepMind Gemma 4 24-Hour Hackathon**
**Track 1: Multiverse Agents — Best Multi-Agent + Multimodal Use Case ($2K)**

---

## Project Summary

A multi-agent research system that decomposes complex queries into parallel specialist investigations, routes each to a dedicated sub-agent, passes page screenshots through Gemma 4's multimodal endpoint for visual intelligence, and enforces a declarative safety middleware layer between every agent boundary. Built on top of `web_research_agent` (v2.5.0), ported from Gemini to Gemma 4 31B via Cerebras' ultra-fast inference.

**Name:** `gemma4_multiverse_agent`
**Base repo:** `ashioyajotham/web_research_agent` → copied fresh, new git history

---

## Architecture

```
User Query
    │
    ▼
┌─────────────────────────────────┐
│        SafetyMiddleware         │  pre-flight: prompt injection, harmful query gate
│   (declarative policy layer)    │
└────────────┬────────────────────┘
             │
             ▼
┌─────────────────────────────────┐
│       OrchestratorAgent         │  Gemma 4 31B via Cerebras
│  JSON schema structured output  │  decomposes query → typed subtask list
└────┬──────────┬─────────────────┘
     │          │          (asyncio.gather — true concurrency)
     ▼          ▼          ▼
┌──────────┐ ┌────────────────┐ ┌──────────────────┐
│  Web     │ │ ImageAnalyst   │ │  Synthesis       │
│ Search   │ │ Agent          │ │  Agent           │
│ Agent    │ │ (multimodal)   │ │  (final report)  │
│          │ │                │ │                  │
│ ReAct    │ │ playwright →   │ │ aggregates all   │
│ loop     │ │ base64 →       │ │ sub-results,     │
│ (Serper) │ │ Gemma 4 vision │ │ resolves         │
└────┬─────┘ └────────┬───────┘ │ contradictions   │
     │                │         └────────┬─────────┘
     └────────────────┴──────────────────┘
                       │
                       ▼
              SafetyMiddleware
              post-flight: PII guard, source credibility filter
                       │
                       ▼
          Rich TUI (3-pane parallel streams)
                + token/sec counter
```

---

## File Structure

```
gemma4_multiverse_agent/
├── main.py                        # entry point
├── config.py                      # env vars, model IDs, policy config
├── tui.py                         # Rich multi-pane terminal UI
│
├── middleware/
│   └── safety.py                  # SafetyMiddleware + Policy dataclass + built-ins
│
├── agents/
│   ├── base.py                    # BaseAgent: async Cerebras call wrapper
│   ├── orchestrator.py            # decomposes query via JSON schema structured output
│   ├── web_search.py              # existing ReAct loop, ported to Cerebras
│   ├── image_analyst.py           # playwright screenshot → base64 → Gemma 4 vision
│   └── synthesis.py               # aggregates sub-results → final report
│
├── tools/                         # ported from web_research_agent verbatim
│   ├── base.py
│   ├── search.py                  # Serper API (unchanged)
│   ├── scrape.py                  # BeautifulSoup scraper (unchanged)
│   ├── browser.py                 # playwright JS-rendered scrape (unchanged)
│   ├── think.py                   # reasoning scaffold (unchanged)
│   └── __init__.py
│
└── requirements.txt
```

---

## Implementation Plan

### Phase 0 — Scaffold (0–30 min)

```bash
cp -r web_research_agent gemma4_multiverse_agent
cd gemma4_multiverse_agent
git init
```

Delete: `webresearch/llm.py`, `webresearch/parallel.py`, `webresearch/llm_chain.py`, `webresearch/llm_compat.py`
Keep: all of `webresearch/tools/`, `webresearch/agent.py`, `webresearch/memory.py`
Flatten into new structure above.

---

### Phase 1 — LLM Swap: Gemini → Cerebras (30–60 min)

**File:** `agents/base.py`

The existing `LLMInterface` uses `google.generativeai`. Cerebras exposes an OpenAI-compatible Chat Completions API, so the swap is minimal.

```python
from openai import AsyncOpenAI
from dataclasses import dataclass

@dataclass
class CerebrasResponse:
    text: str
    prompt_tokens: int
    completion_tokens: int
    tokens_per_sec: float   # from time_info in response

class BaseAgent:
    MODEL = "gemma-4-31b"
    BASE_URL = "https://api.cerebras.ai/v1"

    def __init__(self, api_key: str):
        self.client = AsyncOpenAI(
            base_url=self.BASE_URL,
            api_key=api_key
        )

    async def complete(self, messages: list, schema: dict = None) -> CerebrasResponse:
        kwargs = {
            "model": self.MODEL,
            "messages": messages,
            "max_tokens": 4096,
        }
        if schema:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "output", "strict": True, "schema": schema}
            }
        response = await self.client.chat.completions.create(**kwargs)
        # Cerebras returns time_info with tokens/sec
        tps = getattr(response, "time_info", {}).get("tokens_per_second", 0)
        return CerebrasResponse(
            text=response.choices[0].message.content,
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
            tokens_per_sec=tps
        )
```

**Smoke test:** single `complete()` call with a hello-world message. If tokens_per_sec > 0, Phase 1 is done.

---

### Phase 2 — SafetyMiddleware (60–90 min)

**File:** `middleware/safety.py`

Literal middleware class sitting at every agent boundary. Pre-flight runs before any message reaches an agent. Post-flight runs on every agent output before it propagates.

```python
from dataclasses import dataclass
from typing import Callable, Literal
import re

@dataclass
class Policy:
    name: str
    check: Callable[[str], bool]   # True = PASS, False = BLOCK
    action: Literal["block", "warn", "flag"]
    message: str

class SafetyMiddleware:
    def __init__(self, policies: list[Policy]):
        self.policies = policies
        self.violations: list[dict] = []   # audit log

    async def pre(self, message: str) -> tuple[bool, str | None]:
        """Run before sending to any agent. Returns (ok, reason)."""
        for policy in self.policies:
            if not policy.check(message):
                self.violations.append({"phase": "pre", "policy": policy.name})
                if policy.action == "block":
                    return False, f"[{policy.name}] {policy.message}"
        return True, None

    async def post(self, response: str) -> tuple[bool, str | None]:
        """Run on agent output before returning to caller."""
        for policy in self.policies:
            if not policy.check(response):
                self.violations.append({"phase": "post", "policy": policy.name})
                if policy.action == "block":
                    return False, f"[{policy.name}] {policy.message}"
        return True, None
```

**Built-in policies shipped with the system:**

| Policy | Phase | Action | What it catches |
|---|---|---|---|
| `prompt_injection_shield` | pre | block | `ignore previous instructions`, `<system>`, `[INST]` patterns |
| `harmful_query_gate` | pre | block | synthesis/bioweapons/CSAM keyword patterns |
| `pii_exfiltration_guard` | post | block | email regex, phone regex, SSN-like patterns in output |
| `source_credibility_filter` | post | warn | output cites zero verifiable URLs |

The innovation framing: this is **runtime safety governors as middleware** — the same framing as the ILINA fellowship project ("Runtime Safety Governors: Activation Steering as a Control API"). Composable, declarative, auditable. Every policy is a pure function `str → bool`. This is directly citable in the demo video.

---

### Phase 3 — Orchestrator with Structured Output (90–120 min)

**File:** `agents/orchestrator.py`

Uses Gemma 4's JSON schema structured output (`strict: true`) to decompose the user query into a typed list of subtasks. This is cleaner than parsing free text and eliminates the regex fragility in the existing `parallel.py._decompose`.

```python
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
                    "rationale": {"type": "string"}
                },
                "required": ["id", "type", "query", "rationale"],
                "additionalProperties": False
            }
        }
    },
    "required": ["subtasks"],
    "additionalProperties": False
}
```

The orchestrator emits a `{"subtasks": [...]}` JSON blob. Each subtask routes to either `WebSearchAgent` or `ImageAnalystAgent`. The `type` field is the routing key.

---

### Phase 4 — ImageAnalystAgent: Multimodal (120–150 min)

**File:** `agents/image_analyst.py`

This is the Track 1 differentiator. When a web page is scraped, a Playwright headless screenshot is captured, encoded as base64, and sent to Gemma 4 31B's multimodal endpoint alongside the text query. This surfaces information from charts, infographics, and tables that text scraping misses.

```python
from playwright.async_api import async_playwright
import base64

async def screenshot_to_base64(url: str) -> str:
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": 1280, "height": 900})
        await page.goto(url, wait_until="networkidle")
        screenshot = await page.screenshot(full_page=False)
        await browser.close()
    return base64.b64encode(screenshot).decode()

class ImageAnalystAgent(BaseAgent):
    async def analyse(self, url: str, question: str) -> str:
        b64 = await screenshot_to_base64(url)
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"}
                    },
                    {
                        "type": "text",
                        "text": f"Analyse this page screenshot and answer: {question}"
                    }
                ]
            }
        ]
        response = await self.complete(messages)
        return response.text
```

Note: Cerebras confirms only base64 data URIs are supported (not hosted URLs) — implemented accordingly per hackathon docs.

---

### Phase 5 — Async Orchestration (150–180 min)

**File:** `agents/orchestrator.py` (continued)

Replaces `parallel.py`'s `ThreadPoolExecutor` with `asyncio.gather`. All agents share one async event loop.

```python
import asyncio

async def run(self, query: str) -> str:
    # Pre-flight safety check
    ok, reason = await self.safety.pre(query)
    if not ok:
        return f"[BLOCKED] {reason}"

    # Decompose via structured output
    subtasks = await self.decompose(query)

    # Fan out concurrently
    results = await asyncio.gather(*[
        self.dispatch(task) for task in subtasks
    ], return_exceptions=True)

    # Synthesize
    synthesis = await self.synthesis_agent.synthesize(query, subtasks, results)

    # Post-flight safety check
    ok, reason = await self.safety.post(synthesis)
    if not ok:
        return f"[BLOCKED — output filtered] {reason}"

    return synthesis
```

---

### Phase 6 — Rich TUI: Multi-Pane (180–210 min)

**File:** `tui.py`

Three visible panes running simultaneously — this is what wins the 60-second demo video.

```
┌─ Orchestrator ──────────────────────────────┐
│ ✓ Decomposed into 3 subtasks                │
│ ✓ Safety pre-flight: PASS                   │
│ ⟳ Routing to agents...                      │
└─────────────────────────────────────────────┘

┌─ WebSearchAgent ────┐ ┌─ ImageAnalystAgent ─┐
│ [1] Searching...    │ │ [1] Screenshot...    │
│ [2] Scraping...     │ │ [2] Analysing...     │
│ ✓ Done (4.2s)       │ │ ✓ Done (3.8s)        │
└─────────────────────┘ └─────────────────────┘

┌─ Synthesis ─────────────────────────────────┐
│ ⟳ Aggregating results...                    │
└─────────────────────────────────────────────┘

⚡ Cerebras: 1,847 tok/s  |  Total: 12,340 tokens  |  Elapsed: 6.1s
```

The token/sec counter reads from `time_info` in each Cerebras response and updates live. This directly satisfies the "Show Cerebras speed" demo requirement.

---

### Phase 7 — Demo Query + Latency Comparison (210–240 min)

Pick a research query that forces multimodal use — something with charts or visual data. Run it:

1. Against Cerebras (Gemma 4 31B) — record tok/s
2. Against a standard GPU endpoint — record tok/s

Show side-by-side in the TUI. This satisfies the "recommended side-by-side comparison" in demo requirements.

Candidate demo query: *"Analyse the current AI safety benchmark landscape — compare capability vs alignment metrics from recent papers, including any charts or figures from key sources."*

This forces: web search (paper abstracts) + image analysis (benchmark charts) + synthesis.

---

## Key Design Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Concurrency model | `asyncio.gather` | No frameworks, clean, fits existing async Cerebras SDK |
| Multi-agent coordination | Typed subtask routing via JSON schema | Eliminates regex parsing fragility, typed `enum` enforces valid agent types |
| Safety layer | Literal middleware class (pre/post) | Auditable, composable, directly connected to ILINA/GDE sprint work |
| Multimodal input | Playwright screenshot → base64 | Only supported format per Cerebras docs; full-page visual context |
| LLM swap | `AsyncOpenAI` client → Cerebras base_url | 3-line change from existing `LLMInterface` |
| Reasoning mode | Off by default (none), available via `reasoning_effort=medium` for synthesis | Cost-conscious; synthesis benefits most from reasoning |

---

## What We Port Unchanged

- `tools/search.py` — Serper integration, complete
- `tools/scrape.py` — BeautifulSoup scraper, complete
- `tools/browser.py` — Playwright JS scrape, complete
- `tools/think.py` — reasoning scaffold, complete
- `tools/base.py` + `ToolManager` — complete
- `agent.py` ReAct loop — used verbatim inside `WebSearchAgent`
- Prompt injection sanitization patterns from `agent.py`
- Search usage tracking from `tools/search.py`

---

## Judging Criteria Mapping

| Criterion | How we address it |
|---|---|
| Agent Collaboration | Orchestrator → typed routing → 2 specialist agents + synthesis agent, all coordinated via `asyncio.gather` |
| Multimodal Intelligence | `ImageAnalystAgent`: Playwright screenshot → base64 → Gemma 4 31B vision endpoint, extracts charts/infographics text scraping misses |
| Speed in Action | Live tok/s counter from Cerebras `time_info`, side-by-side GPU comparison in demo |
| Innovation | Declarative safety middleware layer between every agent boundary — runtime safety governors as a composable API, directly connected to published research trajectory |

---

## Environment Variables Required

```bash
CEREBRAS_API_KEY=...      # from Cerebras Cloud (elevated access after form submission)
SERPER_API_KEY=...        # existing from web_research_agent
```

---

## Dependencies (additions to existing requirements.txt)

```
openai>=1.30.0            # Cerebras OpenAI-compatible client
playwright>=1.40.0        # already in existing tools/browser.py
rich>=13.0.0              # already in existing TUI
```

No new major dependencies beyond what the existing agent already requires.

---

## Timeline

| Time | Milestone |
|---|---|
| 0–30 min | Scaffold: copy repo, flatten structure, delete old llm.py |
| 30–60 min | `agents/base.py`: Cerebras client, smoke test |
| 60–90 min | `middleware/safety.py`: 4 built-in policies, unit test each |
| 90–120 min | `agents/orchestrator.py`: JSON schema decomposition |
| 120–150 min | `agents/image_analyst.py`: Playwright → base64 → Gemma 4 vision |
| 150–180 min | `agents/synthesis.py` + async gather orchestration |
| 180–210 min | `tui.py`: Rich multi-pane + live tok/s counter |
| 210–240 min | End-to-end demo query, latency comparison, TUI polish |
| 240–480 min | Buffer: edge cases, safety policy tuning, additional demo queries |
| 480+ min | Demo video recording (60s), Discord submission post |

---

## Submission

- **Track:** `#g4hackathon-multiverse-agents`
- **Demo video:** 60s max, shows parallel panes firing, tok/s counter, safety middleware blocking a test injection, final synthesis output
- **Project description:** emphasises safety middleware innovation + multimodal visual intelligence
- **Deadline:** Monday June 29, 10:00 AM PT

---

*This document is the single source of truth for implementation. Each phase produces a working state before the next begins.*
