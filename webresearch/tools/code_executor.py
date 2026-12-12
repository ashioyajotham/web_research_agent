"""
Opt-in Python code execution tool (`--allow-code` / `ALLOW_CODE_EXECUTION=true`).
Uses `sys.executable`, shares `agent_workspace/` with `FileOpsTool`, strips
sensitive environment secrets, and applies hardened AST static checks.

Note: AST checks are defense-in-depth, not an OS/container security boundary;
this tool is therefore disabled by default unless opted into.
"""

import ast
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .base import Tool

logger = logging.getLogger(__name__)

_BLOCKED_MODULES = frozenset(
    {
        "subprocess",
        "socket",
        "socketserver",
        "urllib",
        "urllib3",
        "http",
        "requests",
        "httpx",
        "aiohttp",
        "websocket",
        "websockets",
        "playwright",
        "ftplib",
        "smtplib",
        "telnetlib",
        "imaplib",
        "poplib",
        "nntplib",
        "paramiko",
        "fabric",
        "ctypes",
        "cffi",
        "pty",
        "multiprocessing",
        "winreg",
        "msilib",
        "msvcrt",
        "importlib",
        "builtins",
        "inspect",
        "shutil",
    }
)

_BLOCKED_OS_ATTRS = frozenset(
    {
        "system",
        "popen",
        "popen2",
        "popen3",
        "popen4",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "execlp",
        "execlpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
        "fork",
        "forkpty",
        "kill",
        "killpg",
        "abort",
        "putenv",
        "unsetenv",
        "environ",
    }
)

_BLOCKED_BUILTINS = frozenset(
    {
        "eval",
        "exec",
        "__import__",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "breakpoint",
    }
)

_SENSITIVE_ENV_PREFIXES = (
    "GEMINI",
    "SERPER",
    "GROQ",
    "OPENROUTER",
    "DEEPSEEK",
    "OLLAMA",
    "OPENAI",
    "ANTHROPIC",
    "HUGGING",
    "HF_",
    "AWS",
    "AZURE",
    "GCP",
    "GOOGLE",
    "GITHUB",
    "PYPI",
)

_SENSITIVE_ENV_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_CREDENTIAL")


def _is_sensitive_env_var(name: str) -> bool:
    upper = name.upper()
    return any(upper.startswith(p) for p in _SENSITIVE_ENV_PREFIXES) or any(
        upper.endswith(s) for s in _SENSITIVE_ENV_SUFFIXES
    )


def _check_code_safety(code: str) -> Optional[str]:
    """
    Analyse Python source with AST and return an error string if disallowed
    constructs are detected, else None.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        hint = ""
        if "triple-quoted" in str(e) or "unterminated" in str(e):
            hint = (
                " Tip: avoid triple-quoted strings; use single/double quotes "
                "with escaped characters instead."
            )
        return f"Syntax error in code: {e}{hint}"

    os_aliases = {"os"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top == "os" and alias.asname:
                    os_aliases.add(alias.asname)
                if top in _BLOCKED_MODULES:
                    return (
                        f"Sandbox blocked: cannot import '{alias.name}'. "
                        "Network, introspection, and process modules are not allowed."
                    )

        elif isinstance(node, ast.ImportFrom):
            if node.module:
                top = node.module.split(".")[0]
                if top in _BLOCKED_MODULES:
                    return (
                        f"Sandbox blocked: cannot import from '{node.module}'. "
                        "Network, introspection, and process modules are not allowed."
                    )
                if top == "os":
                    for alias in node.names:
                        if alias.name == "*" or alias.name in _BLOCKED_OS_ATTRS:
                            return (
                                f"Sandbox blocked: cannot import '{alias.name}' from 'os'. "
                                "Process execution and environment access are not allowed."
                            )

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id in os_aliases
                and node.attr in _BLOCKED_OS_ATTRS
            ):
                return (
                    f"Sandbox blocked: 'os.{node.attr}' is not allowed. "
                    "Use os.path and os.listdir for file operations."
                )

        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _BLOCKED_BUILTINS:
                return (
                    f"Sandbox blocked: '{node.func.id}' is not permitted. "
                    "Dynamic code execution and reflection bypasses are not allowed."
                )

    return None


class CodeExecutorTool(Tool):
    """Tool for executing Python calculations and data-processing snippets."""

    def __init__(
        self,
        timeout: int = 60,
        max_output_length: int = 10000,
        workspace_dir: Optional[Path] = None,
        approval_callback: Optional[Callable[[str], bool]] = None,
    ):
        self.timeout = timeout
        self.max_output_length = max_output_length
        self.workspace_dir = (
            Path(workspace_dir) if workspace_dir else (Path.cwd() / "agent_workspace")
        )
        self.approval_callback = approval_callback
        super().__init__()

    @property
    def name(self) -> str:
        return "execute_code"

    @property
    def description(self) -> str:
        return """Execute Python code in `agent_workspace/` and return stdout/stderr.

