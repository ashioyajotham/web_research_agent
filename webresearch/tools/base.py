"""
Base tool class for the agent's tool system.
Supports both structured JSON Schema declarations for native LLM function calling
and human-readable descriptions, automatically deriving JSON Schemas from
`execute()` type annotations for custom user-defined tools.
"""

import inspect
import logging
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Union, get_args, get_origin, get_type_hints

logger = logging.getLogger(__name__)

_PY_TYPE_TO_JSON_TYPE = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


def _annotation_to_json_type(annotation: Any) -> str:
    if annotation is inspect.Parameter.empty or annotation is Any:
        return "string"
    if annotation in _PY_TYPE_TO_JSON_TYPE:
        return _PY_TYPE_TO_JSON_TYPE[annotation]

    origin = get_origin(annotation)
    if origin in (list, List):
        return "array"
    if origin in (dict, Dict):
        return "object"
    if origin is Union:
        non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(non_none) == 1:
            return _annotation_to_json_type(non_none[0])
    return "string"


class Tool(ABC):
    """
    Abstract base class for all tools.

    Tools expose:
    - name: unique identifier for the tool
    - description: clear guidance on what the tool does and when to call it
    - parameters_schema: JSON Schema object for native LLM tool calling
      (auto-derived from `execute()` signature if not overridden)
    - execute: the tool implementation returning a string observation
    """

    def __init__(self):
        self._validate()

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the unique name of the tool."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Return a description of what the tool does and when to use it."""

    @property
    def parameters_schema(self) -> Dict[str, Any]:
        """
        Return a JSON Schema `object` definition for this tool's parameters.
        Subclasses may override this for richer field descriptions/enums; by default
        it is inferred automatically from `self.execute`'s signature and type hints.
        """
        sig = inspect.signature(self.execute)
        try:
            hints = get_type_hints(self.execute)
        except Exception:
            hints = {}

        properties: Dict[str, Any] = {}
        required: List[str] = []

        for param_name, param in sig.parameters.items():
            if param_name == "self" or param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue
            ann = hints.get(param_name, param.annotation)
            prop: Dict[str, Any] = {"type": _annotation_to_json_type(ann)}
            if param.default is inspect.Parameter.empty:
                required.append(param_name)
            elif param.default is not None:
                prop["default"] = param.default
            properties[param_name] = prop

        schema: Dict[str, Any] = {
            "type": "object",
            "properties": properties,
        }
        if required:
            schema["required"] = required
        return schema

    @abstractmethod
    def execute(self, **kwargs) -> str:
        """Execute the tool with the given parameters and return a string result."""

    def _validate(self) -> None:
        if not self.name:
            raise ValueError("Tool name cannot be empty")
        if not self.description:
            raise ValueError("Tool description cannot be empty")

    def __str__(self) -> str:
        return f"Tool({self.name})"

    def __repr__(self) -> str:
        return f"Tool(name={self.name}, description={self.description[:50]}...)"

    def get_info(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }
