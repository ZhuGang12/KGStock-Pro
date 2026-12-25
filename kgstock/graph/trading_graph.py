
import logging
import os
from pathlib import Path
import json
from datetime import datetime, timedelta
from typing import Dict, Any, Tuple, List, Optional

from kgstock.dataflows.a_stock import (
    get_astock_close_series,
    get_hs300_close_series,
    validate_analysis_ticker,
)

logger = logging.getLogger(__name__)

from langgraph.prebuilt import ToolNode

from kgstock.llm_clients import create_llm_client

from kgstock.agents import *
from kgstock.default_config import DEFAULT_CONFIG
from kgstock.agents.utils.memory import TradingMemoryLog
from kgstock.dataflows.utils import safe_ticker_component
from kgstock.agents.utils.agent_states import (
    AgentState,
    InvestDebateState,
    RiskDebateState,
)
from kgstock.dataflows.config import set_config
from kgstock.modules import DEPRECATED_MODULES, normalize_modules
from kgstock.dataflows.missing_data import (
    attach_missing_data_snapshot,
    mark_resolved_tasks_consumed,
    make_tool_call_recorder,
    reset_missing_tasks_for_run,
)

from kgstock.agents.utils.agent_utils import (
    get_stock_data,
    get_stock_data_clamped,
    get_indicators,
    get_fundamentals,
    get_balance_sheet,
    get_cashflow,
    get_income_statement,
    get_news,
    get_insider_transactions,
    get_global_news,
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

from .checkpointer import checkpoint_step, clear_checkpoint, get_checkpointer, thread_id
from .conditional_logic import ConditionalLogic
from .setup import ROLE_KEYS, GraphSetup
from .propagation import Propagator
from .reflection import Reflector
from .signal_processing import SignalProcessor
from ..llm_clients.factory import _OPENAI_COMPATIBLE

_ANALYST_ROLES = frozenset({
    "market", "social", "news", "fundamentals", "industry", "policy", "institutional", "lockup",
})

_DEBATE_GROUP_ROLES = frozenset({"bull", "bear", "research_manager", "trader"})
_RISK_GROUP_ROLES = frozenset({
    "risk_aggressive", "risk_neutral", "risk_conservative", "portfolio_manager",
})

_PROVIDER_SPECIFIC_KWARGS = frozenset({
    "reasoning_effort",
    "thinking_level",
    "effort",
})

_RESILIENCE_KWARGS = frozenset({
    "timeout", "max_retries", "app_retries", "app_retry_delay",
})


def _normalize_yfinance_ticker(ticker: str) -> str:
    symbol = str(ticker).strip().upper()

    if (
        len(symbol) == 9
        and symbol[:6].isdigit()
        and symbol[6:] in (".SH", ".SZ", ".BJ")
    ):
        code, exchange = symbol[:6], symbol[7:]
        if exchange == "SH":
            return f"{code}.SS"
        if exchange == "SZ":
            return f"{code}.SZ"
        return code
    if (
        len(symbol) == 8
        and symbol[:2] in ("SH", "SZ", "BJ")
        and symbol[2:].isdigit()
    ):
        code, exchange = symbol[2:], symbol[:2]
        if exchange == "SH":
            return f"{code}.SS"
        if exchange == "SZ":
            return f"{code}.SZ"
        return code

    if len(symbol) != 6 or not symbol.isdigit():
        return symbol

    if symbol.startswith("92"):
        return symbol
    if symbol.startswith(("5", "6", "9")):
        return f"{symbol}.SS"
    if symbol.startswith(("4", "8")):
        return symbol
    return f"{symbol}.SZ"


def _is_unsupported_by_yfinance(symbol: str) -> bool:
    return (
        len(symbol) == 6
        and symbol.isdigit()
        and (symbol.startswith("92") or symbol[:2] in ("43", "83", "87"))
    )


def merge_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = DEFAULT_CONFIG.copy()
    if config:
        merged.update(config)
    return merged


class KGStockGraph:

    def __init__(
        self,
        selected_analysts=["market", "social", "news", "fundamentals", "industry", "policy", "institutional", "lockup"],
        debug=False,
        config: Dict[str, Any] = None,
        callbacks: Optional[List] = None,
    ):
        self.debug = debug
        self.config = merge_config(config)
        self.callbacks = callbacks or []

        _mods = normalize_modules({
            "debate": self.config.get("debate_enabled", True),
            "risk": self.config.get("risk_management_enabled", True),
        })
        self.debate_enabled = _mods["debate"]
        self.risk_management_enabled = _mods["risk"]

        set_config(self.config)

        os.makedirs(self.config["data_cache_dir"], exist_ok=True)
        os.makedirs(self.config["results_dir"], exist_ok=True)

        llm_kwargs = self._get_provider_kwargs()

        if self.callbacks:
            llm_kwargs["callbacks"] = self.callbacks

        deep_on = self.config.get("deep_think_provider_override") == "claude_agent_sdk"
        quick_on = self.config.get("quick_think_provider_override") == "claude_agent_sdk"

        if (deep_on or quick_on) and os.getenv("ANTHROPIC_API_KEY"):
            logger.warning(
                "ANTHROPIC_API_KEY is set while the claude_agent_sdk override is on. "
                "It is stripped from the Agent SDK subprocess so subscription quota is "
                "used, and kept in this process only so an `anthropic` fallback can "
                "still authenticate. If you did not intend to keep a paid Anthropic "
                "fallback, unset it."
            )

        _fb_provider = self.config.get("agent_sdk_fallback_provider")
        _fb_model = self.config.get("agent_sdk_fallback_model")
        if (deep_on or quick_on) and bool(_fb_provider) != bool(_fb_model):
            missing = "agent_sdk_fallback_model" if _fb_provider else "agent_sdk_fallback_provider"
            given = "agent_sdk_fallback_provider" if _fb_provider else "agent_sdk_fallback_model"
            raise ValueError(
                f"{given} is set but {missing} is not — the two must be configured "
                f"together. Otherwise the fallback pairs one provider with another "
                f"provider's model name and fails exactly when the subscription hits "
                f"its quota. Set both, or leave both unset to fall back to "
                f"llm_provider + its own model."
            )

        def _make_client(override_on, sdk_model_key, fallback_model_key):
            if override_on:
                _fb_norm = str(_fb_provider or "").strip().lower()
                _main_norm = str(self.config["llm_provider"] or "").strip().lower()
                cross_provider = bool(_fb_norm) and _fb_norm != _main_norm
                _fb_effective = _fb_norm or _main_norm
                fallback_spec = {
                    "provider": _fb_effective,
                    "model": _fb_model or self.config[fallback_model_key],
                    "base_url": None if cross_provider else self.config.get("backend_url"),
                    **({"callbacks": self.callbacks} if self.callbacks else {}),
                    **({"max_tokens": self.config["max_tokens"]}
                       if self.config.get("max_tokens") else {}),
                    **self._resilience_kwargs(_fb_effective),
                }
                return create_llm_client(
                    provider="claude_agent_sdk",
                    model=self.config[sdk_model_key],
                    base_url=self.config.get("backend_url"),
                    fallback_spec=fallback_spec,
                    **self._resilience_kwargs("claude_agent_sdk"),
                )
            return create_llm_client(
                provider=self.config["llm_provider"],
                model=self.config[fallback_model_key],
                base_url=self.config.get("backend_url"),
                **llm_kwargs,
            )

        deep_client = _make_client(deep_on, "agent_sdk_model", "deep_think_llm")
        quick_client = _make_client(quick_on, "agent_sdk_quick_model", "quick_think_llm")

        self.deep_thinking_llm = deep_client.get_llm()
        self.quick_thinking_llm = quick_client.get_llm()

        self.role_llms = self._build_role_llms(
            llm_kwargs, deep_on or quick_on, selected_analysts
        )

        self.memory_log = TradingMemoryLog(self.config)

        self.tool_nodes = self._create_tool_nodes()

        self.conditional_logic = ConditionalLogic(
            max_debate_rounds=self.config["max_debate_rounds"],
            max_risk_discuss_rounds=self.config["max_risk_discuss_rounds"],
        )
        self.graph_setup = GraphSetup(
            self.quick_thinking_llm,
            self.deep_thinking_llm,
            self.tool_nodes,
            self.conditional_logic,
            resolve_llm=self.role_llms.get,
        )

        self.propagator = Propagator()
        self.reflector = Reflector(self.quick_thinking_llm)
        self.signal_processor = SignalProcessor(self.quick_thinking_llm)

        self.curr_state = None
        self.ticker = None
        self.log_states_dict = {}

        self.workflow = self.graph_setup.setup_graph(
            selected_analysts,
            debate_enabled=self.debate_enabled,
            risk_management_enabled=self.risk_management_enabled,
        )
        self.graph = self.workflow.compile()
        self._checkpointer_ctx = None

    def _build_role_llms(
        self,
        llm_kwargs: Dict[str, Any],
        subscription_on: bool,
        selected_analysts=None,
    ) -> Dict[str, Any]:
        specs = self.config.get("role_llms") or {}
        if not specs:
            return {}

        dropped = sorted(set(specs) & DEPRECATED_MODULES)
        if dropped:
            logger.info(
                "role_llms: 忽略已下线角色的旧键 %s（与 modules 口径一致，静默丢弃）",
                ", ".join(dropped),
            )
            specs = {k: v for k, v in specs.items() if k not in DEPRECATED_MODULES}
            if not specs:
                return {}

        unknown = sorted(set(specs) - set(ROLE_KEYS))
        if unknown:
            raise ValueError(
                f"role_llms 里有无法识别的角色名：{unknown}。"
                f"合法角色：{', '.join(ROLE_KEYS)}。"
                f"（写错的角色名如果被静默忽略，你会以为配置生效了，实际没有。）"
            )

        if selected_analysts is not None:
            active = set(selected_analysts)
            skipped = [r for r in specs if r in _ANALYST_ROLES and r not in active]
            if skipped:
                specs = {k: v for k, v in specs.items() if k not in skipped}
                logger.info(
                    "role_llms: 跳过未选中的分析师角色 %s（不建模型）",
                    ", ".join(sorted(skipped)),
                )
            if not specs:
                return {}

        disabled_roles = set()
        if not getattr(self, "debate_enabled", True):
            disabled_roles |= _DEBATE_GROUP_ROLES
        if not getattr(self, "risk_management_enabled", True):
            disabled_roles |= _RISK_GROUP_ROLES
        skipped = [r for r in specs if r in disabled_roles]
        if skipped:
            specs = {k: v for k, v in specs.items() if k not in skipped}
            logger.info(
                "role_llms: 跳过已关闭辩论决策组所属角色 %s（不建模型）",
                ", ".join(sorted(skipped)),
            )
        if not specs:
            return {}

        if subscription_on:
            logger.warning(
                "role_llms 为以下角色单独指定了模型，它们会绕开 claude_agent_sdk "
                "订阅覆盖、按 token 计费：%s", ", ".join(sorted(specs)),
            )

        main_provider = self.config["llm_provider"]
        cache: Dict[tuple, Any] = {}
        resolved: Dict[str, Any] = {}
        for role, spec in specs.items():
            if not isinstance(spec, dict) or not spec.get("model"):
                raise ValueError(
                    f"role_llms['{role}'] 必须是带 model 的字典，"
                    f'例如 {{"provider": "deepseek", "model": "deepseek-flash"}}。'
                )
            provider = spec.get("provider") or main_provider
            provider_norm = provider.strip().lower()
            main_norm = str(main_provider or "").strip().lower()
            if "backend_url" in spec:
                base_url = spec["backend_url"]
            elif provider_norm == main_norm:
                base_url = self.config.get("backend_url")
            else:
                base_url = None

            role_kwargs = (
                dict(llm_kwargs) if provider_norm == main_norm
                else {k: v for k, v in llm_kwargs.items()
                      if k not in _PROVIDER_SPECIFIC_KWARGS}
            )
            for key in _RESILIENCE_KWARGS:
                role_kwargs.pop(key, None)
            role_kwargs.update(self._resilience_kwargs(provider_norm))

            key = (provider_norm, spec["model"], base_url, spec.get("api_key"))
            if key not in cache:
                client_kwargs = dict(role_kwargs)
                if spec.get("api_key"):
                    client_kwargs["api_key"] = spec["api_key"]
                cache[key] = create_llm_client(
                    provider=provider,
                    model=spec["model"],
                    base_url=base_url,
                    **client_kwargs,
                ).get_llm()
            resolved[role] = cache[key]

        logger.info(
            "role_llms: %d 个角色单独配置，实际建了 %d 个模型实例",
            len(resolved), len(cache),
        )
        return resolved

    def _resilience_kwargs(self, target_provider: Any) -> Dict[str, Any]:
        provider = str(target_provider or "").strip().lower()
        kwargs: Dict[str, Any] = {}

        timeout = self.config.get("llm_timeout")
        if timeout is not None:
            kwargs["timeout"] = timeout

        if provider in _OPENAI_COMPATIBLE:
            kwargs["max_retries"] = 0
            kwargs["app_retries"] = self.config.get("llm_max_retries", 3)
            kwargs["app_retry_delay"] = self.config.get("llm_retry_delay", 5)

        return kwargs

    def _get_provider_kwargs(self) -> Dict[str, Any]:
        kwargs = {}
        provider = self.config.get("llm_provider", "").strip().lower()

        max_tokens = self.config.get("max_tokens")
        if max_tokens:
            kwargs["max_tokens"] = max_tokens

        kwargs.update(self._resilience_kwargs(provider))

        if provider == "google":
            thinking_level = self.config.get("google_thinking_level")
            if thinking_level:
                kwargs["thinking_level"] = thinking_level

        elif provider == "openai":
            reasoning_effort = self.config.get("openai_reasoning_effort")
            if reasoning_effort:
                kwargs["reasoning_effort"] = reasoning_effort

        elif provider == "anthropic":
            effort = self.config.get("anthropic_effort")
            if effort:
                kwargs["effort"] = effort

        return kwargs

    def _create_tool_nodes(self) -> Dict[str, ToolNode]:
        return {
            "market": ToolNode(
                [
                    get_stock_data_clamped,
                    get_indicators,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("market"),
            ),
            "social": ToolNode(
                [
                    get_news,
                    get_fund_flow,
                    get_margin_trading,
                    get_ah_shares,
                    get_hot_stocks,
                    get_stock_data,
                    get_convertible_bonds,
                    get_dragon_tiger_board,
                    get_concept_blocks,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("social"),
            ),
            "news": ToolNode(
                [
                    get_news,
                    get_global_news,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("news"),
            ),
            "fundamentals": ToolNode(
                [
                    get_fundamentals,
                    get_balance_sheet,
                    get_cashflow,
                    get_income_statement,
                    get_profit_forecast,
                    get_top_shareholders,
                    get_news,
                    get_guarantee_details,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("fundamentals"),
            ),
            "industry": ToolNode(
                [
                    get_industry_comparison,
                    get_concept_blocks,
                    get_fundamentals,
                    get_stock_data,
                    get_news,
                    get_global_news,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("industry"),
            ),
            "policy": ToolNode(
                [
                    get_news,
                    get_global_news,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("policy"),
            ),
            "institutional": ToolNode(
                [
                    get_top_shareholders,
                    get_institutional_holdings,
                    get_news,
                    get_global_news,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("institutional"),
            ),
            "lockup": ToolNode(
                [
                    get_insider_transactions,
                    get_news,
                    get_fundamentals,
                    get_lockup_expiry,
                    get_top_shareholders,
                    get_dividend_history,
                ],
                handle_tool_errors=True,
                wrap_tool_call=make_tool_call_recorder("lockup"),
            ),
        }

    def _fetch_returns(
        self, ticker: str, trade_date: str, holding_days: int = 5
    ) -> Tuple[Optional[float], Optional[float], Optional[int]]:
        try:
            start = datetime.strptime(trade_date, "%Y-%m-%d")
            end = start + timedelta(days=holding_days + 7)
            end_str = end.strftime("%Y-%m-%d")

            stock = get_astock_close_series(ticker, trade_date, end_str)
            benchmark = get_hs300_close_series(trade_date, end_str)

            if len(stock) < 2 or len(benchmark) < 2:
                return None, None, None

            actual_days = min(holding_days, len(stock) - 1, len(benchmark) - 1)
            raw = float(
                (stock["Close"].iloc[actual_days] - stock["Close"].iloc[0])
                / stock["Close"].iloc[0]
            )
            bench_ret = float(
                (benchmark["Close"].iloc[actual_days] - benchmark["Close"].iloc[0])
                / benchmark["Close"].iloc[0]
            )
            alpha = raw - bench_ret
            return raw, alpha, actual_days
        except Exception as e:
            logger.warning(
                "Could not resolve outcome for %s on %s (will retry next run): %s",
                ticker, trade_date, e,
            )
            return None, None, None

    def _resolve_pending_entries(self, ticker: str) -> None:
        pending = [e for e in self.memory_log.get_pending_entries() if e["ticker"] == ticker]
        if not pending:
            return

        updates = []
        for entry in pending:
            raw, alpha, days = self._fetch_returns(ticker, entry["date"])
            if raw is None:
                continue
            reflection = self.reflector.reflect_on_final_decision(
                final_decision=entry.get("decision", ""),
                raw_return=raw,
                alpha_return=alpha,
            )
            updates.append({
                "ticker": ticker,
                "trade_date": entry["date"],
                "raw_return": raw,
                "alpha_return": alpha,
                "holding_days": days,
                "reflection": reflection,
            })

        if updates:
            self.memory_log.batch_update_with_outcomes(updates)

    def propagate(self, company_name, trade_date):
        return self._run_graph(company_name, trade_date)

    def prepare_graph_run(
        self,
        company_name,
        trade_date,
        callbacks: Optional[List] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any], Optional[int]]:
        validate_analysis_ticker(company_name)

        self.ticker = company_name

        self._resolve_pending_entries(company_name)

        checkpoint_enabled = self.config.get("checkpoint_enabled")
        resume_step = None

        if checkpoint_enabled:
            self._checkpointer_ctx = get_checkpointer(
                self.config["data_cache_dir"], company_name
            )
            saver = self._checkpointer_ctx.__enter__()
            self.graph = self.workflow.compile(checkpointer=saver)

            resume_step = checkpoint_step(
                self.config["data_cache_dir"], company_name, str(trade_date)
            )
            if resume_step is not None:
                logger.info(
                    "Resuming from step %d for %s on %s",
                    resume_step,
                    company_name,
                    trade_date,
                )
            else:
                logger.info("Starting fresh for %s on %s", company_name, trade_date)

        args = self.propagator.get_graph_args(callbacks=callbacks)

        if checkpoint_enabled:
            tid = thread_id(company_name, str(trade_date))
            args.setdefault("config", {}).setdefault("configurable", {})["thread_id"] = tid

        if checkpoint_enabled and resume_step is not None:
            return None, args, resume_step

        reset_missing_tasks_for_run(company_name, str(trade_date))
        if self.config.get("memory_context_enabled", True):
            past_context = self.memory_log.get_past_context(company_name)
        else:
            past_context = ""
        init_agent_state = self.propagator.create_initial_state(
            company_name, trade_date, past_context=past_context
        )
        return init_agent_state, args, resume_step

    def finalize_graph_run(self, company_name, trade_date, final_state):
        attach_missing_data_snapshot(final_state, company_name, str(trade_date))
        self.curr_state = final_state

        self._log_state(trade_date, final_state)
        mark_resolved_tasks_consumed(company_name, str(trade_date))

        final_decision = str(final_state.get("final_trade_decision") or "").strip()
        if final_decision:
            self.memory_log.store_decision(
                ticker=company_name,
                trade_date=trade_date,
                final_trade_decision=final_state["final_trade_decision"],
            )

        if self.config.get("checkpoint_enabled"):
            clear_checkpoint(
                self.config["data_cache_dir"], company_name, str(trade_date)
            )

        if not final_decision:
            return ""
        return self.process_signal(final_state["final_trade_decision"])

    def close_graph_run(self) -> None:
        if self._checkpointer_ctx is not None:
            self._checkpointer_ctx.__exit__(None, None, None)
            self._checkpointer_ctx = None
            self.graph = self.workflow.compile()

    def _run_graph(self, company_name, trade_date):
        init_agent_state, args, _ = self.prepare_graph_run(company_name, trade_date)

        try:
            if self.debug:
                trace = []
                for chunk in self.graph.stream(init_agent_state, **args):
                    if len(chunk["messages"]) == 0:
                        pass
                    else:
                        chunk["messages"][-1].pretty_print()
                        trace.append(chunk)
                final_state = trace[-1]
            else:
                final_state = self.graph.invoke(init_agent_state, **args)

            signal = self.finalize_graph_run(company_name, trade_date, final_state)
            return final_state, signal
        finally:
            self.close_graph_run()

    def _log_state(self, trade_date, final_state):
        debate = final_state.get("investment_debate_state") or {}
        risk = final_state.get("risk_debate_state") or {}
        self.log_states_dict[str(trade_date)] = {
            "company_of_interest": final_state.get("company_of_interest", ""),
            "trade_date": final_state.get("trade_date", ""),
            "market_report": final_state.get("market_report", ""),
            "sentiment_report": final_state.get("sentiment_report", ""),
            "news_report": final_state.get("news_report", ""),
            "fundamentals_report": final_state.get("fundamentals_report", ""),
            "industry_report": final_state.get("industry_report", ""),
            "industry_report": final_state.get("industry_report", ""),
            "policy_report": final_state.get("policy_report", ""),
            "institutional_report": final_state.get("institutional_report", ""),
            "lockup_report": final_state.get("lockup_report", ""),
            "data_quality_summary": final_state.get("data_quality_summary", ""),
            "missing_data_tasks": final_state.get("missing_data_tasks", []),
            "missing_data_complete": final_state.get("missing_data_complete", True),
            "missing_data_requires_reanalysis": final_state.get("missing_data_requires_reanalysis", False),
            "missing_data_updated_at": final_state.get("missing_data_updated_at"),
            "investment_debate_state": {
                "bull_history": debate.get("bull_history", ""),
                "bear_history": debate.get("bear_history", ""),
                "history": debate.get("history", ""),
                "current_response": debate.get("current_response", ""),
                "judge_decision": debate.get("judge_decision", ""),
            },
            "trader_investment_decision": final_state.get("trader_investment_plan", ""),
            "risk_debate_state": {
                "aggressive_history": risk.get("aggressive_history", ""),
                "conservative_history": risk.get("conservative_history", ""),
                "neutral_history": risk.get("neutral_history", ""),
                "history": risk.get("history", ""),
                "judge_decision": risk.get("judge_decision", ""),
            },
            "investment_plan": final_state.get("investment_plan", ""),
            "final_trade_decision": final_state.get("final_trade_decision", ""),
        }

        safe_ticker = safe_ticker_component(self.ticker)
        directory = Path(self.config["results_dir"]) / safe_ticker / "KGStock-ProProStrategy_logs"
        directory.mkdir(parents=True, exist_ok=True)

        log_path = directory / f"full_states_log_{trade_date}.json"
        with open(log_path, "w", encoding="utf-8") as f:
            json.dump(self.log_states_dict[str(trade_date)], f, indent=4)

    def process_signal(self, full_signal):
        return self.signal_processor.process_signal(full_signal)
