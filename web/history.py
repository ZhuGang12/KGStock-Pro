"""Manage completed and incomplete analysis history."""

from __future__ import annotations

import json
import logging
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from kgstock.default_config import DEFAULT_CONFIG


logger = logging.getLogger(__name__)

_INCOMPLETE_TASKS_FILE = Path.home() / ".kgstock" / "incomplete_tasks.json"
_INCOMPLETE_TASKS_LOCK = threading.Lock()


def _results_dir() -> Path:
    return Path.home() / ".kgstock" / "logs"


def get_history() -> list[dict[str, str]]:
    """Scan saved analysis logs and return a sorted list (newest first).

    Each entry: {"ticker": "300750", "date": "2026-05-12", "path": "/abs/path/...json"}
    """
    root = _results_dir()
    if not root.exists():
        return []

    # 共用 ~/.kgstock/logs 根的多个程序各写各的 Strategy_logs 子目录，同一 ticker+date
    # 可能落两份文件；下游（_completed_keys、侧栏按钮 key）都按 ticker+date 唯一来假定，
    # 重复会让 st.button 撞 key（StreamlitDuplicateElementKey）。只保留 mtime 最新的一份。
    best: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}
    for log_file in root.rglob("full_states_log_*.json"):
        match = re.search(r"full_states_log_(\d{4}-\d{2}-\d{2})\.json$", log_file.name)
        if not match:
            continue
        date = match.group(1)
        ticker = log_file.parent.parent.name
        try:
            mtime = log_file.stat().st_mtime
        except OSError:
            mtime = 0.0
        key = _completed_key(ticker, date)
        current = best.get(key)
        if current is None or mtime >= current[0]:
            best[key] = (mtime, {"ticker": ticker, "date": date, "path": str(log_file)})

    entries = [entry for _, entry in best.values()]
    entries.sort(key=lambda e: e["date"], reverse=True)
    return entries


def _completed_key(ticker: str, trade_date: str) -> tuple[str, str]:
    return ticker.upper(), trade_date


def _completed_keys() -> set[tuple[str, str]]:
    return {
        _completed_key(entry["ticker"], entry["date"])
        for entry in get_history()
    }


def _load_incomplete_index() -> list[dict[str, Any]]:
    if not _INCOMPLETE_TASKS_FILE.exists():
        return []

    try:
        with open(_INCOMPLETE_TASKS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []

    if not isinstance(data, list):
        return []

    entries: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker", "")).strip().upper()
        trade_date = str(item.get("trade_date", "")).strip()
        if not ticker or not re.match(r"^\d{4}-\d{2}-\d{2}$", trade_date):
            continue
        item["ticker"] = ticker
        item["trade_date"] = trade_date
        entries.append(item)
    return entries


def _save_incomplete_index(entries: list[dict[str, Any]]) -> None:
    """原子写 incomplete_tasks.json，兼容 Windows 文件占用。

    目标文件可能被其他进程短暂占用（如多实例 Web UI、杀毒软件扫描），
    此时 ``tmp.replace`` 在 Windows 上会抛 ``PermissionError``。
    先重试几次等待锁释放，仍失败则降级为直接覆写——读取端
    （``_load_incomplete_index``）已容错损坏 JSON，索引写不进去不致命。
    """
    parent = _INCOMPLETE_TASKS_FILE.parent
    parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(entries, ensure_ascii=False, indent=2)

    for attempt in range(3):
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=parent,
                prefix=f"{_INCOMPLETE_TASKS_FILE.stem}.",
                suffix=".tmp",
                delete=False,
            ) as f:
                f.write(payload)
                tmp = Path(f.name)
            tmp.replace(_INCOMPLETE_TASKS_FILE)
            return
        except PermissionError:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            if attempt < 2:
                time.sleep(0.15 * (attempt + 1))
        except OSError:
            raise

    try:
        _INCOMPLETE_TASKS_FILE.write_text(payload, encoding="utf-8")
    except OSError as e:
        logger.warning(
            "写入未完成任务索引失败（已重试并降级为直接覆写）：%s。"
            "不影响本次分析，但侧边栏的未完成任务列表可能不是最新的。", e
        )


