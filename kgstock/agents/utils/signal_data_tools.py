import contextvars

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState
from typing import Annotated
from kgstock.dataflows.interface import route_to_vendor

current_stage_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "kgstock_tool_stage", default=""
)


@tool
def get_profit_forecast(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format (required)"],
) -> str:
    """
    Retrieve consensus EPS forecasts with forward valuation metrics.
    Returns analyst coverage count, EPS range, forward PE, PEG, and PE digestion time.
    Uses the configured signal_data vendor.

    ⚠️ curr_date 是**必填**：一致预期只有"当前"版本，没有历史时点值。数据层靠这个
    参数判断是不是在复盘历史，并在正文顶部加未来函数告警。给默认值等于没设防——
    模型按 {"ticker": "600519"} 调用时 curr_date 为空串，判定为"非历史"，告警永远
    不触发，今天的预测就被当成分析日当天的事实（v0.5.5 加告警，v0.5.8 才真正生效）。

    Args:
        ticker (str): A-stock code
        curr_date (str): Analysis date, used to flag look-ahead when historical
    Returns:
        str: Consensus forecast report with valuation metrics
    """
    return route_to_vendor("get_profit_forecast", ticker, curr_date)


@tool
def get_hot_stocks(
    curr_date: Annotated[str, "Date in YYYY-MM-DD format, empty for today"] = "",
) -> str:
    """
    Retrieve today's strong stocks with topic attribution reason tags.
    Shows WHY stocks surged (e.g. '算力租赁+AI政务'), curated by 同花顺 editorial team.
    Includes theme frequency analysis.
    Uses the configured signal_data vendor.
    Args:
        curr_date (str): Date in YYYY-MM-DD format, empty string for today
    Returns:
        str: Hot stocks list with reason tags and theme frequency
    """
    return route_to_vendor("get_hot_stocks", curr_date)


@tool
def get_northbound_flow(
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    include_history: Annotated[
        bool, "Include historical daily data (last 20 trading days)"
    ] = False,
) -> str:
    """
    Retrieve northbound capital flow (沪深股通) data.
    Realtime: minute-level cumulative net buying for HGT(沪股通)/SGT(深股通);
              a channel whose intraday series stopped updating is reported as such
              instead of being summed into a fake total.
    History (optional): 东财每日记录 — 净买入额 (undisclosed since 2024-08-16) or the
              daily deal-amount/volume trend, truncated at curr_date.
    Uses the configured signal_data vendor.
    Args:
        curr_date (str): Date in YYYY-MM-DD format
        include_history (bool): Whether to include historical daily data
    Returns:
        str: Northbound capital flow report with per-channel caveats and signals
    """
    return route_to_vendor("get_northbound_flow", curr_date, include_history)


@tool
def get_concept_blocks(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
) -> str:
    """
    Retrieve concept/sector/region blocks that a stock belongs to.
    Shows industry (申万), concept themes (e.g. 机器人概念, 减速器), and region.
    Each block includes current day's change percentage.
    Uses the configured signal_data vendor.
    Args:
        ticker (str): A-stock code
    Returns:
        str: Concept and sector block membership with daily changes
    """
    return route_to_vendor("get_concept_blocks", ticker)


@tool
def get_fund_flow(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    include_history: Annotated[
        bool, "Include historical daily fund flow (last 20 days)"
    ] = True,
) -> str:
    """
    Retrieve individual stock fund flow (main force vs retail investor).
    Realtime: minute-level super/large/medium/small order flow.
    History: daily net inflow by order size for 20 trading days.
    Uses the configured signal_data vendor.
    Args:
        ticker (str): A-stock code
        curr_date (str): Date in YYYY-MM-DD format
        include_history (bool): Include 20-day historical daily flow
    Returns:
        str: Fund flow report with main force signal
    """
    return route_to_vendor("get_fund_flow", ticker, curr_date, include_history)


