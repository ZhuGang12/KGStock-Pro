import logging

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage

from kgstock.agents.utils.core_stock_tools import (
    get_stock_data,
    get_stock_data_clamped
)
from kgstock.agents.utils.technical_indicators_tools import (
    get_indicators
)
from kgstock.agents.utils.fundamental_data_tools import (
    get_fundamentals,
    get_balance_sheet,
    get_cashflow,
    get_income_statement
)
from kgstock.agents.utils.news_data_tools import (
    get_news,
    get_insider_transactions,
    get_global_news
)
from kgstock.agents.utils.signal_data_tools import (
    get_profit_forecast,
    get_hot_stocks,
    get_northbound_flow,
    get_concept_blocks,
    get_fund_flow,
    get_dragon_tiger_board,
    get_lockup_expiry,
    get_industry_comparison,
    get_top_shareholders,
    get_dividend_history,
    get_margin_trading,
    get_convertible_bonds,
    get_guarantee_details,
    get_ah_shares,
    get_institutional_holdings,
)


def get_language_instruction() -> str:
    from kgstock.dataflows.config import get_config
    lang = get_config().get("output_language", "English")
    if lang.strip().lower() == "english":
        return ""
    return f" Write your entire response in {lang}."


def build_instrument_context(ticker: str) -> str:
    return (
        f"The instrument to analyze is `{ticker}`. "
        "Use this exact ticker in every tool call, report, and recommendation, "
        "preserving any exchange suffix (e.g. `.TO`, `.L`, `.HK`, `.T`). "
        "When a tool argument is named `ticker`, pass only this ticker value; "
        "do not pass company names, sectors, concepts, or search keywords."
    )

def create_msg_delete():
    def delete_messages(state):
        messages = state["messages"]

        removal_operations = [RemoveMessage(id=m.id) for m in messages]

        placeholder = HumanMessage(content="Continue")

        return {"messages": removal_operations + [placeholder]}

    return delete_messages


logger = logging.getLogger(__name__)

EMPTY_RESPONSE_REPORT_PREFIX = "[模型退化]"


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content or "")


def _is_degenerate_response(result) -> bool:
    if getattr(result, "tool_calls", None) or getattr(result, "invalid_tool_calls", None):
        return False
    return not _content_text(getattr(result, "content", "")).strip()


_DEGENERATE_NUDGE = HumanMessage(
    content=(
        "你上一条回复没有任何正文内容，也没有发起工具调用（疑似输出退化）。"
        "请继续完成任务：需要数据就调用工具；数据已足够就直接输出完整的分析报告正文。"
        "不要返回空回复。"
    )
)


def invoke_analyst_llm(chain, messages, role: str):
    result = chain.invoke(messages)
    convo = list(messages)
    retries = 0
    while _is_degenerate_response(result) and retries < 2:
        retries += 1
        meta = getattr(result, "response_metadata", {}) or {}
        usage = getattr(result, "usage_metadata", {}) or {}
        logger.warning(
            "analyst %s: LLM 返回空响应（第 %d 次，finish_reason=%s, usage=%s），重试 %d/2",
            role, retries, meta.get("finish_reason"), usage, retries,
        )
        convo = convo + [result, _DEGENERATE_NUDGE]
        result = chain.invoke(convo)
    if _is_degenerate_response(result):
        logger.error(
            "analyst %s: LLM 连续 3 次空响应，写占位失败报告继续跑", role,
        )
        result = AIMessage(
            content=(
                f"{EMPTY_RESPONSE_REPORT_PREFIX} 模型连续 3 次返回空响应（无正文、无工具调用），"
                f"本模块（{role}）分析失败。本报告为占位失败说明，不含任何分析结论，"
                "下游辩论/决策不得将本模块视为已完成分析。"
            )
        )
    return result


