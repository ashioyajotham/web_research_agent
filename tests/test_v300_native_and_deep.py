"""Tests for v3.0.0 native function calling, google-genai conversion, adaptive Deep Research, and --json CLI."""

import json
import threading
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

from google.genai import types as genai_types

from webresearch import (
    LLMInterface,
    LLMResponse,
    ModelFallbackChain,
    ParallelResearchAgent,
    ReActAgent,
    Tool,
    ToolCall,
    ToolManager,
)
from webresearch.cli import _build_parser, _extract_sources, _run_query
from webresearch.llm_compat import OpenAICompatibleLLMInterface
from webresearch.tools import ThinkTool


# ── 1. Auto JSON-Schema derivation on custom & built-in tools ───────────────


class _CustomTickerTool(Tool):
    @property
    def name(self) -> str:
        return "lookup_ticker"

    @property
    def description(self) -> str:
        return "Look up financial metrics for a stock ticker."

    def execute(self, symbol: str, years: int = 3, adjusted: bool = True) -> str:
        return f"{symbol}:{years}:{adjusted}"


def test_custom_tool_auto_derives_json_schema():
    tool = _CustomTickerTool()
    schema = tool.parameters_schema
    assert schema["type"] == "object"
    assert schema["required"] == ["symbol"]
    assert schema["properties"]["symbol"]["type"] == "string"
    assert schema["properties"]["years"] == {"type": "integer", "default": 3}
    assert schema["properties"]["adjusted"] == {"type": "boolean", "default": True}


def test_tool_manager_excludes_think_when_requested():
    tm = ToolManager()
    tm.register_tool(ThinkTool())
    tm.register_tool(_CustomTickerTool())

    native_schemas = tm.get_tool_schemas(exclude={"think"})
    assert [s["name"] for s in native_schemas] == ["lookup_ticker"]


# ── 2. Gemini google-genai & OpenAI message/response translation ────────────


def test_gemini_content_and_response_roundtrip_preserves_thoughts_and_calls():
    tm = ToolManager()
    tm.register_tool(_CustomTickerTool())
    gemini_tools = LLMInterface._build_gemini_tools(tm.get_tool_schemas())
    assert gemini_tools is not None
    assert gemini_tools[0].function_declarations[0].name == "lookup_ticker"

    # Simulate a Gemini candidate with a thought part + a function_call part
    thought_part = genai_types.Part(text="I should inspect AAPL metrics.", thought=True)
    call_part = genai_types.Part.from_function_call(
        name="lookup_ticker",
        args={"symbol": "AAPL", "years": 5},
    )
    raw_model_content = genai_types.Content(role="model", parts=[thought_part, call_part])
    fake_resp = SimpleNamespace(candidates=[SimpleNamespace(content=raw_model_content)])

    parsed = LLMInterface._parse_gemini_response(fake_resp)
    assert parsed.thought == "I should inspect AAPL metrics."
    assert parsed.text == ""
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0].name == "lookup_ticker"
    assert parsed.tool_calls[0].args == {"symbol": "AAPL", "years": 5}
    assert parsed.raw_content is raw_model_content

    # Round-trip conversation back into Gemini Contents — raw_content must be preserved verbatim
    messages = [
        {"role": "user", "content": "Check AAPL"},
        {
            "role": "assistant",
            "content": parsed.text,
            "thought": parsed.thought,
            "tool_calls": parsed.tool_calls,
            "raw_content": parsed.raw_content,
        },
        {
            "role": "tool",
            "tool_call_id": parsed.tool_calls[0].id,
            "name": "lookup_ticker",
            "content": "AAPL:5:True",
        },
    ]
    contents = LLMInterface._build_gemini_contents(messages)
    assert len(contents) == 3
    assert contents[1] is raw_model_content
    assert contents[2].role == "user"
    assert contents[2].parts[0].function_response.name == "lookup_ticker"


