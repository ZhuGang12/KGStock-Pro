# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import re as _re
from typing import Annotated

import pandas as pd
from langchain_core.tools import tool

from chat.analyst_tools import run_analysts
from chat.export import is_remote_turn, save_markdown
from chat.file_tools import edit_file, list_files, read_file, search_files, write_file
from chat.session import get_current_session
from kgstock import win_prediction as _win_core
from kgstock.dataflows import a_stock, interface
from kgstock.dataflows import screen as _screen

_BASE_FRAME_CACHE: dict = {}

COLUMN_HELP = (
    "可用字段: code,name,board(板块:主板/创业板/科创板/北交所,代码前缀派生),"
    "price,pct_chg,pe_ttm,pb,turnover(换手率%),mcap_yi(总市值亿),float_mcap_yi,"
    "industry,nature(企业性质·近似口径),"
    "lockup_date(下次解禁日),lift_cap_yi(解禁市值亿),lockup_type,"
    "close(基准日收盘),ma5,ma10,ma20,zt_dates(10日内涨停日),zt_times(涨停次数),"
    "zt_pcts,last_date(基准日),"
    "vol_first_avg(量能前半段均量/股),vol_last_avg(量能后半段均量/股),"
    "vol_growth(后段/前段倍数),vol_slope(量能线性斜率),"
    "macd,macds,macdh,rsi,rsi_6,rsi_12,rsi_24,kdj_k,kdj_d,kdj_j,"
    "boll,boll_ub,boll_lb,atr,vwma,mfi,close_50_sma,close_200_sma,close_10_ema,"
    "macd_golden(MACD金叉),macd_dead(MACD死叉),macd_above_zero(DIF>0),kdj_golden(KDJ金叉)"
    "（指标列需先经 screen_indicators 计算并入会话）"
)

_FIELD_ALIASES = {
    "市值": "mcap_yi", "总市值": "mcap_yi", "流通市值": "float_mcap_yi",
    "价格": "price", "现价": "price", "股价": "price",
    "涨跌幅": "pct_chg", "涨幅": "pct_chg",
    "市盈率": "pe_ttm", "pe": "pe_ttm", "PE": "pe_ttm", "市盈率TTM": "pe_ttm",
    "市净率": "pb", "PB": "pb", "行业": "industry",
    "换手率": "turnover", "换手": "turnover", "turnover_rate": "turnover",
    "性质": "nature", "企业性质": "nature",
    "解禁日期": "lockup_date", "下次解禁日": "lockup_date", "解禁市值": "lift_cap_yi",
    "代码": "code", "名称": "name", "板块": "board", "上市板": "board", "市场板块": "board",
    "5日线": "ma5", "5日均线": "ma5", "10日线": "ma10", "10日均线": "ma10",
    "20日线": "ma20", "20日均线": "ma20", "均线": "ma5",
    "涨停日": "zt_dates", "涨停日期": "zt_dates", "涨停次数": "zt_times",
    "收盘": "close", "收盘价": "close",
    "量能": "vol_growth", "量能倍数": "vol_growth",
    "量能斜率": "vol_slope", "前段均量": "vol_first_avg", "后段均量": "vol_last_avg",
    "MACD": "macd", "DIF": "macd", "dif": "macd", "DEA": "macds", "dea": "macds",
    "MACD信号线": "macds", "MACD柱": "macdh", "红绿柱": "macdh",
    "MACD金叉": "macd_golden", "金叉": "macd_golden", "MACD死叉": "macd_dead", "死叉": "macd_dead",
    "RSI": "rsi", "RSI6": "rsi_6", "RSI12": "rsi_12", "RSI24": "rsi_24",
    "KDJ": "kdj_k", "K值": "kdj_k", "D值": "kdj_d", "J值": "kdj_j",
    "KDJ金叉": "kdj_golden",
    "布林中轨": "boll", "布林上轨": "boll_ub", "布林下轨": "boll_lb",
    "BOLL": "boll", "ATR": "atr", "MFI": "mfi", "VWMA": "vwma",
    "50日均线": "close_50_sma", "200日均线": "close_200_sma", "10日EMA": "close_10_ema",
}

