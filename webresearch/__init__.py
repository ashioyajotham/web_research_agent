"""
Web Research Agent - An AI agent using ReAct methodology for autonomous web research.

Usage:
    From command line:
        $ webresearch

    From Python:
        from webresearch import initialize_agent

        agent = initialize_agent()
        result = agent.run("Your research question")

For more information, see: https://github.com/ashioyajotham/web_research_agent
"""

try:
    from importlib.metadata import version as _pkg_version
    __version__ = _pkg_version("web-research-agent")
except Exception:
    __version__ = "3.0.1"
__author__ = "Victor Jotham Ashioya"
__license__ = "Apache-2.0"

from .agent import ReActAgent, Step
from .config import Config, config
from .credentials import (
    delete_credential,
    get_credential,
    keyring_available,
    set_credential,
)
from .llm import LLMInterface, LLMResponse, ToolCall
from .llm_chain import ModelFallbackChain
from .llm_compat import PROVIDERS, OpenAICompatibleLLMInterface, openai_available
from .main import (
    build_llm_chain,
    build_tool_manager,
    initialize_agent,
    initialize_parallel_agent,
)
from .memory import ConversationMemory
from .parallel import ParallelResearchAgent
from .tools.browser import close_browser_sessions
from .tools import (
    BrowserScrapeTool,
    CodeExecutorTool,
    FileOpsTool,
    PDFExtractTool,
    ScrapeTool,
    SearchTool,
    TabularDataTool,
    ThinkTool,
    Tool,
    ToolManager,
)

__all__ = [
    "__version__",
    "__author__",
    "__license__",
    "initialize_agent",
    "initialize_parallel_agent",
    "build_tool_manager",
    "build_llm_chain",
    "ReActAgent",
    "ParallelResearchAgent",
    "Step",
    "Config",
    "config",
    "LLMInterface",
    "LLMResponse",
    "ToolCall",
    "OpenAICompatibleLLMInterface",
    "ModelFallbackChain",
    "openai_available",
    "PROVIDERS",
    "ConversationMemory",
    "close_browser_sessions",
    "get_credential",
    "set_credential",
    "delete_credential",
    "keyring_available",
    "Tool",
    "ToolManager",
    "ThinkTool",
    "SearchTool",
    "ScrapeTool",
    "BrowserScrapeTool",
    "CodeExecutorTool",
    "FileOpsTool",
    "PDFExtractTool",
    "TabularDataTool",
]
