# KGStock-Pro

面向 A 股的多 Agent 智能投研项目，包含两个模块、三个入口：

- **analy** — 深入分析生成报告（7 分析师 → 多空辩论 → 交易决策 → 风控评估 → 最终决策的完整管线），入口 `kgstockpro-analy`（Streamlit Web UI）
- **chat** — 对话式选股 Agent（用户对话 → LLM 调工具 → 全市场层层筛选/排序 → 报告导出 .md/.pdf），入口 `kgstockpro-chat`，含 `/win` 单票价格档预测、`/full` 全面评估命令与全市场技术面筛选（多头排列 + 近 N 日涨停）
- **飞书遥控桥** — 手机在飞书上发指令、收回复与报告文件，入口 `kgstockpro-feishu`

> ⚠️ 本项目输出由 AI 自动生成，仅供学习研究与技术演示，不构成任何投资建议。

## 特性

### analy 深入分析

- **7 分析师 → 辩论决策管线**：市场（技术）/新闻舆情与情绪/基本面 + A 股特化（行业、政策、机构资金、解禁监控），随后多空辩论 → 交易员决策 → 风控三方辩论 → 组合经理终审；Web UI 侧栏可按模块分组勾选（2026-12-30 新闻分析师并入情绪分析师并更名「新闻舆情与情绪分析师」，同轮按「主题单一归宿」去重：量价事实归技术、行业/板块归属归行业、大股东增减持明细归解禁、基本面减持风险项改引用解禁监控结论、行业供应链议价引用基本面净占款；旧断点与新 7 节点拓扑不一致，旧半程任务作废重跑）
- **分析师空响应重试防线**：分析师 LLM 返回「正文空白且无工具调用」的退化输出时自动带提醒重试（最多 2 次、共 3 次机会）；耗尽后写「[模型退化]」占位失败报告继续跑完管线，不再出现阶段永不完成的卡死
- **数据质量门控**：全部分析师报告先经硬检查 + LLM 复审，缺口写入报告头部告警
- **历史复盘**：传入历史日期即可回放分析，数据层按时点截断，避免未来函数
- **决策绩效统计**：`kgstockpro performance` 读取已结算决策计算方向正确率等指标，零 LLM 调用
- **报告导出**：Markdown / PDF（容器与精简系统需中文字体）

### chat 对话式选股

- **全市场初筛 + 追问式收窄**：如「在所有 A 股中找出民营企业」→「再筛出市盈率低于 30、总市值 100~500 亿的」；全量命中存会话结果集，`refine_current` 继续筛选/排序
- **换手率条件**：快照新增 `turnover`（换手率%）列，「换手率>3%」「按换手率排序」直接用 `screen_market` / `refine_current`；`pe`/`pb` 等大小写混写字段名自动归一
- **全市场技术指标筛选**：如「MACD金叉」「RSI<30」「KDJ的J值>100」→ `screen_indicators` 对全部 A 股批量计算 MACD/RSI（含 RSI6/12/24）/KDJ/BOLL/ATR/MFI 等指标（与单票指标同一 stockstats 口径），支持金叉/死叉/DIF>0 等派生条件，命中入会话后可继续叠加快照条件收窄；也可用 `enrich_current` 给既有结果集补指标列
- **全市场技术面筛选**：如「找出 5日线>10日线>20日线，10日内有过涨停，并且近十日量能逐步放大的公司」→ `screen_technical` 走 `kgstock/dataflows/screen.py` 标准函数（交易日历 / 东财涨停池 / 新浪日K / 涨停价与均线 / 量能趋势计算），全量命中同样入会话结果集；结果带 `vol_growth`、`vol_slope` 等量能列
- **板块条件**：「北交所」「科创板」「创业板」「主板」可作 `board` 条件字段（由代码前缀派生，近似口径），`screen_market` / `refine_current` / `screen_technical` 结果集均支持
- **单票深度明细**：概念板块 / 解禁明细 / 基本面等按代码追问
- **`/win` 价格档预测**：对单只 A 股「今日剩余/下一交易日」期末价做 40 档等宽概率分布（跌停→涨停，统计近似模型）
- **`/full` 全面评估**：一条命令跑完整 analy 管线 + 辩论决策（需回复确认，可能超 1 小时）
- **分析师方向分析**：直接说「技术分析002008」，按方向复用 analy 的真分析师出报告（共 7 个方向：技术/新闻舆情与情绪/基本面/行业/政策/机构资金/解禁；「新闻」「舆情」别名路由到新闻舆情与情绪分析师）
- **本地文件工具集**：列目录/全文检索/读取/写入/精确编辑（写与编辑仅限项目内）
- **报告导出** .md / .pdf，会话自动存档可 `/continue` 续跑

