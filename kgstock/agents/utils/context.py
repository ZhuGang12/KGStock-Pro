
from __future__ import annotations

import re

_ROUND_SPLIT = re.compile(
    r"\n(?=(?:Bull|Bear|Aggressive|Conservative|Neutral) Analyst:)"
)

_SUMMARY_MAX_CHARS = 120


def compact_history(history: str, max_turns: int = 4) -> str:
    if not history.strip():
        return ""

    turns = [t for t in _ROUND_SPLIT.split(history) if t.strip()]
    if len(turns) <= max_turns:
        return history

    head = turns[:-max_turns]
    tail = turns[-max_turns:]
    summaries = [f"{_speaker(t)}: {_first_sentence(t)}" for t in head]

    return (
        "[早期论点摘要]\n"
        + "\n".join(summaries)
        + "\n\n[近期完整辩论]\n"
        + "\n".join(tail)
    )


def _speaker(turn: str) -> str:
    text = turn.strip()
    for name in ("Bull", "Bear", "Aggressive", "Conservative", "Neutral"):
        if text.startswith(f"{name} Analyst"):
            return f"{name} Analyst"
    return "Analyst"


def _first_sentence(turn: str) -> str:
    body = turn.strip()
    _, _, body = body.partition(":")
    body = body.strip()
    stops = [i for i in (body.find(ch) for ch in (".", "。", "!", "！", "?", "？", "\n")) if i != -1]
    if stops:
        body = body[: min(stops) + 1]
    body = body.strip()
    if len(body) > _SUMMARY_MAX_CHARS:
        return body[:_SUMMARY_MAX_CHARS] + "…"
    return body
