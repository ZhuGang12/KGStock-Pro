# -*- coding: utf-8 -*-
from __future__ import annotations

import json as _json
import re as _re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

import pandas as pd
import requests as _requests

from kgstock.dataflows import a_stock as a
from kgstock.trading_calendar import is_trading_day

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"}
_ZT_URL = "https://push2ex.eastmoney.com/getTopicZTPool"
_ZT_UT = "7eea3edcaed734bea9cbfc24409ed989"
_SINA_URL = "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
_MAX_POOL_PAGE = 500
_MAX_WORKERS = 8
_ZT_SORTS = ("fbt:asc", "fbt:desc", "zdp:asc", "lbc:asc", "fund:asc", "amount:asc")
_ZT_ATTEMPTS = 12



def recent_trading_days(end_date: str | date | None = None, window: int = 10) -> list[str]:
    if window <= 0:
        raise ValueError("window 必须为正整数")
    end = _to_date(end_date) if end_date is not None else a._market_today()
    out: list[str] = []
    cur = end
    for _ in range(max(window * 3, 30)):
        ok, _warning = is_trading_day(cur)
        if ok:
            out.append(cur.strftime("%Y%m%d"))
            if len(out) >= window:
                break
        cur -= timedelta(days=1)
    if len(out) < window:
        raise RuntimeError(f"未能推出 {window} 个交易日（截至 {end}），仅得 {len(out)}")
    return out[::-1]


def _to_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10].replace("/", "-"), "%Y-%m-%d").date()



def get_limit_up_pool(trade_date: str) -> pd.DataFrame:
    ds = str(trade_date).replace("-", "")[:8]
    cache = _zt_cache_path(ds)
    if cache.is_file():
        try:
            cached = pd.read_json(cache, orient="records", dtype={"code": str})
            if not cached.empty:
                return cached
        except Exception:
            pass
    rows: list[dict] = []
    page = 0
    tc = 0
    while True:
        pool: list[dict] = []
        for attempt in range(_ZT_ATTEMPTS):
            params = {"ut": _ZT_UT, "dpt": "wz.ztzt", "Pageindex": str(page),
                      "pagesize": str(_MAX_POOL_PAGE),
                      "sort": _ZT_SORTS[attempt % len(_ZT_SORTS)], "date": ds}
            r = a._em_get(_ZT_URL, params=params, headers=_UA, timeout=20)
            d = r.json() or {}
            if d.get("rc") not in (None, 0):
                raise RuntimeError(f"涨停池 {ds} 返回 rc={d.get('rc')} message={d.get('message')!r}")
            data = d.get("data") or {}
            tc = int(data.get("tc") or 0)
            if tc > _MAX_POOL_PAGE:
                raise RuntimeError(f"涨停池 {ds} 共 {tc} 只 > 单页上限 {_MAX_POOL_PAGE}，需扩页口径")
            seen = {str(x.get("c") or "") for x in pool}
            for it in data.get("pool") or []:
                c = str(it.get("c") or "")
                if c and c not in seen:
                    pool.append(it)
                    seen.add(c)
            if len(pool) >= tc:
                break
            time.sleep(0.2)
        if len(pool) < tc:
            raise RuntimeError(
                f"涨停池 {ds} 不完整（{len(pool)}/{tc}，轮换 {_ZT_ATTEMPTS} 次仍缺），拒绝当作全量使用"
            )
        for it in pool:
            code = str(it.get("c") or "")
            if not code:
                continue
            zttj = it.get("zttj") or {}
            rows.append({"code": code, "name": str(it.get("n") or ""),
                         "pct": float(it.get("zdp") or 0), "amount": float(it.get("amount") or 0),
                         "lbc": int(it.get("lbc") or 0), "hybk": str(it.get("hybk") or ""),
                         "zttj_days": int(zttj.get("days") or 0), "zttj_ct": int(zttj.get("ct") or 0)})
        if len(rows) >= tc or not pool:
            break
        page += 1
    frame = pd.DataFrame(rows, columns=["code", "name", "pct", "amount", "lbc", "hybk",
                                       "zttj_days", "zttj_ct"])
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(frame.to_json(orient="records", force_ascii=False), encoding="utf-8")
    except Exception as exc:
        a.logger.warning("涨停池缓存写入失败 %s: %r", ds, exc)
    return frame


def _zt_cache_path(ds: str) -> Path:
    return Path(a._market_cache_dir()) / f"ztpool_{ds}.json"


