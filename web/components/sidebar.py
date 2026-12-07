"""Sidebar: stock input, LLM config, and history list."""

from __future__ import annotations

import logging
import os
from datetime import date

import streamlit as st

from kgstock.default_config import DEFAULT_CONFIG
from kgstock.graph.checkpointer import clear_checkpoint
from kgstock.modules import ANALYST_MODULES, DEBATE_MODULES, normalize_modules
from web.history import (
    clear_incomplete_task,
    get_history,
    get_incomplete_history,
    record_incomplete_task,
)

logger = logging.getLogger(__name__)


_MODULE_LABELS: list[tuple[str, str]] = [
    ("market", "技术分析"),
    ("social", "情绪分析"),
    ("news", "新闻舆情"),
    ("fundamentals", "基本面"),
    ("policy", "政策分析"),
    ("institutional", "机构资金"),
    ("lockup", "解禁监控"),
]

_DEBATE_LABELS: list[tuple[str, str]] = [
    ("debate", "多空辩论"),
    ("risk", "风控评估"),
]


def modules_from_checks(checks: dict) -> tuple[dict, str | None]:
    """把 9 个 checkbox（7 分析师 + 2 辩论决策）的原始勾选值翻成归一化模块选择 + 错误文案。

    纯函数、不碰 st widget——联动禁用是渲染层的事，这里的强制纠正保证任何调用方
    （含直接塞 session_state 的）都越不过「风控依赖多空」「第二组需第一组全勾」。
    返回 (10 键字典, None)；仅「一个分析师都没勾」时给错误文案（按钮禁用由界面处理）。
    """
    corrected = {k: bool(v) for k, v in checks.items()}

    analysts_all = all(corrected.get(name, True) for name in ANALYST_MODULES)
    analysts_any = any(corrected.get(name, False) for name in ANALYST_MODULES)
    if not analysts_all:
        corrected["debate"] = False
        corrected["risk"] = False
    elif corrected.get("risk") and not corrected.get("debate"):
        corrected["risk"] = False

    modules = normalize_modules(corrected)
    error = (
        None if analysts_any else "请至少勾选一个分析模块（分析组 7 个模块任选其一即可运行）。"
    )
    return modules, error


def collect_checks_from_session() -> dict:
    """从 session_state 收集当前勾选原语（widget 未渲染过时按默认全勾处理）。"""
    return {
        name: bool(st.session_state.get(f"mod_{name}", True))
        for name in ANALYST_MODULES + DEBATE_MODULES
    }


def _render_module_controls() -> None:
    """渲染两组模块 checkbox。禁用态下值仍可能为 True（Streamlit 语义），
    正确性由 modules_from_checks 的强制纠正兜底，置灰原因用 caption 说明。"""
    st.markdown("#### 分析模块")
    for name, label in _MODULE_LABELS:
        st.checkbox(label, value=True, key=f"mod_{name}")

    all_analysts = all(
        bool(st.session_state.get(f"mod_{name}", True)) for name in ANALYST_MODULES
    )

    st.markdown("#### 辩论决策")
    st.checkbox("多空辩论", value=True, key="mod_debate", disabled=not all_analysts)
    risk_enabled = all_analysts and bool(st.session_state.get("mod_debate", True))
    st.checkbox("风控评估", value=True, key="mod_risk", disabled=not risk_enabled)
    if not all_analysts:
        st.caption("辩论决策需勾选全部 7 个分析模块后才可勾选。")

# analy 单模型化：独立配置 ~/.kgstock/llm_config.json 弃用，侧栏 LLM 段复用 chat.config.render_llm_config
# （单模型、读写 chat 的 ~/.kgstock-chat/llm_config.json，与 chat/feishu 共享）；映射见 build_analy_model_config。

_CUSTOM_MODEL_SENTINEL = "custom"


def _resolve_model_value(value: str, text_key: str, label: str) -> str:
    """把下拉选中的模型值翻成真正要发给 API 的模型 ID。

    选中哨兵项时渲染一个文本输入框、用它填的 ID——补上 CLI 已有的那一步。
    analy 单模型化后侧栏复用 chat.config.render_llm_config，自定义 ID 经 custom_chat_model 键保存记住。
    """
    if value != _CUSTOM_MODEL_SENTINEL:
        return value
    return st.text_input(
        label,
        key=text_key,
        placeholder="填该供应商实际支持的模型 ID，例: deepseek-v4-pro",
    ).strip()


