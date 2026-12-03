"""Sidebar: stock input, LLM config, and history list."""

from __future__ import annotations

import json
import logging
import os
from datetime import date
from pathlib import Path

import streamlit as st

from kgstock.default_config import DEFAULT_CONFIG
from kgstock.graph.checkpointer import clear_checkpoint
from kgstock.llm_clients.model_catalog import MODEL_OPTIONS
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

_LLM_CONFIG_PATH = Path(os.path.expanduser("~")) / ".kgstock" / "llm_config.json"
_SCOPE_VALUES = ["off", "deep", "all"]

_CUSTOM_MODEL_SENTINEL = "custom"


def _resolve_model_value(value: str, text_key: str, label: str) -> str:
    """把下拉选中的模型值翻成真正要发给 API 的模型 ID。

    选中哨兵项时渲染一个文本输入框、用它填的 ID——补上 CLI 已有的那一步。输入框复用
    `custom_quick_model` / `custom_deep_model` 两个键，而这两个键本来就在配置持久化
    清单里（`_save_llm_config` / `_load_saved_llm_config`），所以填过的 ID 会被记住。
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

    `config` 传入**真正要发出去的配置**时校验的就是最终值；不传则退回读 session_state，
    供侧栏按钮做即时反馈。
    """
    source = config if config is not None else st.session_state
    for label, key in (
        ("快速思考模型", "quick_think_llm"),
        ("深度思考模型", "deep_think_llm"),
    ):
        model = str(source.get(key) or "").strip()
        if not model or model == _CUSTOM_MODEL_SENTINEL:
            return (
                f"{label}的模型 ID 没填。请在「⚙️ 模型配置」里选一个模型，"
                "或选「Custom model ID」后填上该供应商实际支持的 ID。"
            )
    return None