def test_openai_compat_tool_schema_and_response_parsing():
    tm = ToolManager()
    tm.register_tool(_CustomTickerTool())
    oai_tools = OpenAICompatibleLLMInterface._build_openai_tools(tm.get_tool_schemas())
    assert oai_tools is not None
    assert oai_tools[0]["function"]["name"] == "lookup_ticker"

    fake_oai_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="Checking ticker now.",
                    reasoning_content="Need live financials.",
                    tool_calls=[
                        SimpleNamespace(
                            id="call_abc",
                            function=SimpleNamespace(
                                name="lookup_ticker",
                                arguments='{"symbol": "MSFT", "years": 2}',
                            ),
                        )
                    ],
                )
            )
        ]
    )
    parsed = OpenAICompatibleLLMInterface._parse_openai_response(fake_oai_resp)
    assert parsed.thought == "Need live financials."
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0].id == "call_abc"
    assert parsed.tool_calls[0].args == {"symbol": "MSFT", "years": 2}


# ── 3. ReActAgent native multi-turn loop, parallel tool calls & fallback ────


class _ScriptedNativeLLM:
    supports_native_tools = True
    provider_name = "ScriptedNative"

    def __init__(self, turns: List[LLMResponse]):
        self.turns = list(turns)
        self.calls: List[Dict[str, Any]] = []

    def generate_turn(
        self,
        messages: List[Dict[str, Any]],
        system_instruction: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "tools": [t["name"] for t in (tools or [])],
            }
        )
        return self.turns.pop(0)

    def generate(self, prompt: str, retry_count: int = 3, stop=None) -> str:
        return "best effort"


class _StubScrapeTool(Tool):
    def __init__(self):
        self.visited: List[str] = []
        self._lock = threading.Lock()
        super().__init__()

    @property
    def name(self) -> str:
        return "scrape"

    @property
    def description(self) -> str:
        return "Stub scraper"

    def execute(self, url: str) -> str:
        with self._lock:
            self.visited.append(url)
        return f"Verified content from {url}"


def test_native_agent_enforces_tool_use_and_executes_parallel_tool_calls():
    scraper = _StubScrapeTool()
    tm = ToolManager()
    tm.register_tool(ThinkTool())
    tm.register_tool(scraper)

    llm = _ScriptedNativeLLM(
        [
            # Turn 1: tries to answer from parametric memory -> must be intercepted!
            LLMResponse(text="Unverified guess from memory.", thought="I think I know."),
            # Turn 2: emits TWO parallel scrape tool calls in a single turn
            LLMResponse(
                thought="Scraping both primary sources concurrently.",
                tool_calls=[
                    ToolCall(name="scrape", args={"url": "https://a.example.com"}, id="c1"),
                    ToolCall(name="scrape", args={"url": "https://b.example.com"}, id="c2"),
                ],
            ),
            # Turn 3: grounded final answer
            LLMResponse(
                thought="Both sources agree.",
                text="Confirmed answer citing https://a.example.com and https://b.example.com.",
            ),
        ]
    )

    agent = ReActAgent(llm=llm, tool_manager=tm, max_iterations=6)  # type: ignore[arg-type]
    answer = agent.run("Verify across two sources")

    assert "Confirmed answer" in answer
    # Think tool must be excluded from native tool declarations
    assert llm.calls[0]["tools"] == ["scrape"]
    assert set(scraper.visited) == {"https://a.example.com", "https://b.example.com"}

    trace = agent.get_execution_trace()
    sources = _extract_sources(trace)
    assert sources == ["https://a.example.com", "https://b.example.com"]


def test_native_chain_rotates_mid_conversation_on_quota_error():
    class FailingPrimary:
        supports_native_tools = True
        provider_name = "GeminiPrimary"

        def generate_turn(self, messages, system_instruction=None, tools=None, retry_count=3, stop=None):
            raise Exception("HTTP 429 Resource exhausted")

    fallback = _ScriptedNativeLLM(
        [
            LLMResponse(
                thought="Fallback provider taking over.",
                tool_calls=[ToolCall(name="scrape", args={"url": "https://ok.example.com"}, id="f1")],
            ),
            LLMResponse(text="Answered via fallback provider."),
        ]
    )
    tm = ToolManager()
    tm.register_tool(_StubScrapeTool())

    switches = []
    chain = ModelFallbackChain(
        interfaces=[FailingPrimary(), fallback],  # type: ignore[list-item]
        switch_callback=lambda a, b: switches.append((a, b)),
    )
    assert chain.supports_native_tools is True

    agent = ReActAgent(llm=chain, tool_manager=tm, max_iterations=5)  # type: ignore[arg-type]
    result = agent.run("Test failover")
    assert result == "Answered via fallback provider."
    assert switches == [("GeminiPrimary", "ScriptedNative")]


