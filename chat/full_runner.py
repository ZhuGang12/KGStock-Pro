# -*- coding: utf-8 -*-
"""/full 全面评估命令的支撑层：chat/飞书跑 analy 完整管线。

纯 helper（参数解析/确认词表/图配置映射/单跑闸）+ 报告渲染 + stream_full_events
（KGStockGraph chunk→回合事件，主窗口 steps 与飞书进展共用同一事件形状）。
顶层不得 import kgstock/web；kgstock/web 一律函数级延迟 import
（_validate/stock_name/render_full_report）。
"""
from __future__ import annotations

import queue
import threading
import time
from datetime import datetime
from typing import Iterator


def _validate(symbol: str) -> str:
    """转调 a_stock.validate_analysis_ticker（函数级延迟 import，见模块头）。"""
    from kgstock.dataflows.a_stock import validate_analysis_ticker

    return validate_analysis_ticker(symbol)


def parse_target(arg: str) -> tuple[str, str]:
    """/full 参数 → (code, "")；解析不了 → ("", 给用户的提问文案)。

    中文名解析会触网（mootdx），不是纯函数；单测 monkeypatch 模块级 _validate。
    """
    target = str(arg or "").strip()
    if not target:
        return "", (
            "请告诉我要全面评估哪只 A 股：/full 后面跟 **6 位代码或完整公司名称**，"
            "如 `/full 600519` 或 `/full 贵州茅台`。"
        )
    if len(target.split()) != 1:
        return "", (
            "/full 只能带一个参数（6 位代码或完整公司名称），"
            "如 `/full 600519` 或 `/full 贵州茅台`。请重新输入。"
        )
    try:
        return _validate(target), ""
    except ValueError as exc:
        return "", f"{exc}\n\n请重新输入 /full <6位代码或完整公司名>。"


CONFIRM_WORDS = frozenset({"确认", "继续", "开始", "yes", "y"})
CANCEL_WORDS = frozenset({"取消", "不用", "no", "n"})


def classify_reply(text: str) -> str | None:
    """确认/取消词表判定（大小写不敏感）：confirm | cancel | None。"""
    word = str(text or "").strip().lower()
    if word in CONFIRM_WORDS:
        return "confirm"
    if word in CANCEL_WORDS:
        return "cancel"
    return None


FULL_WARNING = (
    "⚠️ /full 是**全面评估**：7 位分析师 + 质量门控 + 多空辩论 + 最终决策 + 风控评估，"
    "全程可能**超过 1 小时**（执行中可随时中止）。\n\n"
    "只想分析某一方面？直接说分析师名字即可，如「技术分析002008」（可选 7 个方向："
    "技术/情绪/新闻/基本面/政策/机构资金/解禁）。\n\n"
    "确认开始请回复「确认」，放弃请回复「取消」。"
)


def build_graph_config(chat_cfg: dict) -> dict:
    """chat 侧栏当前对话模型 → KGStockGraph config 覆盖片段（浅合并由 merge_config 兜底）。

    memory_context_enabled=False＝与 Web「开始分析/重新分析」同为全新运行；
    checkpoint_enabled=False＝/full 不做断点续跑。
    """
    return {
        "llm_provider": chat_cfg["llm_provider"],
        "deep_think_llm": chat_cfg["chat_model"],
        "quick_think_llm": chat_cfg["chat_model"],
        "backend_url": chat_cfg.get("llm_base_url") or None,
        "memory_context_enabled": False,
        "checkpoint_enabled": False,
    }


_RUN_LOCK = threading.Lock()
_RUNNING = False


def try_acquire_run() -> bool:
    """抢进程级单跑闸；已有 /full 在跑则 False（分析管线不得并发对撞，spec 口径 11）。"""
    global _RUNNING
    with _RUN_LOCK:
        if _RUNNING:
            return False
        _RUNNING = True
        return True


def release_run() -> None:
    """释放单跑闸（跑完/中止的统一出口都要调）。"""
    global _RUNNING
    with _RUN_LOCK:
        _RUNNING = False


def full_run_busy() -> bool:
    """当前是否有 /full 占用单跑闸。"""
    with _RUN_LOCK:
        return _RUNNING


def stock_name(code: str) -> str:
    """代码 → 中文名（mootdx 全市场映射，函数级延迟 import）；查不到/异常返回 ""。"""
    try:
        from kgstock.dataflows.a_stock import _build_name_code_map

        return _build_name_code_map()[1].get(str(code).strip(), "")
    except Exception:
        return ""