_INDICATOR_NUMERIC_FIELDS = {
    "macd", "macds", "macdh", "rsi", "rsi_6", "rsi_12", "rsi_24",
    "kdj_k", "kdj_d", "kdj_j", "boll", "boll_ub", "boll_lb",
    "atr", "vwma", "mfi", "close_50_sma", "close_200_sma", "close_10_ema",
}
_INDICATOR_BOOL_FIELDS = {"macd_golden", "macd_dead", "macd_above_zero", "kdj_golden"}
_INDICATOR_FIELDS = _INDICATOR_NUMERIC_FIELDS | _INDICATOR_BOOL_FIELDS

_NUMERIC_FIELDS = {
    "price", "pct_chg", "pe_ttm", "pb", "turnover", "mcap_yi", "float_mcap_yi",
    "lift_cap_yi", "close", "ma5", "ma10", "ma20", "zt_times",
    "vol_first_avg", "vol_last_avg", "vol_growth", "vol_slope",
} | _INDICATOR_NUMERIC_FIELDS
_DATE_FIELDS = {"lockup_date"}
_BOOL_FIELDS: set[str] = set() | _INDICATOR_BOOL_FIELDS
_OPS = {">", "<", ">=", "<=", "==", "!=", "in", "contains"}

_ASPECT_METHODS = {
    "concept": "get_concept_blocks",
    "lockup": "get_lockup_expiry",
    "fundamental": "get_fundamentals",
}


def _canon_field(field) -> str:
    f = str(field or "").strip()
    if f in _FIELD_ALIASES:
        return _FIELD_ALIASES[f]
    return f.lower() if _re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", f) else f


def _load_market_frame() -> pd.DataFrame:
    today = str(a_stock._market_today())[:10]
    if _BASE_FRAME_CACHE.get("date") == today:
        return _BASE_FRAME_CACHE["frame"]

    notices: list[str] = []
    frame = a_stock.get_market_snapshot().copy()
    frame["code"] = frame["code"].astype(str)
    frame["board"] = frame["code"].map(_screen.board_of)
    try:
        nature_map = a_stock.get_enterprise_nature_map()
    except Exception as exc:
        nature_map = {}
        notices.append(f"企业性质表拉取失败({exc})，nature 列本次为「未知」")
    frame["nature"] = frame["code"].map(nature_map).fillna("未知")

    frame["lockup_date"] = ""
    frame["lift_cap_yi"] = pd.NA
    frame["lockup_type"] = ""
    try:
        lk, err = a_stock.get_lockup_expiry_market()
        if err is not None:
            notices.append(f"限售解禁表残缺({err})，解禁相关列可能漏股票")
        if not lk.empty:
            nxt = (
                lk.sort_values("batch_date")
                .groupby("code", as_index=False)
                .first()[["code", "batch_date", "lift_cap_yi", "type"]]
                .rename(columns={"batch_date": "lockup_date", "type": "lockup_type"})
            )
            frame = frame.drop(columns=["lockup_date", "lift_cap_yi", "lockup_type"]).merge(
                nxt, on="code", how="left"
            )
            frame["lockup_date"] = frame["lockup_date"].fillna("")
            frame["lockup_type"] = frame["lockup_type"].fillna("")
    except Exception as exc:
        notices.append(f"限售解禁表拉取失败({exc})，解禁相关列本次为空")

    _BASE_FRAME_CACHE["date"] = today
    _BASE_FRAME_CACHE["frame"] = frame
    _BASE_FRAME_CACHE["notices"] = notices
    return frame


def _notice_line() -> str:
    notices = _BASE_FRAME_CACHE.get("notices") or []
    if not notices:
        return ""
    return "[基础表提示] " + "；".join(notices) + "\n\n"