### 飞书遥控桥（可选）

- 私聊机器人发指令即执行，报告文件自动作为附件发回；支持语音输入（可选依赖）
- 白名单 + 管理员审批制多用户准入；图形监控界面（侧栏配 LLM、开始/停止机器人、实时面板）

## 数据源

全部为直连公开接口，无第三方数据库依赖：

| 来源 | 协议 | 数据 |
|------|------|------|
| mootdx | TCP 7709 | K线、财务快照、F10 文本 |
| 腾讯财经 | HTTP | 实时估值、批量报价、日K备选 |
| 东方财富 | HTTP | 龙虎榜、解禁、板块、机构持股、资金流、新闻 |
| 新浪财经 | HTTP | K线历史、财报三表、个股资金流兜底（东财 fflow 熔断时） |
| 同花顺 | HTTP | EPS 一致预期、热股题材、行业榜兜底 |
| 财联社 | HTTP | 全球财经快讯 |
| 百度股市通 | HTTP | 概念板块归属 |

## 安装

要求 Python >= 3.10。

```bash
pip install -e .
```

可选依赖：

```bash
pip install -e ".[agentsdk]"   # Claude Pro/Max 订阅额度接入
pip install -e ".[feishu]"     # 飞书遥控桥
pip install -e ".[feishu-voice]"  # 飞书语音输入
```

## 配置

复制 `.env.example` 为 `.env` 并填入所用供应商的 API key（OpenAI / Anthropic / DeepSeek / MiniMax / 智谱 / 通义 / Kimi（月之暗面）/ OpenRouter 等，支持 OpenAI 兼容端点与 Azure）：

