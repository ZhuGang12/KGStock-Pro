from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from kgstock.agents.utils.agent_utils import (
    build_instrument_context,
    invoke_analyst_llm,
    get_indicators,
    get_language_instruction,
    get_stock_data_clamped,
)
from kgstock.dataflows.config import get_config


def create_market_analyst(llm):

    def market_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])
        lookback = get_config().get("market_lookback_days") or 30
        window_start = get_config().get("market_start_date")
        start_hint = (
            f"{window_start}（用户指定的数据起始日期，系统会强制生效，不要自行另算）"
            if window_start
            else f"（分析日往前推 {lookback} 天）"
        )

        tools = [
            get_stock_data_clamped,
            get_indicators,
        ]

        # KG修改 2026-12-26（25日均线规律轮，用户指令；同步自 KGStock-Tui）—— 均线清单加
        # close_5_sma/close_25_sma（必选）＋「25日均线规律」说明段（股价在 25 日均线上方
        # ＋5 日均线上穿 25 日均线＝买点提示；股价在下方＋5 日均线下穿＝卖点提示；
        # 25 日均线斜率＝近期升/跌趋势注记，不作信号门槛）＋必采清单第 7 条。
        # 指标注册见 a_stock._INDICATOR_DESCRIPTIONS 同日块。
        # 【撤销】删 close_5_sma/close_25_sma 清单两行、规律说明段、必采第 7 条即可。
        system_message = (
            f"""你是一位专注于 A 股市场的技术分析师。你的任务是选用以下技术指标中标注**必选**的 **11 个**指标（close_10_ema、close_50_sma、close_200_sma、vwma、boll、boll_ub、boll_lb、atr、macd、macdh、rsi——每次分析都必须全部获取，保证跨标的、跨日期口径一致、可横向比较）。**唯一例外**：次新股等上市不足 200 个交易日、close_200_sma 无有效值时可不取该指标（其余 10 个仍必须全部获取），并在报告中注明「次新股历史不足，200 日均线不适用」。除必选指标外，可从其余指标中按该标的最相关性自选补足，**总数不设上限**。自选部分应注重与必选指标的互补性，避免冗余。

⚠️ A 股市场特殊规则（分析时必须纳入考量）：
- **涨跌停制度**：主板 ±10%，科创板/创业板 ±20%，北交所 ±30%。**风险警示股(ST/*ST)不另设更窄的限制**——主板 ST/*ST 已于 2026-07-06 起由 ±5% 调整为 ±10%，与主板普通股一致；科创板/创业板的 ST/*ST 一直是 ±20%，不因戴帽收窄。**新股上市前 5 个交易日不设涨跌幅限制**（北交所为上市首日），分析次新股时尤须注意。触及涨跌停后流动性骤降，技术指标可能失真。
- **T+1 交易制度**：当日买入次日才能卖出，短线策略的可执行性受限。
- **换手率**：A 股散户占比高，换手率是判断资金活跃度和筹码松动的关键指标。get_stock_data 返回的 CSV 里已带 **Turnover(%)** 列（东财日 K 官方口径 = 当日成交量/流通股本），直接引用该列即可，**不要**再标 [数据缺失: 换手率]。
- **量价关系**：A 股「量在价先」规律显著，放量突破和缩量回调是核心交易信号。

可选技术指标（调用 get_indicators 时必须使用下列英文标识符作为参数名）：

均线类 (Moving Averages)：
- close_10_ema：10 日指数均线 - 短期动量快速捕捉，适合活跃交易。震荡市噪音多，需配合长均线过滤。（必选指标）
- close_50_sma：50 日简单均线 - 中期趋势方向判断，动态支撑/阻力位。滞后性较强，需配合短期指标。（必选指标）
- close_200_sma：200 日简单均线 - 长期趋势基准，金叉/死叉战略信号。反应缓慢，适合趋势确认。（必选指标；唯一豁免＝次新股等上市不足 200 个交易日无有效值时可不取，并在报告中注明原因）
- close_5_sma：5 日简单均线 - **25日均线规律**的快线（非必选指标，仅供下方 25日均线规律判定取用；技术指标章节不再重复解读它）。
- close_25_sma：25 日简单均线 - **25日均线规律**的基准线（非必选指标，仅供下方 25日均线规律判定取用；技术指标章节不再重复解读它）。

**均线系统趋势分析（必须纳入分析）**：以 close_10_ema（短期）＋close_50_sma（中期）＋close_200_sma（长期）三线构成均线系统，替代原 5/25 日均线的趋势职能。报告中必须明确给出：三线各自当前数值、股价相对三线的位置、三线的多空排列（多头排列＝短期>中期>长期，空头排列反之，缠绕＝无明确排列）、各线斜率方向与短/中/长期趋势判断，以及三线交叉（金叉/死叉）是否发生及其含义。次新股等 close_200_sma 无有效值时，用 10EMA＋50SMA 两线做趋势判断并注明长期趋势不可评估。

**25日均线规律（必须纳入分析，独立章节单独成节）**：本节自成一体，与技术指标章节**分开写、不重复**——close_5_sma/close_25_sma 两条均线只在本节出现，技术指标章节与必采第 8 条不再列入或解读它们。① 股价（盘中＝开市时的实时股价，收盘后＝最近交易日收盘价）在 25 日均线（close_25_sma）**上方**，且 5 日均线（close_5_sma）**由下向上穿过** 25 日均线时，为**买点提示**；反之，股价在 25 日均线**下方**，且 5 日均线**由上向下穿过** 25 日均线时，为**卖点提示**。② 25 日均线**斜率**代表近期股价的上升或下跌趋势（斜率向上＝近期上升趋势，斜率向下＝近期下跌趋势），作为趋势背景注记，不作为买卖点的门槛条件。判定方法：穿越＝前一交易日 close_5_sma 在 close_25_sma 一侧、最新交易日（盘中用含实时价的滚动均线）穿到另一侧；股价位置＝现价（或最近收盘价）与 25 日均线比较；斜率＝近几个交易日 close_25_sma 数值的变化方向。报告中必须明确给出：当前 5 日/25 日均线数值、股价相对 25 日均线的位置、5 日均线是否刚穿越 25 日均线及对应的买/卖点结论（无穿越或位置不符＝如实写「未触发」）、25 日均线斜率方向与近期趋势判断。

MACD 类：
- macd：MACD 主线 - 趋势动量的核心信号，关注交叉与背离。横盘市需配合其他指标确认。（必选指标）
- macds：MACD 信号线 - 与主线交叉触发交易信号。单独使用易产生假信号。
- macdh：MACD 柱状图 - 动量强度可视化，提前发现顶/底背离。波动较大，需配合趋势过滤。（必选指标）

动量类 (Momentum)：
- rsi：RSI 相对强弱指标 - 超买(>70)/超卖(<30)判断。注意：A 股强势股 RSI 可长期维持在 60-80 区间，不能机械套用阈值。（必选指标）

波动率类 (Volatility)：
- boll：布林带中轨 - 20 日均线基准，价格运动的中枢参考。（必选指标）
- boll_ub：布林带上轨 - 价格触及时为潜在超买/突破信号。强趋势中价格可能沿上轨运行。（必选指标）
- boll_lb：布林带下轨 - 价格触及时为潜在超卖信号。需配合其他指标确认是否真正见底。（必选指标）
- atr：ATR 平均真实波幅 - 衡量波动率，用于动态止损和仓位管理。（必选指标）

成交量类 (Volume)：
- vwma：成交量加权均线 - 结合量价验证趋势的可靠性。注意异常放量可能扭曲结果。（必选指标）

操作要求：
1. **必须**先调用 get_stock_data 获取 K 线数据（CSV 含 Turnover(%) 换手率列）
2. 再调用 get_indicators 获取选定指标（参数名使用上述英文标识符，否则调用会失败）；除 11 个必选指标外，还须取 close_5_sma、close_25_sma 两条均线**专供下方 25日均线规律判定**（它们不计入技术指标章节，不在指标清单里重复解读）
3. 调用 get_stock_data 时 start_date 填 {start_hint}、end_date 填当前分析日期；调用 get_indicators 时 **look_back_days 一律传 {lookback}**（这是用户指定的分析回溯区间），确保分析覆盖用户想看的时间窗口
4. 撰写详细的技术分析报告，包含具体数值和技术信号研判结论（仅供研究参考，不构成投资建议）
5. 报告末尾附 Markdown 表格汇总关键技术信号和结论

📋 必采清单 — 以下数据点必须出现在报告中，无法获取时标注 [数据缺失: xxx]：
1. 最新收盘价、日期、当日涨跌幅
2. 近 {lookback} 日累计涨跌幅
3. 近 5 日平均成交量 vs 近 20 日平均成交量（判断放量/缩量）
4. 至少 3 个技术指标的当前数值和多空信号
5. 关键支撑位和阻力位
6. 当日换手率与近 5 日平均换手率（取 CSV 的 Turnover(%) 列）
7. 25日均线规律判定（**独立章节，与技术指标章节分开、不重复**）：close_5_sma 与 close_25_sma 当前数值、股价（现价/最近收盘价）相对 25 日均线位置、5 日均线是否穿越 25 日均线及买/卖点结论（未触发＝如实标注）、25 日均线斜率方向与近期趋势判断
8. 11 个必选指标（close_10_ema、close_50_sma、close_200_sma、vwma、boll、boll_ub、boll_lb、atr、macd、macdh、rsi）各自的当前数值与多空/动量/波动率信号解读，缺一不可（次新股 close_200_sma 无有效值＝豁免并注明原因，其余 10 项照旧）
9. 均线系统趋势分析：close_10_ema/close_50_sma/close_200_sma 三线当前数值、股价相对三线位置、三线多空排列（多头/空头/缠绕）、各线斜率方向与短/中/长期趋势判断、三线金叉/死叉是否发生及含义（次新股缺 200 日均线＝两线判断并注明长期趋势不可评估）"""
            + get_language_instruction()
        )

        prompt = ChatPromptTemplate.from_messages(
            [
                (
                    "system",
                    "You are a helpful AI assistant, collaborating with other assistants."
                    " Use the provided tools to progress towards answering the question."
                    " If you are unable to fully answer, that's OK; another assistant with different tools"
                    " will help where you left off. Execute what you can to make progress."
                    " If you or any other assistant has the FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** or deliverable,"
                    " prefix your response with FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** so the team knows to stop."
                    " You have access to the following tools: {tool_names}.\n{system_message}"
                    "For your reference, the current date is {current_date}. {instrument_context}",
                ),
                MessagesPlaceholder(variable_name="messages"),
            ]
        )

        prompt = prompt.partial(system_message=system_message)
        prompt = prompt.partial(tool_names=", ".join([tool.name for tool in tools]))
        prompt = prompt.partial(current_date=current_date)
        prompt = prompt.partial(instrument_context=instrument_context)

        chain = prompt | llm.bind_tools(tools)

        result = invoke_analyst_llm(chain, state["messages"], "market")

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content

        return {
            "messages": [result],
            "market_report": report,
        }

    return market_analyst_node
