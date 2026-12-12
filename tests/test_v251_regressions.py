"""Regression tests for v2.5.1 security, reliability, and efficiency fixes."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

import webresearch
from webresearch import Config, ReActAgent, build_tool_manager, initialize_agent, initialize_parallel_agent
from webresearch.cli import _build_parser, _extract_sources, _mask_secret, _prompt_optional_key, _prompt_required_key
from webresearch.credentials import get_credential
from webresearch.llm_chain import ModelFallbackChain
from webresearch.llm_compat import _is_rate_limit_error
from webresearch.parallel import ParallelResearchAgent
from webresearch.tools import ToolManager
from webresearch.tools.code_executor import CodeExecutorTool, _check_code_safety, _is_sensitive_env_var
from webresearch.tools.file_ops import FileOpsTool
from webresearch.tools.scrape import ScrapeTool, validate_public_http_url
from webresearch.tools.search import _unwrap_yahoo_redirect


# ── 1. Public exports & unified factory ─────────────────────────────────────


def test_public_api_exports_initialize_agent():
    assert callable(initialize_agent)
    assert callable(initialize_parallel_agent)
    assert hasattr(webresearch, "initialize_agent")


def test_tool_manager_opt_in_code_execution():
    cfg = Config()
    cfg.serper_api_key = "dummy"
    tm_default = build_tool_manager(cfg, allow_code=False)
    assert tm_default.get_tool("think") is not None
    assert tm_default.get_tool("search") is not None
    assert tm_default.get_tool("scrape") is not None
    assert tm_default.get_tool("file_ops") is not None
    assert tm_default.get_tool("execute_code") is None

    tm_opt_in = build_tool_manager(cfg, allow_code=True)
    assert tm_opt_in.get_tool("execute_code") is not None


# ── 2. Credential precedence & lazy Config ──────────────────────────────────


def test_keyring_is_primary_and_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "env-fallback-key")
    monkeypatch.setattr("webresearch.credentials._KEYRING_AVAILABLE", True)
    fake_kr = MagicMock()
    fake_kr.get_password.return_value = "keyring-primary-key"
    monkeypatch.setattr("webresearch.credentials._keyring", fake_kr, raising=False)

    assert get_credential("GEMINI_API_KEY") == "keyring-primary-key"

    # When keyring has no entry, falls back cleanly to environment variable
    fake_kr.get_password.return_value = None
    assert get_credential("GEMINI_API_KEY") == "env-fallback-key"


def test_config_is_lazy_on_instantiation(monkeypatch):
    import sys

    cfg_module = sys.modules["webresearch.config"]
    calls = []
    monkeypatch.setattr(
        cfg_module,
        "get_credential",
        lambda key: (calls.append(key), "val")[1],
    )
    cfg = Config()
    assert calls == [], "Config() must not touch keyring/credentials until a key property is accessed"
    assert cfg.gemini_api_key == "val"
    assert calls == ["GEMINI_API_KEY"]


# ── 3. ReAct parser: balanced JSON braces, raw newlines, hallucinated turns ─


def test_parse_json_with_braces_and_newlines_inside_code_string():
    agent = ReActAgent(llm=MagicMock(), tool_manager=ToolManager())
    resp = (
        "Thought: Run calculation.\n"
        "Action: execute_code\n"
        'Action Input: {"code": "data = {\'a\': 10, \'b\': 20}\nprint(f\'{data}\')"}'
    )
    _, action, action_input, final = agent._parse_response(resp)
    assert action == "execute_code"
    assert final is None
    assert action_input is not None
    assert "data = {'a': 10, 'b': 20}" in action_input["code"]


def test_action_takes_priority_over_hallucinated_observation_and_final_answer():
    agent = ReActAgent(llm=MagicMock(), tool_manager=ToolManager())
    resp = (
        "Thought: I need to search first.\n"
        "Action: search\n"
        'Action Input: {"query": "Shaikh Group COO"}\n'
        "Observation: Hallucinated snippet saying Jane Doe is COO.\n"
        "Thought: Now I know.\n"
        "Final Answer: Jane Doe"
    )
    _, action, action_input, final = agent._parse_response(resp)
    assert action == "search"
    assert action_input == {"query": "Shaikh Group COO"}
    assert final is None


# ── 4. Rate-limit error classification & fast fallback rotation ─────────────


def test_rate_limit_classifier_does_not_match_generate():
    assert _is_rate_limit_error(Exception("Failed to generate response: invalid model")) is False
    assert _is_rate_limit_error(Exception("Content moderation check failed")) is False
    assert _is_rate_limit_error(Exception("Error code: 429 - Rate limit reached")) is True
    assert _is_rate_limit_error(Exception("Daily quota exceeded")) is True


def test_fallback_chain_fails_fast_to_next_provider():
    calls = []

    class PrimaryLLM:
        provider_name = "Primary"

        def generate(self, prompt: str, retry_count: int = 3, stop=None) -> str:
            calls.append(("primary", retry_count))
            raise Exception("HTTP 429 Per-minute rate limit hit")

    class SecondaryLLM:
        provider_name = "Secondary"

        def generate(self, prompt: str, retry_count: int = 3, stop=None) -> str:
            calls.append(("secondary", retry_count))
            return "fallback answer"

    switched = []
    chain = ModelFallbackChain(
        interfaces=[PrimaryLLM(), SecondaryLLM()],  # type: ignore[list-item]
        switch_callback=lambda a, b: switched.append((a, b)),
    )
    out = chain.generate("hello")
    assert out == "fallback answer"
    # Primary must be called with retry_count=1 so it rotates immediately without sleeping
    assert calls[0] == ("primary", 1)
    assert calls[1] == ("secondary", 3)
    assert switched == [("Primary", "Secondary")]


# ── 5. Parallel error callback compatibility ────────────────────────────────


def test_parallel_error_callback_accepts_error_kwarg(monkeypatch):
    llm = MagicMock()
    llm.generate.side_effect = ["1. Sub A\n2. Sub B", "SATISFIED", "Synthesized output"]
    tm = MagicMock()
    tm.get_tool_descriptions.return_value = "No tools"
    agent = ParallelResearchAgent(llm=llm, tool_manager=tm, max_sub_queries=2, sub_iterations=1)

    def failing_sub(q, idx, cb=None):
        if idx == 1:
            raise RuntimeError("boom")
        return "ok"

    monkeypatch.setattr(agent, "_research_sub_question", failing_sub)

    events = []

    def cli_compatible_cb(idx, state, question=None, error=None):
        events.append((idx, state, error))

    res = agent.run("Test query", sub_status_callback=cli_compatible_cb)
    assert res == "Synthesized output"
    assert any(state == "error" and err == "boom" for _, state, err in events)


# ── 6. Scraper: navbar login modal, links, pagination/search, SSRF ──────────


def test_scraper_keeps_public_article_despite_navbar_login_modal():
    scraper = ScrapeTool(max_length=5000)
    article_text = " ".join(["Volkswagen reduced Scope 1 and Scope 2 emissions in 2023."] * 25)
    html = f"""
    <html><body>
      <header>
        <form id="login-form" action="/login">
          <input type="text" name="user" />
          <input type="password" name="password" />
        </form>
      </header>
      <article>
        <h1>2023 Sustainability Report</h1>
        <p>{article_text}</p>
        <a href="/reports/vw-esg-2023.pdf">Download Full 2023 ESG PDF</a>
      </article>
    </body></html>
    """
    parsed = scraper._parse_html(html, "https://example.com/sustainability")
    assert "Skipped (auth redirect)" not in parsed
    assert "Volkswagen reduced Scope 1" in parsed
    assert "https://example.com/reports/vw-esg-2023.pdf" in parsed


def test_scraper_offset_and_in_page_query():
    scraper = ScrapeTool(max_length=700)
    long_body = ("Intro paragraph. " * 40) + "SECRET_TARGET_FACT: Yannis Pallikaris is COO. " + ("Outro. " * 30)
    html = f"<html><body><article><p>{long_body}</p></article></body></html>"

    first_page = scraper._parse_html(html, "https://example.com/team", offset=0)
    assert "Content truncated" in first_page

    queried = scraper._parse_html(html, "https://example.com/team", query="Yannis Pallikaris")
    assert "Yannis Pallikaris is COO" in queried


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/data.csv",
        "http://localhost:8000/admin",
        "http://127.0.0.1:5000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/router",
    ],
)
def test_ssrf_url_validator_blocks_internal_targets(bad_url):
    assert validate_public_http_url(bad_url) is not None


def test_ssrf_url_validator_allows_public_https():
    assert validate_public_http_url("https://www.volkswagenag.com/report.pdf") is None


def test_yahoo_redirect_unwrapper():
    wrapped = "https://r.search.yahoo.com/_ylt=Awr/RV=2/RE=170/RO=10/RU=https%3a%2f%2fexample.org%2fpaper.pdf/RK=2/RS=xyz"
    assert _unwrap_yahoo_redirect(wrapped) == "https://example.org/paper.pdf"


# ── 7. FileOps & CodeExecutor shared workspace and hardened sandbox ─────────


def test_file_ops_lazy_workspace_and_sibling_prefix_traversal_blocked(tmp_path):
    ws = tmp_path / "agent_workspace"
    sibling = tmp_path / "agent_workspace_evil"
    sibling.mkdir()
    secret = sibling / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")

    fops = FileOpsTool(workspace_dir=ws)
    assert not ws.exists(), "FileOpsTool must not create agent_workspace eagerly on init"

    blocked = fops.execute("read", "../agent_workspace_evil/secret.txt")
    assert "path traversal not permitted" in blocked


def test_file_ops_and_code_executor_share_workspace(tmp_path):
    ws = tmp_path / "agent_workspace"
    fops = FileOpsTool(workspace_dir=ws)
    executor = CodeExecutorTool(workspace_dir=ws)

    write_msg = fops.execute("write", "numbers.txt", "10\n25\n65\n")
    assert "Successfully wrote" in write_msg

    out = executor.execute(
        "with open('numbers.txt', encoding='utf-8') as f:\n"
        "    vals = [int(x) for x in f.read().split()]\n"
        "print(sum(vals))"
    )
    assert "100" in out


@pytest.mark.parametrize(
    "unsafe_code",
    [
        "import requests\nrequests.get('https://example.com')",
        "import urllib.request",
        "from os import system\nsystem('id')",
        "import os as my_os\nmy_os.system('id')",
        "import os\ngetattr(os, 'system')('id')",
    ],
)
def test_hardened_ast_sandbox_blocks_new_escape_vectors(unsafe_code):
    err = _check_code_safety(unsafe_code)
    assert err is not None
    assert "Sandbox blocked" in err


def test_sensitive_env_vars_stripped():
    assert _is_sensitive_env_var("GROQ_API_KEY") is True
    assert _is_sensitive_env_var("OPENROUTER_API_KEY") is True
    assert _is_sensitive_env_var("DEEPSEEK_API_KEY") is True
    assert _is_sensitive_env_var("CUSTOM_AUTH_TOKEN") is True
    assert _is_sensitive_env_var("PATH") is False


# ── 8. CLI source extraction & flags ────────────────────────────────────────


def test_extract_sources_prefers_visited_scrape_js_and_pdf():
    trace = [
        {
            "action": "search",
            "action_input": {"query": "test"},
            "observation": "1. Unvisited https://noise.example.com/ad",
        },
        {
            "action": "scrape_js",
            "action_input": {"url": "https://visited.example.com/app"},
            "observation": "Rendered content",
        },
        {
            "action": "pdf_extract",
            "action_input": {"url": "https://visited.example.com/report.pdf"},
            "observation": "PDF table",
        },
    ]
    sources = _extract_sources(trace)
    assert sources == [
        "https://visited.example.com/app",
        "https://visited.example.com/report.pdf",
    ]


def test_cli_parser_supports_headless_and_allow_code_flags():
    parser = _build_parser()
    args = parser.parse_args(["--deep", "--allow-code", "What is X?"])
    assert args.deep is True
    assert args.allow_code is True
    assert args.query == "What is X?"


def test_api_key_prompts_hide_secret_input_but_show_url_input(monkeypatch):
    captured_kwargs = []

    def fake_ask(prompt_text, **kwargs):
        captured_kwargs.append(kwargs)
        return "AIzaSySuperSecretKey1234"

    monkeypatch.setattr("webresearch.cli.Prompt.ask", fake_ask)
    monkeypatch.setattr("webresearch.cli.get_credential", lambda _k: None)
    monkeypatch.setattr("webresearch.cli.console", MagicMock())

    val = _prompt_required_key(1, "Gemini API Key", "https://example.com", "GEMINI_API_KEY")
    assert val == "AIzaSySuperSecretKey1234"
    assert captured_kwargs[-1].get("password") is True

    cleared = []
    _prompt_optional_key(3, "Groq API Key", "optional", "https://groq.com", "GROQ_API_KEY", cleared, mask=True)
    assert captured_kwargs[-1].get("password") is True

    _prompt_optional_key(5, "Ollama Base URL", "optional", "http://localhost:11434/v1", "OLLAMA_BASE_URL", cleared, mask=False)
    assert captured_kwargs[-1].get("password") is False

    # Short secrets must never expose their characters in the masked preview
    assert _mask_secret("short") == "••••••••"
    assert _mask_secret("AIzaSySuperSecretKey1234") == "••••••••1234"

