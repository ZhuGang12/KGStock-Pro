"""/win 价格档预测核心。

对单只 A 股「今日剩余 / 下一交易日」期末价格做 40 档等宽概率预测：
区间 [跌停价, 涨停价] 等宽 40 分，±2σ 恰为涨跌停全幅，
σ ∝ √当日剩余交易分钟。输出固定结构的 markdown（标题行、事实行、
40 行档位表、三条尾部注记），日历降级告警原样透传到顶部。

口径要点：

- 目标日=今日剩余（交易日且剩余>0 且 now<15:00，μ=现价、现价≤0 退回昨收，
  r=剩余/240）；否则下一交易日（μ=最后交易日收盘价，r=1）。集合竞价开始前
  （9:15 前）行情快照仍是上一交易日收盘时点，与下一交易日分支共用同一换算。
- 非交易时段涨跌停不直取接口值，按 μ×上一交易日涨跌幅比例（自动贴
  5%/10%/20%/30% 分档，Decimal 半进位到分）重算；比例非标准时保留接口值。
- compute_ladder：等宽 40 档，高斯权重 w_i=exp(-((center_i-mu)/sigma)^2/2)，
  先全表归一化再逐档 round(2)，残差按 0.01 粒度摊给高概率档保证合计=100.00。
- 档位表按价格由高到低排列（档位 1=涨停侧，★=参照价所在档）；方向概率数字前
  加 ↑/↓ 箭头标明整档相对参照价的方向。
"""

from __future__ import annotations

import math
from datetime import datetime, time as dtime
from decimal import ROUND_HALF_UP, Decimal

import pytz

from kgstock import trading_calendar as tc
from kgstock.dataflows import a_stock

_BEIJING_TZ = pytz.timezone("Asia/Shanghai")
_FULL_DAY_MINUTES = 240
_BANDS = 40
_CLOSE_TIME = dtime(15, 0)
_AUCTION_OPEN = dtime(9, 15)

_ARROW_ABOVE = "↑"
_ARROW_BELOW = "↓"
_ARROW_GAP = "  "

_NOTE_DIR_TMPL = (
    "注：档位按价格由高到低排列（★=参照价所在档，该档不设箭头）。方向概率口径——以{ref_label} {ref:.2f} 为参照："
    "整档都高于参照价的档位，方向概率=该档及所有更高价档概率合（期末价不低于该档下限的累计概率），"
    "数字前标↑；整档都低于参照价的档位，方向概率=该档及所有更低价档概率合（期末价不高于该档上限的累计概率），"
    "数字前标↓；参照价落在区间内的档位，方向概率=该档自身概率"
)
_NOTE_MODEL = "注：本表为近似模型（对数收益正态、σ∝√剩余时间），非投资建议"
_NOTE_LIMITS = "注：涨跌停幅度按交易所报价直取，ST/新股无涨跌幅限制时以接口值为准"
_NOTE_RECALC = (
    "注：报价快照属上一交易日，昨收/涨跌停已换算为目标日口径——"
    "昨收=最近交易日收盘价（即下一交易日的昨收），"
    "涨跌停=昨收×上一交易日涨跌幅比例四舍五入到分"
)
_NOTE_REL_TMPL = "注：「相对现价」列=该档中枢价相对{ref_label} {ref:.2f} 的比率，正值高于参照价、负值低于参照价"


def _fmt_price(x: float) -> str:
    """价格显示：3 位小数起（档宽可细于 0.01），去掉多余的末位 0、最少保 2 位。"""
    s = f"{x:.3f}"
    if s.endswith("0"):
        s = s[:-1]
    return s


def compute_ladder(limit_down: float, limit_up: float, mu: float, sigma: float) -> list[dict]:
    """40 档等宽概率表（**按价格升序**，渲染层负责倒序展示）：
    """
    if not limit_up > limit_down:
        raise ValueError(f"要求 limit_up > limit_down，实得 limit_up={limit_up}, limit_down={limit_down}")
    if not sigma > 0 or not math.isfinite(sigma):
        raise ValueError(f"sigma 必须为正的有限值，实得 {sigma}")

    width = (limit_up - limit_down) / _BANDS
    centers = [limit_down + (i + 0.5) * width for i in range(_BANDS)]
    weights = [math.exp(-0.5 * ((c - mu) / sigma) ** 2) for c in centers]
    total = math.fsum(weights)
    if not total > 0:
        raise ValueError("权重全部下溢为 0：mu 距区间过远或 sigma 过小，无法归一化")

    probs = [round(w / total * 100.0, 2) for w in weights]
    residual_cents = round((100.0 - math.fsum(probs)) * 100)
    if residual_cents:
        order = sorted(range(_BANDS), key=lambda i: (-probs[i], i))
        step = 0.01 if residual_cents > 0 else -0.01
        for i in order[: abs(residual_cents)]:
            probs[i] = round(probs[i] + step, 2)
    rels = [_band_rel(mu, limit_down + i * width, limit_down + (i + 1) * width, i)
            for i in range(_BANDS)]
    dirs = _direction_probs(rels, probs)
    return [
        {"center": c, "prob_pct": p, "dir_prob_pct": d, "rel": r}
        for c, p, d, r in zip(centers, probs, dirs, rels)
    ]