def get_limit_up_pool_window(trade_dates: Iterable[str]) -> pd.DataFrame:
    cand: dict[str, dict] = {}
    for ds in trade_dates:
        pool = get_limit_up_pool(ds)
        norm = str(ds).replace("-", "")[:8]
        for row in pool.to_dict("records"):
            code = row["code"]
            e = cand.setdefault(code, {"code": code, "name": row["name"],
                                      "zt_dates": [], "zt_pcts": []})
            if norm not in e["zt_dates"]:
                e["zt_dates"].append(norm)
                e["zt_pcts"].append(round(row["pct"], 2))
    out = [{"code": e["code"], "name": e["name"],
            "zt_dates": "、".join(e["zt_dates"]), "zt_times": len(e["zt_dates"]),
            "zt_pcts": "、".join(str(p) for p in e["zt_pcts"])}
           for e in cand.values()]
    return pd.DataFrame(out, columns=["code", "name", "zt_dates", "zt_times", "zt_pcts"])



def get_sina_daily_closes(code: str, datalen: int = 60, retries: int = 3) -> list[dict]:
    code = a._normalize_ticker(code)
    prefix = a._get_prefix(code)
    params = {"symbol": f"{prefix}{code}", "scale": "240", "ma": "no", "datalen": str(datalen)}
    last_exc = None
    for attempt in range(max(1, retries)):
        try:
            r = _requests.get(_SINA_URL, params=params, headers=_UA, timeout=15)
            r.raise_for_status()
            txt = r.text.strip()
            if not txt or txt == "null":
                return []
            data = _json.loads(txt)
            if not isinstance(data, list):
                return []
            return [{"date": str(it["day"])[:10].replace("-", ""), "close": float(it["close"]),
                     "volume": float(it.get("volume") or 0)}
                    for it in data if it.get("day") and it.get("close")]
        except Exception as exc:
            last_exc = exc
            time.sleep(0.4 * (attempt + 1))
    a.logger.warning("新浪日K取数失败 %s: %r", code, last_exc)
    return []


def get_sina_daily_closes_batch(codes: Iterable[str], datalen: int = 60,
                                max_workers: int = _MAX_WORKERS) -> dict[str, list[dict]]:
    uniq = list(dict.fromkeys(a._normalize_ticker(str(c)) for c in codes))
    out: dict[str, list[dict]] = {}
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as ex:
        futs = {ex.submit(get_sina_daily_closes, c, datalen): c for c in uniq}
        for fut in as_completed(futs):
            out[futs[fut]] = fut.result()
    return out



def limit_up_ratio(code: str, name: str = "") -> float:
    code = str(code)
    if "ST" in str(name or "").upper():
        return 0.05
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if a._get_prefix(code) == "bj":
        return 0.30
    return 0.10


def limit_up_price(prev_close: float, ratio: float) -> float:
    return round(float(prev_close) * (1 + float(ratio)) + 1e-9, 2)


def find_limit_up_days(closes: list[dict], ratio: float, window: int = 10,
                       tolerance: float = 0.005) -> list[dict]:
    if len(closes) < 2:
        return []
    start = max(1, len(closes) - int(window))
    out = []
    for i in range(start, len(closes)):
        prev, cur = closes[i - 1]["close"], closes[i]["close"]
        if not prev:
            continue
        limit = limit_up_price(prev, ratio)
        if cur >= limit - tolerance:
            out.append({"date": closes[i]["date"], "close": cur, "limit": limit,
                        "pct": round((cur / prev - 1) * 100, 2)})
    return out


def moving_averages(closes: list[dict], windows: tuple[int, ...] = (5, 10, 20)) -> dict[int, float]:
    vals = [float(k["close"]) for k in closes]
    return {w: (sum(vals[-w:]) / w if len(vals) >= w else float("nan")) for w in windows}


def is_ma_bull(closes: list[dict], windows: tuple[int, ...] = (5, 10, 20)) -> bool:
    ma = moving_averages(closes, windows)
    vals = [ma[w] for w in windows]
    return all(v == v and vals[i] > vals[i + 1] for i, v in enumerate(vals[:-1])) if len(vals) > 1 \
        else bool(vals and vals[0] == vals[0])



def board_of(code: str) -> str:
    c = str(code or "").zfill(6)
    if c.startswith(("688", "689")):
        return "科创板"
    if c.startswith(("300", "301")):
        return "创业板"
    if c.startswith(("43", "83", "87", "92")) or a._get_prefix(c) == "bj":
        return "北交所"
    if c.startswith(("60", "000", "001", "002", "003")):
        return "主板"
    return "其他"


