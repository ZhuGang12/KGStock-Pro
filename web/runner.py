"""Background thread runner for KGStockGraph pipeline."""

from __future__ import annotations

import re
import threading
import time
import traceback
from typing import Any

from kgstock.modules import ANALYST_MODULES, normalize_modules, selected_stage_ids
from web.history import clear_incomplete_task, record_incomplete_task
from web.progress import PIPELINE_STAGES, ProgressTracker
from web.stock_display import normalize_report_state_mentions, normalize_stock_mentions

ORPHAN_REATTACH_WINDOW = 1800.0

_ACTIVE_RUNS: dict[tuple[str, str], dict[str, Any]] = {}
_ACTIVE_RUNS_LOCK = threading.Lock()


def _run_key(ticker: str, trade_date: str) -> tuple[str, str]:
    return ticker.strip().upper(), trade_date.strip()


def _prune_active_runs(now: float) -> None:
    """Drop finished entries past the re-attach window (completed runs are kept forever)."""
    expired = [
        key
        for key, entry in _ACTIVE_RUNS.items()
        if entry["finished_at"] is not None
        and now - entry["finished_at"] > ORPHAN_REATTACH_WINDOW
        and not entry["tracker"].is_complete
    ]
    for key in expired:
        _ACTIVE_RUNS.pop(key, None)


def adopt_orphan_run() -> ProgressTracker | None:
    """Re-attach a background run orphaned by a lost browser session.

    运行中的线程优先（任意时刻都能挂上）；已完成的运行**永久**可挂（结束画面不因时间退出），
    其余已结束的运行只在 ORPHAN_REATTACH_WINDOW 内可挂，超时/中止/无果的运行返回 None。
    """
    now = time.time()
    with _ACTIVE_RUNS_LOCK:
        _prune_active_runs(now)
        best: ProgressTracker | None = None
        best_score: tuple[int, float] | None = None
        for entry in _ACTIVE_RUNS.values():
            tracker: ProgressTracker = entry["tracker"]
            thread: threading.Thread | None = entry["thread"]
            if thread is not None and thread.is_alive():
                if tracker.error or tracker.is_complete or tracker.stop_requested:
                    continue
                score: tuple[int, float] = (1, now)
            else:
                finished_at = entry["finished_at"]
                if finished_at is None:
                    continue
                if not tracker.is_complete and now - finished_at > ORPHAN_REATTACH_WINDOW:
                    continue
                if not (tracker.is_complete or tracker.error):
                    continue
                score = (0, finished_at)
            if best_score is None or score > best_score:
                best_score = score
                best = tracker
        return best


_REPORT_KEY_TO_STAGE = {s["report_key"]: s["id"] for s in PIPELINE_STAGES}

_ANALYST_REPORT_KEYS = [
    "market_report", "sentiment_report", "news_report",
    "fundamentals_report", "policy_report", "institutional_report", "lockup_report",
]


def _is_selected(tracker: ProgressTracker, stage_id: str) -> bool:
    """未选中的阶段一律不标 done——旧断点重放带出已关模块的键时也不掺进分母。"""
    return tracker.selected_stages is None or stage_id in tracker.selected_stages


def _discard_stopped_run(
    ticker: str,
    trade_date: str,
    config: dict,
    tracker: ProgressTracker,
) -> None:
    """Clear resumable artifacts for a user-stopped run."""
    from kgstock.graph.checkpointer import clear_checkpoint

    clear_incomplete_task(ticker, trade_date)
    clear_checkpoint(config["data_cache_dir"], ticker, trade_date)
    tracker.mark_stopped()


def _strip_think_tags(text: str) -> str:
    """Remove <think>...</think> blocks from LLM output."""
    return re.sub(r"<think>.*?</think>\s*", "", text, flags=re.DOTALL).strip()


def _detect_completed_stages(
    chunk: dict[str, Any],
    tracker: ProgressTracker,
) -> None:
    """Check the streamed chunk for newly completed stages."""
    for report_key in _ANALYST_REPORT_KEYS:
        stage_id = _REPORT_KEY_TO_STAGE[report_key]
        if not _is_selected(tracker, stage_id):
            continue
        content = chunk.get(report_key, "")
        if content and tracker.stage_status(stage_id) != "done":
            report = normalize_stock_mentions(str(content), tracker.ticker, chunk)
            tracker.mark_stage_done(stage_id, _strip_think_tags(report))

    dqs = chunk.get("data_quality_summary", "")
    if (
        dqs
        and _is_selected(tracker, "quality_gate")
        and tracker.stage_status("quality_gate") != "done"
    ):
        tracker.mark_stage_done("quality_gate", normalize_stock_mentions(str(dqs), tracker.ticker, chunk))

    debate = chunk.get("investment_debate_state")
    if debate and isinstance(debate, dict) and _is_selected(tracker, "debate"):
        judge = debate.get("judge_decision", "")
        if judge and tracker.stage_status("debate") != "done":
            tracker.mark_stage_done("debate", normalize_stock_mentions(str(judge), tracker.ticker, chunk))

    trader_plan = chunk.get("trader_investment_plan", "")
    if trader_plan and _is_selected(tracker, "trader") and tracker.stage_status("trader") != "done":
        report = normalize_stock_mentions(str(trader_plan), tracker.ticker, chunk)
        tracker.mark_stage_done("trader", _strip_think_tags(report))

    risk = chunk.get("risk_debate_state")
    if risk and isinstance(risk, dict) and _is_selected(tracker, "risk"):
        risk_judge = risk.get("judge_decision", "")
        if risk_judge and tracker.stage_status("risk") != "done":
            tracker.mark_stage_done("risk", normalize_stock_mentions(str(risk_judge), tracker.ticker, chunk))

    final = chunk.get("final_trade_decision", "")
    if final and _is_selected(tracker, "pm") and tracker.stage_status("pm") != "done":
        report = normalize_stock_mentions(str(final), tracker.ticker, chunk)
        tracker.mark_stage_done("pm", _strip_think_tags(report))