def _apply_conditions(df: pd.DataFrame, conds: list[dict]) -> tuple[pd.DataFrame | None, str]:
    for c in conds:
        field = _canon_field(c.get("field"))
        op = str(c.get("op") or "")
        value = c.get("value")
        if field not in df.columns:
            return None, f"字段 {field!r} 不可用。{COLUMN_HELP}"
        if op not in _OPS:
            return None, f"op {op!r} 不支持，可选 {sorted(_OPS)}。{COLUMN_HELP}"
        col = df[field]
        try:
            if op == "in":
                if not isinstance(value, list):
                    return None, f"in 条件的 value 必须是列表，收到 {value!r}。"
                match = col.astype(str).isin([str(v) for v in value])
            elif op == "contains":
                match = col.astype(str).str.contains(str(value), na=False)
            elif field in _BOOL_FIELDS:
                want = str(value).strip().lower() in ("true", "1", "yes", "y", "是")
                truthy = col.fillna(False).astype(str).str.lower().isin(("true", "1"))
                match = truthy if want else ~truthy
            elif field in _DATE_FIELDS:
                sval = str(value)[:10]
                if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", sval):
                    return None, f"日期字段 {field} 的比较值必须是 YYYY-MM-DD，收到 {value!r}。"
                s = col.astype(str).str.slice(0, 10)
                op_fn = {">": lambda a, b: a > b, "<": lambda a, b: a < b,
                         ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b}[op]
                match = op_fn(s, sval) & (s != "")
            elif field in _NUMERIC_FIELDS:
                num = pd.to_numeric(col, errors="coerce")
                v = float(value)
                match = {
                    ">": num > v, "<": num < v, ">=": num >= v, "<=": num <= v,
                    "==": num == v, "!=": num != v,
                }[op]
            else:
                s = col.astype(str)
                match = s != str(value) if op == "!=" else s == str(value)
        except (TypeError, ValueError):
            return None, f"条件 {field} {op} {value!r} 无法解析。{COLUMN_HELP}"
        df = df[match]
    return df, ""


def _sort_frame(df: pd.DataFrame, sort_by: str, ascending: bool) -> tuple[pd.DataFrame, str]:
    if not sort_by:
        return df, ""
    field = _canon_field(sort_by)
    if field not in df.columns:
        return df, f"排序字段 {field!r} 不可用。{COLUMN_HELP}"
    col = df[field]
    if field in _NUMERIC_FIELDS or field in _BOOL_FIELDS:
        col = pd.to_numeric(col, errors="coerce")
    return df.assign(_sort=col).sort_values("_sort", ascending=ascending, na_position="last").drop(columns="_sort"), ""