def _load_saved_llm_config() -> None:
    """Restore user's last model selection into session_state defaults."""
    try:
        cfg = json.loads(_LLM_CONFIG_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return
    provider_key = cfg.get("llm_provider", "")
    try:
        idx = _PROVIDER_KEYS.index(provider_key)
    except ValueError:
        idx = 0
    st.session_state.setdefault("llm_provider_idx", idx)
    st.session_state.setdefault("quick_model_idx", cfg.get("quick_model_idx", 0))
    st.session_state.setdefault("deep_model_idx", cfg.get("deep_model_idx", 0))
    st.session_state.setdefault("llm_base_url", cfg.get("llm_base_url", ""))
    scope = cfg.get("subscription_scope", "off")
    st.session_state.setdefault("subscription_scope", scope)
    st.session_state.setdefault(
        "subscription_scope_idx", _SCOPE_VALUES.index(scope) if scope in _SCOPE_VALUES else 0
    )
    if cfg.get("agent_sdk_model"):
        st.session_state.setdefault("agent_sdk_model", cfg["agent_sdk_model"])
    for key in ("custom_quick_model", "custom_deep_model"):
        if key in cfg and cfg[key]:
            st.session_state.setdefault(key, cfg[key])


def _save_llm_config() -> None:
    """Persist current LLM config to disk (called before analysis)."""
    cfg = {
        "llm_provider": st.session_state.get("llm_provider", "minimax"),
        "quick_model_idx": st.session_state.get("quick_model_idx", 0),
        "deep_model_idx": st.session_state.get("deep_model_idx", 0),
        "llm_base_url": st.session_state.get("llm_base_url", ""),
        "subscription_scope": st.session_state.get("subscription_scope", "off"),
    }
    if st.session_state.get("agent_sdk_model"):
        cfg["agent_sdk_model"] = st.session_state["agent_sdk_model"]
    for key in ("custom_quick_model", "custom_deep_model"):
        val = st.session_state.get(key)
        if val:
            cfg[key] = val
    try:
        _LLM_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _LLM_CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    except OSError as exc:
        logger.warning("LLM 配置持久化失败（不影响本次分析）: %s", exc)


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


def _reset_model_indices() -> None:
    """换供应商时把快速/深度两个模型下拉重置到新列表第一项（该供应商默认型号）。"""
    st.session_state["quick_model_idx"] = 0
    st.session_state["deep_model_idx"] = 0


def _render_llm_config() -> None:
    """Render LLM provider and model selection controls."""

    provider_idx = st.selectbox(
        "LLM 供应商",
        range(len(_PROVIDERS)),
        format_func=lambda i: _PROVIDER_DISPLAY[i],
        key="llm_provider_idx",
        help="选择你配置了 API Key 的供应商",
        on_change=_reset_model_indices,
    )
    provider_key = _PROVIDER_KEYS[provider_idx]
    st.session_state["llm_provider"] = provider_key

    if provider_key in MODEL_OPTIONS:
        quick_options = MODEL_OPTIONS[provider_key]["quick"]
        deep_options = MODEL_OPTIONS[provider_key]["deep"]

        quick_labels = [label for label, _ in quick_options]
        quick_values = [value for _, value in quick_options]
        deep_labels = [label for label, _ in deep_options]
        deep_values = [value for _, value in deep_options]

        quick_idx = st.selectbox(
            "快速思考模型",
            range(len(quick_options)),
            format_func=lambda i: quick_labels[i],
            key="quick_model_idx",
            help="用于常规分析任务，速度优先",
        )
        st.session_state["quick_think_llm"] = _resolve_model_value(
            quick_values[quick_idx], "custom_quick_model", "快速思考模型 ID"
        )

        deep_idx = st.selectbox(
            "深度思考模型",
            range(len(deep_options)),
            format_func=lambda i: deep_labels[i],
            key="deep_model_idx",
            help="用于辩论/决策等需要深度推理的任务",
        )
        st.session_state["deep_think_llm"] = _resolve_model_value(
            deep_values[deep_idx], "custom_deep_model", "深度思考模型 ID"
        )
    else:
        custom_quick = st.text_input("快速思考模型 ID", key="custom_quick_model")
        custom_deep = st.text_input("深度思考模型 ID", key="custom_deep_model")
        st.session_state["quick_think_llm"] = custom_quick
        st.session_state["deep_think_llm"] = custom_deep

    base_url_required = provider_key == "openai_compatible"
    st.text_input(
        "API Base URL（第三方/代理" + ("·必填" if base_url_required else "，可选") + "）",
        key="llm_base_url",
        placeholder="例: https://your-relay.example/v1",
        help=(
            "通过第三方中转/代理访问模型时填写网关地址；留空则用所选供应商的官方地址。"
            "API Key 仍从 .env 读取，每个供应商用各自的环境变量——"
            "OpenAI=OPENAI_API_KEY、DeepSeek=DEEPSEEK_API_KEY、"
            "通义=DASHSCOPE_API_KEY、智谱=ZHIPU_API_KEY、Kimi=MOONSHOT_API_KEY、MiniMax=MINIMAX_API_KEY、"
            "Claude=ANTHROPIC_API_KEY、OpenRouter=OPENROUTER_API_KEY、xAI=XAI_API_KEY、"
            "OpenAI 兼容（自定义）=OPENAI_COMPATIBLE_API_KEY（也接受 OPENAI_API_KEY）。"
            "也可在 .env 里设 BACKEND_URL 代替此处。"
        ),
    )
    if base_url_required:
        st.caption(
            "已选「OpenAI 兼容（自定义）」：**Base URL 必填**（你的网关，走标准 Chat "
            "Completions），模型 ID 手动填写，Key 在 .env 设 `OPENAI_COMPATIBLE_API_KEY`。"
        )

    _scope_labels = [
        "关闭（走上面选的供应商）",
        "仅深度节点（Research/Portfolio）",
        "所有节点（含 7 个工具分析师）",
    ]
    scope_idx = st.selectbox(
        "个人 Claude 订阅覆盖 (Agent SDK)",
        range(len(_scope_labels)),
        format_func=lambda i: _scope_labels[i],
        key="subscription_scope_idx",
        help=(
            "让部分/全部节点经 Claude Agent SDK 走你个人 Pro/Max 订阅额度，"
            "而非按 token 计费。「所有节点」含 7 个工具分析师（其工具调用已桥接到订阅）。"
            "需装 [agentsdk] 依赖，且本机 claude 已登录（或设 CLAUDE_CODE_OAUTH_TOKEN）。"
        ),
    )
    scope = _SCOPE_VALUES[scope_idx]
    st.session_state["subscription_scope"] = scope
    if scope != "off":
        st.session_state.setdefault("agent_sdk_model", "opus")
        st.text_input(
            "订阅使用的 Claude 模型",
            key="agent_sdk_model",
            help=(
                "填别名 opus / sonnet（恒指向最新模型，推荐）或完整模型 id。"
                "撞额度/失败时自动降级到上面选的供应商 + 对应模型。"
            ),
        )
        if scope == "all":
            st.caption(
                "⚠️ 「所有节点」会把 7 个分析师 + 多空/交易员/风险辩手全部压到订阅上，"
                "订阅是按额度限流的，跑几轮就可能撞上限。可在 config 里把 "
                "`agent_sdk_quick_model` 设为 `sonnet` 降低消耗（默认已是）。"
            )
        if os.getenv("ANTHROPIC_API_KEY"):
            st.info(
                "检测到 ANTHROPIC_API_KEY。它**不会**泄进 Agent SDK 子进程"
                "（已在子进程环境显式置空），所以订阅额度照常生效；"
                "父进程保留它，是为了让 `anthropic` 仍能作为撞额度后的降级 provider。"
                "如果你并不打算保留付费降级，可在 .env 里清掉它。"
            )


def render_sidebar() -> None:
    """Render the sidebar with input controls and history."""
    _load_saved_llm_config()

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
        _render_llm_config()

    tracker = st.session_state.get("tracker")
    is_busy = tracker is not None and tracker.is_running
    is_stopping = is_busy and tracker.stop_requested

    if st.button(
        "开始分析" if not is_busy else "停止中..." if is_stopping else "分析进行中...",
        use_container_width=True,
        disabled=is_busy or not ticker or modules_err is not None,
        type="primary",
    ):
        _save_llm_config()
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
