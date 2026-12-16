
from __future__ import annotations

from typing import Any

from kgstock.agents.utils.rating import parse_rating


class SignalProcessor:

    def __init__(self, quick_thinking_llm: Any = None):
        self.quick_thinking_llm = quick_thinking_llm

    def process_signal(self, full_signal: str) -> str:
        return parse_rating(full_signal)