_LIMIT_RATIO_BANDS = (0.05, 0.10, 0.20, 0.30)
_LIMIT_RATIO_TOL = 0.02


def _snap_limit_ratio(value: float) -> float | None:
    """把报价隐含的涨跌停比例贴到交易所分档；贴不上（差>0.02）返回 None。"""
    best = min(_LIMIT_RATIO_BANDS, key=lambda b: abs(b - value))
    return best if abs(best - value) <= _LIMIT_RATIO_TOL else None


def _mul_round_half_up(base: float, ratio: float, up: bool) -> float:
    """base×(1±ratio) 四舍五入到分（Decimal 半进位，避开 float round 的银行家舍入）。"""
    factor = Decimal(1) + (Decimal(str(ratio)) if up else -Decimal(str(ratio)))
    return float((Decimal(str(base)) * factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _next_day_limits(mu: float, last_close: float, limit_up: float, limit_down: float):
    """目标日口径的涨跌停：μ×上一交易日涨跌幅比例重算，返回 (涨停, 跌停, 是否已换算)。

    适用于报价快照属上一交易日收盘时点的两种目标日：
    「下一交易日」（非交易日/盘后）与「今日剩余」但开盘前（pre_open）。

    μ==last_close（平盘/僵尸价退回）时基准未变不重算；比例贴不上交易所分档、或结果
    非法时保留接口值（recomputed=False，由 _NOTE_LIMITS「以接口值为准」口径兜底）。
    """
    if not (last_close > 0) or mu <= 0 or mu == last_close:
        return limit_up, limit_down, False
    r_up = _snap_limit_ratio(limit_up / last_close - 1.0)
    r_dn = _snap_limit_ratio(1.0 - limit_down / last_close)
    if r_up is None or r_dn is None:
        return limit_up, limit_down, False
    lu = _mul_round_half_up(mu, r_up, up=True)
    ld = _mul_round_half_up(mu, r_dn, up=False)
    if not (lu > ld > 0):
        return limit_up, limit_down, False
    return lu, ld, True


def _band_rel(mu: float, lo: float, hi: float, i: int) -> str:
    """档与参照价的位置关系："above"（整档高于 mu）/"below"（整档低于 mu）/"at"（mu 落在档内）。

    方向概率累计与表格箭头/★ 标记共用同一口径。
    """
    if mu < lo:
        return "above"
    if mu > hi or (mu == hi and i != _BANDS - 1):
        return "below"
    return "at"


def _direction_probs(rels: list[str], probs: list[float]) -> list[float]:
    """各档方向概率（%）：以 mu（现价，非交易时段为昨收）为参照的**同向累计**概率。

    rel="above" → Σ prob[j], j≥i；rel="below" → Σ prob[j], j≤i；rel="at" → 该档自身
    概率。入参 probs 为**已摊残差**的显示值，故方向概率与表内概率逐行自洽
    （不会出现「合计对不上」）。
    """
    out: list[float] = []
    for i, rel in enumerate(rels):
        if rel == "above":
            s = math.fsum(probs[i:])
        elif rel == "below":
            s = math.fsum(probs[: i + 1])
        else:
            s = probs[i]
        out.append(round(s, 2))
    return out


def win_prediction(ticker: str, now_cn: datetime | None = None) -> str:
    """单票 40 档价格分布预测 markdown。now_cn 仅测试注入用，缺省 beijing_now()。"""
    now = now_cn if now_cn is not None else tc.beijing_now()
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError("now_cn 必须是 tz-aware 的北京时间 datetime，不接受 naive 时间")
    now = now.astimezone(_BEIJING_TZ)

    code = a_stock._normalize_ticker(ticker)
    quote = a_stock._tencent_quote([code]).get(code) or {}
    price = float(quote.get("price", 0) or 0)
    last_close = float(quote.get("last_close", 0) or 0)
    limit_up = float(quote.get("limit_up", 0) or 0)
    limit_down = float(quote.get("limit_down", 0) or 0)
    name = quote.get("name") or code

    if not (last_close > 0 and limit_up > limit_down > 0):
        return (
            f"[数据不可用] {name}({code}) 报价异常（现价={price}, 昨收={last_close}, "
            f"涨停={limit_up}, 跌停={limit_down}），可能为停牌/退市/僵尸报价，无法预测。"
        )

    warnings: dict[str, None] = {}
    is_td, warning = tc.is_trading_day(now.date())
    if warning:
        warnings[warning] = None

    remaining = 0
    if is_td and now.time() < _CLOSE_TIME:
        remaining = tc.remaining_trading_minutes(now)
    pre_open = is_td and now.time() < _AUCTION_OPEN
    last_close_display = last_close
    limits_recomputed = False
    if is_td and remaining > 0 and now.time() < _CLOSE_TIME and not pre_open:
        target_label = "今日剩余"
        mu = price if price > 0 else last_close
        ref_label = "现价" if price > 0 else "昨收"
        r = remaining / _FULL_DAY_MINUTES
        sigma_note = f"剩余 {remaining}/{_FULL_DAY_MINUTES} 分钟 → r={r:g}"
    else:
        if pre_open:
            target_label = "今日剩余"
        else:
            next_day, warning = tc.next_trading_day(now.date())
            if warning:
                warnings[warning] = None
            target_label = f"下一交易日 {next_day.isoformat()}"
        mu = price if (price > 0 and limit_down <= price <= limit_up) else last_close
        ref_label = "现价" if (pre_open and price > 0 and mu == price) else "昨收"
        r = 1.0
        sigma_note = "开盘前全天 → r=1" if pre_open else "下一交易日全天 → r=1"
        limit_up, limit_down, limits_recomputed = _next_day_limits(
            mu, last_close, limit_up, limit_down
        )
        last_close_display = mu

    sigma_full = (limit_up - limit_down) / 4.0
    sigma = sigma_full * math.sqrt(r)
    ladder = compute_ladder(limit_down, limit_up, mu, sigma)

    width = (limit_up - limit_down) / _BANDS
    lines: list[str] = []
    for w in warnings:
        lines.append(f"> ⚠️ {w}")
    lines.append(f"## {name}({code}) 价格档预测 —— 目标：{target_label}")
    lines.append("")
    lines.append(
        f"- 现价：{price:.2f} ｜ 昨收：{last_close_display:.2f} ｜ "
        f"涨停价：{limit_up:.2f} ｜ 跌停价：{limit_down:.2f}"
    )
    if limits_recomputed:
        lines.append(f"- {_NOTE_RECALC}")
    lines.append(
        f"- σ 口径：σ_full=(涨停价-跌停价)/4={sigma_full:g}，{sigma_note}，"
        f"σ=σ_full×√r={sigma:g}"
    )
    lines.append("")
    lines.append("| 档位 | 价格区间 | 中枢价 | 概率 | 方向概率 | 相对现价 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for disp_i in range(_BANDS):
        i = _BANDS - 1 - disp_i
        band = ladder[i]
        lo = limit_down + i * width
        hi = lo + width
        interval = f"{_fmt_price(lo)} ~ {_fmt_price(hi)}"
        rel = band["rel"]
        label = f"★{disp_i + 1}" if rel == "at" else str(disp_i + 1)
        arrow = _ARROW_ABOVE if rel == "above" else (_ARROW_BELOW if rel == "below" else "")
        prefix = f"{arrow}{_ARROW_GAP}" if arrow else ""
        rel_pct = (band["center"] - mu) / mu * 100.0
        lines.append(
            f"| {label} | {interval} | {_fmt_price(band['center'])} | {band['prob_pct']:.2f}% "
            f"| {prefix}{band['dir_prob_pct']:.2f}% | {rel_pct:+.2f}% |"
        )
    lines.append("")
    lines.append(_NOTE_DIR_TMPL.format(ref_label=ref_label, ref=mu))
    lines.append(_NOTE_REL_TMPL.format(ref_label=ref_label, ref=mu))
    lines.append(_NOTE_MODEL)
    lines.append(_NOTE_LIMITS)
    return "\n".join(lines) + "\n"