> **v1.0.2 新增 Kimi（Moonshot，月之暗面）供应商**：Web 侧栏 / CLI 的模型供应商直接选「Kimi（月之暗面 Moonshot）」，`.env` 填 `MOONSHOT_API_KEY=sk-xxx`（申请地址 https://platform.moonshot.cn/ ）。默认端点 `https://api.moonshot.cn/v1`，无需填 Base URL；常用模型 ID：kimi-k3.1-pro、kimi-k3.1-pro-highspeed、kimi-k3（K2 系列 2026-12 底下线）。
>
> **v1.0.3**：chat 主窗口与飞书监控台的模型选择改为按供应商下拉候选（末项「Custom model ID」手动输入，与 analy 侧栏一致）；且两边切换供应商时都会自动切到新供应商的默认型号，不会再拿上一家的型号去请求新端点。同时把下拉目录刷新为各厂商 2026-12 最新型号（DeepSeek `deepseek-flash`/`deepseek-v4-pro`、Kimi K3.1、GLM-5.3、Qwen4 Max、MiniMax M3、Claude Opus 5.5、Grok 4.5、GPT-6 Astra、Gemini 4 等；拿不准的仍可手填 Custom）。
>
> **v1.0.5**：`kgstockpro-chat` 全市场技术面筛选新增「近 N 日量能逐步放大」判定（成交量线性斜率为正 + 后段均量 ≥ 前段均量×倍数下限，可调）与量能列；新增 `board` 板块条件字段（主板/创业板/科创板/北交所），两条筛选链路与追问式收窄均可用。板块由 6 位代码前缀派生，属近似口径。
>
> **v1.0.6**：`kgstockpro-chat` 全市场快照新增 `turnover`（换手率%）列，「换手率>3%」「按换手率排序」直接用 `screen_market`/`refine_current`；新增 `screen_indicators` 全市场技术指标筛选（MACD/RSI 含 6/12/24 窗口/KDJ/BOLL/ATR/MFI 等，与单票指标同一 stockstats 口径），支持「MACD金叉」「RSI<30」「KDJ的J值>100」等条件与金叉/死叉/DIF>0 派生列，命中入会话可继续叠加快照条件；`enrich_current` 可给既有结果集补指标列；`pe`/`pb`/`MACD` 等大小写混写字段名自动归一。与 KGStock 0.5.2 同步。
>
> **v1.0.7**：基本面分析师新增对外担保详细情况 `get_guarantee_details`（东财公告大全近 3 年担保/诉讼/仲裁公告标题＋正文要素摘录，含担保总额、担保对象分类、诉讼与逾期/违规/代偿风险，公告日按分析日时点截断）；报告新增「担保与负债集中分析」与「现金流集中分析」两个专章，必采清单加第 9 条对外担保；analy/chat/飞书桥共用同一份基本面分析师实现。与 KGStock-TUI 3.2.1、KGStock 0.5.3 同口径同步（用户裁定「完整同步，3个项目都升级版本」）。
>
> **v1.0.8**：基本面报告结构调整为三专章——新增「资产负债集中分析」专章（资产逐项价值分层：高价值/存疑需折价/无价值或递减，估算净资产含金量；负债三类定性：客户定金等良性占款、供应商账期辩证看（应收对照衡量产业链话语权）、有息负债直接侵蚀盈利；受限资产抵押质押比例与净资产质量），原「担保与负债集中分析」瘦身为「担保集中分析」（负债明细移入资产负债专章），与「现金流集中分析」三章互相引用呼应，汇总为资金·资产·负债·担保四维评级与 0-10 综合评分的整体健康评估，必采清单加第 10 条；analy/chat/飞书桥共用同一份实现。与 KGStock-TUI 3.4.1、KGStock 0.5.4 同日改动同口径同步（用户裁定「3个项目都升级一个小版本」）。
>
> **v1.0.9**：分析师 7→8——新增**行业分析师**（行业横向对比自基本面迁入＋行业景气/股价表现/发展/风险/机遇/前景、美股及国际同行业映射与行业影响新闻、国内外主要竞争对手对比与公司产品/竞争地位、供应链地位、护城河评估（技术/产品/品牌/市场等）；对手与国际同行无实时接口时按定性分析并标注核验边界）；同轮**情绪分析师删除已过时的北向资金内容**、**可转债分析自基本面迁入情绪分析师**（存续转债检测＋现金流/股本摊薄/股价博弈三路径，基本面必采重排、专章内转债改为引用情绪结论）；**大模型延迟 `llm_timeout` 1050→1500**（重试仍 ×3）。analy/chat/飞书桥共用同一份实现。与 KGStock-TUI 3.5.0、KGStock 0.5.5 同日改动同口径同步（用户裁定「版本升级，同步 kgstock 和 kgstock-pro」）。旧断点与新 8 节点拓扑不一致，旧半程任务应作废重跑。
>
> **v1.0.10**：**openai_compatible 自定义网关默认流式保活**——部分网关（如本地 Unsloth Studio）有「首 token 等待上限」（实测 1200s），大 prompt 非流式请求 prefill 超限会被 502 掐断；流式首帧秒级到达即满足上限，长思考不再中途报错。LangChain 聚合流式帧返回完整回复，调用方无感知；token 统计随 stream_usage 保留；显式 `streaming=False` 仍被尊重；官方直连供应商行为不变。连带补齐流式 reasoning_content 捕获上移基类（思考链不丢）。只解决 502 掐断、不解决本地模型慢。与 KGStock-TUI 3.5.3、KGStock 0.5.6 同日改动同口径同步（用户裁定「方案A＋同步＋升级版本 commit+push」）。
>
> **v1.0.11**：**25日均线规律（技术分析师必采）**——股价（盘中＝实时价，收盘后＝最近收盘价）在 25 日均线上方且 5 日均线由下向上穿过 25 日均线＝买点提示；股价在下方且 5 日均线由上向下穿过＝卖点提示；25 日均线斜率＝近期升/跌趋势注记（不作信号门槛）。指标层注册 close_5_sma/close_25_sma＋市场分析师均线清单双必选＋规律说明段＋必采清单第 7 条（报告必须给出双均线数值/股价位置/穿越及买卖点结论/斜率趋势判断）。与 KGStock-TUI 3.5.4、KGStock 0.5.7 同日改动同口径同步（用户裁定「技术分析师修改部分同步＋3 项目升级小版本 commit+push」；TUI 的 /run 盯盘检测为 TUI 专属不跨仓）。
>
> **v1.0.12**：**技术分析师 7 指标固定必选（指标必选统一轮）**——close_5_sma、close_25_sma、vwma、boll、boll_ub、boll_lb、atr 每次分析必须全部获取（跨标的/跨日期指标口径一致、可横向比较；此前模型全自由自选，ATR/VWMA 等每次组合不同）；200SMA 非必选（次新股历史不足可不选）；其余候选（50SMA/10EMA/MACD 三件套/RSI）按个股股况自选补足，总数上限 8 个不变；必采清单新增第 8 条（7 必选指标各自当前数值与信号解读，缺一不可）。与 KGStock-TUI 3.5.5、KGStock 0.5.8 同日改动同口径同步（用户裁定「一致都选便于比较，200SMA 不必选，boll*/atr 都重要；同步三仓＋版本升级 commit+push」）。
>
> **v1.0.13**：**股东名册工具传参兜底**——`get_top_shareholders` 收到空/占位符/畸形 ticker（flash 类模型实测坏传参 `ticker=""`、`ticker="x"`）时自动回填本次分析目标代码（从图状态注入，模型不可见；港股/美股代码仍显式拒绝、不静默偷换）；`periods<=0` 回默认 4 期（此前被钳成 1 期，机构分析师逐期匹配国家队缺期）；坏参数修复且取数成功后自动销掉坏调用留下的「接口返回失败」缺数任务，报告查看器不再永久挂错误条目。与 KGStock-TUI 3.6.5、KGStock 0.5.9 同日改动同口径同步（用户裁定「同步 kgstock-tui/kgstock-pro，3 projects 升级小版本 commit/push」）。
>
> **v1.0.14**：**新闻分析师并入情绪分析师＋分析师空响应重试防线**——①删新闻分析师，情绪分析师更名「**新闻舆情与情绪分析师**」，承接新闻利好/利空分类与影响评级、关键事件时间线（≥3 条）、风险事件清单、消息来源权重（财联社>新华网主线>门户>股吧）；宏观快讯仍唯一归宿＝政策分析师；分析师 8→**7**。②**同轮按「主题单一归宿」去重**：量价事实归技术、行业/板块归属与涨幅归行业（`get_concept_blocks` 自情绪移交行业）、大股东/机构增减持明细归解禁监控、基本面减持风险项改引用解禁监控结论、行业供应链议价引用基本面净占款。③**空响应重试防线**：分析师 LLM 退化输出（正文空白且无工具调用）自动带提醒重试最多 2 次，耗尽写「[模型退化]」占位失败报告继续跑完管线（根因＝本地 GGUF 模型只回 10 个 reasoning token、正文与工具调用全空，旧代码把空串当报告致阶段永不完成）。与 KGStock-TUI 3.6.6、KGStock 0.5.10 同日改动同口径同步（用户裁定「3 projects，版本升级，commit/push」）。**本仓库无质押模块，去重项只引用解禁监控师。旧断点与新 7 节点拓扑不一致，旧半程任务作废重跑。**