def _infer_active_stage(tracker: ProgressTracker) -> None:
    """Set the current_stage to the first non-completed *selected* stage."""
    from web.progress import STAGE_IDS

    candidates = tracker.selected_stages if tracker.selected_stages is not None else STAGE_IDS
    for sid in candidates:
        if tracker.stage_status(sid) == "pending":
            tracker.mark_stage_active(sid)
            return


def _run(ticker: str, trade_date: str, config: dict, tracker: ProgressTracker) -> None:
    """Execute the full pipeline in the current thread."""
    from cli.stats_handler import StatsCallbackHandler
    from kgstock.graph.trading_graph import KGStockGraph

    stats = StatsCallbackHandler()

    if tracker.modules is not None:
        selected_analysts = [m for m in ANALYST_MODULES if tracker.modules[m]]
    else:
        selected_analysts = list(ANALYST_MODULES)

    graph = KGStockGraph(
        selected_analysts,
        debug=True,
        config=config,
        callbacks=[stats],
    )

    init_state, args, _ = graph.prepare_graph_run(
        ticker,
        trade_date,
        callbacks=[stats],
    )

    last_chunk: dict[str, Any] = {}

    try:
        def _close_and_discard() -> None:
            graph.close_graph_run()
            _discard_stopped_run(ticker, trade_date, config, tracker)

        if tracker.stop_requested:
            _close_and_discard()
            return

        stream = graph.graph.stream(init_state, **args)
        while True:
            tracker.wait_if_paused()
            if tracker.stop_requested:
                _close_and_discard()
                return
            try:
                chunk = next(stream)
            except StopIteration:
                break

            if tracker.stop_requested:
                _close_and_discard()
                return

            last_chunk = chunk
            _detect_completed_stages(chunk, tracker)
            _infer_active_stage(tracker)
            record_incomplete_task(
                ticker,
                trade_date,
                status="paused" if tracker.is_paused else "running",
                completed_stages=tracker.completed_stages,
                modules=tracker.modules,
            )

            s = stats.get_stats()
            tracker.update_stats(s["llm_calls"], s["tool_calls"], s["tokens_in"], s["tokens_out"])

        if tracker.stop_requested:
            _close_and_discard()
            return

        if not last_chunk:
            raise RuntimeError("分析没有返回任何结果，请清理断点后重试。")

        normalize_report_state_mentions(last_chunk, ticker)

        signal = graph.finalize_graph_run(ticker, trade_date, last_chunk)
        if tracker.stop_requested:
            _close_and_discard()
            return

        tracker.mark_complete(last_chunk, signal)
        clear_incomplete_task(ticker, trade_date)
    finally:
        graph.close_graph_run()


def run_analysis_in_thread(
    ticker: str,
    trade_date: str,
    config: dict,
    tracker: ProgressTracker,
    modules: dict | None = None,
) -> threading.Thread:
    """Launch the pipeline in a daemon thread. Returns the thread handle.

    modules=None 表示调用方没有模块选择概念（旧调用方），行为与从前一致；
    传入时存的是**归一化后**的 10 键字典——续跑、暂停记录、错误页继续都从
    tracker.modules 取，保证断点拓扑与图构建用的始终是同一份选择。
    """
    tracker.ticker = ticker
    tracker.trade_date = trade_date
    tracker.is_running = True
    if modules is not None:
        mods = normalize_modules(modules)
        tracker.modules = mods
        tracker.selected_stages = selected_stage_ids(mods)
    first_stage = (
        tracker.selected_stages[0]
        if tracker.selected_stages
        else "market"
    )
    tracker.mark_stage_active(first_stage)
    record_incomplete_task(
        ticker,
        trade_date,
        status="running",
        completed_stages=tracker.completed_stages,
        modules=tracker.modules,
    )

    entry: dict[str, Any] = {"tracker": tracker, "thread": None, "finished_at": None}

    def _target() -> None:
        try:
            try:
                _run(ticker, trade_date, config, tracker)
            except Exception as exc:
                if tracker.stop_requested:
                    try:
                        _discard_stopped_run(ticker, trade_date, config, tracker)
                    except Exception:
                        traceback.print_exc()
                    return
                traceback.print_exc()
                record_incomplete_task(
                    ticker,
                    trade_date,
                    status="error",
                    error=str(exc),
                    completed_stages=tracker.completed_stages,
                    modules=tracker.modules,
                )
                tracker.mark_error(str(exc))
        finally:
            entry["finished_at"] = time.time()

    t = threading.Thread(target=_target, daemon=True)
    entry["thread"] = t
    with _ACTIVE_RUNS_LOCK:
        _prune_active_runs(time.time())
        _ACTIVE_RUNS[_run_key(ticker, trade_date)] = entry
    t.start()
    return t
