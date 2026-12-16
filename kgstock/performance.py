
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from kgstock.agents.utils.rating import RATINGS_5_TIER

MIN_MEANINGFUL_SAMPLE = 20


def _parse_pct(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    text = str(value).strip().replace("%", "")
    try:
        return float(text) / 100.0
    except ValueError:
        return None


def _parse_holding_days(value) -> Optional[int]:
    if value is None:
        return None
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return int(digits) if digits else None


_RATING_DIRECTION = {
    "Buy": 1, "Overweight": 1,
    "Hold": 0,
    "Underweight": -1, "Sell": -1,
}


@dataclass
class DecisionRecord:

    date: str
    ticker: str
    rating: str
    raw_return: float
    alpha_return: Optional[float]
    holding_days: Optional[int]


@dataclass
class GroupStats:

    count: int = 0
    up_rate: Optional[float] = None
    outperform_rate: Optional[float] = None
    direction_accuracy: Optional[float] = None
    directional_count: int = 0
    avg_return: Optional[float] = None
    median_return: Optional[float] = None
    avg_alpha: Optional[float] = None
    best: Optional[float] = None
    worst: Optional[float] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "count": self.count,
            "up_rate": self.up_rate,
            "outperform_rate": self.outperform_rate,
            "direction_accuracy": self.direction_accuracy,
            "directional_count": self.directional_count,
            "avg_return": self.avg_return,
            "median_return": self.median_return,
            "avg_alpha": self.avg_alpha,
            "best": self.best,
            "worst": self.worst,
        }


def _stats(records: List[DecisionRecord]) -> GroupStats:
    if not records:
        return GroupStats()
    raws = [r.raw_return for r in records]
    alphas = [r.alpha_return for r in records if r.alpha_return is not None]

    directional = [
        r for r in records if _RATING_DIRECTION.get(r.rating, 0) != 0
    ]
    hits = sum(
        1 for r in directional
        if (r.alpha_return if r.alpha_return is not None else r.raw_return)
        * _RATING_DIRECTION[r.rating] > 0
    )

    return GroupStats(
        count=len(records),
        up_rate=sum(1 for v in raws if v > 0) / len(raws),
        outperform_rate=(
            sum(1 for v in alphas if v > 0) / len(alphas) if alphas else None
        ),
        direction_accuracy=(hits / len(directional) if directional else None),
        directional_count=len(directional),
        avg_return=statistics.fmean(raws),
        median_return=statistics.median(raws),
        avg_alpha=statistics.fmean(alphas) if alphas else None,
        best=max(raws),
        worst=min(raws),
    )


def load_records(entries: List[dict]) -> List[DecisionRecord]:
    records: List[DecisionRecord] = []
    for e in entries:
        if e.get("pending"):
            continue
        raw = _parse_pct(e.get("raw"))
        if raw is None:
            continue
        holding_days = _parse_holding_days(e.get("holding"))
        records.append(
            DecisionRecord(
                date=e.get("date", ""),
                ticker=e.get("ticker", ""),
                rating=e.get("rating", "") or "Unknown",
                raw_return=raw,
                alpha_return=_parse_pct(e.get("alpha")),
                holding_days=holding_days,
            )
        )
    return records


def rating_monotonicity(by_rating: Dict[str, GroupStats]) -> Optional[bool]:
    ordered = [by_rating.get(r) for r in RATINGS_5_TIER]
    if any(g is None or g.count == 0 or g.avg_alpha is None for g in ordered):
        return None
    values = [g.avg_alpha for g in ordered]
    return all(a >= b for a, b in zip(values, values[1:]))


def summarize(entries: List[dict]) -> Dict[str, Any]:
    total = len(entries)
    pending = sum(1 for e in entries if e.get("pending"))
    records = load_records(entries)

    by_rating: Dict[str, GroupStats] = {}
    for rating in RATINGS_5_TIER:
        by_rating[rating] = _stats([r for r in records if r.rating == rating])
    others = [r for r in records if r.rating not in RATINGS_5_TIER]
    if others:
        by_rating["Unknown"] = _stats(others)

    by_ticker: Dict[str, GroupStats] = {}
    for ticker in sorted({r.ticker for r in records}):
        by_ticker[ticker] = _stats([r for r in records if r.ticker == ticker])

    overall = _stats(records)
    holdings = [r.holding_days for r in records if r.holding_days]

    return {
        "total_decisions": total,
        "pending": pending,
        "resolved": len(records),
        "sample_is_meaningful": len(records) >= MIN_MEANINGFUL_SAMPLE,
        "direction_sample_is_meaningful": (
            overall.directional_count >= MIN_MEANINGFUL_SAMPLE
        ),
        "min_meaningful_sample": MIN_MEANINGFUL_SAMPLE,
        "avg_holding_days": statistics.fmean(holdings) if holdings else None,
        "overall": overall.as_dict(),
        "by_rating": {k: v.as_dict() for k, v in by_rating.items() if v.count},
        "by_ticker": {k: v.as_dict() for k, v in by_ticker.items()},
        "rating_monotonic": rating_monotonicity(by_rating),
        "date_range": (
            (min(r.date for r in records), max(r.date for r in records))
            if records else None
        ),
    }