# ── 4. Adaptive Deep Research: shared worker cache & FOLLOWUP round ─────────


def test_parallel_deep_research_shared_cache_and_followup_round():
    scraper = _StubScrapeTool()
    tm = ToolManager()
    tm.register_tool(scraper)

    class OrchestratorAndWorkerLLM:
        supports_native_tools = True

        def __init__(self):
            self._gen_lock = threading.Lock()
            self.eval_calls = 0

        def generate(self, prompt: str, retry_count: int = 3, stop=None) -> str:
            with self._gen_lock:
                if "Break the following question" in prompt:
                    # Both workers will scrape the same landing page to test shared_cache
                    return "1. Identify mediator org\n2. Check Geneva 2023 talks"
                if "research evaluator" in prompt.lower():
                    self.eval_calls += 1
                    if self.eval_calls == 1:
                        return "FOLLOWUP: Find the COO of the Shaikh Group"
                    return "SATISFIED"
                return "Yannis Pallikaris is COO of the Shaikh Group (https://shaikh.example.com/team)."

        def generate_turn(self, messages, system_instruction=None, tools=None, retry_count=3, stop=None):
            has_tool_obs = any(m.get("role") == "tool" for m in messages)
            user_q = messages[0]["content"]
            if not has_tool_obs:
                target = (
                    "https://shaikh.example.com/team"
                    if "COO" in user_q
                    else "https://shaikh.example.com/event"
                )
                return LLMResponse(
                    thought="Fetch source",
                    tool_calls=[ToolCall(name="scrape", args={"url": target}, id="w1")],
                )
            return LLMResponse(text=f"Resolved: {user_q}")

    llm = OrchestratorAndWorkerLLM()
    deep_agent = ParallelResearchAgent(
        llm=llm,  # type: ignore[arg-type]
        tool_manager=tm,
        max_sub_queries=2,
        sub_iterations=3,
        max_workers=1,  # deterministic ordering so worker 2 hits worker 1's shared cache
        max_rounds=2,
    )

    statuses = []
    final = deep_agent.run(
        "Who is the COO of the Geneva mediator?",
        sub_status_callback=lambda idx, st, q=None, error=None: statuses.append((idx, st)),
    )

    assert "Yannis Pallikaris" in final
    # Round 1 had 2 sub-queries scraping identical /event URL -> shared cache must deduplicate to 1 network hit!
    assert scraper.visited.count("https://shaikh.example.com/event") == 1
    # Round 2 FOLLOWUP scraped /team
    assert scraper.visited.count("https://shaikh.example.com/team") == 1
    # Trace propagates real visited URLs for citation extraction
    assert _extract_sources(deep_agent.get_execution_trace()) == [
        "https://shaikh.example.com/event",
        "https://shaikh.example.com/team",
    ]


# ── 5. CLI --json output & runtime override flags ───────────────────────────


def test_cli_json_mode_outputs_clean_json(monkeypatch, capsys):
    scraper = _StubScrapeTool()
    tm = ToolManager()
    tm.register_tool(scraper)
    llm = _ScriptedNativeLLM(
        [
            LLMResponse(
                thought="Scraping source",
                tool_calls=[ToolCall(name="scrape", args={"url": "https://src.example.com"}, id="j1")],
            ),
            LLMResponse(text="JSON mode verified."),
        ]
    )
    fake_agent = ReActAgent(llm=llm, tool_manager=tm, max_iterations=4)  # type: ignore[arg-type]
    monkeypatch.setattr("webresearch.cli.initialize_agent", lambda allow_code=None, quiet=False: fake_agent)
    monkeypatch.setattr("webresearch.cli._save_trace", lambda *a, **kw: None)
    monkeypatch.setattr("webresearch.cli.save_to_history", lambda *a, **kw: None)

    ans = _run_query("Test JSON output", interactive=False, as_json=True)
    assert ans == "JSON mode verified."

    captured = capsys.readouterr().out
    payload = json.loads(captured)
    assert payload["query"] == "Test JSON output"
    assert payload["mode"] == "single"
    assert payload["answer"] == "JSON mode verified."
    assert payload["error"] is False
    assert payload["sources"] == ["https://src.example.com"]
    assert payload["steps"] == 2


