"""Built-in plugin: Per-turn style reinforcement & motif/opener anti-repetition."""

from typing import Any, Dict

from bot_plugins import BotPlugin


class StyleHygienePlugin(BotPlugin):
    id = "style_hygiene"
    name = "每轮风格强化与口癖防重"
    version = "1.0.0"
    category = "enhancement"
    order = 10
    description = (
        "提供本地零 Token 短句口语化后处理；并在最近几条回复出现重复口头禅、固定开头、句句带语气词或连着叠三截时，给下一轮加一行「换个说法」提醒（没重复就不加）。"
    )
    author = "内置"
    builtin = True
    default_enabled = True
    hot_reload = True
    affects_sandbox_prompt = False
    related_views = ("persona", "config")

    token_impact = {
        "level": "high",
        "per_turn_tokens": 285,
        "per_session_tokens": 0,
        "background_llm": False,
        "extra_turns": False,
        "summary": "本地后处理零 Token；只有最近的回复出现重复时，才给这一轮加约 20~60 字的「换个说法」提醒",
    }

    settings_schema = (
        {
            "key": "inject_style_reminder",
            "label": "每轮注入 [回复风格] 提醒（仅 lean/full 及管理员私聊生效）",
            "type": "bool",
            "default": True,
            "description": "V4 模式自动跳过；在 lean/full 或管理员私聊下关闭此项可省约 240 tokens/轮",
        },
        {
            "key": "inject_motif_guard",
            "label": "最近用过的口头禅提醒模型换个说法",
            "type": "bool",
            "default": True,
            "description": "看机器人自己最近几条回复，命中重复才追加一行；词库和条数由 BOT_OVERUSED_MOTIFS / BOT_OVERUSED_LOOKBACK 控制",
        },
        {
            "key": "casual_postprocess",
            "label": "本地短句口语化后处理（全模式生效，零 Token）",
            "type": "bool",
            "default": True,
            "description": "纯本地正则：将短回复逗号转空格并去掉句尾句号，不消耗任何 Token",
        },
    )

    def estimate_token_usage(
        self, enabled: bool, settings: Dict[str, Any]
    ) -> Dict[str, Any]:
        base = super().estimate_token_usage(enabled, settings)
        if not enabled:
            return base
        active = 0
        if settings.get("inject_style_reminder", True):
            active += 245
        if settings.get("inject_motif_guard", True):
            active += 40
        base["per_turn_active"] = active
        return base
