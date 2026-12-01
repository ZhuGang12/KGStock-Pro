# -*- coding: utf-8 -*-
"""对话筛选会话状态：当前结果集 + ContextVar 传递（工具不接会话参数）。"""
from __future__ import annotations

import contextvars

import pandas as pd


class ScreeningSession:
    """一次对话会话的「当前结果集」。

    set_result 存**全量**命中表（回复给模型的表格会截断，但追问筛选要用全量），
    history 记录每次结果是怎么来的，便于回溯。
    """

    def __init__(self) -> None:
        self.df: pd.DataFrame | None = None
        self.history: list[str] = []

    def set_result(self, df: pd.DataFrame, note: str = "") -> None:
        self.df = df.copy()
        self.history.append(note)

    def clear(self) -> None:
        self.df = None
        self.history = []


current_session_var: contextvars.ContextVar[ScreeningSession | None] = contextvars.ContextVar(
    "kgstock_chat_session", default=None
)


def get_current_session() -> ScreeningSession | None:
    return current_session_var.get()
