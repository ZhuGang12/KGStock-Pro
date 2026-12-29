# KGStock-Pro

A multi-agent AI research project for China A-shares, with two modules and three entry points:

- **analy** — deep-analysis report generation (a full pipeline of 7 analysts → bull/bear debate → trader decision → risk-control debate → portfolio-manager final call), entry point `kgstockpro-analy` (Streamlit Web UI)
- **chat** — conversational stock-screener Agent (chat → LLM calls tools → progressive whole-market filtering/sorting → report export as .md/.pdf), entry point `kgstockpro-chat`, including the `/win` price-band prediction, `/full` comprehensive-evaluation commands and whole-market technical screening (MA bull alignment + recent limit-ups)
- **Feishu bridge** — send commands from a phone via Feishu (Lark) and receive replies and report files, entry point `kgstockpro-feishu`

> ⚠️ All outputs are AI-generated for research and demonstration only, and do not constitute investment advice.

## Features

### analy deep analysis

- **7 analysts → debate-decision pipeline**: market (technical) / news-sentiment / fundamentals + A-share specialists (industry, policy, institutional capital, lock-up expiry monitor); then bull vs bear debate → trader decision → three-way risk debate → portfolio-manager final call. The Web UI sidebar groups modules for selection by group (2026-12-30: the News Analyst merged into the Sentiment Analyst, renamed "News & Sentiment Analyst"; the same round deduplicated topics by single ownership: price/volume facts → Market, industry/concept membership → Industry, major-shareholder holding-change details → Lock-up, the fundamentals holding-change risk item now cites the Lock-up report, industry supply-chain bargaining power cites the fundamentals net-occupation figure; old checkpoints are incompatible with the new 7-node topology — unfinished old runs must be restarted)
- **Empty-response retry guard for analysts**: when an analyst LLM returns a degenerate response (blank body and no tool calls), the call is retried with a reminder (up to 2 retries, 3 attempts total); if still empty, a "[model degradation]" placeholder failure report is written and the pipeline continues — stages no longer hang forever
- **Data-quality gate**: every analyst report passes hard checks plus an LLM review; gaps are surfaced as warnings in the report header
- **Historical replay**: pass a past date to re-run analysis; the data layer truncates point-in-time data to avoid lookahead bias
- **Decision performance stats**: `kgstockpro performance` computes settled-decision metrics (e.g. direction accuracy) with zero LLM calls
- **Report export**: Markdown / PDF (CJK fonts required in containers and minimal systems)

### chat conversational screening

- **Whole-market first pass + progressive narrowing**: e.g. "find all private enterprises among A-shares" → "keep those with PE under 30 and market cap 10–50 B"; full hits are stored in the session result set, and `refine_current` keeps filtering/sorting them
- **Turnover-rate conditions**: the snapshot now carries a `turnover` column (turnover rate %); queries like "turnover rate > 3%" or "sort by turnover" work directly with `screen_market` / `refine_current`; mixed-case field names such as `pe`/`pb` are normalized automatically
- **Whole-market technical-indicator screening**: e.g. "MACD golden cross", "RSI < 30", "KDJ J-value > 100" → `screen_indicators` batch-computes MACD/RSI (incl. RSI6/12/24)/KDJ/BOLL/ATR/MFI etc. for all A-shares (same stockstats conventions as the per-stock indicators), supports derived conditions such as golden/dead cross and DIF>0, and hits enter the session for further narrowing with snapshot conditions; `enrich_current` can also append indicator columns to an existing result set
- **Whole-market technical screening**: e.g. "find companies with MA5>MA10>MA20, a limit-up within 10 sessions, and gradually expanding volume over the last 10 sessions" → `screen_technical` uses the standard functions in `kgstock/dataflows/screen.py` (trading calendar / Eastmoney limit-up pool / Sina daily K-lines / limit-up price, MA and volume-trend calculations); full hits also enter the session result set, with columns such as `vol_growth` and `vol_slope`
- **Board conditions**: "Beijing Stock Exchange", "STAR Market", "ChiNext" and "Main Board" are available as `board` condition values (derived from code prefixes, an approximate rule), supported by `screen_market` / `refine_current` / `screen_technical` result sets
- **Per-stock deep detail**: concept blocks, lock-up expiry details, fundamentals, etc. by ticker
- **`/win` price-band prediction**: a 40-band equal-width probability distribution of the next session's closing price for one A-share (limit-down → limit-up; an approximate statistical model)
- **`/full` comprehensive evaluation**: run the entire analy pipeline + debate decision from one command (requires confirmation, may take over an hour)
- **Analyst-direction analysis**: say e.g. "technical analysis 002008" to reuse the real analy analysts by direction (7 directions: technical / news-sentiment / fundamentals / industry / policy / institutional / lock-up; the "news" and "sentiment" aliases route to the News & Sentiment Analyst)
- **Local file tools**: list/search/read/write/edit (write and edit are restricted to the project directory)
- **Report export** .md / .pdf; sessions auto-archive and `/continue` resumes interrupted turns