```bash
cp .env.example .env
```

| 变量 | 默认 | 说明 |
|------|------|------|
| `LLM_PROVIDER` | `openai` | 供应商：openai / anthropic / deepseek / minimax / azure / ollama 等 |
| `DEEP_THINK_LLM` / `QUICK_THINK_LLM` | — | 深度/快速两档模型名 |
| `LLM_TIMEOUT` | `1500` | 单次请求超时（秒；2026-12-26 由 1050 调大，与 KGStock-TUI 同源同改） |
| `BACKEND_URL` | — | 可选代理网关地址 |

Web UI 侧栏也可直接配置连接参数（analy 已单模型化，与 chat/feishu 共享 `~/.kgstock-chat/llm_config.json`），保存于本机。

## 使用

### analy Web UI

```bash
kgstockpro-analy
```

浏览器打开后在侧栏选择模型与目标股票（代码或中文名均可），勾选模块分组，一键生成完整投研报告；运行中可暂停/中止并续跑，历史任务可查看与继续。

### chat 对话选股

```bash
kgstockpro-chat
```

斜杠命令：

| 命令 | 作用 |
| --- | --- |
| `/help` | 显示帮助 |
| `/clear` | 新会话（旧会话自动存档） |
| `/session [n\|关键词]` | 列出/载入历史会话 |
| `/continue` | 继续上次被中止的回合 |
| `/export md\|pdf` | 导出整个聊天记录 |
| `/win [代码或名称]` | 单票价格档预测（40 档，跌停→涨停） |
| `/full <代码或名称>` | 全面评估：完整 analy 管线+辩论决策（需确认） |

