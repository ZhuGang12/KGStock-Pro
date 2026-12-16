# -*- coding: utf-8 -*-
from __future__ import annotations

import contextvars

import pandas as pd


class ScreeningSession:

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
