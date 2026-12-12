"""
File operations tool for reading and writing files inside `agent_workspace/`.
Lazily creates `agent_workspace/` only on write and prevents path traversal
using `Path.is_relative_to()`.
"""

import logging
from pathlib import Path
from typing import Any, Dict, Optional

from .base import Tool

logger = logging.getLogger(__name__)


class FileOpsTool(Tool):
    """Tool for reading and writing files within an isolated workspace folder."""

    def __init__(self, max_read_length: int = 50000, workspace_dir: Optional[Path] = None):
        self.max_read_length = max_read_length
        self.safe_root = Path(workspace_dir) if workspace_dir else (Path.cwd() / "agent_workspace")
        super().__init__()

    @property
    def name(self) -> str:
        return "file_ops"

    @property
    def description(self) -> str:
        return """Read from or write to files inside the local `agent_workspace/` directory.

Parameters:
- operation (str, required): Either "read" or "write"
- path (str, required): Relative file path inside agent_workspace/
- content (str, optional): Content to write (required if operation is "write")
"""

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["read", "write"],
                    "description": 'File operation to perform: "read" or "write".',
                },
                "path": {
                    "type": "string",
                    "description": "Relative file path inside agent_workspace/.",
                },
                "content": {
                    "type": "string",
                    "description": 'UTF-8 text content to write (required when operation is "write").',
                },
            },
            "required": ["operation", "path"],
        }

    def execute(self, operation: str, path: str, content: Optional[str] = None) -> str:
        if not operation or operation not in ("read", "write"):
            return 'Error: operation must be either "read" or "write"'

        if not path or not path.strip():
            return "Error: path cannot be empty"

        try:
            safe_path = self._resolve_safe(path)
            if safe_path is None:
                return "Error: path traversal not permitted — all paths must stay within agent_workspace/"
            if operation == "read":
                return self._read_file(safe_path)
            if content is None:
                return "Error: content parameter is required for write operation"
            return self._write_file(safe_path, content)
        except Exception as e:
            logger.error("File operation failed: %s", e)
            return f"Error: File operation failed: {str(e)}"

    def _resolve_safe(self, path: str) -> Optional[Path]:
        """Resolve `path` under `safe_root` and block any escape (including sibling prefixes)."""
        try:
            root_resolved = self.safe_root.resolve()
            raw = Path(path.strip())
            if raw.is_absolute():
                candidate = (root_resolved / raw.name).resolve()
            else:
                candidate = (root_resolved / raw).resolve()

            if not candidate.is_relative_to(root_resolved):
                logger.warning("Path traversal attempt blocked: %r", path)
                return None
            return candidate
        except Exception:
            return None

    def _rel_display(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.safe_root.resolve()))
        except Exception:
            return path.name

    def _read_file(self, path: Path) -> str:
        rel = self._rel_display(path)
        try:
            if not path.exists():
                return f"Error: File not found: agent_workspace/{rel}"
            if not path.is_file():
                return f"Error: Path is not a file: agent_workspace/{rel}"

            file_size = path.stat().st_size
            content = path.read_text(encoding="utf-8")

            if len(content) > self.max_read_length:
                truncated = content[: self.max_read_length]
                truncated += (
                    f"\n\n... [Content truncated. Total size: {file_size} bytes, "
                    f"showing first {self.max_read_length} characters]"
                )
                return truncated

            return f"Content of agent_workspace/{rel}:\n{'=' * 80}\n{content}"
        except UnicodeDecodeError:
            return f"Error: File {rel} is not a UTF-8 text file"
        except PermissionError:
            return f"Error: Permission denied reading file: {rel}"
        except Exception as e:
            return f"Error reading file {rel}: {str(e)}"

    def _write_file(self, path: Path, content: str) -> str:
        rel = self._rel_display(path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            file_size = len(content.encode("utf-8"))
            return f"Successfully wrote {file_size} bytes to agent_workspace/{rel}"
        except PermissionError:
            return f"Error: Permission denied writing to file: {rel}"
        except Exception as e:
            return f"Error writing to file {rel}: {str(e)}"