def _pct(value: Optional[float], digits: int = 1) -> str:
    return "—" if value is None else f"{value:+.{digits}%}"


def _rate(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.1%}"


def format_report(summary: Dict[str, Any]) -> str:
    if summary["resolved"] == 0:
        return (
            f"暂无可统计的决策结果。\n"
            f"共 {summary['total_decisions']} 条决策记录，其中 {summary['pending']} 条"
            f"尚未结算。\n"
            f"结算发生在下一次分析同一只股票时（自动拉取真实行情回填收益），"
            f"或等持有期结束后重新跑一次该股票。"
        )

    lines: List[str] = ["# 决策绩效统计", ""]
    if summary["date_range"]:
        lines.append(f"区间：{summary['date_range'][0]} → {summary['date_range'][1]}")
    lines.append(
        f"决策 {summary['total_decisions']} 条 · 已结算 {summary['resolved']} 条 · "
        f"待结算 {summary['pending']} 条"
    )
    if summary["avg_holding_days"]:
        lines.append(f"平均持有 {summary['avg_holding_days']:.1f} 个交易日")

    if not summary["sample_is_meaningful"]:
        lines += [
            "",
            f"⚠️ 样本仅 {summary['resolved']} 条，少于 "
            f"{summary['min_meaningful_sample']} 条时下面的比率基本是噪音，"
            f"**不要据此判断这套流程有效或无效**。",
        ]
    elif not summary["direction_sample_is_meaningful"]:
        lines += [
            "",
            f"⚠️ 已结算 {summary['resolved']} 条，但其中**有方向的评级只有 "
            f"{summary['overall']['directional_count']} 条**（Hold 不计入方向判断）。"
            f"少于 {summary['min_meaningful_sample']} 条时「方向正确率」基本是噪音，"
            f"**不要据此判断这套流程准不准**；下面其余比率的样本量以已结算总数为准。",
        ]

    o = summary["overall"]
    lines += [
        "",
        "## 整体",
        f"- **方向正确率：{_rate(o['direction_accuracy'])}**"
        f"（{o['directional_count']} 条有方向的评级；看多要跑赢、看空要跑输才算对）",
        f"- 标的上涨占比：{_rate(o['up_rate'])}",
        f"- 跑赢沪深300占比：{_rate(o['outperform_rate'])}",
        f"- 平均收益：{_pct(o['avg_return'])}　中位数：{_pct(o['median_return'])}",
        f"- 平均 alpha：{_pct(o['avg_alpha'])}",
        f"- 最好：{_pct(o['best'])}　最差：{_pct(o['worst'])}",
        "",
        "> **只有「方向正确率」衡量判断准不准。** 下面两个比率描述的是标的怎么走，"
        "与评级方向无关：给出卖出评级后股价下跌是**判断正确**，但它不会计入"
        "「上涨占比」。Hold 不表态，不计入方向正确率。",
        "> A 股 beta 很强，跟着大盘涨不等于判断对，所以看 alpha 口径比看绝对收益更可靠。",
    ]

    if summary["by_rating"]:
        lines += ["", "## 按评级", "",
                  "| 评级 | 条数 | 方向正确率 | 上涨占比 | 跑赢占比 | 平均收益 | 平均alpha |",
                  "|---|---|---|---|---|---|---|"]
        for rating, g in summary["by_rating"].items():
            lines.append(
                f"| {rating} | {g['count']} | {_rate(g['direction_accuracy'])} | "
                f"{_rate(g['up_rate'])} | {_rate(g['outperform_rate'])} | "
                f"{_pct(g['avg_return'])} | {_pct(g['avg_alpha'])} |"
            )
        mono = summary["rating_monotonic"]
        if mono is True:
            lines += ["", "✅ 评级越看好，平均 alpha 越高——评级带有区分度。"]
        elif mono is False:
            lines += ["", "⚠️ 评级与实际 alpha **不单调**：更看好的评级并没有带来更高的超额收益。"]
        else:
            lines += ["", "（五档评级尚未各自积累到样本，暂不判断评级是否有区分度。）"]

    if summary["by_ticker"]:
        lines += ["", "## 按标的", "",
                  "| 代码 | 条数 | 方向正确率 | 平均收益 | 平均alpha |",
                  "|---|---|---|---|---|"]
        for ticker, g in summary["by_ticker"].items():
            lines.append(
                f"| {ticker} | {g['count']} | {_rate(g['direction_accuracy'])} | "
                f"{_pct(g['avg_return'])} | {_pct(g['avg_alpha'])} |"
            )

    lines += [
        "",
        "---",
        "⚠️ **这不是回测，也不是策略业绩。** 每条记录是「某天做出的判断在固定持有期后的"
        "表现」，持有窗口互相重叠、没有仓位管理、未计交易成本与冲击成本，样本也可能有"
        "选择偏差。它只用来观察这套分析流程自身的一致性，不构成任何投资建议。",
    ]
    return "\n".join(lines)
