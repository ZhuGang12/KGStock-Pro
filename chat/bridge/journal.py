# -*- coding: utf-8 -*-
"""飞书桥事件日志：桥子进程 → 图形监控界面的单向 JSONL 管道。

设计口径：
- 桥进程只管追加写（线程安全、永不抛），GUI 进程增量 tail 读——两进程零耦合，
  不破「回合只在 worker 线程池跑、lark 回调毫秒级返回」的线程铁律；
- path=None → no-op journal（未配 KGSTOCK_FS_JOURNAL 时零成本，行为与旧版一致）；
- 长文本统一截断（tool_result 等口径同 turns.py：事件本身即前 2000 字）。
"""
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
    """线程安全 JSONL 追加写；任何 IO 失败只吞不抛（日志坏了不能拖垮桥）。"""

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
    """agent 原始事件 → (kind, name, text)，形状对齐 turns.consume_events 认的全部类型。"""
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
    """GUI 侧增量读取：只消费完整行（半行留待下轮），返回 (事件, 新偏移)。

    文件被清空/轮转（size < offset）自动从头再来；坏行静默跳过。"""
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
