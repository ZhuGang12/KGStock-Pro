import os

_KGSTOCK_HOME = os.path.join(os.path.expanduser("~"), ".kgstock")

DEFAULT_CONFIG = {
    "project_dir": os.path.abspath(os.path.join(os.path.dirname(__file__), ".")),
    "results_dir": os.getenv("KGSTOCK_RESULTS_DIR", os.path.join(_KGSTOCK_HOME, "logs")),
    "data_cache_dir": os.getenv("KGSTOCK_CACHE_DIR", os.path.join(_KGSTOCK_HOME, "cache")),
    "memory_log_path": os.getenv("KGSTOCK_MEMORY_LOG_PATH", os.path.join(_KGSTOCK_HOME, "memory", "trading_memory.md")),
    "memory_log_max_entries": None,
    "llm_provider": "openai",
    "deep_think_llm": "gpt-5.4",
    "quick_think_llm": "gpt-5.4-mini",
    "backend_url": None,
    "max_tokens": (
        int(os.environ["KGSTOCK_MAX_TOKENS"])
        if os.environ.get("KGSTOCK_MAX_TOKENS")
        else None
    ),
    "llm_timeout": 1050,
    "llm_max_retries": 3,
    "llm_retry_delay": 5,
    "role_llms": {},
    "google_thinking_level": None,
    "openai_reasoning_effort": None,
    "anthropic_effort": None,
    "deep_think_provider_override": None,
    "quick_think_provider_override": None,
    "agent_sdk_model": "opus",
    "agent_sdk_quick_model": "sonnet",
    "agent_sdk_fallback_provider": None,
    "agent_sdk_fallback_model": None,
    "checkpoint_enabled": False,
    "memory_context_enabled": True,
    "output_language": "Chinese",
    "market_lookback_days": None,
    # Window start date (YYYY-MM-DD) picked by the user. When set, the market
    # analyst's get_stock_data call is forced to this start_date in code
    # (core_stock_tools.get_stock_data_clamped); None disables the clamp.
    "market_start_date": None,
    "max_debate_rounds": 1,
    "max_risk_discuss_rounds": 1,
    "max_recur_limit": 100,
    "debate_enabled": True,
    "risk_management_enabled": True,
    "data_vendors": {
        "core_stock_apis": "a_stock",
        "technical_indicators": "a_stock",
        "fundamental_data": "a_stock",
        "news_data": "a_stock",
        "signal_data": "a_stock",
    },
    "tool_vendors": {
    },
}
