"""Per-turn tool catalog. The advertised tools and the dispatch table are one snapshot."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import mcp_client


class Policy(Enum):
    READ = auto()
    ASK_FILE = auto()
    AUTO_EDIT = auto()
    SESSION_COMMAND = auto()
    ASK_MCP = auto()


@dataclass(frozen=True, slots=True)
class Tool:
    definition: dict
    policy: Policy
    reader: Callable | None = None
    external: mcp_client.Tool | None = None

    @property
    def name(self) -> str:
        return self.definition["function"]["name"]


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = ()):
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            if not tool.name or tool.name in self._tools:
                raise ValueError("工具名称缺失或重复。")
            if (tool.policy is Policy.READ) != (tool.reader is not None):
                raise ValueError("只读工具必须绑定对应的读取操作。")
            if (tool.policy is Policy.ASK_MCP) != (tool.external is not None):
                raise ValueError("外部工具必须逐次审批。")
            self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def definitions(self) -> list[dict]:
        return [deepcopy(tool.definition) for tool in self._tools.values()]

    def with_mcp(self, discovered: Mapping[str, mcp_client.Tool]) -> ToolRegistry:
        """Validate the complete batch before making any external tools visible."""
        tools = list(self._tools.values())
        for name, external in discovered.items():
            definition = external.definition
            if (
                not isinstance(name, str)
                or not name.startswith("mcp_")
                or not isinstance(definition, dict)
                or not isinstance(definition.get("function"), dict)
                or definition.get("type") != "function"
                or definition["function"].get("name") != name
                or external.server.risk not in {"write", "network"}
            ):
                raise ValueError("MCP 工具定义无效。")
            tools.append(Tool(deepcopy(definition), Policy.ASK_MCP, external=external))
        return ToolRegistry(tools)