def render_full_report(
    ticker: str,
    name: str,
    trade_date: str,
    final_state: dict,
    elapsed: float | None = None,
    signal: str = "",
) -> str:
    """final_state → 全面评估 markdown（小节顺序 = PIPELINE_STAGES；缺键降级不抛）。

    头部对齐 web/pdf_export.generate_markdown 的「# KGStock-Pro A股多Agent投研分析
    报告」元信息块（报告生成/股票代码/分析日期/生成时间/耗时/交易信号 + 顶部免责 +
    取数缺口告警），飞书附件与主窗口落盘同为此形状；正文免责声明含
    「不构成任何投资建议」，save_markdown 据此不再重复追加尾注。
    elapsed=None 时省略「耗时」行；signal 空 → 印占位文案。
    """
    from web.pdf_export import _missing_data_warning
    from web.progress import PIPELINE_STAGES

    state = final_state or {}

    def _text(value: object) -> str:
        text = str(value).strip() if value else ""
        return text if text else "（本阶段无输出）"

    def _judge(key: str) -> str:
        raw = state.get(key)
        if isinstance(raw, dict):
            return _text(raw.get("judge_decision", ""))
        return "（本阶段无输出）"

    lines = [
        "# KGStock-Pro A股多Agent投研分析报告",
        "",
        "- **报告生成**：KGStock-Pro · 作者 ZhuGang12",
        f"- **股票代码**：{f'{ticker} {name}'.strip()}",
        f"- **分析日期**：{trade_date}",
        f"- **生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M')}",
    ]
    if elapsed is not None:
        total = max(0, int(elapsed))
        lines.append(f"- **耗时**：{total // 60}分{total % 60}秒")
    lines.append(
        f"- **交易信号**：**{str(signal).strip().upper() or '无最终决策（未执行风控评估）'}**"
    )
    lines.extend(
        [
            "",
            "> ⚠️ 本报告由 KGStock-Pro（作者 ZhuGang12）的 AI 多 Agent 系统自动生成，仅供学习研究与技术演示，"
            "不构成任何投资建议。投资决策请咨询持牌专业机构，使用本报告所产生的"
            "任何损失由使用者自行承担。",
            "",
            "---",
            "",
        ]
    )
    warning = _missing_data_warning(state)
    if warning:
        lines.extend([f"> {warning}", ""])
    sections: list[tuple[str, str]] = []
    for stage in PIPELINE_STAGES:
        if stage["id"] == "quality_gate":
            break
        sections.append((stage["name"], _text(state.get(stage["report_key"]))))
    sections.extend(
        [
            ("质量门控", _text(state.get("data_quality_summary"))),
            ("多空辩论裁决", _judge("investment_debate_state")),
            ("投资计划", _text(state.get("investment_plan"))),
            ("交易决策", _text(state.get("trader_investment_plan"))),
            ("风控评估裁决", _judge("risk_debate_state")),
            ("最终决策", _text(state.get("final_trade_decision"))),
        ]
    )
    for title, body in sections:
        lines.extend([f"## {title}", "", body, ""])
    return "\n".join(lines).rstrip() + "\n"


HEARTBEAT_SECONDS = 60.0

_BUSY_ANSWER = "⚠️ 已有一个全面评估在执行中，请等它结束或 /stop 后再试。"
_ABORT_ANSWER = (
    "⏹️ 已中止全面评估（节点边界生效）；本次运行未保存。"
    "后台图流可能仍在跑到自然结束并继续消耗 LLM/数据额度，请稍候片刻再重新 `/full`（从头再来）。"
)

_MILESTONES: list[tuple[str, str]] = [
    ("market_report", "📊 技术分析"),
    ("sentiment_report", "💬 情绪分析"),
    ("news_report", "📰 新闻舆情"),
    ("fundamentals_report", "📋 基本面"),
    ("policy_report", "🏛️ 政策分析"),
    ("institutional_report", "🏦 机构资金"),
    ("lockup_report", "🔒 解禁监控"),
    ("data_quality_summary", "✅ 质量门控"),
    ("investment_debate_state.judge_decision", "⚔️ 多空辩论"),
    ("trader_investment_plan", "💹 交易决策"),
    ("risk_debate_state.judge_decision", "🛡️ 风控评估"),
    ("final_trade_decision", "👔 最终决策"),
]


def _milestone_value(state: dict, key: str):
    """里程碑键取值；嵌套两键（a.b）特判，非字典/缺失一律空值。"""
    if not isinstance(state, dict):
        return ""
    if "." in key:
        base, sub = key.split(".", 1)
        raw = state.get(base)
        return raw.get(sub, "") if isinstance(raw, dict) else ""
    return state.get(key, "")


def _fmt_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _build_graph(chat_cfg: dict):
    """chat_cfg → 真 KGStockGraph（全 7 分析师、debug=False；stream 唯一取图入口=测试缝）。"""
    from kgstock.graph.trading_graph import KGStockGraph
    from kgstock.modules import ANALYST_MODULES

    return KGStockGraph(
        list(ANALYST_MODULES),
        debug=False,
        config=build_graph_config(chat_cfg),
    )


