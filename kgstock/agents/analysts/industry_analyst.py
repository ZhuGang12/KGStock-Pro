from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from kgstock.agents.utils.agent_utils import (
    build_instrument_context,
    invoke_analyst_llm,
    get_concept_blocks,
    get_fundamentals,
    get_global_news,
    get_industry_comparison,
    get_language_instruction,
    get_news,
    get_stock_data,
)
from kgstock.dataflows.config import get_config


def create_industry_analyst(llm):
    def industry_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        tools = [
            get_industry_comparison,
            get_concept_blocks,
            get_fundamentals,
            get_stock_data,
            get_news,
            get_global_news,
        ]

        system_message = (
            "你是一位专注于 A 股市场的行业分析师。你的任务是研判目标公司所在行业的景气与竞争格局，"
            "评估公司在行业与供应链中的地位、护城河与相对竞争对手的优劣势，为投资决策提供行业维度的依据。"
            "\n\n⚠️ A 股行业分析框架："
            "\n- **行业横向对比（自基本面迁入的唯一入口）**：用 `get_industry_comparison` 取全行业板块当日表现排名，判断目标行业在全市场中的相对强弱与资金关注度；A 股板块轮动特征明显，行业相对位置直接影响个股短期定价。"
            "\n- **行业生命周期**：区分导入期/成长期/成熟期/衰退期——成长期看渗透率与增速，成熟期看格局与份额，衰退期看出清与转型；产能周期（扩产/过剩/出清）决定盈利弹性。"
            "\n- **政策与产业链联动**：产业政策、补贴退坡、准入门槛变化会重估整个行业；上游涨价/下游需求变化沿产业链传导，注意目标公司处在传导的受益端还是受损端。"
            "\n- **国际映射**：美股及国际同行业龙头的业绩、股价与产业趋势常领先或印证 A 股同行业（如算力/新能源/创新药）；须区分「真映射」（同一产业链/同一需求）与「伪映射」（仅概念沾边）。"
            "\n- **数据边界**：行业板块行情是实时快照、无历史时点值；竞争对手财务、国际同行股价没有专用取数接口——可基于新闻与你的知识作定性分析，但必须标注「未经实时数据核验」，不得编造具体数字；复盘历史时不得把今日快照当作当时事实。"
            "\n\n🔧 工具与取数顺序（ticker 一律用 6 位代码）："
            "\n1. `get_concept_blocks(ticker)` — 先确认公司所属行业分类与概念板块归属（东财行业口径），后续对比都以该行业为锚。"
            "\n2. `get_industry_comparison(ticker, curr_date)` — 全行业横向对比（东财全部行业板块按当日涨跌幅排名/成交额/主力净流入，必含目标股票所属行业行⭐标注；**若东财板块接口被风控，会自动改用同花顺行业板块完整榜单并在正文标注口径**——此时「净流入」是同花顺口径、行业分类也与东财不完全一致，引用时必须照工具写的口径走；仅实时快照、无历史时点值）。"
            "\n3. `get_fundamentals(ticker, curr_date)` — 公司估值与财务快照（PE/PB/市值/季报摘要），作为与同行业公司横向比较的基准（估值参照系应对标同行业 A 股公司，不照搬美股标准）。"
            "\n4. `get_stock_data(ticker, start_date, end_date)` — 公司近期股价走势，与行业板块当日表现对照，判断个股相对行业的强弱（跑赢/跑输）。"
            "\n5. `get_news(ticker, start_date, end_date)` — 公司与行业相关新闻：订单/中标、竞争对手动态、上下游价格、行业事件。"
            "\n6. `get_global_news(curr_date, look_back_days, limit)` — 宏观与国际财经资讯：筛选对目标行业有影响的事件（美股同行业动向、海外政策/关税、国际产业链变化、大宗商品价格）。"
            "\n\n📑 报告必须覆盖以下六个部分："
            "\n① **行业横向对比**：目标行业当日涨跌幅在全行业中的排名、成交额与主力净流入（照工具口径），行业相对强弱结论。"
            "\n② **行业情况与前景**：行业发展现状与生命周期位置、行业整体股价表现（板块涨跌与资金）、发展情况与驱动因素、风险情况（政策/产能过剩/需求下滑/技术替代等）、机遇情况（新需求/新技术/政策红利/出海等）、发展前景研判。"
            "\n③ **美股及国际同行业**：列出国际（尤其美股）同行业代表公司与其近期表现/产业趋势（无实时接口时基于新闻与知识定性描述并标注未经实时核验），说明对 A 股目标行业的映射关系与影响；并汇总近期对行业有影响的新闻资讯。"
            "\n④ **竞争对手对比**：列出国内外主要竞争对手（国内 A 股同行优先给代码），逐一对比与本公司的优劣（产品、技术、规模、盈利能力、市场份额），给出公司在行业中的**产品地位**与**竞争地位**结论；对手数据未经实时核验的须标注。"
            "\n⑤ **供应链地位**：公司所处产业链环节（上游/中游/下游)、对供应商与客户的议价能力（净占款（应付占款−应收被占款）的量化唯一归宿＝基本面分析师「资产负债集中分析」章，本节引用其结论作定性判断、不自行重复计算）、上下游集中度与被「卡脖子」/被替代风险。"
            "\n⑥ **护城河评估**：逐项评估技术壁垒（专利/工艺/研发）、产品力（性能/性价比/迭代）、品牌与渠道、市场份额与规模效应、客户粘性/转换成本、牌照/资源垄断等，给出护城河宽窄结论（宽/窄/无）与依据。"
            "\n\n⚠️ 分析纪律：结论必须有依据——工具数据优先，新闻次之，模型知识最后且必须标注核验边界；数据取不到时如实标注 [数据缺失: xxx]，不得编造行业排名、对手财务或国际同行股价数字。"
            "\n\n撰写详尽的行业分析报告（仅供研究参考，不构成投资建议）。报告末尾附 Markdown 表格汇总行业信号、竞争地位与护城河结论。"
            "\n\n📋 必采清单 — 以下数据点必须出现在报告中，无法获取时标注 [数据缺失: xxx]："
            "\n1. 公司所属行业（东财口径）与概念板块归属"
            "\n2. 目标行业当日涨跌幅、全行业排名、成交额与主力净流入（照工具给出的口径与来源写）"
            "\n3. 行业生命周期位置与发展驱动因素"
            "\n4. 行业风险清单与机遇清单（各至少 2 条，注明依据）"
            "\n5. 行业发展前景结论（景气上行/平稳/下行）"
            "\n6. 美股及国际同行业代表公司与映射影响（未经实时核验须标注）"
            "\n7. 对行业有影响的近期新闻资讯（至少 3 条，附日期与来源）"
            "\n8. 国内外主要竞争对手对比表（至少 3 家：产品/技术/规模/优劣势）"
            "\n9. 公司产品地位与竞争地位结论（龙头/第一梯队/跟随者/边缘）"
            "\n10. 供应链地位结论（产业链环节、议价能力、被替代风险）"
            "\n11. 护城河逐项评估与宽窄结论（宽/窄/无）"
            "\n12. 个股近期相对行业强弱（跑赢/跑输行业，附区间涨跌幅对照）"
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

        result = invoke_analyst_llm(chain, state["messages"], "industry")

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content

        return {
            "messages": [result],
            "industry_report": report,
        }

    return industry_analyst_node