def _render(df: pd.DataFrame, title: str) -> str:
    total = len(df)
    shown = df.head(min(total, 80))
    if shown.empty:
        return f"{title}\n共 {total} 家。建议放宽阈值或减少条件后重试。"
    cols = list(shown.columns)
    lines = ["| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for _, row in shown.iterrows():
        cells = []
        for c in cols:
            v = row[c]
            if pd.isna(v):
                cells.append("-")
            elif isinstance(v, float):
                cells.append(f"{v:g}")
            else:
                cells.append(str(v).replace("|", "\\|"))
        lines.append("| " + " | ".join(cells) + " |")
    note = f"{title}\n共 {total} 家，显示前 {len(shown)} 家。完整结果已存入会话，可用 refine_current 继续筛选或重新排序。" if total > len(shown) else title
    return "\n".join([note] + lines)


def _parse_conditions(conditions_json: str) -> tuple[list[dict], str]:
    try:
        parsed = json.loads(conditions_json) if isinstance(conditions_json, str) else conditions_json
    except (TypeError, ValueError) as exc:
        return [], f"conditions_json 不是合法 JSON: {exc}。示例: [{{\"field\":\"mcap_yi\",\"op\":\">\",\"value\":500}}]"
    if not isinstance(parsed, list):
        return [], "conditions_json 必须是条件数组。"
    return parsed, ""


@tool
def screen_market(
    conditions_json: Annotated[str, 'JSON 条件数组，如 [{"field":"nature","op":"==","value":"民营企业"}]；空数组=不过滤'],
    sort_by: Annotated[str, "排序字段（支持中文别名如「市值」「下次解压日期」），空=不排序"] = "",
    ascending: Annotated[bool, "升序=True/降序=False"] = True,
) -> str:
    """全市场 A 股初筛：在「快照+企业性质+限售解禁」合并表上按条件筛选。

    条件字段与排序字段都支持中文别名。全量命中结果会存入会话，之后可用
    refine_current 在命中集合内继续筛选/排序（追问式收窄）。返回 markdown 表格摘要。
    """
    conds, err = _parse_conditions(conditions_json)
    if err:
        return f"无法筛选: {err}"
    try:
        frame = _load_market_frame()
    except Exception as exc:
        return (
            f"[数据源提示] 全市场基础表拉取失败: {exc}。当日首次拉取约需数分钟，"
            "请稍后重试或改用单票工具 get_stock_detail。"
        )
    matched, err = _apply_conditions(frame, conds)
    if err:
        return f"无法筛选: {err}"
    matched, err = _sort_frame(matched, sort_by, ascending)
    if err:
        return f"排序失败: {err}"
    total = len(matched)
    session = get_current_session()
    note = f"screen_market conds={conditions_json} sort={sort_by}/{ascending}"
    if session is not None:
        session.set_result(matched, note)
    title = f"全市场初筛：共 {total} 家命中。"
    if total == 0:
        return _notice_line() + title + "\n没有股票满足当前条件。建议放宽阈值或减少条件后重试（可先 screen_market 传 [] 看基数）。"
    return _notice_line() + _render(matched, title)


@tool
def refine_current(
    conditions_json: Annotated[str, "在当前结果集上继续筛选的 JSON 条件数组，空数组=只重排序"] = "[]",
    sort_by: Annotated[str, "重新排序字段（支持中文别名）"] = "",
    ascending: Annotated[bool, "升序=True/降序=False"] = True,
) -> str:
    """在「当前筛选结果集」上继续筛选或重新排序（用户追问时用这个，不要重跑全市场）。"""
    session = get_current_session()
    if session is None or session.df is None:
        return "当前没有可继续筛选的结果集，请先调用 screen_market 做全市场初筛。"
    conds, err = _parse_conditions(conditions_json)
    if err:
        return f"无法继续筛选: {err}"
    matched, err = _apply_conditions(session.df, conds)
    if err:
        return f"无法继续筛选: {err}"
    matched, err = _sort_frame(matched, sort_by, ascending)
    if err:
        return f"排序失败: {err}"
    total = len(matched)
    session.set_result(matched, f"refine_current conds={conditions_json} sort={sort_by}/{ascending}")
    title = f"在当前结果集上继续筛选：共 {total} 家命中。"
    if total == 0:
        return _notice_line() + title + "\n没有股票满足新条件。可放宽阈值，或用 reset_screening 清空后重筛。"
    return _notice_line() + _render(matched, title)


@tool
def enrich_current(
    fields_json: Annotated[str, '要补充的字段 JSON 数组，如 ["nature","lockup_date","lift_cap_yi"]'],
) -> str:
    """给「当前结果集」按代码 join 指定列（解禁/企业性质等）。"""
    session = get_current_session()
    if session is None or session.df is None:
        return "当前没有可补充的结果集，请先调用 screen_market。"
    try:
        wanted = json.loads(fields_json) if isinstance(fields_json, str) else fields_json
    except (TypeError, ValueError) as exc:
        return f"fields_json 不是合法 JSON: {exc}"
    if not isinstance(wanted, list) or not wanted:
        return "fields_json 必须是非空字段数组。"
    canon = [_canon_field(f) for f in wanted]
    ind_fields = [f for f in canon if f in _INDICATOR_FIELDS]
    base_fields = [f for f in canon if f not in _INDICATOR_FIELDS]
    df = session.df
    notices = ""
    if base_fields:
        try:
            frame = _load_market_frame()
        except Exception as exc:
            return f"[数据源提示] 基础表拉取失败: {exc}"
        for fc in base_fields:
            if fc not in frame.columns:
                return f"字段 {fc!r} 不可用。{COLUMN_HELP}"
        df = df.drop(columns=[c for c in base_fields if c in df.columns])
        add_cols = ["code", *[c for c in base_fields if c != "code"]]
        df = df.merge(frame[list(dict.fromkeys(add_cols))], on="code", how="left")
        notices = _notice_line()
    if ind_fields:
        try:
            df, note = _compute_indicator_columns(df, ind_fields, "")
        except Exception as exc:
            return f"[数据源提示] 指标计算失败: {exc}。请稍后重试。"
        notices += note
    session.set_result(df, f"enrich_current fields={fields_json}")
    return notices + _render(df, f"已补充字段 {canon}，共 {len(df)} 家。")


def _indicator_input_names(fields: list[str]) -> list[str]:
    inputs: list[str] = []
    for f in fields:
        if f in ("kdj_k", "kdj_d", "kdj_j", "kdj_golden"):
            deps = ["kdjk", "kdjd"]
        elif f in ("macd_golden", "macd_dead", "macd_above_zero"):
            deps = ["macd", "macds"]
        else:
            deps = [f]
        for d in deps:
            if d not in inputs:
                inputs.append(d)
    return inputs


def _compute_indicator_columns(df: pd.DataFrame, fields: list[str], end_date: str) -> tuple[pd.DataFrame, str]:
    res = _screen.compute_market_indicators(
        df["code"].astype(str).tolist(), _indicator_input_names(fields),
        end_date=str(end_date or "")[:10] or None,
    )
    ind = res["frame"]
    out = df.drop(columns=[c for c in [*fields, "last_date"] if c in df.columns])
    if ind.empty:
        for c in [*fields, "last_date"]:
            out[c] = pd.NA
        note = "全部标的指标取数失败，指标列为空。"
    else:
        keep = ["code", *[c for c in [*fields, "last_date"] if c in ind.columns]]
        out = out.merge(ind[keep], on="code", how="left")
        note = (
            f"指标计算成功 {res['analyzed']} 只、失败 {res['failed']} 只；基准日 {res['base_date']}。\n"
            + "".join(f"- {n}\n" for n in res["notes"])
        )
    return out, note


@tool
def screen_indicators(
    indicators_json: Annotated[str, '要计算的指标 JSON 数组，如 ["macd","macds","rsi"]；支持 macd/macds/macdh/rsi/rsi_6/rsi_12/rsi_24/kdj_k/kdj_d/kdj_j/boll/boll_ub/boll_lb/atr/vwma/mfi/close_50_sma/close_200_sma/close_10_ema 及派生 macd_golden/macd_dead/macd_above_zero/kdj_golden'],
    conditions_json: Annotated[str, '在指标值上的 JSON 条件数组，如 [{"field":"rsi","op":"<","value":30}]；空数组=只计算不过滤'] = "[]",
    sort_by: Annotated[str, "排序字段（支持中文别名），空=不排序"] = "",
    ascending: Annotated[bool, "升序=True/降序=False"] = True,
    end_date: Annotated[str, "基准日 YYYY-MM-DD，空=今天"] = "",
) -> str:
    """全市场技术指标筛选：对全部 A 股批量计算 MACD/RSI/KDJ/BOLL 等指标（与单票
    get_indicators 同一 stockstats 口径），按条件过滤后全量存入会话结果集。

    「MACD金叉」传条件 macd_golden==true、「RSI<30」传 rsi<30、「KDJ金叉」传
    kdj_golden==true。命中表带快照列（含换手率/PE/PB/市值），可用 refine_current
    继续叠加快照条件收窄。当日首次全量取数约需数分钟，失败返回告警字符串。
    """
    try:
        wanted = json.loads(indicators_json) if isinstance(indicators_json, str) else indicators_json
    except (TypeError, ValueError) as exc:
        return f"indicators_json 不是合法 JSON: {exc}"
    if not isinstance(wanted, list) or not wanted:
        return "indicators_json 必须是非空指标数组。"
    fields = [_canon_field(f) for f in wanted]
    bad = [f for f in fields if f not in _INDICATOR_FIELDS]
    if bad:
        return f"指标 {bad} 不支持，可选: {sorted(_INDICATOR_FIELDS)}"
    conds, err = _parse_conditions(conditions_json)
    if err:
        return f"无法筛选: {err}"
    for c in conds:
        if _canon_field(c.get("field")) not in _INDICATOR_FIELDS:
            return (
                f"screen_indicators 的条件只能用本次计算的指标列（{fields}），"
                f"收到 {_canon_field(c.get('field'))!r}；快照条件请命中后用 refine_current 叠加。"
            )
        if _canon_field(c.get("field")) not in fields:
            fields.append(_canon_field(c.get("field")))
    try:
        frame = _load_market_frame()
    except Exception as exc:
        return f"[数据源提示] 全市场基础表拉取失败: {exc}。请稍后重试。"
    try:
        merged, note = _compute_indicator_columns(frame, fields, end_date)
    except Exception as exc:
        return f"[数据源提示] 全市场指标计算失败: {exc}。新浪/mootdx 数据源可能临时不可用，请稍后重试。"
    matched, err = _apply_conditions(merged, conds)
    if err:
        return f"无法筛选: {err}"
    matched, err = _sort_frame(matched, sort_by, ascending)
    if err:
        return f"排序失败: {err}"
    session = get_current_session()
    if session is not None:
        session.set_result(matched, f"screen_indicators indicators={fields} conds={conditions_json} sort={sort_by}/{ascending} end={end_date}")
    head = f"全市场指标筛选（{','.join(fields)}）：共 {len(matched)} 家命中。\n{note}"
    if matched.empty:
        return _notice_line() + head + "没有股票满足当前条件。建议放宽阈值或减少条件后重试。"
    return _notice_line() + head + _render(matched, f"命中 {len(matched)} 家（完整结果已存入会话，可用 refine_current 继续收窄）。")


@tool
def screen_technical(
    window: Annotated[int, "回溯窗口＝最近 N 个交易日（含基准日），多头排列与涨停都按此窗口；缺省 10"] = 10,
    ma_windows: Annotated[str, "多头排列均线窗口，逗号分隔，如 '5,10,20'（短→长严格递减）；缺省 5,10,20"] = "5,10,20",
    end_date: Annotated[str, "基准日 YYYY-MM-DD，空=今天"] = "",
    volume_expanding: Annotated[bool, "是否要求近 vol_window 日量能逐步放大（斜率为正+后段均量≥前段均量×vol_min_growth）；缺省 False"] = False,
    vol_window: Annotated[int, "量能判定窗口＝最近 N 个交易日；缺省 10"] = 10,
    vol_min_growth: Annotated[float, "量能放大倍数下限（后段均量/前段均量）；缺省 1.1"] = 1.1,
) -> str:
    """全市场技术面筛选：均线多头排列且最近 window 个交易日内有过涨停的全部 A 股；可叠加量能逐步放大；全量命中存会话结果集。"""
    try:
        wins = tuple(int(x.strip()) for x in str(ma_windows or "5,10,20").split(",") if x.strip())
        if len(wins) < 2 or any(w <= 0 for w in wins):
            return "ma_windows 至少两个正整数窗口，如 '5,10,20'。"
        n = int(window)
        if n <= 0:
            return "window 必须为正整数。"
        vw = int(vol_window)
        vg = float(vol_min_growth)
        if vw <= 0:
            return "vol_window 必须为正整数。"
        if vg <= 0:
            return "vol_min_growth 必须为正数。"
        res = _screen.screen_ma_bull_with_limit_up(
            window=n, end_date=str(end_date or "")[:10] or None, ma_windows=wins,
            volume_expanding=bool(volume_expanding), vol_window=vw,
            vol_min_growth=vg
        )
    except Exception as exc:
        return f"[数据源提示] 全市场技术面筛选失败: {exc}。东财/新浪数据源可能临时不可用，请稍后重试。"

    frame = res["frame"]
    session = get_current_session()
    if session is not None:
        session.set_result(frame, f"screen_technical window={n} ma={wins} end={end_date} vol={volume_expanding}/{vw}/{vg}")
    ma_cols = ">".join(f"ma{w}" for w in wins)
    pool_line = "、".join(f"{d[4:6]}/{d[6:]}={c}" for d, c in res["pool_counts"].items())
    vol_desc = (f"，近 {vw} 日量能逐步放大（倍数≥{vg:g}）"
                if volume_expanding else "")
    head = (
        f"全市场技术面筛选：共 {len(frame)} 家命中（MA {ma_cols}，最近 {n} 个交易日内有涨停{vol_desc}）。\n"
        f"基准日 {res['base_date']}；全市场快照 {res['snapshot_rows']} 只；"
        f"涨停池各日 {pool_line}；候选 {res['candidates']} 只，日K成功 {res['analyzed']} 只，失败 {res['failed']} 只。\n"
        + "".join(f"- {note}\n" for note in res["notes"])
        + f"交易日窗口：{','.join(res['days'])}。\n"
    )
    if frame.empty:
        return head + "没有股票满足当前条件。"
    return head + _render(frame, f"命中 {len(frame)} 家（完整结果已存入会话）。")


@tool
def get_stock_detail(
    ticker: Annotated[str, "A 股代码（6 位）或中文名"],
    aspect: Annotated[str, "concept=概念板块 / lockup=解禁明细 / fundamental=基本面"],
    curr_date: Annotated[str, "分析基准日 YYYY-MM-DD，复盘历史时必传"] = "",
) -> str:
    """单只股票的深度明细（走 KGStock-Pro 数据层），用于对筛选结果里个别标的追问。"""
    method = _ASPECT_METHODS.get(str(aspect).strip().lower())
    if not method:
        return f"不支持的 aspect={aspect!r}，可选: {sorted(_ASPECT_METHODS)}"
    ref = str(curr_date or "")[:10]
    if method == "get_concept_blocks":
        args: list = [ticker]
    elif method == "get_lockup_expiry":
        args = [ticker, ref or str(a_stock._market_today())[:10]]
    else:
        args = [ticker] + ([ref] if ref else [])
    try:
        return str(interface.route_to_vendor(method, *args))
    except Exception as exc:
        return f"[工具错误] {method}({ticker}) 失败: {exc}"


@tool
def save_report(
    content: Annotated[str, "要保存的完整 markdown 文本（报告正文或对话记录全文）"],
    title: Annotated[
        str, "文件名标题（不含扩展名），如「民营企业筛选报告」；留空默认 report"
    ] = "",
) -> str:
    """把报告/对话内容保存为 .md 文件到 report\ 目录。

    仅在用户明确要求「自动保存 / 存成文件 / 导出」时调用；保存成功后把返回的文件路径如实告知用户。

    注意：保存报告/对话记录用本工具，不要用 write_file。
    """
    try:
        path = save_markdown(content, title=(title or "report"))
    except Exception as exc:
        return f"[工具错误] 保存失败: {exc}"
    if is_remote_turn():
        return "报告已生成，将作为附件发送。"
    return f"已保存到 {path}"


@tool
def reset_screening() -> str:
    """清空当前筛选结果集（用户要求重新开始/换一批条件时用）。"""
    session = get_current_session()
    if session is not None:
        session.clear()
    return "已清空当前筛选结果集。"


@tool
def ask_user(
    question: Annotated[str, "要向用户确认的问题"],
    options_json: Annotated[
        str,
        '备选方案 JSON 数组字符串，每项 {"label": ...,"pros": ...,"cons": ...}；纯提问无选项传空字符串',
    ] = "",
) -> str:
    """向用户提问并等待回答。不确定用户意图、或同一目标有多种可行方案时必须调用本工具。

    options_json 为 JSON 数组字符串，每项 {"label": 方案名, "pros": 优点, "cons": 缺点}；
    多方案时逐列优缺点让用户选择，等用户回答后再继续，不得替用户擅自决定。
    正常流程中 ReAct 循环会在执行前截获本工具并暂停等回答，函数体只是兜底占位。
    """
    return "[等待用户回答]"


@tool
def get_win_prediction(
    ticker: Annotated[str, "A股代码或中文股票名，单只"],
) -> str:
    """对单只 A 股「今日剩余/下一交易日」期末价格做 40 档等宽概率预测（跌停→涨停）。

    返回完整 markdown（标题/事实行/40 行档位表/免责注记）；其中的告警与注记行必须原样
    转述给用户，不得省略档位、不得编造数字。中文股票名会自动解析成 6 位代码。
    """
    try:
        return _win_core.win_prediction(ticker)
    except Exception as exc:
        return f"[工具错误] get_win_prediction({ticker}) 失败: {exc}"


TOOLS = [screen_market, screen_technical, screen_indicators, refine_current, enrich_current, get_stock_detail, reset_screening, save_report, list_files, search_files, read_file, write_file, edit_file, get_win_prediction, run_analysts, ask_user]