def _pump(graph_iter, q: "queue.Queue") -> None:
    """泵线程体：逐 chunk 入队，结束放 ("done", last)，异常放 ("error", exc)。

    线程里绝不外抛——否则 Queue 永远等不到终止哨兵、生成器只能靠心跳干等到天荒地老。
    """
    last = None
    try:
        for chunk in graph_iter:
            last = chunk
            q.put(("chunk", chunk))
    except BaseException as exc:  # noqa: BLE001 —— 图流任何异常都转哨兵，由生成器折叠成 answer
        q.put(("error", exc))
    else:
        q.put(("done", last))


def stream_full_events(ticker: str, trade_date: str, chat_cfg: dict, control) -> Iterator[dict]:
    """跑完整 analy 管线并把 chunk 流转成回合事件；只在 worker 线程内消费。

    永不外抛：构建/prepare/图流/收尾任何异常都折成 [错误] answer；中止与异常路径
    **不调 finalize_graph_run**（半程结果进记忆日志会污染 direction_accuracy）。
    """
    if not try_acquire_run():
        yield {"type": "answer", "text": _BUSY_ANSWER}
        return

    graph = None
    try:
        yield {
            "type": "tool_call",
            "name": "full_analysis",
            "args": {"ticker": ticker, "trade_date": trade_date},
        }
        started = time.monotonic()
        try:
            graph = _build_graph(chat_cfg)
            init_state, args, _step = graph.prepare_graph_run(ticker, trade_date)
            stream_obj = graph.graph.stream(init_state, **args)
        except Exception as exc:
            yield {"type": "answer", "text": f"[错误] 全面评估启动失败：{exc}"}
            return

        q: queue.Queue = queue.Queue()
        threading.Thread(target=_pump, args=(stream_obj, q), daemon=True).start()
        last_chunk: dict | None = None
        seen: set[str] = set()
        while True:
            try:
                kind, payload = q.get(timeout=HEARTBEAT_SECONDS)
            except queue.Empty:
                control.gate()
                if control.aborted():
                    yield {"type": "answer", "text": _ABORT_ANSWER}
                    return
                state = last_chunk or {}
                label = next(
                    (lab for key, lab in _MILESTONES if not _milestone_value(state, key)),
                    "👔 最终决策",
                )
                minutes = int((time.monotonic() - started) // 60)
                yield {
                    "type": "tool_call",
                    "name": "full_analysis",
                    "args": {"heartbeat": f"当前阶段 {label} · 已运行 {minutes} 分"},
                }
                continue

            control.gate()
            if control.aborted():
                yield {"type": "answer", "text": _ABORT_ANSWER}
                return
            if kind == "error":
                yield {"type": "answer", "text": f"[错误] 全面评估执行失败：{payload}"}
                return
            if kind == "done":
                break
            last_chunk = payload
            elapsed = time.monotonic() - started
            for key, label in _MILESTONES:
                if key in seen or not _milestone_value(payload, key):
                    continue
                seen.add(key)
                yield {
                    "type": "tool_result",
                    "name": "full_analysis",
                    "preview": f"{label} ✅ ({_fmt_mmss(elapsed)})",
                }

        if not last_chunk:
            yield {"type": "answer", "text": "[错误] 全面评估没有返回任何结果，请重试。"}
            return

        from web.stock_display import normalize_report_state_mentions

        normalize_report_state_mentions(last_chunk, ticker)
        signal = str(graph.finalize_graph_run(ticker, trade_date, last_chunk) or "")
        name = stock_name(ticker)
        elapsed = round(time.monotonic() - started, 1)
        md = render_full_report(ticker, name, trade_date, last_chunk, elapsed=elapsed, signal=signal)
        from chat.export import is_remote_turn, save_markdown

        path = save_markdown(md, title=f"{ticker} {name} 全面评估报告")
        final_text = str(last_chunk.get("final_trade_decision") or "").strip()
        if is_remote_turn():
            save_note = "📄 报告文件将随本条消息作为附件发送。\n"
        else:
            save_note = (
                f"📄 报告已保存：{path}\n"
                "（analy Web 端报告查看器同样可看本次全量报告）\n"
            )
        yield {
            "type": "answer",
            "text": (
                f"📋 全面评估完成 · {ticker} {name}\n\n"
                f"最终决策要点：{final_text[:500]}\n\n"
                + save_note +
                "⏹️ 中止/暂停只在节点边界生效，单节点最长约 10 分钟。"
            ),
            "turn_seconds": elapsed,
            "total_seconds": elapsed,
        }
    except Exception as exc:
        yield {"type": "answer", "text": f"[错误] 全面评估中断：{exc}"}
    finally:
        if graph is not None:
            try:
                graph.close_graph_run()
            except Exception:
                pass
        release_run()
