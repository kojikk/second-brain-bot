"""Локальные инструменты бота — не из Vault MCP.

Инструменты вольта приходят из tools/list; здесь живёт своя маленькая реестр:
схема (для промпта) + async-обработчик. В run_loop имя из локального реестра
dispatchится ДО обращения к MCP; идемпотентность и confirm-флоу к ним не
применяются (аддитивных операций среди них нет). Первый житель — web_search.
"""
import logging
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass
class BotTool:
    name: str
    description: str
    parameters: dict = field(default_factory=dict)   # JSON Schema свойств
    handler: object = None                          # async (args: dict) -> str


TOOLS: dict[str, BotTool] = {}


def register(tool: BotTool) -> None:
    TOOLS[tool.name] = tool
    logger.info("bot tool registered: %s", tool.name)


def describe() -> str:
    """Описание локальных тулов для системного промпта (как _tools_description)."""
    lines = []
    for tool in TOOLS.values():
        props = tool.parameters.get("properties", {})
        required = set(tool.parameters.get("required", []))
        params = ", ".join(f"{k}{'*' if k in required else '?'}" for k in props)
        lines.append(f"- {tool.name}({params}): {tool.description}")
    return "\n".join(lines)