def _checkpoint_step(ticker: str, trade_date: str) -> int | None:
    try:
        from kgstock.graph.checkpointer import checkpoint_step

        return checkpoint_step(DEFAULT_CONFIG["data_cache_dir"], ticker, trade_date)
    except Exception:
        return None


def record_incomplete_task(
    ticker: str,
    trade_date: str,
    *,
    status: str,
    error: str | None = None,
    completed_stages: list[str] | None = None,
    modules: dict[str, Any] | None = None,
) -> None:
    """Upsert a resumable task entry.

    modules 非 None 时随条目持久化模块选择——续跑必须沿用断点当时的拓扑，
    而不是恢复界面上可能已经改过的勾选。None 不写键，旧记录形状不变。
    """
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    if not ticker or not trade_date:
        return

    with _INCOMPLETE_TASKS_LOCK:
        entries = [
            entry
            for entry in _load_incomplete_index()
            if _completed_key(entry["ticker"], entry["trade_date"])
            != _completed_key(ticker, trade_date)
        ]
        now = time.time()
        record = {
            "ticker": ticker,
            "trade_date": trade_date,
            "status": status,
            "error": error or "",
            "completed_stages": completed_stages or [],
            "updated_at": now,
        }
        if modules is not None:
            record["modules"] = modules
        entries.append(record)
        entries.sort(key=lambda e: float(e.get("updated_at", 0)), reverse=True)
        _save_incomplete_index(entries)


def clear_incomplete_task(ticker: str, trade_date: str) -> None:
    """Remove an incomplete task once it completes successfully."""
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    with _INCOMPLETE_TASKS_LOCK:
        entries = [
            entry
            for entry in _load_incomplete_index()
            if _completed_key(entry["ticker"], entry["trade_date"])
            != _completed_key(ticker, trade_date)
        ]
        _save_incomplete_index(entries)


def get_incomplete_history() -> list[dict[str, Any]]:
    """Return unfinished tasks that can be resumed from their checkpoint."""
    completed = _completed_keys()
    active_entries: list[dict[str, Any]] = []

    with _INCOMPLETE_TASKS_LOCK:
        entries = _load_incomplete_index()
        for entry in entries:
            key = _completed_key(entry["ticker"], entry["trade_date"])
            if key in completed:
                continue

            step = _checkpoint_step(entry["ticker"], entry["trade_date"])
            entry["checkpoint_step"] = step
            active_entries.append(entry)

        active_entries.sort(key=lambda e: float(e.get("updated_at", 0)), reverse=True)
        if len(active_entries) != len(entries):
            _save_incomplete_index(active_entries)
    return active_entries


def load_analysis(path: str) -> dict[str, Any]:
    """Load a saved analysis JSON file."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def extract_signal(state: dict[str, Any]) -> str:
    """Extract the 5-tier rating from a final state dict for history reload.

    Delegates to the shared ``parse_rating`` heuristic so the history-reload
    display matches the live signal (``KGStockGraph.process_signal``) and
    understands Chinese free-text decisions — not just English keywords. The
    old English-only ``BUY/SELL/HOLD`` scan silently returned Hold/N/A for
    every Chinese-output run (issues #78 / #80). ``final_trade_decision`` is
    checked first so the reload matches the authoritative live signal.
    """
    import re

    from kgstock.agents.utils.rating import parse_rating

    _UNKNOWN = ""
    if "final_trade_decision" in state and not str(state.get("final_trade_decision") or "").strip():
        return "N/A"
    for field in (
        "final_trade_decision",
        "trader_investment_decision",
        "investment_plan",
    ):
        text = state.get(field, "")
        if not text:
            continue
        cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
        rating = parse_rating(cleaned, default=_UNKNOWN)
        if rating:
            return rating
    return "N/A"
