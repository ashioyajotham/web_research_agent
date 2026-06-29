# 🌐 Gemma 4 Multiverse Agent

> Multi-agent research system powered by **Gemma 4 31B on Cerebras**. Parallel specialist agents, multimodal visual intelligence, and a declarative safety middleware layer — built for the Cerebras × Google DeepMind Gemma 4 24-Hour Hackathon (Track 1: Multiverse Agents).

---

## Overview

Complex research queries decomposed into parallel investigations, each routed to a specialist agent, coordinated concurrently, and synthesized into a single cited report. Every agent boundary is governed by a composable safety middleware layer with pre-flight and post-flight policy enforcement.

```
User Query
    │
    ▼
SafetyMiddleware (pre-flight)          ← prompt injection shield, harmful query gate
    │
    ▼
OrchestratorAgent                      ← Gemma 4 31B / Cerebras
  JSON schema structured output
  typed subtask decomposition
    │
    ├──────────────── asyncio.gather ───────────────┐
    ▼                                               ▼
WebSearchAgent                          ImageAnalystAgent
ReAct loop (Thought→Action→Obs)         Playwright screenshot → base64
Serper + scrape + PDF extract           Gemma 4 31B vision endpoint
    │                                               │
    └───────────────────┬───────────────────────────┘
                        ▼
                SynthesisAgent                     ← Gemma 4 31B / Cerebras
                Aggregates, resolves contradictions
                Produces cited Markdown report
                        │
                        ▼
              SafetyMiddleware (post-flight)        ← PII guard, credibility filter
                        │
                        ▼
              Rich TUI + results/report.md
```

---

## Agents

### OrchestratorAgent
Sends the user query to Gemma 4 via Cerebras using **JSON schema structured output** (`strict: true`) to produce a typed list of subtasks. Each subtask has a `type` field (`web_search` | `image_analysis`) used as a routing key. All subtasks are dispatched concurrently via `asyncio.gather`.

### WebSearchAgent
Implements the **ReAct (Reasoning and Acting)** loop over a registered tool suite:
- `search` — Serper API web search (10 results per call)
- `scrape` — BeautifulSoup HTML text extraction
- `scrape_js` — Playwright JS-rendered page scraping
- `pdf_extract` — PDF download and text extraction
- `think` — explicit reasoning scaffold
- `execute_code` — sandboxed Python execution
- `file_ops` — local file read/write

Features: sliding-window prompt history, action cache (deduplication), prompt injection sanitization on all scraped observations, enforced minimum tool use before Final Answer.

### ImageAnalystAgent
Captures a **Playwright headless screenshot** of a target URL (or reads a local image file), encodes it as a base64 data URI, and sends it to Gemma 4 31B's multimodal endpoint. Surfaces information from charts, infographics, and tables that text scraping cannot reach.

Only base64 data URIs are used — consistent with Cerebras API requirements.

### SynthesisAgent
Receives all sub-results and the original query, then asks Gemma 4 to produce a comprehensive, well-structured Markdown report — integrating findings, resolving contradictions, and retaining all source URLs.

---

## SafetyMiddleware

A **declarative runtime safety governor** sitting at every agent boundary. Policies are composable `Policy` dataclasses:

```python
@dataclass
class Policy:
    name: str
    check: Callable[[str], bool]   # True = PASS, False = BLOCK
    action: Literal["block", "warn", "flag"]
    message: str
```

**Built-in policies:**

| Policy | Phase | Action | What it catches |
|---|---|---|---|
| `prompt_injection_shield` | pre-flight | block | Jailbreak patterns, role-override instructions, `[INST]`/`<system>` tags |
| `harmful_query_gate` | pre-flight | block | CBRN synthesis, CSAM, cyberweapon patterns |
| `pii_exfiltration_guard` | post-flight | flag | Email addresses, SSNs, phone numbers in output |
| `source_credibility_filter` | post-flight | warn | Output with zero verifiable URL citations |

All violations are written to an audit log (`self.violations`). The middleware is instantiated once and shared across all agents via dependency injection.

---

## TUI

Live Rich terminal interface with four panels:

