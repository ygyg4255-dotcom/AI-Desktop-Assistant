"""Core tool types: Tool, ToolResult, ToolCategory, ToolParameter and small shared helpers.

Dependency-free from executor.py and verifiers.py."""
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass, field
from enum import Enum
import inspect
from src.config import capabilities
from src.config.log import get_logger


logger = get_logger(__name__)


class ToolCategory(Enum):
    """Categories for organizing tools."""
    FILE_SYSTEM = "file_system"
    TERMINAL = "terminal"
    SYSTEM = "system"
    BROWSER = "browser"
    CODING = "coding"
    UTILITY = "utility"


@dataclass
class ToolParameter:
    """Represents a tool parameter definition."""
    name: str
    type: str  # "string", "number", "boolean", "array", "object"
    description: str
    required: bool = True
    default: Any = None
    enum: List[str] = None


@dataclass
class ToolResult:
    """Result of a tool execution."""
    success: bool
    output: Any
    error: Optional[str] = None
    requires_permission: bool = False
    permission_message: str = ""
    is_dangerous: bool = False
    message: Optional[str] = None
    # Transient multimodal payload (Anthropic base64 image block) for the model to see.
    # Kept out of ``output`` and ``repr`` so it is never JSON-serialised, logged or stored.
    image: Optional[Dict[str, Any]] = field(default=None, repr=False)
    image_kind: str = "screenshot"  # "screenshot" or "camera": picks the text placeholder
    # Extra transient content blocks (e.g. a label plus a second image) sent after ``image``.
    extra_content: List[Dict[str, Any]] = field(default_factory=list, repr=False)
    # Set by the executor: the turn resumed after this approved call already told the user what came of it.
    answered: bool = field(default=False, repr=False)

    def __post_init__(self):
        if self.message and isinstance(self.output, dict) and "message" not in self.output:
            self.output["message"] = self.message


@dataclass
class Tool:
    """Represents a registered tool."""
    name: str
    description: str
    category: ToolCategory
    parameters: List[ToolParameter]
    handler: Callable[[Dict[str, Any]], ToolResult]
    requires_permission: bool = True
    is_dangerous: bool = False
    hidden: bool = False  # callable internally, never shown to the model

    def run(self, params: Dict[str, Any], approved: bool = False) -> ToolResult:
        """Dispatch to the handler with model input sanitized.

        Approval is passed out-of-band as a keyword argument, never via the
        input dict, so model-supplied keys cannot bypass the permission gate.
        """
        blocked = capabilities.refusal(self.name)  # user toggles hold even for approved calls
        if blocked:
            return ToolResult(success=False, output=None, error=blocked)
        clean = strip_internal_keys(params)
        if approved and "approved" in inspect.signature(self.handler).parameters:
            return self.handler(clean, approved=True)
        return self.handler(clean)

    def to_api_schema(self) -> Dict[str, Any]:
        """Convert to Anthropic tool use schema format."""
        properties = {}
        required = []

        for param in self.parameters:
            prop = {
                "type": param.type,
                "description": param.description
            }
            if param.enum:
                prop["enum"] = param.enum
            if param.default is not None:
                prop["default"] = param.default
            properties[param.name] = prop

            if param.required:
                required.append(param.name)

        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": properties,
                "required": required
            }
        }


def strip_internal_keys(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Remove reserved "_"-prefixed keys from model-supplied tool input."""
    return {k: v for k, v in (params or {}).items() if not str(k).startswith("_")}


def _tool_error(message: str) -> ToolResult:
    return ToolResult(success=False, output=None, error=message)


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y")
    return bool(value)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 for ch in text)
