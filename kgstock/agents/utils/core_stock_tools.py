from langchain_core.tools import tool
from typing import Annotated
from kgstock.dataflows.config import get_config
from kgstock.dataflows.interface import route_to_vendor


@tool
def get_stock_data(
    symbol: Annotated[str, "6-digit A-stock code (e.g. 600379). Must be numeric, NOT company name or Chinese text"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """
    Retrieve stock price data (OHLCV) for a given stock code.
    Uses the configured core_stock_apis vendor.
    Args:
        symbol (str): 6-digit A-stock code, e.g. 600379, 300750. Must be the numeric code, not the company name.
        start_date (str): Start date in yyyy-mm-dd format
        end_date (str): End date in yyyy-mm-dd format
    Returns:
        str: A formatted dataframe containing the stock price data for the specified stock code in the specified date range.
    """
    return route_to_vendor("get_stock_data", symbol, start_date, end_date)


@tool("get_stock_data")
def get_stock_data_clamped(
    symbol: Annotated[str, "6-digit A-stock code (e.g. 600379). Must be numeric, NOT company name or Chinese text"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """
    Retrieve stock price data (OHLCV) for a given stock code.
    Uses the configured core_stock_apis vendor. When the config carries a
    user-picked window start date ("market_start_date"), it overrides
    start_date in code so the technical analyst always covers exactly the
    requested window instead of relying on the model's own date arithmetic.
    Args:
        symbol (str): 6-digit A-stock code, e.g. 600379, 300750. Must be the numeric code, not the company name.
        start_date (str): Start date in yyyy-mm-dd format
        end_date (str): End date in yyyy-mm-dd format
    Returns:
        str: A formatted dataframe containing the stock price data for the specified stock code in the specified date range.
    """
    forced_start = get_config().get("market_start_date")
    if forced_start:
        start_date = str(forced_start)[:10]
    return route_to_vendor("get_stock_data", symbol, start_date, end_date)