```
┌─ Orchestrator Agent ────────────────────────────────────────────┐
│ Query: ...   🛡️ Pre-flight: PASS                                 │
│ Decomposed Tasks: [web_search] task1 | [image_analysis] task2    │
└─────────────────────────────────────────────────────────────────┘

┌─ WebSearchAgent ──────┐ ┌─ ImageAnalystAgent ───┐ ┌─ Synthesis ──────────┐
│ ⟳ task1: Searching... │ │ ✓ task2: Done (3.8s)  │ │ ⟳ Aggregating...     │
│   └─ Step 3: scrape   │ │   └─ Vision analysis  │ │   Reconciling data   │
└───────────────────────┘ └───────────────────────┘ └──────────────────────┘

⚡ 1,847 tok/s (30.8x speedup vs GPU)  📊 12,340 tokens  ⏱️ 6.1s  Post-flight: PASS
```

Token/sec counter is read live from Cerebras `time_info` in every completion response, with a wall-clock fallback.

---

## Setup

```bash
# Clone
git clone https://github.com/ashioyajotham/web_research_agent
cd web_research_agent/gemma4_multiverse_agent

# Install dependencies
pip install -r requirements.txt
playwright install chromium

# Configure
cp .env.example .env
# Add your keys to .env:
#   CEREBRAS_API_KEY=...
#   SERPER_API_KEY=...
```

---

## Usage

```bash
# Single query
python main.py "Compare Scope 1 and 2 emissions for Volkswagen 2021 vs 2022"

# With output file
python main.py "Analyse recent AI safety benchmark results" -o safety_report.md

# Batch mode (queries separated by double newlines in a text file)
python main.py --tasks queries.txt

# Verbose logging
python main.py "your query" -v
```

Results are saved to `results/report.md`. Logs are written to `logs/`.

---

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `CEREBRAS_API_KEY` | Yes | Cerebras Cloud API key |
| `SERPER_API_KEY` | Yes | Serper.dev API key for web search |
| `MODEL_NAME` | No | Default: `gemma-4-31b` |
| `MAX_ITERATIONS` | No | ReAct loop max steps (default: 15) |
| `TEMPERATURE` | No | LLM temperature (default: 0.1) |

---

## Requirements

```
openai>=1.30.0
playwright>=1.40.0
rich>=13.0.0
beautifulsoup4>=4.12.0
html2text>=2024.2.0
python-dotenv>=1.0.0
requests>=2.32.0
pdfplumber>=0.10.0
```

---

## Tests

```bash
# Safety middleware unit tests
python test_safety.py

# Full system smoke test (mock Cerebras client — no API key needed)
python test_agent.py
```

---

## Batch results

Tested against 5 demanding research queries:

| Query | Outcome |
|---|---|
| 10 sourced Biden statements on US-China relations | Full cited report, 10 statements with primary sources |
| COO of the US-China AI mediation organization | Identified with source |
| Epoch AI training compute time series | Extracted from dataset, time series compiled |
| Volkswagen Scope 1+2 GHG reduction 2021→2022 | Sourced directly from primary sustainability PDFs |
| EU companies meeting 5 financial screening criteria | Screened list with sources |

---

## Connection to AI safety research

The `SafetyMiddleware` architecture is a practical implementation of **runtime safety governors** — the framing used in my ILINA Junior Research Fellowship project ("Runtime Safety Governors: Activation Steering as a Control API for Deployed Language Models"). The key design principle: safety policies should be **composable, declarative, and auditable**, sitting at system boundaries rather than baked into model weights. Every `Policy` is a pure function `str → bool`, making policies individually testable and independently deployable.

---

## Built by

**Victor Jotham Ashioya** — ML Researcher, Bluedot Impact AI Safety | Google Developer Expert (AI/ML) | Co-founder, SAIL Africa

- GitHub: [@ashioyajotham](https://github.com/ashioyajotham)
- Web: [ashioyajotham.github.io](https://ashioyajotham.github.io)
- Substack: Unsupervised Insights

---

*Cerebras × Google DeepMind Gemma 4 24-Hour Hackathon — Track 1: Multiverse Agents*
