# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

SESSION_DF_MAX_ROWS = 6000
HISTORY_MAX = 50


def sessions_dir() -> Path:
    base = os.environ.get("KGSTOCK_CHAT_SESSION_DIR") or os.path.join(
        os.path.expanduser("~"), ".kgstock-chat", "sessions"
    )
    return Path(base).expanduser()


def history_path() -> Path:
    base = os.environ.get("KGSTOCK_CHAT_HISTORY_FILE") or os.path.join(
        os.path.expanduser("~"), ".kgstock-chat", "history.json"
    )
    return Path(base).expanduser()


def new_session_id() -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def serialize_messages(messages: list) -> list[dict]:
    payload: list[dict] = []
    for m in messages:
        if isinstance(m, SystemMessage):
            payload.append({"role": "system", "content": str(m.content)})
        elif isinstance(m, HumanMessage):
            payload.append({"role": "human", "content": str(m.content)})
        elif isinstance(m, AIMessage):
            item: dict = {"role": "ai", "content": str(m.content or "")}
            tool_calls = getattr(m, "tool_calls", None) or []
            if tool_calls:
                item["tool_calls"] = [dict(tc) for tc in tool_calls]
            payload.append(item)
        elif isinstance(m, ToolMessage):
            payload.append({
                "role": "tool",
                "content": str(m.content),
                "tool_call_id": str(getattr(m, "tool_call_id", "") or ""),
            })
        else:
            raise TypeError(f"无法序列化的消息类型: {type(m).__name__}")
    return payload


def deserialize_messages(payload: list[dict]) -> list:
    messages: list = []
    for item in payload or []:
        if not isinstance(item, dict):
            raise ValueError("消息条目不是对象")
        role, content = item.get("role"), str(item.get("content") or "")
        if role == "system":
            messages.append(SystemMessage(content=content))
        elif role == "human":
            messages.append(HumanMessage(content=content))
        elif role == "ai":
            messages.append(AIMessage(content=content, tool_calls=item.get("tool_calls") or []))
        elif role == "tool":
            messages.append(ToolMessage(content=content, tool_call_id=str(item.get("tool_call_id") or "")))
        else:
            raise ValueError(f"未知消息角色: {role!r}")
    return messages


def df_to_payload(df: pd.DataFrame | None) -> dict | None:
    if df is None:
        return None
    truncated = len(df) > SESSION_DF_MAX_ROWS
    body = df.head(SESSION_DF_MAX_ROWS) if truncated else df
    return {
        "columns": list(body.columns),
        "records": json.loads(body.to_json(orient="split", force_ascii=False))["data"],
        "truncated": truncated,
    }


def payload_to_df(payload: dict | None) -> pd.DataFrame | None:
    if not payload:
        return None
    return pd.DataFrame(payload.get("records") or [], columns=list(payload.get("columns") or []))


def save_session(record: dict) -> Path:
    sid = str(record["id"])
    directory = sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{sid}.json"
    fd, tmp_name = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, ensure_ascii=False)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
    return path


def _read_record(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    return data


def load_session(session_id: str) -> dict | None:
    path = sessions_dir() / f"{session_id}.json"
    if not path.exists():
        return None
    return _read_record(path)


def list_sessions() -> list[dict]:
    directory = sessions_dir()
    summaries: list[dict] = []
    if not directory.exists():
        return summaries
    for path in directory.glob("*.json"):
        data = _read_record(path)
        if data is None:
            continue
        summaries.append({
            "id": str(data["id"]),
            "title": str(data.get("title") or ""),
            "created_at": str(data.get("created_at") or ""),
            "updated_at": str(data.get("updated_at") or ""),
            "interrupted": bool(data.get("interrupted")),
            "model": data.get("model") or {},
            "n_messages": len(data.get("messages_ui") or []),
        })
    summaries.sort(key=lambda s: s["updated_at"], reverse=True)
    return summaries


def load_history() -> list[str]:
    try:
        data = json.loads(history_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if str(item).strip()]


def append_history(text: str) -> None:
    text = str(text or "").strip()
    if not text:
        return
    hist = load_history()
    if text in hist:
        hist.remove(text)
    hist.append(text)
    hist = hist[-HISTORY_MAX:]
    path = history_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(hist, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def build_record(agent, session_id: str, created_at: str | None, messages_ui: list[dict],
                 model_info: dict, interrupted: bool, pending_ask: dict | None = None) -> dict:
    title = next(
        (str(m.get("content", ""))[:40] for m in messages_ui if m.get("role") == "user"),
        "",
    ).strip() or "新会话"
    session = getattr(agent, "session", None)
    return {
        "id": session_id,
        "created_at": created_at or now_iso(),
        "updated_at": now_iso(),
        "title": title,
        "model": dict(model_info or {}),
        "interrupted": bool(interrupted),
        "pending_ask": dict(pending_ask) if pending_ask else None,
        "messages_ui": messages_ui,
        "agent_messages": serialize_messages(getattr(agent, "messages", [])),
        "session_df": df_to_payload(getattr(session, "df", None) if session else None),
        "session_history": list(getattr(session, "history", []) if session else []),
        "totals": {
            "total_elapsed_seconds": round(float(getattr(agent, "total_elapsed_seconds", 0.0)), 1),
            "total_tokens": int(getattr(agent, "total_tokens", 0)),
        },
    }