### 飞书遥控桥

```bash
pip install -e ".[feishu]"
kgstockpro-feishu
```

在 `.env` 配置 `KGSTOCK_FS_APP_ID` / `KGSTOCK_FS_APP_SECRET`（飞书自建应用）与 `KGSTOCK_FS_ALLOWED_OPEN_ID`（留空为配对模式）。默认打开图形监控界面，`--no-gui` 走无头 CLI。同一应用仅允许一条长连接。

### legacy CLI 与 Docker

```bash
kgstockpro           # 数据/分析工具的交互式入口
docker compose up web          # Web UI（http://localhost:8501）
docker compose run --rm kgstock
```

## 项目结构

```
KGStock-Pro/
├── kgstock/            # 数据层与多 Agent 分析框架
│   ├── dataflows/      #   A 股数据 vendor（直连 HTTP/TCP）
│   ├── agents/         #   7 个分析师 + 辩论/风控/决策角色 + 质量门控
│   ├── graph/          #   LangGraph 管线装配与运行
│   └── llm_clients/    #   多供应商 LLM 客户端
├── kgpro/              # kgstockpro-* 命令专属入口（隔离同名 editable 包的 import 抢占）
├── web/                # analy Web UI（kgstockpro-analy）
├── chat/               # 对话式选股 Agent（kgstockpro-chat）
│   └── bridge/         #   飞书遥控桥（kgstockpro-feishu）
├── cli/                # legacy CLI 入口
├── .streamlit/         # Streamlit 主题配置
├── Dockerfile
└── docker-compose.yml
```

## 测试

本公众版随附不含测试套件。若自行添加测试，遵循与 KGStock / KGCode 一致的测试政策：**只跑「明确与本次改动相关」的测试**（推荐 pytest-testmon，`addopts = --testmon`，按代码覆盖只跑受影响测试，无关测试瞬间跳过）；**禁止默认全量回归**，「跑全量确认基线」也只跑相关测试；全量仅在明确要求时（`--no-testmon`）。

## 版权与许可

Copyright 2026 Zhu Gang (zhugang12@gmail.com)

本项目基于 [Apache License 2.0](LICENSE) 发布。KGStock-Pro 衍生自
[KGStock](https://github.com/ZhuGang12/KGStock)，上游为
[TradingAgents-astock](https://github.com/simonlin1212/TradingAgents-astock)
与 [TradingAgents](https://github.com/TauricResearch/TradingAgents)（均为
Apache 2.0），上游署名见 [NOTICE](NOTICE)。

本项目输出内容仅供学习研究与技术演示，不构成任何投资建议；投资决策请咨询持牌专业机构。
