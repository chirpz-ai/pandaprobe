"""Tool evidence used by the argument and selection judges."""

import json
import textwrap
from typing import Any

from pydantic import AliasChoices, BaseModel, Field


class ToolCall(BaseModel):
    """A named tool with recorded arguments and optional context."""

    name: str
    type: str | None = Field(default=None, description="Invocation type when explicitly recorded")
    description: str | None = None
    reasoning: str | None = None
    parameters: Any = Field(
        default=None,
        validation_alias=AliasChoices("parameters", "input_parameters", "inputParameters"),
        serialization_alias="input_parameters",
    )
    output: Any = None

    def judge_fields(self) -> dict[str, Any]:
        """Use DeepEval's argument key and preserve non-object arguments under a wrapper."""
        fields = self.model_dump(by_alias=True, exclude_none=True)
        if self.parameters is not None and not isinstance(self.parameters, dict):
            fields["input_parameters"] = {"output": self.parameters}
        return fields

    def __repr__(self) -> str:
        """Match the ToolCall representation used in DeepEval's argument prompt."""
        fields = [
            f"{key}={json.dumps(value, indent=4, ensure_ascii=False)}"
            for key, value in self.judge_fields().items()
            if value or key in ("input_parameters", "output")
        ]
        return "ToolCall(\n" + textwrap.indent(",\n".join(fields), "    ") + "\n)"


def format_tools(tools: list[ToolCall]) -> str:
    """Render each tool as an indented JSON object for the selection prompt."""
    if not tools:
        return ""
    items = (textwrap.indent(json.dumps(tool.judge_fields(), indent=4), "  ") for tool in tools)
    return "[\n" + ",\n".join(items) + "\n]"