@tool
def get_dragon_tiger_board(
    ticker: Annotated[str, "A-stock code (e.g. 000858)"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    look_back_days: Annotated[int, "Days to look back (default 30)"] = 30,
) -> str:
    """
    Retrieve dragon-tiger board (龙虎榜) data for a stock.
    Shows recent LHB appearances, top buyer/seller seats (营业部),
    and institutional involvement. Key signal for hot money tracking.
    Args:
        ticker (str): A-stock code
        curr_date (str): Date in YYYY-MM-DD format
        look_back_days (int): How many days back to search
    Returns:
        str: LHB appearances with seat details and institutional activity
    """
    return route_to_vendor("get_dragon_tiger_board", ticker, curr_date, look_back_days)


@tool
def get_lockup_expiry(
    ticker: Annotated[str, "A-stock code (e.g. 000858)"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
    forward_days: Annotated[int, "Days forward to check (default 90)"] = 90,
) -> str:
    """
    Retrieve lockup expiry (限售解禁) schedule for a stock.
    Shows historical unlock records and upcoming expiry calendar
    with impact metrics (unlock quantity, market cap ratio).
    Args:
        ticker (str): A-stock code
        curr_date (str): Date in YYYY-MM-DD format
        forward_days (int): How many days forward to check
    Returns:
        str: Lockup expiry schedule with impact assessment
    """
    return route_to_vendor("get_lockup_expiry", ticker, curr_date, forward_days)


@tool
def get_industry_comparison(
    ticker: Annotated[str, "A-stock code (e.g. 000858)"],
    curr_date: Annotated[str, "Date in YYYY-MM-DD format"],
) -> str:
    """
    Retrieve industry sector performance comparison (行业横向对比).
    Shows all Eastmoney industry boards (~496) ranked by daily change with
    turnover, main net capital inflow, and leading stocks; the industry of
    the target stock is always included and marked with a star. Falls back to
    the complete THS (同花顺, ~90 boards) ranking when Eastmoney's board-listing
    endpoint is risk-controlled — the output then states which source and
    inflow definition were used, so quote it as written. Note: this
    is a realtime snapshot with no historical point-in-time values.
    Args:
        ticker (str): A-stock code (used to identify relevant sector)
        curr_date (str): Date in YYYY-MM-DD format
    Returns:
        str: Industry performance ranking with key metrics
    """
    return route_to_vendor("get_industry_comparison", ticker, curr_date)


@tool
def get_top_shareholders(
    ticker: Annotated[str, "A-stock code (e.g. 600519)"],
    curr_date: Annotated[str, "Analysis date YYYY-MM-DD; pass the trade date when replaying history"] = None,
    periods: Annotated[int, "Number of report periods to return (default 4)"] = 4,
    state: Annotated[dict, InjectedState] = None,
) -> str:
    """
    Retrieve top-10 shareholders and top-10 free-float shareholders rosters (东财数据中心 F10).
    Returns per-period (quarterly) holder lists with share count, holding ratio and
    change vs previous period. Only periods already disclosed as of curr_date are
    returned when replaying history.
    Args:
        ticker (str): A-stock code
        curr_date (str): Analysis date in YYYY-MM-DD format
        periods (int): Number of report periods to return
    Returns:
        str: Shareholder rosters grouped by report period
    """
    from kgstock.dataflows.a_stock import _normalize_ticker

    raw_ticker = ticker
    code = str(ticker or "").strip()
    repaired = False
    try:
        code = _normalize_ticker(code)
    except ValueError:
        fallback = str((state or {}).get("company_of_interest", "")).strip()
        if fallback and not _looks_like_non_a_share(code):
            try:
                code = _normalize_ticker(fallback)
            except ValueError:
                pass
            else:
                repaired = True
        if not repaired:
            return (
                f"Invalid ticker for `get_top_shareholders`: {ticker!r}. "
                "Pass the 6-digit A-stock code of the analysis target (e.g. 600519)."
            )
    n_periods = _coerce_periods(periods)
    out = route_to_vendor("get_top_shareholders", code, curr_date, n_periods)
    if repaired or n_periods != periods:
        _resolve_bad_args_task(state, current_stage_var.get(), raw_ticker, curr_date, periods, out)
    return out


def _looks_like_non_a_share(raw: str) -> bool:
    s = raw.strip().upper()
    if s.endswith(".HK"):
        return True
    if s.isdigit() and len(s) in (4, 5):
        return True
    return len(s) >= 2 and s.isalpha()


def _coerce_periods(periods) -> int:
    try:
        n = int(periods)
    except (TypeError, ValueError):
        return 4
    return n if n > 0 else 4


def _resolve_bad_args_task(state, stage: str, ticker: str, curr_date, periods, content: str) -> None:
    from kgstock.dataflows import missing_data

    state = state or {}
    target = str(state.get("company_of_interest", "")).strip().upper()
    trade_date = str(state.get("trade_date", "")).strip()
    if not target or not trade_date:
        return
    text = str(content or "")
    if not text or missing_data._diagnose_result(text, status="success") is not None:
        return
    try:
        missing_data.record_tool_result(
            ticker=target,
            trade_date=trade_date,
            stage=stage,
            tool_name="get_top_shareholders",
            args={"ticker": ticker, "curr_date": curr_date, "periods": periods},
            content=text,
        )
    except Exception:
        pass


@tool
def get_dividend_history(
    ticker: Annotated[str, "A-stock code (e.g. 600519)"],
    curr_date: Annotated[str, "Analysis date YYYY-MM-DD; pass the trade date when replaying history"] = None,
    years: Annotated[int, "Number of fiscal years to return (default 6)"] = 6,
) -> str:
    """
    Retrieve cash dividend / bonus-share distribution history and per-fiscal-year summary
    (东财数据中心 RPT_SHAREBONUS_DET). Each year shows estimated total cash payout, DPS and
    estimated payout ratio vs annual-report basic EPS, used to check the 2024 reduction-rule
    clause that controlling shareholders cannot reduce if cumulative cash dividends over the
    last three disclosed audited years are below 30% of average annual net profit. Only rows
    already announced as of curr_date are returned when replaying history, and distributions
    not yet paid by curr_date are excluded from the totals.
    Args:
        ticker (str): A-stock code
        curr_date (str): Analysis date in YYYY-MM-DD format
        years (int): Number of fiscal years to return
    Returns:
        str: Yearly dividend summary plus per-plan detail rows
    """
    return route_to_vendor("get_dividend_history", ticker, curr_date, years)


@tool
def get_margin_trading(
    ticker: Annotated[str, "A-stock code (e.g. 600519)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format (required)"],
) -> str:
    """
    Retrieve margin trading (融资融券) daily detail and leverage trend for a stock
    (东财数据中心 RPTA_WEB_RZRQ_GGMX). Last ~20 trading days ending at curr_date:
    融资余额/融资买入额/融资净买入/融券余额/融券卖出量 plus close and daily change.
    A summary block gives period margin-balance delta & %, cumulative net margin buy,
    short-balance direction, net new short volume, and the financing/shorts ratio.
    Interpretation: 融资余额上升＝杠杆多头进场（看多情绪增强）；融券余额或卖出量上升＝空头
    力量增强；融资/融券比极高＝空头缺席，警惕多头拥挤反转。Rows are truncated at curr_date
    (DATE<=), safe for historical replay; an empty result means the stock is NOT
    margin-eligible — that is information, not a tool failure.
    Args:
        ticker (str): A-stock code
        curr_date (str): Analysis date; data is cut off at this date
    Returns:
        str: Margin trading detail table with long/short leverage summary
    """
    return route_to_vendor("get_margin_trading", ticker, curr_date)


@tool
def get_convertible_bonds(
    ticker: Annotated[str, "A-stock code (e.g. 601012)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format (required)"],
) -> str:
    """
    Detect whether the company has issued convertible bonds (可转债), and if so return full
    details per issue (东财数据中心 RPT_BOND_CB_LIST): 发行规模/票面利率/初始转股价/转股期/
    强赎与回售条款原文（截断）/评级/上市退市状态, plus an estimated full-dilution share count
    for outstanding bonds and a real-time bond price/premium snapshot (live mode only).
    Analyze impact along three channels given in the tool output: cash flow (raised once at
    issuance, tiny coupons, but repayment if never converted and putback risk), equity dilution
    (conversion ≈ new share issuance near par), and stock-price games (conversion arbitrage,
    conversion-price revision when shares fall, forced redemption at 130% accelerating dilution).
    Empty result means the company NEVER issued convertibles — but a PENDING plan (预案/注册)
    is NOT in this tool; cross-check announcements with get_news before concluding otherwise.
    Bonds applied for after curr_date are excluded when replaying history.
    Args:
        ticker (str): A-stock code (the underlying stock, not the bond code)
        curr_date (str): Analysis date; used to cut off future issuances
    Returns:
        str: Per-bond detail blocks with impact-analysis guidance
    """
    return route_to_vendor("get_convertible_bonds", ticker, curr_date)


@tool("get_guarantee_details", description="Retrieve external-guarantee (对外担保) detail from East Money announcement disclosures: ~3 years of 担保/诉讼/仲裁 announcements up to curr_date with body evidence excerpts; analyze total guarantee amount/quota/balance and % of net assets, guarantee targets (控股/全资子公司, 股东/关联方, 合并报表外第三方, 资产负债率>70%), risk (诉讼/仲裁, 逾期/违规担保, 代偿, 反担保, 连带责任, 或有负债). 授信额度 != 担保额度 != 实际发生担保总额; keep original units (万元/亿元). Empty result means no related announcement, NOT proof of no guarantees/lawsuits; cross-check 预计负债 and get_news. Announcements after curr_date are excluded.")
def get_guarantee_details(
    ticker: Annotated[str, "A-stock code (e.g. 300001)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format (required)"],
) -> str:
    return route_to_vendor("get_guarantee_details", ticker, curr_date)


@tool
def get_ah_shares(
    ticker: Annotated[str, "A-stock code (e.g. 600030)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format (required)"],
) -> str:
    """
    Detect whether the A-share company also has H shares listed in Hong Kong (东财 F10 STR_CODEH),
    and if so return live H-share quote (price/市值 港元), current AH premium (A-price vs H-price×
    HKD/CNY mid-rate, a TODAY snapshot), and the recent ~20-session cumulative change of BOTH legs
    for lead/lag comparison. Analyze the long/short impact channels listed in the tool output:
    valuation anchor & premium convergence, H-share leading price action (foreign institutional
    pricing), H-share placement dilution (折价配售 short-term bearish), dual-regulation governance.
    Empty result means pure A-share company — but a FILED-YET-UNISSUED H-share plan is NOT here;
    cross-check with get_news. In historical replay mode realtime quote/premium are hidden (no
    point-in-time values) and K-lines are cut off at curr_date.
    Args:
        ticker (str): A-stock code
        curr_date (str): Analysis date; snapshot fields hidden when replaying history
    Returns:
        str: H-share details, AH premium, lead/lag comparison with impact guidance
    """
    return route_to_vendor("get_ah_shares", ticker, curr_date)


@tool
def get_institutional_holdings(
    ticker: Annotated[str, "A-stock code (e.g. 600519)"],
    curr_date: Annotated[str, "Analysis date in YYYY-MM-DD format (required)"],
) -> str:
    """
    Retrieve institutional holdings structure by organization category and broad-index membership
    (东财数据中心 RPT_MAIN_ORGHOLD + RPT_INDEX_TS_COMPONENT). Section 1 shows the latest up-to-8
    report periods grouped by org type (基金/券商/保险/社保/QFII/其他...): holder count, shares held,
    market value, % of total & free-float shares and change vs previous period — read cross-period
    institutional accumulation/reduction direction from it. Section 2 lists which major broad indices
    the stock currently belongs to with its weight (the passive allocation base national teams use
    via broad-based ETFs) — a TODAY-only snapshot. Named state funds (汇金/证金/社保) must be checked
    in the top-10 shareholder roster; holdings below the disclosure threshold are invisible in BOTH
    tools, so absence here never proves absence of state ownership. When replaying history, section 1
    only shows periods whose statutory disclosure deadline passed before curr_date and section 2
    carries a lookahead warning.
    Args:
        ticker (str): A-stock code
        curr_date (str): Analysis date; REQUIRED — pass the current analysis date every call
    Returns:
        str: Org-hold structure by report period plus index membership with weights
    """
    return route_to_vendor("get_institutional_holdings", ticker, curr_date)