def test_cli_parser_supports_v3_flags():
    parser = _build_parser()
    args = parser.parse_args(["--json", "--model", "gemini-2.5-pro", "--max-iterations", "25", "query"])
    assert args.json is True
    assert args.model == "gemini-2.5-pro"
    assert args.max_iterations == 25


def test_research_panel_maintains_fixed_height_and_suppresses_stream_logs():
    import io
    import logging
    import time
    from rich.console import Console
    from webresearch.agent import Step
    from webresearch.tui import ResearchPanel, suppress_stream_logs

    buf = io.StringIO()
    c = Console(file=buf, width=100, force_terminal=False)
    panel = ResearchPanel("Multi\nline\nquery?", 15, time.time())

    c.print(panel)
    h_initial = len(buf.getvalue().strip().splitlines())

    buf.truncate(0)
    buf.seek(0)
    panel.update(
        3,
        Step(
            thought="Line 1 of thought\nLine 2 of thought\nLine 3 of thought",
            action="scrape",
            action_input={"url": "https://example.com/a\nb"},
            observation="x" * 500,
        ),
    )
    c.print(panel)
    h_multiline = len(buf.getvalue().strip().splitlines())

    buf.truncate(0)
    buf.seek(0)
    panel.done = True
    c.print(panel)
    h_done = len(buf.getvalue().strip().splitlines())

    assert h_initial == h_multiline == h_done, "ResearchPanel height must stay constant across refreshes"

    # StreamHandler logs must be silenced inside suppress_stream_logs()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with suppress_stream_logs():
            root.warning("should not tear Live terminal")
        assert stream.getvalue() == ""
    finally:
        root.removeHandler(handler)


def test_pdf_extract_query_jumps_to_matching_page(monkeypatch):
    import io
    from webresearch.tools.pdf import PDFExtractTool

    class _FakePage:
        def __init__(self, text, tables=None):
            self._text = text
            self._tables = tables or []

        def extract_text(self):
            return self._text

        def extract_tables(self):
            return self._tables

        def find_tables(self):
            return []

    class _FakePDF:
        def __init__(self):
            self.pages = [
                _FakePage("Table of Contents\n1. Strategy"),
                _FakePage("General governance and board overview"),
                _FakePage(
                    "Environmental KPIs 2023\nScope 1 GHG emissions",
                    tables=[[["Metric", "2023"], ["Scope 1 GHG", "4.03 Mt"]]],
                ),
            ]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("webresearch.tools.pdf.pdfplumber.open", lambda _b: _FakePDF())
    tool = PDFExtractTool(max_length=8000)
    out = tool._extract(io.BytesIO(b"%PDF"), "https://vw.example.com/2023.pdf", "all", query="Scope 1")
    assert "--- Page 3 ---" in out
    assert "4.03 Mt" in out
    assert "--- Page 1 ---" not in out
    assert "--- Page 2 ---" not in out


def test_scraper_prefers_article_body_over_noisy_main_wrapper():
    from webresearch.tools.scrape import ScrapeTool

    noise = "Trending ticker item. " * 150
    article = "The Shaikh Group mediated the secret US-China AI safety talks in Geneva. " * 8
    html = f"""
    <html><body>
      <main>
        <div class="trending-ticker">{noise}</div>
        <div class="article-body"><p>{article}</p></div>
      </main>
    </body></html>
    """
    out = ScrapeTool(max_length=4000)._parse_html(html, "https://news.example.com/story")
    assert "The Shaikh Group mediated" in out
    assert "Trending ticker item" not in out


