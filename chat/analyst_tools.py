# -*- coding: utf-8 -*-
from __future__ import annotations

import contextvars
import re
import threading
from datetime import datetime
from typing import Annotated

from langchain_core.tools import tool


current_llm_var: contextvars.ContextVar = contextvars.ContextVar(
    "kgstock_chat_llm", default=None
)

ANALYST_DIRECTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "market": ("技术分析师", ("技术", "技术分析师", "技术分析")),
    "social": ("情绪分析师", ("情绪", "情绪分析师", "情绪分析", "舆情")),
    "news": ("新闻分析师", ("新闻", "新闻分析师", "新闻分析", "消息")),
    "fundamentals": ("基本面分析师", ("基本面", "基本面分析师", "基本面分析")),
    "industry": ("行业分析师", ("行业", "行业分析师", "行业分析")),
    "policy": ("政策分析师", ("政策", "政策分析师", "政策分析")),
    "institutional": ("机构资金分析师", ("机构资金", "机构", "机构资金分析师", "国家队")),
    "lockup": ("解禁监控师", ("解禁", "解禁监控", "解禁监控师", "减持")),
}

_ALL_TOKENS = {"all"}
_ORDER = list(ANALYST_DIRECTIONS)


def _legal_hint() -> str:
    return "合法方向: " + ", ".join(
        f"{role}({display})" for role, (display, _) in ANALYST_DIRECTIONS.items()
    ) + "；全部传 all"


def _parse_roles(roles: str) -> tuple[list[str], str]:
    tokens = [t for t in re.split(r"[,，、\s]+", str(roles or "").strip()) if t]
    if not tokens:
        return [], f"分析方向不能为空，至少选 1 个。{_legal_hint()}"
    alias_to_role: dict[str, str] = {}
    for role, (_, aliases) in ANALYST_DIRECTIONS.items():
        alias_to_role[role.lower()] = role
        for alias in aliases:
            alias_to_role[alias] = role
    picked: set[str] = set()
    unknown: list[str] = []
    for token in tokens:
        low = token.lower()
        if low in _ALL_TOKENS or token in ("全部", "所有"):
            picked.update(_ORDER)
            continue
        role = alias_to_role.get(low) or alias_to_role.get(token)
        if role is None:
            unknown.append(token)
        else:
            picked.add(role)
    if unknown:
        return [], f"无法识别的分析方向: {'、'.join(unknown)}。{_legal_hint()}"
    return sorted(picked, key=_ORDER.index), ""


_TOOL_NODES_CACHE: dict | None = None
_TOOL_NODES_LOCK = threading.Lock()


def _tool_nodes() -> dict:
    global _TOOL_NODES_CACHE
    cached = _TOOL_NODES_CACHE
    if cached is not None:
        return cached
    with _TOOL_NODES_LOCK:
        cached = _TOOL_NODES_CACHE
        if cached is not None:
            return cached
        from kgstock.graph import trading_graph
        from kgstock.graph.trading_graph import KGStockGraph

        original = trading_graph.make_tool_call_recorder
        trading_graph.make_tool_call_recorder = lambda stage: None
        try:
            nodes = KGStockGraph.__new__(KGStockGraph)._create_tool_nodes()
        finally:
            trading_graph.make_tool_call_recorder = original
        _TOOL_NODES_CACHE = nodes
        return nodes


_REPORT_KEYS = {
    "market": "market_report",
    "social": "sentiment_report",
    "news": "news_report",
    "fundamentals": "fundamentals_report",
    "industry": "industry_report",
    "policy": "policy_report",
    "institutional": "institutional_report",
    "lockup": "lockup_report",
}

_FACTORIES_CACHE: dict | None = None


def _factories() -> dict:
    global _FACTORIES_CACHE
    if _FACTORIES_CACHE is None:
        from kgstock.agents.analysts.fundamentals_analyst import create_fundamentals_analyst
        from kgstock.agents.analysts.industry_analyst import create_industry_analyst
        from kgstock.agents.analysts.institutional_analyst import create_institutional_analyst
        from kgstock.agents.analysts.lockup_watcher import create_lockup_watcher
        from kgstock.agents.analysts.market_analyst import create_market_analyst
        from kgstock.agents.analysts.news_analyst import create_news_analyst
        from kgstock.agents.analysts.policy_analyst import create_policy_analyst
        from kgstock.agents.analysts.social_media_analyst import create_social_media_analyst

        _FACTORIES_CACHE = {
            "market": create_market_analyst,
            "social": create_social_media_analyst,
            "news": create_news_analyst,
            "fundamentals": create_fundamentals_analyst,
            "industry": create_industry_analyst,
            "policy": create_policy_analyst,
            "institutional": create_institutional_analyst,
            "lockup": create_lockup_watcher,
        }
    return _FACTORIES_CACHE