def volume_trend(closes: list[dict], window: int = 10, min_growth: float = 1.1) -> dict | None:
    vals = [float(k.get("volume") or 0) for k in closes[-int(window):]] if window > 0 else []
    if len(vals) < max(4, int(window)) or any(v <= 0 for v in vals):
        return None
    half = len(vals) // 2
    first = sum(vals[:half]) / half
    last = sum(vals[half:]) / (len(vals) - half)
    n = len(vals)
    mean_x = (n - 1) / 2
    mean_y = sum(vals) / n
    denom = sum((i - mean_x) ** 2 for i in range(n))
    slope = sum((i - mean_x) * (v - mean_y) for i, v in enumerate(vals)) / denom
    return {"vol_first_avg": first, "vol_last_avg": last,
            "vol_growth": last / first, "vol_slope": slope,
            "vol_expanding": bool(slope > 0 and last >= first * float(min_growth))}


def is_volume_expanding(closes: list[dict], window: int = 10, min_growth: float = 1.1) -> bool:
    res = volume_trend(closes, window, min_growth)
    return bool(res and res["vol_expanding"])


_INDICATOR_RENAMES = {"kdjk": "kdj_k", "kdjd": "kdj_d"}


def compute_market_indicators(codes: Iterable[str], indicators: Iterable[str],
                              end_date: str | date | None = None,
                              max_workers: int = _MAX_WORKERS) -> dict:
    from stockstats import wrap

    uniq_codes = list(dict.fromkeys(a._normalize_ticker(str(c)) for c in codes))
    wanted = [str(i).strip().lower() for i in indicators if str(i).strip()]
    if not wanted:
        raise ValueError("indicators 不能为空")
    if any(not _re.fullmatch(r"[a-z][a-z0-9_]*", i) for i in wanted):
        raise ValueError(f"indicators 含非法标识符: {wanted}")
    end_str = _to_date(end_date).strftime("%Y-%m-%d") if end_date is not None \
        else str(a._market_today())[:10]

    def _one(code: str) -> dict | None:
        try:
            data = a._load_ohlcv_astock(code, end_str)
            if data is None or data.empty:
                return None
            df = wrap(data.copy())
            row: dict = {"code": code}
            for ind in wanted:
                series = df[ind]
                v = series.iloc[-1]
                row[_INDICATOR_RENAMES.get(ind, ind)] = None if pd.isna(v) else float(v)
            if {"kdjk", "kdjd"} & set(wanted):
                k, d = df["kdjk"], df["kdjd"]
                kv, dv = k.iloc[-1], d.iloc[-1]
                row["kdj_j"] = None if pd.isna(kv) or pd.isna(dv) else float(3 * kv - 2 * dv)
                row["kdj_golden"] = bool(
                    len(k) >= 2 and k.iloc[-2] <= d.iloc[-2] and kv > dv
                )
            if {"macd", "macds"} & set(wanted):
                m, s = df["macd"], df["macds"]
                mv, sv = m.iloc[-1], s.iloc[-1]
                cross = len(m) >= 2 and not pd.isna(m.iloc[-2]) and not pd.isna(s.iloc[-2])
                row["macd_golden"] = bool(cross and m.iloc[-2] <= s.iloc[-2] and mv > sv)
                row["macd_dead"] = bool(cross and m.iloc[-2] >= s.iloc[-2] and mv < sv)
                row["macd_above_zero"] = bool(not pd.isna(mv) and mv > 0)
            dates = pd.to_datetime(data["Date"])
            row["last_date"] = dates.iloc[-1].strftime("%Y-%m-%d")
            return row
        except Exception as exc:
            a.logger.warning("指标计算失败 %s: %r", code, exc)
            return None

    rows: list[dict] = []
    failed = 0
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as ex:
        futs = {ex.submit(_one, c): c for c in uniq_codes}
        for fut in as_completed(futs):
            r = fut.result()
            if r is None:
                failed += 1
            else:
                rows.append(r)
    frame = pd.DataFrame(rows)
    if not frame.empty:
        frame = frame.sort_values("code").reset_index(drop=True)
    base_dates = set(frame["last_date"]) if not frame.empty else set()
    notes = [
        "指标口径与单票 get_indicators 相同（stockstats 默认参数：MACD 12/26/9、RSI 14、KDJ 9,3,3）；"
        "rsi_6/rsi_12/rsi_24 为对应窗口 RSI",
        "派生列：macd_golden=当日 DIF 上穿 DEA（金叉）、macd_dead=下穿（死叉）、"
        "macd_above_zero=DIF>0、kdj_golden=当日 K 上穿 D、kdj_j=3K-2D",
        "数据源=新浪/mootdx 日K（当日磁盘缓存），指标值为基准日最近一个交易日收盘口径",
    ]
    if failed:
        notes.append(f"{failed} 只取数/计算失败，未纳入结果")
    if len(base_dates) > 1:
        notes.append(f"各股基准日不一致: {sorted(base_dates)}（可能含停牌/新股）")
    return {"frame": frame, "analyzed": len(rows), "failed": failed,
            "base_date": max(base_dates) if base_dates else "", "notes": notes}


