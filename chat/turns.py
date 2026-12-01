# -*- coding: utf-8 -*-
"""回合事件流 → UI 消息字典的纯聚合器（原 ui._run_turn 的去 Streamlit 化版本）。

worker 线程消费 agent 事件时跑这里得到权威 reply dict；fragment 只负责把原始事件
实时渲染给人看，收尾用的是本函数的返回值。纯函数：不 import streamlit、不碰 IO。
"""
from __future__ import annotations

from typing import Iterator


def fmt_duration(seconds: float) -> str:
    """秒数 → 人类可读时长：≥1 小时带「小时」，≥1 分钟带「分」，秒保留 1 位小数。"""
    total = round(float(seconds), 1)
    hours, rem = divmod(total, 3600.0)
    minutes, secs = divmod(rem, 60.0)
    if hours:
        return f"{int(hours)}小时{int(minutes)}分{secs:.1f}秒"
    if minutes:
        return f"{int(minutes)}分{secs:.1f}秒"
    return f"{secs:.1f}秒"


def consume_events(events: Iterator[dict]) -> dict:
    steps: list[dict] = []
    answer = ""
    asked = False
    ask_payload: dict | None = None
    interrupted = False
    turn_seconds: float | None = None
    total_seconds: float | None = None
    last_usage: dict | None = None
    for ev in events or []:
        etype = ev.get("type")
        if etype == "usage":
            last_usage = {k: v for k, v in ev.items() if k != "type"}
        elif etype == "reasoning":
            steps.append({"kind": "reasoning", "text": ev["text"]})
        elif etype == "tool_call":
            steps.append({"kind": "tool_call", "name": ev.get("name"), "args": ev.get("args") or {}})
        elif etype == "tool_result":
            steps.append({"kind": "tool_result", "name": ev.get("name"), "preview": str(ev.get("preview", ""))})
        elif etype == "error":
            steps.append({"kind": "error", "name": ev.get("name"), "text": str(ev.get("text", ""))})
        elif etype == "ask_user":
            asked = True
            question = str(ev.get("question") or "")
            options = ev.get("options") or []
            ask_payload = {"question": question, "options": options}
            steps.append({"kind": "ask_user", "question": question, "options": options})
        elif etype == "answer":
            answer = str(ev.get("text") or "")
            turn_seconds = ev.get("turn_seconds")
            total_seconds = ev.get("total_seconds")
        elif etype == "interrupted":
            interrupted = True
    reply = {"role": "assistant", "content": answer, "steps": steps}
    if interrupted:
        reply["interrupted"] = True
        reply["content"] = (answer + "\n\n> ⏸️ 已中止，输入 `/continue` 可继续。").strip()
    elif isinstance(turn_seconds, (int, float)) and isinstance(total_seconds, (int, float)):
        reply["content"] = answer + (
            f"\n\n> ⏱️ 本次分析耗时 **{fmt_duration(turn_seconds)}**"
            f"（本会话累计 **{fmt_duration(total_seconds)}**）"
        )
    if last_usage is not None:
        reply["usage"] = last_usage
    if asked:
        reply["asked"] = True
        reply["ask"] = ask_payload or {"question": "", "options": []}
    return reply


def event_to_line(ev: dict) -> str | None:
    """agent 事件 → 一行人类可读摘要；usage/answer 等无需展示的事件返回 None。"""
    etype = ev.get("type")
    if etype == "reasoning":
        return f"🧠 {str(ev.get('text', ''))[:200]}"
    if etype == "tool_call":
        args = ", ".join(f"{k}={str(v)[:60]}" for k, v in (ev.get("args") or {}).items())
        return f"🔧 调用工具 `{ev.get('name')}`({str(args)[:160]})"
    if etype == "tool_result":
        preview = str(ev.get("preview", "")).replace("\n", " ")[:160]
        return f"✅ `{ev.get('name')}` → {preview}"
    if etype == "error":
        return f"⚠️ 工具 `{ev.get('name')}` 出错: {str(ev.get('text', ''))[:120]}"
    if etype == "ask_user":
        return f"❓ {str(ev.get('question', ''))[:200]}"
    if etype == "interrupted":
        return "⏸️ 已中止，输入 /continue 可继续"
    return None