Parameters:
- code (str, required): Python snippet for calculations or CSV/JSON analysis

Notes:
- Runs inside `agent_workspace/` (shares files read/written by `file_ops`)
- Network and subprocess modules are blocked
- Avoid triple-quoted strings inside JSON arguments
"""

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Self-contained Python code to execute inside agent_workspace/ (print results to stdout).",
                }
            },
            "required": ["code"],
        }

    def execute(self, code: str) -> str:
        if not code or not code.strip():
            return "Error: Code cannot be empty"

        safety_error = _check_code_safety(code)
        if safety_error:
            logger.warning("Code blocked by sandbox: %s", safety_error)
            return f"Sandbox error: {safety_error}"

        if self.approval_callback is not None:
            try:
                decision = self.approval_callback(code)
            except Exception as exc:
                logger.warning("Code approval callback failed: %s", exc)
                decision = False
            if isinstance(decision, str):
                return decision
            if not bool(decision):
                return (
                    "User declined code execution for this snippet. "
                    "Do not retry execute_code for this step; answer analytically or use tabular_data instead."
                )

        code_path: Optional[str] = None
        try:
            logger.info("Executing Python snippet (%d chars)", len(code))

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if not _is_sensitive_env_var(k)
            }
            clean_env.setdefault("PATH", os.environ.get("PATH", ""))

            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".py",
                prefix="_exec_",
                dir=self.workspace_dir,
                encoding="utf-8",
                delete=False,
            ) as tmp:
                tmp.write(code)
                code_path = tmp.name

            result = subprocess.run(
                [sys.executable, code_path],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                cwd=str(self.workspace_dir),
                env=clean_env,
            )

            output = ""
            if result.stdout:
                output += "STDOUT:\n" + result.stdout
            if result.stderr:
                if output:
                    output += "\n\n"
                output += "STDERR:\n" + result.stderr
            if not output:
                output = "Code executed successfully with no output."
            if result.returncode != 0:
                output += f"\n\nReturn code: {result.returncode}"

            return self._truncate_output(output)

        except subprocess.TimeoutExpired:
            logger.error("Code execution timed out after %ss", self.timeout)
            return f"Error: Code execution timed out after {self.timeout} seconds"
        except FileNotFoundError:
            logger.error("Python interpreter not found: %s", sys.executable)
            return "Error: Python interpreter not found."
        except Exception as e:
            logger.error("Unexpected error during code execution: %s", e)
            return f"Error: Unexpected error during code execution: {str(e)}"
        finally:
            if code_path and os.path.exists(code_path):
                try:
                    os.remove(code_path)
                except OSError:
                    pass

    def _truncate_output(self, output: str) -> str:
        if len(output) <= self.max_output_length:
            return output
        truncated = output[: self.max_output_length]
        truncated += (
            f"\n\n... [Output truncated. Total length: {len(output)} chars, "
            f"showing first {self.max_output_length}]"
        )
        return truncated