def screen_ma_bull_with_limit_up(window: int = 10, end_date: str | date | None = None,
                                 ma_windows: tuple[int, ...] = (5, 10, 20),
                                 max_workers: int = _MAX_WORKERS,
                                 force_refresh_snapshot: bool = False,
                                  volume_expanding: bool = False,
                                  vol_window: int = 10,
                                  vol_min_growth: float = 1.1) -> dict:
    days = recent_trading_days(end_date, window)
    pool = get_limit_up_pool_window(days)
    pool_counts = {ds: int((pool["zt_dates"].str.contains(ds, regex=False)).sum()) for ds in days}
    cand_map: dict[str, dict] = {}
    for row in pool.to_dict("records"):
        cand_map[row["code"]] = {"code": row["code"], "name": row["name"],
                                "dates": str(row["zt_dates"]).split("、"),
                                "pcts": [float(x) for x in str(row["zt_pcts"]).split("、") if x]}
    codes = sorted(cand_map)
    kl = get_sina_daily_closes_batch(codes, datalen=max(60, max(ma_windows) + window + 30),
                                     max_workers=max_workers)
    snap = a.get_market_snapshot(force_refresh=force_refresh_snapshot)
    snap = snap.copy()
    snap["code"] = snap["code"].astype(str)
    name_map = dict(zip(snap["code"], snap["name"].astype(str)))
    ma_cols = [f"ma{w}" for w in ma_windows]
    rows: list[dict] = []
    failed = 0
    analyzed = 0
    base_dates: set[str] = set()
    for code in codes:
        closes = kl.get(code) or []
        if not closes:
            failed += 1
            continue
        analyzed += 1
        base_dates.add(closes[-1]["date"])
        if len(closes) < max(ma_windows) + 1:
            continue
        if not is_ma_bull(closes, ma_windows):
            continue
        name = name_map.get(code, cand_map[code]["name"])
        hits = find_limit_up_days(closes, limit_up_ratio(code, name), window)
        if not hits:
            continue
        vt = volume_trend(closes, vol_window, vol_min_growth) if volume_expanding else None
        if volume_expanding and not (vt and vt["vol_expanding"]):
            continue
        ma = moving_averages(closes, ma_windows)
        row = {"code": code, "name": name, "board": board_of(code), "close": closes[-1]["close"],
               "last_date": closes[-1]["date"],
               "zt_dates": "、".join(h["date"] for h in hits), "zt_times": len(hits),
               "zt_pcts": "、".join(str(h["pct"]) for h in hits)}
        for w, col in zip(ma_windows, ma_cols):
            row[col] = ma[w]
        if vt:
            row.update({k: v for k, v in vt.items() if k != "vol_expanding"})
        rows.append(row)
    frame = pd.DataFrame(rows)
    if frame.empty:
        vol_cols = ["vol_first_avg", "vol_last_avg", "vol_growth", "vol_slope"] if volume_expanding else []
        frame = pd.DataFrame(columns=["code", "name", "board", "close", "last_date", "zt_dates",
                                      "zt_times", "zt_pcts", *ma_cols, *vol_cols,
                                      "industry", "price", "pct_chg"])
    else:
        frame = frame.merge(snap[["code", "industry", "price", "pct_chg"]], on="code", how="left")
        frame = frame.sort_values("code").reset_index(drop=True)
    notes = ["涨停＝东财涨停池逐日全量 + 新浪不复权日K收盘价达涨停价交叉判定；"
             "ST 5%/创业板·科创板 20%/北交所 30%/其它 10%",
             f"多头排列＝基准日不复权收盘价 {'>'.join(ma_cols)} 简单移动均线严格递减",
             "board 由 6 位代码前缀派生（科创板 688/689、创业板 300/301、北交所 43/83/87/92、主板 60/000/001/002/003）",
             "候选只来自涨停池窗口，若东财涨停池当日口径与交易所不符会漏该股，须以 notes 为准"]
    if volume_expanding:
        notes.append(f"量能逐步放大＝新浪日K成交量最近 {vol_window} 个交易日线性斜率为正，"
                     f"且后半段均量 ≥ 前半段均量×{vol_min_growth:g}；"
                     "vol_first_avg/vol_last_avg 单位为股，vol_slope 为每日平均增量")
    if failed:
        notes.append(f"{failed} 只候选日K取数失败，未参与计算")
    if len(base_dates) > 1:
        notes.append(f"候选日K基准日不一致: {sorted(base_dates)}（可能含停牌/新股）")
    return {"frame": frame, "days": days, "pool_counts": pool_counts, "candidates": len(codes),
            "analyzed": analyzed, "failed": failed, "snapshot_rows": len(snap),
            "base_date": max(base_dates) if base_dates else "", "notes": notes}