def test_native_anti_search_loop_hint_and_final_synthesis_turn():
    class _StubSearch(Tool):
        @property
        def name(self):
            return "search"

        @property
        def description(self):
            return "Stub search"

        def execute(self, query: str) -> str:
            return f"Results for {query}"

    tm = ToolManager()
    tm.register_tool(_StubSearch())

    llm = _ScriptedNativeLLM(
        [
            LLMResponse(tool_calls=[ToolCall(name="search", args={"query": "q1"}, id="s1")]),
            LLMResponse(tool_calls=[ToolCall(name="search", args={"query": "q2"}, id="s2")]),
            LLMResponse(tool_calls=[ToolCall(name="search", args={"query": "q3"}, id="s3")]),
            LLMResponse(tool_calls=[ToolCall(name="search", args={"query": "q4"}, id="s4")]),
            # Final post-budget synthesis turn (called with tools=None)
            LLMResponse(text="Synthesized from full tool history without truncation."),
        ]
    )

    agent = ReActAgent(llm=llm, tool_manager=tm, max_iterations=4)  # type: ignore[arg-type]
    ans = agent.run("Test anti-loop and post-budget synthesis")
    assert ans == "Synthesized from full tool history without truncation."

    # 5th call is the post-loop synthesis call (tools=[]) and sees the 3-search AGENT HINT
    assert len(llm.calls) == 5
    assert llm.calls[4]["tools"] == []
    tool_msgs = [m["content"] for m in llm.calls[4]["messages"] if m.get("role") == "tool"]
    assert any("AGENT HINT: You have run 3+ consecutive searches" in c for c in tool_msgs)


def test_latex_normalization_source_deduplication_and_json_file_save(tmp_path):
    from webresearch.cli import _save_output_file
    from webresearch.tui import extract_and_deduplicate_sources, normalize_terminal_prose

    raw = (
        "### **1. Emissions Comparison**\n"
        "* **Company A:** **4.03 million tons of $\\text{CO}_2\\text{e}$** and $\\text{CH}_4$.\n"
        "* Price stayed between $100 and $200.\n\n"
        "---\n\n"
        "### **Primary Source References**\n"
        "* **Company A:**\n"
        "  * [AR24 Report](https://a.example.com/report.pdf)\n"
        "  * [Portal](https://b.example.com/climate.html)\n"
    )

    body, sources = extract_and_deduplicate_sources(
        raw,
        trace_sources=["https://visited.example.com/main.pdf", "https://a.example.com/report.pdf"],
    )
    assert "CO₂e" in body
    assert "CH₄" in body
    assert "$100 and $200" in body  # Currency must NOT be mangled!
    assert "Primary Source References" not in body
    assert sources == [
        "https://visited.example.com/main.pdf",
        "https://a.example.com/report.pdf",
        "https://b.example.com/climate.html",
    ]

    # Saving to .json must write valid JSON, not plain text headers
    json_out = tmp_path / "out.json"
    _save_output_file(str(json_out), "My Query", raw, sources, 12.34, steps=5, mode="deep", sub_queries=2)
    saved = json.loads(json_out.read_text(encoding="utf-8"))
    assert saved["query"] == "My Query"
    assert saved["sub_queries"] == 2
    assert "CO₂e" in saved["answer"]
    assert len(saved["sources"]) == 3


def test_tabular_mixed_iso_date_and_year_sorts_chronologically():
    from webresearch.tools.tabular import TabularDataTool

    csv_data = (
        "Name,Date,Score\n"
        "ModelC,2023-03-14,100\n"
        "ModelA,2021,50\n"
        "ModelB,2022-05-01,80\n"
        "ModelD,2024-01-10,120\n"
    )
    out = TabularDataTool()._analyze_csv_text(
        csv_data,
        url="https://data.example.com/models.csv",
        sort_by="Date",
        descending=False,
    )
    # Chronological order must put ModelA (2021) < ModelB (2022-05-01) < ModelC (2023-03-14) < ModelD (2024-01-10)
    assert out.index("ModelA") < out.index("ModelB") < out.index("ModelC") < out.index("ModelD")