def _today() -> str:
    from kgstock.dataflows import a_stock

    return str(a_stock._market_today())[:10]


def _run_one(role: str, llm, ticker: str, trade_date: str) -> str:
    from kgstock.agents.utils.agent_states import AgentState
    from kgstock.agents.utils.agent_utils import create_msg_delete
    from kgstock.graph.conditional_logic import ConditionalLogic
    from kgstock.graph.propagation import Propagator
    from langgraph.graph import END, START, StateGraph

    node_name = f"{role.capitalize()} Analyst"
    clear_name = f"Msg Clear {role.capitalize()}"
    tools_name = f"tools_{role}"

    wf = StateGraph(AgentState)
    wf.add_node(node_name, _factories()[role](llm))
    wf.add_node(clear_name, create_msg_delete())
    wf.add_node(tools_name, _tool_nodes()[role])
    wf.add_edge(START, node_name)
    logic = ConditionalLogic()
    wf.add_conditional_edges(
        node_name, getattr(logic, f"should_continue_{role}"), [tools_name, clear_name]
    )
    wf.add_edge(tools_name, node_name)
    wf.add_edge(clear_name, END)

    propagator = Propagator()
    final = wf.compile().invoke(
        propagator.create_initial_state(ticker, trade_date),
        **propagator.get_graph_args(),
    )
    report = str(final.get(_REPORT_KEYS[role]) or "").strip()
    if not report:
        raise RuntimeError(f"{ANALYST_DIRECTIONS[role][0]}未产出报告（模型可能停在工具调用）")
    return report


@tool
def run_analysts(
    roles: Annotated[
        str,
        "分析方向，逗号分隔：market 技术 / social 情绪 / news 新闻 / fundamentals 基本面 / "
        "industry 行业 / policy 政策 / institutional 机构资金 / lockup 解禁；全部传 all",
    ],
    ticker: Annotated[str, "A 股代码（6 位）或中文名，单只"],
    curr_date: Annotated[str, "分析基准日 YYYY-MM-DD，留空=当日（复盘时必传）"] = "",
) -> str:
    """按方向调用 analy 管线的真分析师，对单只 A 股出报告（可 1..8 个方向，串行）。

    每个选中角色在其独立的最小图里调工具完成分析，返回 markdown 分节报告。
    未经质量门控与辩论决策，不构成最终交易建议；结果需全文转述给用户并提示可保存。
    """
    from kgstock.dataflows import a_stock

    parsed, err = _parse_roles(roles)
    if err:
        return f"[工具错误] {err}"
    try:
        code = a_stock.validate_analysis_ticker(ticker)
    except Exception as exc:
        return f"[工具错误] {exc}"
    ref = str(curr_date or "").strip()
    if not ref:
        ref = _today()
    else:
        try:
            canon = datetime.strptime(ref, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            canon = ""
        if canon != ref:
            return f"[工具错误] 分析基准日格式非法: {curr_date}，应为 YYYY-MM-DD（补零）。"
    llm = current_llm_var.get()
    if llm is None:
        return "[工具错误] 未注入对话模型（current_llm_var 为空），请在对话回合内调用本工具。"

    sections: list[str] = [
        f"# 分析师方向报告 · {code}",
        f"\n> 分析基准日 {ref} ｜ 复用当前对话模型 ｜ 未经质量门控/辩论决策，不构成最终建议\n",
    ]
    for role in parsed:
        display = ANALYST_DIRECTIONS[role][0]
        sections.append(f"## {display}报告\n")
        try:
            sections.append(_run_one(role, llm, code, ref))
        except Exception as exc:
            sections.append(f"[工具错误] {display}分析失败: {exc}")
        sections.append("")
    return "\n".join(sections)
