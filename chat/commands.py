# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass

from chat.analyst_tools import ANALYST_DIRECTIONS

_KNOWN = {"help", "clear", "session", "continue", "export", "win", "full"}
_NO_ARG = {"help", "clear", "continue"}


@dataclass(frozen=True)
class Command:
    name: str
    arg: str


_HELP_HEAD = (
    "**可用命令**\n\n"
    "| 命令 | 作用 |\n| --- | --- |\n"
    "| `/help` | 显示本帮助 |\n"
    "| `/clear` | 新会话（当前会话先自动存档） |\n"
    "| `/session` | 列出最近历史会话（每条带「载入」按钮，点一下即切换） |\n"
    "| `/session 3` | 载入清单里第 3 个会话（`/session 关键词` 先过滤） |\n"
    "| `/continue` | 继续上次被中止的回合 |\n"
    "| `/export md` / `/export pdf` | 导出整个聊天记录 |\n"
)
_WIN_HELP_ROW = "| `/win [代码或名称]` | 单票价格档预测（40 档，跌停→涨停） |\n"
_FULL_HELP_ROW = "| `/full <代码或名称>` | 全面评估：完整 analy 管线+辩论决策，可能超 1 小时（需回复确认） |\n"
_ANALYST_HELP_ROW = (
    "| 分析师方向分析 | 直接说「技术分析002008」或「分析五粮液」——"
    "也可指定以下 8 个分析师方向（可回一个/多个/全部）："
    + "/".join(display for display, _ in ANALYST_DIRECTIONS.values())
    + " |\n"
)
_HELP_TAIL = (
    "\n"
    "执行中按 ESC 暂停，再按 ESC 中止、Enter 恢复；中止后可用 `/continue` 续跑。"
)


HELP_TEXT = _HELP_HEAD + _WIN_HELP_ROW + _FULL_HELP_ROW + _ANALYST_HELP_ROW + _HELP_TAIL


def parse(text: str) -> Command | None:
    stripped = str(text or "").strip()
    if not stripped.startswith("/"):
        return None
    head, _, rest = stripped.partition(" ")
    word = head[1:]
    if word not in _KNOWN or word in _NO_ARG and rest.strip():
        return Command("", stripped)
    if word == "export":
        arg = rest.strip().lower() or "md"
        return Command("export", arg)
    return Command(word, rest.strip())