def test_gemini_contents_merges_consecutive_user_turns():
    messages = [
        {"role": "user", "content": "Task"},
        {
            "role": "assistant",
            "tool_calls": [ToolCall(name="search", args={"query": "x"}, id="c1")],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "search", "content": "obs"},
        {"role": "user", "content": "Budget reached, synthesize now."},
    ]
    contents = LLMInterface._build_gemini_contents(messages)
    # Tool response (role="user") + budget synthesis prompt (role="user") must merge into one user turn
    assert [c.role for c in contents] == ["user", "model", "user"]
    assert len(contents[2].parts) == 2


def test_code_executor_approval_callback_gate_and_ast_priority(tmp_path):
    from webresearch import Config, build_tool_manager
    from webresearch.tools.code_executor import CodeExecutorTool

    prompted = []

    def decline_cb(snippet: str) -> bool:
        prompted.append(snippet)
        return False

    ws = tmp_path / "agent_workspace"
    tool = CodeExecutorTool(workspace_dir=ws, approval_callback=decline_cb)

    # 1. AST-blocked code must be rejected BEFORE bothering the user with a prompt
    blocked = tool.execute("import subprocess\nsubprocess.run(['id'])")
    assert "Sandbox error" in blocked
    assert prompted == []

    # 2. Safe code triggers approval callback; declining prevents execution
    declined = tool.execute("print(2 + 2)")
    assert "User declined code execution" in declined
    assert len(prompted) == 1

    # 3. Approving runs the code normally
    approved_tool = CodeExecutorTool(workspace_dir=ws, approval_callback=lambda _s: True)
    ran = approved_tool.execute("print(2 + 2)")
    assert "4" in ran

    # 4. Factory registers execute_code when code_approval_callback is supplied (TUI),
    #    and leaves it unregistered when both allow_code=False and callback=None (headless)
    cfg = Config()
    cfg.serper_api_key = "dummy"
    tm_tui = build_tool_manager(cfg, allow_code=False, code_approval_callback=decline_cb)
    assert tm_tui.get_tool("execute_code") is not None
    assert tm_tui.get_tool("execute_code").approval_callback is decline_cb  # type: ignore[union-attr]

    tm_headless = build_tool_manager(cfg, allow_code=False)
    assert tm_headless.get_tool("execute_code") is None


def test_headless_code_skip_notifies_json_and_terminal(monkeypatch, capsys, tmp_path):
    import io
    from rich.console import Console
    from webresearch.tools.code_executor import CodeExecutorTool
    from webresearch.tui import print_result_block

    # 1. Headless --json surfaces code_execution_blocked=True when the agent attempts execute_code
    def fake_init(allow_code=None, quiet=False, interactive_approval=False, code_approval_callback=None):
        tm = ToolManager()
        tm.register_tool(
            CodeExecutorTool(
                workspace_dir=tmp_path / "ws",
                approval_callback=code_approval_callback,
            )
        )
        llm = _ScriptedNativeLLM(
            [
                LLMResponse(
                    thought="Let me compute this.",
                    tool_calls=[ToolCall(name="execute_code", args={"code": "print(1 + 1)"}, id="c1")],
                ),
                LLMResponse(text="Analytical answer: 2."),
            ]
        )
        return ReActAgent(llm=llm, tool_manager=tm, max_iterations=4)  # type: ignore[arg-type]

    monkeypatch.setattr("webresearch.cli.initialize_agent", fake_init)
    monkeypatch.setattr("webresearch.cli._save_trace", lambda *a, **kw: None)
    monkeypatch.setattr("webresearch.cli.save_to_history", lambda *a, **kw: None)

    ans = _run_query("Compute 1+1", interactive=False, as_json=True)
    assert ans == "Analytical answer: 2."
    payload = json.loads(capsys.readouterr().out)
    assert payload["code_execution_blocked"] is True
    assert any(
        "disabled in headless mode without --allow-code" in str(step.get("observation", ""))
        for step in payload["trace"]
    )

    # 2. Terminal footer prints the --allow-code hint when code_execution_blocked=True
    buf = io.StringIO()
    c = Console(file=buf, width=100, force_terminal=False)
    print_result_block(
        c,
        query="Compute 1+1",
        answer="Analytical answer: 2.",
        sources=[],
        duration=1.2,
        n_steps=2,
        code_execution_blocked=True,
    )
    rendered = buf.getvalue()
    assert "--allow-code" in rendered
    assert "Python execution was skipped" in rendered