def validate_model_selection(config: dict | None = None) -> str | None:
    """拦住「模型 ID 没填」，别让它变成服务端的一句 400。

    模型配置在折叠面板里，选成「Custom model ID」却没填输入框时用户看不到任何提示，
    请求会带着 'custom' 或空串打出去，报回来的是「你传了 custom」「你传了 .」这种与
    界面完全对不上号的错误。

    **必须同时挂在唯一的消费点**（web/app.py 拿到 start_analysis 之后、真正起线程之前）：
    `start_analysis` 有 4 个生产者——侧栏「开始分析」、侧栏「未完成任务」续跑、
    报告页「重新分析」、错误页「继续未完成任务」（历史记录只把它清空）——只在按钮里守一个，其余三条路径照样
    把空模型发出去（实测踩过：深模型选「Custom model ID」且留空，走续跑路径，
    收到 `but you passed .`）。

    `config` 传入**真正要发出去的配置**时校验的就是最终值（quick_think_llm＝单模型）；
    不传则读 chat llm_config.json 顶层 chat_model，供侧栏按钮做即时反馈。
    """
    if config is not None:
        model = str(config.get("quick_think_llm") or "").strip()
    else:
        from chat.config import load_saved_config
        model = str(load_saved_config().get("chat_model") or "").strip()
    if not model or model == _CUSTOM_MODEL_SENTINEL:
        return (
            "模型 ID 没填。请在「⚙️ 模型配置」里选一个模型，"
            "或选「Custom model ID」后填上该供应商实际支持的 ID。"
        )
    return None


def build_analy_model_config(cfg: dict) -> dict:
    """chat llm_config.json 顶层 → analy 图模型配置片段：单模型同喂 quick/deep（full_runner 先例），
    backend_url 侧栏优先、否则 .env BACKEND_URL。纯函数、可直测；不含订阅 override。
    无文件 api_key 特性（key 只走 .env），图内核零改动。"""
    model = str(cfg.get("chat_model") or "").strip()
    out = {
        "llm_provider": cfg.get("llm_provider", "minimax"),
        "quick_think_llm": model,
        "deep_think_llm": model,
    }
    backend_url = (cfg.get("llm_base_url") or os.getenv("BACKEND_URL") or "").strip()
    out["backend_url"] = backend_url or None
    return out


_PROVIDERS: list[tuple[str, str]] = [
    ("MiniMax（推荐·国内直连）", "minimax"),
    ("DeepSeek", "deepseek"),
    ("通义千问 Qwen", "qwen"),
    ("智谱 GLM", "glm"),
    ("Kimi（月之暗面 Moonshot）", "kimi"),
    ("OpenAI", "openai"),
    ("Anthropic", "anthropic"),
    ("Google Gemini", "google"),
    ("xAI Grok", "xai"),
    ("OpenRouter（聚合·填 vendor/model 形式 ID）", "openrouter"),
    ("OpenAI 兼容（自定义 base_url·9Router/AI Router/自建代理）", "openai_compatible"),
    ("Ollama（本地）", "ollama"),
]

_PROVIDER_DISPLAY = [name for name, _ in _PROVIDERS]
_PROVIDER_KEYS = [key for _, key in _PROVIDERS]


def _resolve_user_input(raw: str) -> tuple[str, str | None]:
    """Resolve raw user input to (ticker_code, error_msg).

    Accepts 6-digit codes or Chinese stock names (e.g. '宝光股份').
    Returns (code, None) on success or ("", error_msg) on failure.
    """
    from kgstock.dataflows.a_stock import resolve_ticker

    try:
        code = resolve_ticker(raw)
        return code, None
    except ValueError as e:
        return "", str(e)


def _clear_analysis_artifacts(ticker: str, trade_date: str) -> None:
    clear_incomplete_task(ticker, trade_date)
    clear_checkpoint(DEFAULT_CONFIG["data_cache_dir"], ticker, trade_date)


def _render_analysis_controls(raw_ticker: str, trade_date_value: date) -> None:
    tracker = st.session_state.get("tracker")
    is_running = tracker is not None and tracker.is_running
    trade_date = trade_date_value.strftime("%Y-%m-%d")

    pause_col, resume_col, stop_col = st.columns(3)

    pause_disabled = not is_running or tracker.is_paused or tracker.stop_requested
    if pause_col.button(
        "暂停",
        key="sidebar_pause_analysis",
        use_container_width=True,
        disabled=pause_disabled,
    ):
        if tracker.pause():
            record_incomplete_task(
                tracker.ticker,
                tracker.trade_date,
                status="paused",
                completed_stages=tracker.completed_stages,
                modules=tracker.modules,
            )
        st.rerun()

    resume_disabled = not is_running or not tracker.is_paused or tracker.stop_requested
    if resume_col.button(
        "恢复",
        key="sidebar_resume_analysis",
        use_container_width=True,
        disabled=resume_disabled,
    ):
        if tracker.resume():
            record_incomplete_task(
                tracker.ticker,
                tracker.trade_date,
                status="running",
                completed_stages=tracker.completed_stages,
                modules=tracker.modules,
            )
        st.rerun()

    can_stop = tracker is not None or bool(raw_ticker.strip())
    if stop_col.button(
        "停止",
        key="sidebar_stop_analysis",
        use_container_width=True,
        disabled=not can_stop,
    ):
        target_ticker = tracker.ticker if tracker is not None and tracker.ticker else ""
        target_date = (
            tracker.trade_date
            if tracker is not None and tracker.trade_date
            else trade_date
        )

        if not target_ticker:
            target_ticker, err = _resolve_user_input(raw_ticker)
            if err:
                st.error(f"❌ {err}")
                return

        if tracker is not None and tracker.is_running:
            tracker.request_stop()
            clear_incomplete_task(target_ticker, target_date)
        else:
            if tracker is not None:
                tracker.mark_stopped()
                st.session_state["tracker"] = None
            _clear_analysis_artifacts(target_ticker, target_date)

        st.session_state["viewing_history"] = None
        st.success("已清空当前进度；下一次开始分析会从头生成。")
        st.rerun()

    if tracker is not None and tracker.stop_requested:
        st.caption("正在停止并清空，收尾完成后可重新开始。")