### Feishu bridge (optional)

- DM the bot to run commands; report files come back as attachments; voice input supported (optional extra)
- Whitelist + admin-approval multi-user access; graphical monitor UI (LLM settings, start/stop bot, live panels)

## Data sources

All are direct public endpoints; no third-party database dependency:

| Source | Protocol | Data |
|------|------|------|
| mootdx | TCP 7709 | K-lines, financial snapshots, F10 text |
| Tencent Finance | HTTP | Real-time valuation, batch quotes, K-line fallback |
| East Money | HTTP | Dragon-Tiger List, lock-up expiry, sectors, institutional holdings, capital flow, news |
| Sina Finance | HTTP | K-line history, three financial statements, individual-stock fund flow fallback (when East Money fflow endpoints are blocked) |
| 10jqka (THS) | HTTP | Consensus EPS, hot-stock themes, industry-board fallback |
| CLS | HTTP | Global financial news flash |
| Baidu Stock | HTTP | Concept-block membership |

## Installation

Requires Python >= 3.10.

```bash
pip install -e .
```

Optional extras:

```bash
pip install -e ".[agentsdk]"       # Claude Pro/Max subscription routing
pip install -e ".[feishu]"         # Feishu bridge
pip install -e ".[feishu-voice]"   # Feishu voice input
```

## Configuration

Copy `.env.example` to `.env` and set the API key of your provider (OpenAI / Anthropic / DeepSeek / MiniMax / Zhipu / Tongyi / Kimi (Moonshot) / OpenRouter, plus OpenAI-compatible endpoints and Azure):