def test_normalize_terminal_prose_handles_display_and_nested_latex_and_preserves_currency():
    from webresearch.tui import normalize_terminal_prose, status_phrase

    raw = (
        "Combined: $4.74 + 2.42 = \\mathbf{7.16\\text{ million metric tons}}$ of $\\text{CO}_2$\n\n"
        "$$\\text{Percentage Reduction} = \\frac{\\text{Combined}_{2021} - \\text{Combined}_{2023}}"
        "{\\text{Combined}_{2021}} \\times 100$$\n\n"
        "$$\\frac{7.16 - 5.99}{7.16} \\times 100 \\approx \\mathbf{16.34\\%}$$\n\n"
        "Budget stayed between $100 and $200."
    )
    out = normalize_terminal_prose(raw)
    assert "$" not in out.replace("$100", "").replace("$200", "")
    assert "4.74 + 2.42 = **7.16 million metric tons** of CO₂" in out
    assert "Percentage Reduction = (Combined₂₀₂₁ - Combined₂₀₂₃) / Combined₂₀₂₁ × 100" in out
    assert "(7.16 - 5.99) / 7.16 × 100 ≈ **16.34%**" in out
    assert "$100 and $200" in out

    # status_phrase rotates cleanly across elapsed ticks with zero latency
    p0 = status_phrase("search", step=1, elapsed=0.0)
    p1 = status_phrase("search", step=1, elapsed=3.5)
    assert p0 != p1


def test_batch_write_results_formats_md_json_and_clean_txt(tmp_path):
    from webresearch.main import write_results

    sample = [
        {
            "task": "Compute $10^{23}$ FLOPs",
            "answer": "### Result\n\nThreshold is **$10^{23}$ FLOP**.\n\n### Sources\n- https://example.org/a",
            "sources": ["https://example.org/a"],
            "execution_time": 4.2,
            "num_steps": 3,
        }
    ]

    md_path = tmp_path / "out.md"
    write_results(str(md_path), sample)
    md_text = md_path.read_text(encoding="utf-8")
    assert "## Task 1" in md_text
    assert "**10²³ FLOP**" in md_text
    assert "### Sources" in md_text

    txt_path = tmp_path / "out.txt"
    write_results(str(txt_path), sample)
    txt_text = txt_path.read_text(encoding="utf-8")
    assert "10²³ FLOP" in txt_text
    assert "**" not in txt_text
    assert "###" not in txt_text
    assert "[1] https://example.org/a" in txt_text

    json_path = tmp_path / "out.json"
    write_results(str(json_path), sample)
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["total_tasks"] == 1
    assert payload["results"][0]["sources"] == ["https://example.org/a"]


def test_search_tool_accepts_plural_queries_alias_and_caps_batch(monkeypatch):
    from webresearch.tools.search import SearchTool

    tool = SearchTool(api_key="dummy")
    called = []

    def fake_single(q: str) -> str:
        called.append(q)
        return f"Results for {q}"

    monkeypatch.setattr(tool, "_execute_single", fake_single)

    # 1. Plural `queries` list (deduped + capped at 3)
    res = tool.execute(queries=["alpha", "beta", "alpha", "gamma", "delta"])
    assert called == ["alpha", "beta", "gamma"]
    assert "Results for alpha" in res and "Results for gamma" in res
    assert "delta" not in res

    # 2. Single string passed via `queries`
    called.clear()
    res2 = tool.execute(queries="solo query")
    assert called == ["solo query"]
    assert res2 == "Results for solo query"

    # 3. Empty inputs still return clear error
    assert "Error:" in tool.execute(queries=[])








