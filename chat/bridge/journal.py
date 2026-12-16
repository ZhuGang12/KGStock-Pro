# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

MAX_TEXT = 2000


def _clip(text) -> str:
    s = str(text if text is not None else "")
    return s if len(s) <= MAX_TEXT else f"{s[:MAX_TEXT]}…(截断，共 {len(s)} 字)"


class EventJournal:

    def __init__(self, path=None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def trace(self, sender: str, dir_: str, kind: str, text: str = "", name: str = "") -> None:
        if self.path is None:
            return
        line = json.dumps(
            {"ts": datetime.now().isoformat(timespec="milliseconds"),
             "sender": str(sender or ""), "dir": str(dir_), "kind": str(kind),
             "name": str(name or ""), "text": _clip(text)},
            ensure_ascii=False,
        )
        try:
            with self._lock, self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def agent_event(self, sender: str, ev: dict) -> None:
        kind, name, text = format_agent_event(ev)
        self.trace(sender, "out", kind, text, name)


def format_agent_event(ev: dict) -> tuple[str, str, str]:
    etype = str(ev.get("type") or "")
    if etype == "tool_call":
        return "tool_call", str(ev.get("name") or ""), json.dumps(
            ev.get("args") or {}, ensure_ascii=False)
    if etype == "tool_result":
        return "tool_result", str(ev.get("name") or ""), str(ev.get("preview", ""))
    if etype == "reasoning":
        return "reasoning", "", str(ev.get("text", ""))
    if etype == "answer":
        return "answer", "", str(ev.get("text", ""))
    if etype == "error":
        return "error", str(ev.get("name") or ""), str(ev.get("text", ""))
    if etype == "ask_user":
        opts = " / ".join(
            str(o.get("label") if isinstance(o, dict) else o)
            for o in (ev.get("options") or []))
        return "ask_user", "", f"{ev.get('question', '')}\n选项：{opts}"
    if etype == "usage":
        return "usage", "", json.dumps(
            {k: v for k, v in ev.items() if k != "type"}, ensure_ascii=False)
    if etype == "interrupted":
        return "interrupted", "", "已中止"
    return etype or "event", "", ""


def tail_events(path, offset: int = 0) -> tuple[list[dict], int]:
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return [], 0
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    with p.open("rb") as fh:
        fh.seek(offset)
        raw = fh.read()
    cut = raw.rfind(b"\n")
    if cut == -1:
        return [], offset
    new_offset = offset + len(raw[: cut + 1])
    events: list[dict] = []
    for line in raw[: cut + 1].decode("utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    return events, new_offset