> **New in v1.0.2: Kimi (Moonshot) provider.** Pick "Kimi (Moonshot)" in the Web sidebar / CLI provider list and set `MOONSHOT_API_KEY=sk-xxx` in `.env` (apply at https://platform.moonshot.cn/). Default endpoint `https://api.moonshot.cn/v1`, no Base URL needed; common model IDs: kimi-k3.1-pro, kimi-k3.1-pro-highspeed, kimi-k3 (the K2 series retires end of Dec 2026).
>
> **v1.0.3**: the chat main window and the Feishu monitor now pick models from a per-provider dropdown ("Custom model ID" as the last entry for manual input, matching the analy sidebar); switching the provider in either UI now auto-switches to the new provider's default model, so a stale model name is never sent to the wrong endpoint. The dropdown catalog was also refreshed to the latest Dec-2026 lineups (DeepSeek `deepseek-flash`/`deepseek-v4-pro`, Kimi K3.1, GLM-5.3, Qwen4 Max, MiniMax M3, Claude Opus 5.5, Grok 4.5, GPT-6 Astra, Gemini 4, etc.; anything uncertain can still be typed via Custom).
>
> **v1.0.5**: `kgstockpro-chat` whole-market technical screening now supports "gradually expanding volume over the last N sessions" (positive linear slope of volume + latter-half average ≥ former-half average × configurable threshold), with volume columns in the result frame; a new `board` condition field (Main Board / ChiNext / STAR Market / Beijing Stock Exchange) works across both screening paths and progressive narrowing. Board labels are derived from 6-digit code prefixes and are approximate.
>
> **v1.0.6**: the `kgstockpro-chat` whole-market snapshot now carries a `turnover` column (turnover rate %), so "turnover rate > 3%" and "sort by turnover" work directly with `screen_market`/`refine_current`; the new `screen_indicators` tool screens the whole market by technical indicators (MACD/RSI incl. 6/12/24 windows/KDJ/BOLL/ATR/MFI etc., same stockstats conventions as per-stock indicators), supporting conditions like "MACD golden cross", "RSI < 30", "KDJ J-value > 100" plus derived golden/dead-cross and DIF>0 columns, with hits entering the session for further narrowing; `enrich_current` can append indicator columns to an existing result set; mixed-case field names such as `pe`/`pb`/`MACD` are normalized automatically. Synced with KGStock 0.5.2.
>
> **v1.0.7**: the fundamental analyst now covers external-guarantee details via `get_guarantee_details` (East Money announcement disclosures over ~3 years titled with guarantee/litigation/arbitration, including total guarantee amount, classification of guaranteed parties, litigation and overdue/illegal/compensation risks, cut off at the analysis date); the report gains a consolidated "Guarantees & Liabilities Analysis" chapter and a consolidated "Cash Flow Analysis" chapter, plus a 9th must-collect item for guarantees. The analy/chat/Feishu modules share this single fundamental-analyst implementation. Synced with KGStock-TUI 3.2.1 and KGStock 0.5.3 (user decision: full sync, all three projects get a version bump).
>
> **v1.0.8**: the fundamental report structure is reorganized into three dedicated chapters — a new "Assets & Liabilities Analysis" chapter (per-item asset value tiering: high-value / doubtful-needs-haircut / worthless-or-decaying, with a net-asset quality haircut estimate; three-way liability classification: benign occupation such as customer deposits, supplier payment terms viewed dialectically against receivables to gauge supply-chain bargaining power, and interest-bearing debt directly eroding profits; restricted/pledged asset ratios and net-asset quality), the former "Guarantees & Liabilities Analysis" chapter slims down to "Guarantee Analysis" (liability details move to the new chapter), and together with "Cash Flow Analysis" the three chapters cross-reference each other and feed a combined funds·assets·liabilities·guarantees four-dimension rating with a 0-10 composite overall health score, plus a 10th must-collect item; the analy/chat/Feishu modules share this single implementation. Synced same-day with KGStock-TUI 3.4.1 and KGStock 0.5.4 (user decision: all three projects bump one patch version).
>
> **v1.0.9**: analysts 7→8 — a new **Industry Analyst** (cross-industry comparison moved over from fundamentals + industry prosperity / price performance / development / risks / opportunities / outlook, US & international peer mapping and industry-impacting news, domestic/foreign competitor comparison with the company's product & competitive positioning, supply-chain position, moat assessment (technology / products / brand / market etc.); competitor / international-peer claims without live data are qualitative and flagged as unverified); same round: the **outdated northbound-capital content was removed from the Sentiment Analyst**, and **convertible-bond analysis moved from fundamentals to the Sentiment Analyst** (outstanding-CB detection + cash-flow / dilution / price-game three-path analysis; fundamentals must-collect list renumbered, its chapters now cross-reference the sentiment conclusions); **per-request LLM timeout `llm_timeout` 1050→1500** (retries unchanged ×3). The analy/chat/Feishu modules share this single implementation. Synced same-day with KGStock-TUI 3.5.0 and KGStock 0.5.5 (user decision: bump versions and sync kgstock & kgstock-pro). Old checkpoints are incompatible with the new 8-node topology — abandon and re-run old half-finished tasks.
>
> **v1.0.10**: **openai_compatible custom gateways now default to streaming keep-alive** — some gateways (e.g. local Unsloth Studio) enforce a "first-token waiting limit" (1200s observed); a large-prompt non-streaming request whose prefill exceeds the limit gets cut off with a 502. Streaming delivers the first frame within seconds, satisfying the limit, so long reasoning no longer errors out mid-run. LangChain aggregates the streamed chunks back into a complete reply — callers see no difference; token accounting is preserved via stream_usage; an explicit `streaming=False` is still honored; official direct providers are unchanged. Also moved streaming reasoning_content capture up to the base class (thinking traces no longer lost). Fixes the 502 cutoff only — it does not make local models faster. Synced same-day with KGStock-TUI 3.5.3 and KGStock 0.5.6 (user decision: plan A + sync + version bump, commit+push).
>
> **v1.0.11**: **the 25-day MA rule (mandatory for the Market Analyst)** — price (real-time intraday, latest close after hours) above the 25-day MA + the 5-day MA crossing up through the 25-day MA = buy-point signal; price below + the 5-day MA crossing down = sell-point signal; the 25-day MA's slope reads the recent up/down trend (annotation only, not a signal gate). Registered close_5_sma/close_25_sma indicators + both MAs mandatory in the analyst's indicator list + the rule paragraph + must-collect item 7 (reports must state both MA values, price position vs the 25-day MA, the cross and buy/sell verdict, and the slope/trend reading). Synced same-day with KGStock-TUI 3.5.4 and KGStock 0.5.7 (user decision: sync the Market-Analyst part + bump all three projects' patch versions, commit+push; the TUI's /run watch-loop detection stays TUI-only).
>
> **v1.0.12**: **7 mandatory indicators for the Market Analyst (indicator-unification round)** — close_5_sma, close_25_sma, vwma, boll, boll_ub, boll_lb and atr must all be fetched in every analysis (identical indicator set across stocks/dates for horizontal comparison; previously the model picked freely, so ATR/VWMA etc. varied run to run); the 200-day SMA stays optional (may be skipped for recent IPOs with insufficient history); the remaining candidates (50-day SMA / 10-day EMA / MACD trio / RSI) are chosen per stock to fill up to the unchanged cap of 8; must-collect item 8 added (current value and signal reading for each of the 7 mandatory indicators — none may be omitted). Synced same-day with KGStock-TUI 3.5.5 and KGStock 0.5.8 (user decision: always select the same set for comparability, 200SMA optional, boll*/atr all important; sync all three repos + version bump, commit+push).
>
> **v1.0.13**: **Argument fallback for the top-shareholders tool** — when `get_top_shareholders` receives an empty/placeholder/malformed ticker (real-world bad arguments from flash-class models: `ticker=""`, `ticker="x"`), it now auto-backfills the current analysis target code (injected from graph state, invisible to the model; HK/US tickers are still explicitly rejected, never silently swapped); `periods<=0` falls back to the default of 4 periods (previously clamped to 1, starving the institutional analyst's period-by-period national-team matching); after a repaired call fetches data successfully, the stale "tool returned failure" missing-data task left by the bad call is auto-resolved, so the report viewer no longer keeps a permanent error entry. Synced same-day with KGStock-TUI 3.6.5 and KGStock 0.5.9 (user decision: sync kgstock-tui/kgstock-pro, bump minor version in all 3 projects, commit/push).
>
> **v1.0.14**: **the News Analyst merged into the Sentiment Analyst + an empty-response retry guard for analysts** — (1) the News Analyst is removed and the Sentiment Analyst is renamed the "**News & Sentiment Analyst**", inheriting news bullish/bearish classification with impact ratings, a key-event timeline (at least 3 entries), the risk-event checklist and source weighting (CLS > Xinhua mainline > portals > forums); macro news flashes remain owned solely by the Policy Analyst — analysts 8 → **7**. (2) **Topics deduplicated by single ownership in the same round**: price/volume facts → Market; industry/concept membership and gains → Industry (`get_concept_blocks` moved from Sentiment); major-shareholder/institution holding-change details → Lock-up; the fundamentals holding-change risk item now cites the Lock-up report; industry supply-chain bargaining power cites the fundamentals net-occupation figure. (3) **Empty-response retry guard**: a degenerate analyst response (blank body and no tool calls) is retried with a reminder up to 2 times; once exhausted, a "[model degradation]" placeholder failure report is written and the pipeline keeps running (root cause: a local GGUF model returned only 10 reasoning tokens with an empty body and no tool calls, and the old code treated the empty string as a report, so the stage never finished). Synced same-day with KGStock-TUI 3.6.6 and KGStock 0.5.10 (user decision: "3 projects, version bump, commit/push"). **This repo has no pledge module, so the deduplication only cites the Lock-up monitor. Old checkpoints are incompatible with the new 7-node topology — unfinished runs must be restarted.**

```bash
cp .env.example .env
```

| Variable | Default | Description |
|------|------|------|
| `LLM_PROVIDER` | `openai` | Provider: openai / anthropic / deepseek / minimax / azure / ollama, etc. |
| `DEEP_THINK_LLM` / `QUICK_THINK_LLM` | — | Deep / quick tier model names |
| `LLM_TIMEOUT` | `1500` | Per-request timeout (seconds; raised from 1050 on 2026-12-26, in lockstep with KGStock-TUI) |
| `BACKEND_URL` | — | Optional proxy gateway URL |

The Web UI sidebar can also configure connection settings (analy is now single-model, shared with chat/feishu via `~/.kgstock-chat/llm_config.json`), stored locally.

## Usage

### analy Web UI

```bash
kgstockpro-analy
```

Pick the model and target stock (code or Chinese name) in the sidebar, tick module groups, and generate a full research report in one click; turns can be paused/aborted and resumed, and historical runs remain viewable.

### chat screening

```bash
kgstockpro-chat
```

Slash commands:

| Command | Description |
| --- | --- |
| `/help` | Show help |
| `/clear` | New session (old one auto-archived) |
| `/session [n\|keyword]` | List / load historical sessions |
| `/continue` | Resume the last interrupted turn |
| `/export md\|pdf` | Export the whole chat log |
| `/win [code or name]` | Price-band prediction (40 bands, limit-down → limit-up) |
| `/full <code or name>` | Comprehensive evaluation: full analy pipeline + debate decision (requires confirmation) |

### Feishu bridge

```bash
pip install -e ".[feishu]"
kgstockpro-feishu
```

Set `KGSTOCK_FS_APP_ID` / `KGSTOCK_FS_APP_SECRET` (a self-built Feishu app) and `KGSTOCK_FS_ALLOWED_OPEN_ID` in `.env` (empty = pairing mode). Opens the graphical monitor by default; `--no-gui` runs the headless CLI. Only one long connection per app is allowed.

### Legacy CLI & Docker

```bash
kgstockpro                   # interactive entry for data/analysis tools
docker compose up web        # Web UI (http://localhost:8501)
docker compose run --rm kgstock
```

## Project layout

```
KGStock-Pro/
├── kgstock/            # Data layer & multi-agent analysis framework
│   ├── dataflows/      #   A-share data vendors (direct HTTP/TCP)
│   ├── agents/         #   7 analysts + debate/risk/decision roles + quality gate
│   ├── graph/          #   LangGraph pipeline assembly & execution
│   └── llm_clients/    #   Multi-provider LLM clients
├── kgpro/              # Dedicated entry package for kgstockpro-* commands (isolates import shadowing by same-named editable installs)
├── web/                # analy Web UI (kgstockpro-analy)
├── chat/               # Conversational screening Agent (kgstockpro-chat)
│   └── bridge/         #   Feishu bridge (kgstockpro-feishu)
├── cli/                # Legacy CLI entry
├── .streamlit/         # Streamlit theme config
├── Dockerfile
└── docker-compose.yml
```

## Testing

This public edition ships without a test suite. If you add tests, follow the same policy as KGStock / KGCode: **run only the tests clearly relevant to the change** (pytest-testmon recommended, `addopts = --testmon`, which runs only tests affected by the change and instantly skips unrelated ones); **never run the full suite by default** — even a "full regression to confirm the baseline" runs only relevant tests; a full run happens only when explicitly requested (`--no-testmon`).

## License & attribution

Copyright 2026 Zhu Gang (zhugang12@gmail.com)

Licensed under the [Apache License 2.0](LICENSE). KGStock-Pro is a derivative
of [KGStock](https://github.com/ZhuGang12/KGStock), whose upstreams are
[TradingAgents-astock](https://github.com/simonlin1212/TradingAgents-astock)
and [TradingAgents](https://github.com/TauricResearch/TradingAgents) (both
Apache 2.0); see [NOTICE](NOTICE) for upstream attributions.

Outputs are for learning, research and demonstration only and do not
constitute investment advice; consult a licensed professional institution
before making investment decisions.