def render_sidebar() -> None:
    """Render the sidebar with input controls and history."""
    st.markdown(
        """
        <div style="text-align:center; margin-bottom:1.5rem;">
            <span style="font-size:2rem; font-weight:800; color:#ff5a1f;">KG</span><span style="font-size:2rem; font-weight:800; color:#f5f1eb;">Stock</span>
            <div style="font-size:0.85rem; color:#888; margin-top:0.2rem;">
                A股多Agent投研系统
            </div>
            <div style="font-size:0.7rem; color:#555; margin-top:0.3rem;">
                by <a href="https://github.com/ZhuGang12" style="color:#ff5a1f; text-decoration:none;">ZhuGang12</a>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    st.markdown("---")
    st.markdown("#### 新建分析")

    ticker = st.text_input(
        "股票代码",
        placeholder="例: 300750 或 宁德时代",
        key="input_ticker",
        help="输入6位A股代码或中文股票全称",
    )

    trade_date = st.date_input(
        "分析日期",
        value=date.today(),
        key="input_date",
    )

    start_date = st.date_input(
        "数据起始日期",
        value=trade_date.replace(day=1),
        key="input_start_date",
        help="技术分析回溯到该日期（默认本月第一天）。分析区间 = 起始日期 → 分析日期，"
             "用于「按月」或自定义时段分析；留默认即分析当月至今。",
    )
    st.session_state["market_lookback_days"] = max((trade_date - start_date).days, 5)
    # The picked start date itself goes to the config: the technical analyst's
    # get_stock_data start_date is enforced in code (no model date arithmetic).
    st.session_state["market_start_date"] = (
        start_date.strftime("%Y-%m-%d") if start_date < trade_date else None
    )
    if start_date >= trade_date:
        st.caption("⚠️ 起始日期应早于分析日期，已按最小窗口（5 天）处理。")

    _render_module_controls()
    modules_sel, modules_err = modules_from_checks(collect_checks_from_session())

    with st.expander("⚙️ 模型配置", expanded=False):
        # analy 单模型化：复用 chat 单模型控件（延迟 import 避循环）。
        from chat.config import render_llm_config
        render_llm_config()

    tracker = st.session_state.get("tracker")
    is_busy = tracker is not None and tracker.is_running
    is_stopping = is_busy and tracker.stop_requested

    if st.button(
        "开始分析" if not is_busy else "停止中..." if is_stopping else "分析进行中...",
        use_container_width=True,
        disabled=is_busy or not ticker or modules_err is not None,
        type="primary",
    ):
        model_err = validate_model_selection()
        resolved_code, err = _resolve_user_input(ticker)
        if model_err:
            st.error(f"❌ {model_err}")
        elif err:
            st.error(f"❌ {err}")
        else:
            if resolved_code != ticker.strip():
                st.success(f"✅ {ticker.strip()} → {resolved_code}")
            st.session_state["start_analysis"] = {
                "ticker": resolved_code,
                "trade_date": trade_date.strftime("%Y-%m-%d"),
                "fresh": True,
                "modules": modules_sel,
            }
            st.session_state["viewing_history"] = None

    if modules_err is not None and not is_busy:
        st.caption(f"⚠️ {modules_err}")

    _render_analysis_controls(ticker, trade_date)

    st.markdown("---")
    st.markdown("#### 未完成任务")

    incomplete = get_incomplete_history()
    if not incomplete:
        st.caption("暂无未完成任务")
    else:
        for entry in incomplete[:10]:
            t, d = entry["ticker"], entry["trade_date"]
            status_label = {
                "error": "出错",
                "paused": "已暂停",
                "running": "进行中",
            }.get(entry.get("status"), "可继续")
            step = entry.get("checkpoint_step")
            step_label = f" · step {step}" if step is not None else ""
            label = f"{t}  ·  {d}  ·  {status_label}{step_label}"
            if st.button(
                label,
                key=f"resume_{t}_{d}",
                use_container_width=True,
                disabled=is_busy,
            ):
                st.session_state["start_analysis"] = {
                    "ticker": t,
                    "trade_date": d,
                    "modules": entry.get("modules"),
                }
                st.session_state["viewing_history"] = None

    st.markdown("---")
    st.markdown("#### 历史记录")

    history = get_history()
    if not history:
        st.caption("暂无历史记录")
        return

    for entry in history[:20]:
        t, d = entry["ticker"], entry["date"]
        label = f"{t}  ·  {d}"
        if st.button(label, key=f"hist_{t}_{d}", use_container_width=True):
            st.session_state["viewing_history"] = entry["path"]
            st.session_state["start_analysis"] = None

    st.markdown("---")
    st.caption("⚠️ 仅供学习研究，不构成投资建议")
