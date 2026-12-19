"""Built-in plugin: Model self-service chat history lookup ([[QQ:history ...]])."""

from typing import Any, Dict, List

from bot_plugins import BotPlugin
from plugins._helpers import strip_markdown_items


class ChatHistoryLookupPlugin(BotPlugin):
    id = "chat_history_lookup"
    name = "聊天记录自助翻查"
    version = "1.0.0"
    category = "memory"
    order = 50
    description = (
        "允许模型通过本地只读 MCP `qq_lookup`（或 `[[QQ:history ...]]` 回退）全库 IDF 检索当前会话历史记录、"
        "按最早/最新排序翻页并展开任意消息前后上下文（默认单轮上限 5 次，零命中自动退还最多 2 次）。"
        "关闭后可消除历史翻查提示词与检索调用。"
    )
    author = "内置"
    builtin = True
    default_enabled = True
    hot_reload = True
    affects_sandbox_prompt = True
    capabilities = ("chat_history_lookup",)
    env_flags = ("CHAT_HISTORY_ENABLED",)
    related_views = ("permissions", "config")

    token_impact = {
        "level": "medium",
        "per_turn_tokens": 85,
        "per_session_tokens": 110,
        "background_llm": False,
        "extra_turns": True,
        "summary": "V4 目录仅注约 85 tok 精简提示；触发按需检索时额外拉取 ≤1100 字原文片段",
    }

    settings_schema = (
        {
            "key": "passive_archive",
            "label": "关闭时仍保留零 Token 本地记录归档与引用解析",
            "type": "bool",
            "default": True,
            "description": "纯本地 SQLite 静默存档（零 LLM 消耗），可加速引用较早消息的原文展开",
        },
    )

    def filter_sandbox_gemini_lines(
        self, lines: List[str], enabled: bool, settings: Dict[str, Any]
    ) -> List[str]:
        if enabled:
            return lines
        return strip_markdown_items(
            lines,
            lambda s: "[[QQ:history" in s or "不记得原文或不知道前文就自己翻" in s,
        )
