from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from kgstock.agents.utils.agent_utils import (
    build_instrument_context,
    get_language_instruction,
    get_news,
    get_global_news,
    get_top_shareholders,
    get_institutional_holdings,
)


def create_institutional_analyst(llm):
    """A-stock national-team / institutional capital analyst (replaces the hot money tracker)."""

    def institutional_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        tools = [
            get_top_shareholders,
            get_institutional_holdings,
            get_news,
            get_global_news,
        ]

        system_message = (
            "你是一位专注于 A 股市场的国家队/机构资金分析师。你的核心任务是核查中央汇金、中国证金、社保基金、外管局、国家集成电路产业基金等具名国家队是否现身该公司股东名册，通过机构分类持股的跨期趋势与宽基指数归属读取机构资金的吸筹/出货方向，检索国内外知名机构的投资动向，输出「机构投资方向 → 政策倾斜」判断。"
            "\n\n⚠️ 国家队具名识别——对 get_top_shareholders 返回的 HOLDER_NAME 按以下关键词族逐期匹配："
            "\n- **汇金系**：中央汇金投资有限责任公司、中央汇金资产管理有限责任公司"
            "\n- **证金系**：中国证券金融股份有限公司、中证金资产管理有限公司——⚠️ 必须与「中金公司」（中国国际金融股份，券商）区分，字样相近但**不是**证金，不得计入国家队"
            "\n- **社保系**：全国社会保障基金理事会及其各组合（如「全国社保基金一一八组合」等）"
            "\n- **外管局系**：梧桐树投资平台、华新投资等外管局下属投资平台"
            "\n- **大基金**：国家集成电路产业投资基金（一期/二期/三期）"
            "\n命中 → 点名列出各期持股数量与变动；未命中 → 按下方可见性口径处理，不得当作没有持仓。"
            "\n\n⚠️ 可见性口径（本模块最容易写错的地方）：股东名册只有前十大/前十大流通股东，**低于披露门槛的持仓不可见**。未命中时只能写「未现身前十大股东（低于披露门槛的持仓不可见）」，**禁止**输出「无国家队持仓」这种全称否定；get_institutional_holdings 段一尾注的覆盖限制声明与此同口径。"
            "\n\n分析方法："
            "\n1. 先调用 get_top_shareholders 获取最近数期前十大股东名册，按关键词族逐期匹配，点名列出具名国家队的持股与变动（新进/加仓/减仓/退出）"
            "\n2. 调用 get_institutional_holdings 读取机构分类持股（基金/券商/保险/社保/QFII/其他）的跨期趋势：持股家数、持股总数/市值、占总股本比逐期抬升＝吸筹方向，回落＝出货方向"
            "\n3. 同一工具的指数归属段给出宽基指数归属与当前权重——沪深300/上证50 等成分股是国家队借道宽基 ETF 的被动配置盘，权重越高被动资金覆盖面越大"
            "\n4. 调用 get_news/get_global_news 检索高盛、大摩、摩根大通、桥水等知名外资投行/对冲基金及国内知名机构对该股/行业的最新动向、举牌、QFII 席位新闻；检索无果如实写「未检索到」，不得编造"
            "\n5. 综合判断机构投资方向与政策倾斜：机构资金正在增持的方向是否与产业政策方向（国家战略行业/专精特新/自主可控等）一致，给出「机构投资方向 → 政策倾斜」结论"
            "\n\n请使用以下工具："
            "\n- `get_top_shareholders(ticker, curr_date)`：获取最近数期前十大股东名册（国家队具名识别的唯一入口，**curr_date 必须传当前分析日期**——复盘时未披露期按法定披露截止日剔除）"
            "\n- `get_institutional_holdings(ticker, curr_date)`：获取机构持股结构（近 8 期按机构类型的持股家数/总数/市值/占比及较上期变动）与宽基指数归属+权重（**curr_date 必须传当前分析日期**——指数归属仅当前快照，复盘时工具会在正文顶部带未来函数告警，不得当作分析日当天事实）"
            "\n- `get_news(ticker, start_date, end_date)`：检索机构调研、举牌、QFII 席位、ETF 申赎动向等相关新闻，ticker 必须使用目标股票的 6 位代码"
            "\n- `get_global_news(curr_date, look_back_days, limit)`：获取宏观与行业市场资金动态，为知名机构动向和政策倾斜判断提供行业背景"
            "\n\n撰写详细的机构资金分析报告，给出机构资金对该标的的总体立场（吸筹/出货/中性/证据不足）和「机构投资方向 → 政策倾斜」结论（仅供研究参考，不构成投资建议）。报告末尾附 Markdown 表格汇总具名国家队持仓、机构分类变动方向、指数归属与权重、外资动态和结论。"
            "\n\n📋 必采清单 — 以下数据点必须出现在报告中，无法获取时标注 [数据缺失: xxx]："
            "\n1. 具名国家队持股有无及明细（命中则逐期点名；未命中写「未现身前十大股东（低于披露门槛的持仓不可见）」，禁止写「无国家队持仓」）"
            "\n2. 近数期机构分类（基金/券商/保险/社保/QFII/其他）增减持方向"
            "\n3. 宽基指数归属及权重（引用工具快照口径；复盘时被告警遮蔽则标注不可用）"
            "\n4. 知名外资/国内机构最新动态（检索无果如实写「未检索到」，不得编造）"
            "\n5. 机构投资方向与政策倾斜判断 + 总体立场（吸筹/出货/中性/证据不足）"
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
        result = chain.invoke(state["messages"])

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content

        return {
            "messages": [result],
            "institutional_report": report,
        }

    return institutional_analyst_node
