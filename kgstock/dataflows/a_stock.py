
from __future__ import annotations

from typing import Annotated
from datetime import date, datetime, timedelta, timezone
from dateutil.relativedelta import relativedelta
import contextlib
import io
import json as _json
import os
import logging
import math
import random
import re as _re
import socket
import threading
import time
import uuid
import urllib.request

import pandas as pd
import requests as _requests

from .utils import safe_ticker_component

logger = logging.getLogger(__name__)


def _get_prefix(code: str) -> str:
    if code.startswith(("92", "43", "44")):
        return "bj"
    if code.startswith(("6", "9")):
        return "sh"
    elif code.startswith("8"):
        return "bj"
    return "sz"


def _reject_non_a_share(original: str, code: str) -> None:
    if code.isdigit() and len(code) == 6:
        return
    upper = original.strip().upper()
    if upper.endswith(".HK") or (code.isdigit() and len(code) in (4, 5)):
        raise ValueError(
            f"'{original}' 是港股代码。本数据层只支持 A 股"
            f"（6 位数字代码，如 600519 / 000001），不支持港股。"
        )
    if code and not code.isdigit():
        raise ValueError(
            f"'{original}' 不是 A 股代码。本数据层只支持 A 股 6 位数字代码"
            f"（如 600519）。"
        )
    raise ValueError(
        f"'{original}' 不是有效的 A 股代码：A 股代码恒为 6 位数字（如 600519），"
        f"这里解析出的是 '{code}'。"
    )


def validate_analysis_ticker(symbol: str) -> str:
    return _normalize_ticker(safe_ticker_component(str(symbol).strip().upper()))


def _normalize_ticker(symbol: str) -> str:
    s = symbol.strip().upper()
    for suffix in (".SH", ".SZ", ".BJ"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    for prefix in ("SH", "SZ", "BJ"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    code = safe_ticker_component(s)
    _reject_non_a_share(symbol, code)
    return code


_name_to_code: dict[str, str] | None = None
_code_to_name: dict[str, str] | None = None


def _build_name_code_map() -> tuple[dict[str, str], dict[str, str]]:
    global _name_to_code, _code_to_name
    if _name_to_code is not None:
        return _name_to_code, _code_to_name

    n2c: dict[str, str] = {}
    c2n: dict[str, str] = {}

    try:
        for market in (0, 1):
            stocks = _mootdx_call("stocks", market=market)
            if stocks is None or stocks.empty:
                continue
            for _, row in stocks.iterrows():
                code = str(row["code"]).strip()
                name = str(row["name"]).strip()
                if not _re.match(r"^[036]\d{5}$", code):
                    continue
                clean_name = name.replace("\x00", "").replace(" ", "").replace("　", "")
                n2c[clean_name] = code
                c2n[code] = clean_name
    except Exception as e:
        raise ValueError(
            "无法通过 mootdx 解析股票名称（通达信服务暂时不可达）：%s。"
            "请稍后重试，或直接输入 6 位股票代码。" % e
        ) from e

    _name_to_code = n2c
    _code_to_name = c2n
    logger.info("Built stock name-code map: %d entries", len(n2c))
    return _name_to_code, _code_to_name


def resolve_ticker(user_input: str) -> str:
    s = user_input.strip()
    if not s:
        raise ValueError("输入不能为空")

    has_chinese = any("一" <= ch <= "鿿" for ch in s)

    if not has_chinese:
        return _normalize_ticker(s)

    clean = s.replace(" ", "").replace("　", "")
    n2c, _ = _build_name_code_map()

    if clean in n2c:
        return n2c[clean]

    matches = {name: code for name, code in n2c.items() if clean in name}
    if len(matches) == 1:
        return next(iter(matches.values()))
    if len(matches) > 1:
        examples = ", ".join(f"{n}({c})" for n, c in list(matches.items())[:5])
        raise ValueError(f"'{s}' 匹配到多只股票: {examples}，请输入完整名称或代码")

    raise ValueError(
        f"找不到股票 '{s}'。ticker 参数只接受 6 位股票代码（如 '600519'）"
        f"或完整股票名称（如 '贵州茅台'）；行业/概念/板块名（如 '游戏'）不是"
        f"有效的股票标识。请改用目标个股的 6 位股票代码重试。"
    )


_MARKET_TZ = timezone(timedelta(hours=8))


def _market_today() -> "date":
    return datetime.now(_MARKET_TZ).date()


def _is_historical(curr_date) -> bool:
    if not curr_date:
        return False
    try:
        return (
            datetime.strptime(str(curr_date)[:10], "%Y-%m-%d").date()
            < _market_today()
        )
    except ValueError:
        return False


def _snapshot_notice(curr_date: str, what: str) -> str:
    return (
        f"⚠️ 未来函数警告：以下{what}是**此刻的实时快照**，不是 {curr_date} 当天的值。"
        f"本数据源不提供历史时点数据。在复盘历史日期时，**不得**把这些数字当作"
        f"{curr_date} 当天已知的事实，也不要据此推断当时的判断。\n"
    )


_mootdx_client = None

_TDX_SERVERS = [
    ("119.97.185.59", 7709), ("124.70.133.119", 7709), ("116.205.183.150", 7709),
    ("123.60.73.44", 7709), ("116.205.163.254", 7709), ("121.36.225.169", 7709),
    ("123.60.70.228", 7709), ("124.71.9.153", 7709), ("110.41.147.114", 7709),
    ("124.71.187.122", 7709),
]


_TDX_CANARY_SYMBOL = "600519"

_MOOTDX_RETRY_AFTER_S = 300.0
_mootdx_unavailable_until = 0.0


def _candidate_tdx_servers() -> list[tuple[str, int]]:
    servers = list(_TDX_SERVERS)
    seen = set(servers)
    try:
        from mootdx.consts import HQ_HOSTS
        for entry in HQ_HOSTS:
            host = (entry[1], entry[2]) if len(entry) >= 3 else None
            if host and host not in seen:
                seen.add(host)
                servers.append(host)
    except Exception as e:
        logger.debug("读取 mootdx HQ_HOSTS 失败，仅使用内置精选表：%s", e)
    return servers


def _reachable_tdx_servers(servers, timeout: float = 2.0):
    from concurrent.futures import ThreadPoolExecutor

    if not servers:
        return []
    with ThreadPoolExecutor(max_workers=min(16, len(servers))) as pool:
        flags = list(pool.map(lambda s: _probe_tdx(s[0], s[1], timeout), servers))
    return [srv for srv, ok in zip(servers, flags) if ok]


def _probe_tdx(ip: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tdx_client_works(client) -> bool:
    try:
        return bool(client.stock_count(market=1)) or bool(client.stock_count(market=0))
    except Exception:
        return False


def reset_mootdx_client() -> None:
    global _mootdx_client, _mootdx_unavailable_until
    _mootdx_client = None
    _mootdx_unavailable_until = 0.0


@contextlib.contextmanager
def _preserve_mootdx_bestip():
    saved = None
    try:
        from mootdx import config as _cfg
        _cfg.setup()
        saved = _cfg.get("BESTIP")
        if isinstance(saved, dict):
            saved = dict(saved)
    except Exception as e:
        logger.debug("读取 mootdx BESTIP 失败，本次探测不做保护：%s", e)

    keep = {"flag": False}
    try:
        yield lambda: keep.__setitem__("flag", True)
    finally:
        if saved is not None and not keep["flag"]:
            try:
                from mootdx import config as _cfg2
                _cfg2.set("BESTIP", saved)
            except Exception as e:
                logger.debug("恢复 mootdx BESTIP 失败：%s", e)


def _get_mootdx_client():
    global _mootdx_client, _mootdx_unavailable_until
    if _mootdx_client is not None:
        return _mootdx_client

    now = time.time()
    if now < _mootdx_unavailable_until:
        raise RuntimeError(
            "mootdx 通达信服务器暂不可用（%.0f 秒内不再重试）。"
            "已尝试全部内置服务器：端口能连上的也没能完成通达信协议取数。"
            "请检查网络环境（代理/防火墙/公司网络常拦 TCP 7709），"
            "或改用 6 位股票代码直接查询。" % (_mootdx_unavailable_until - now)
        )

    from mootdx.quotes import Quotes

    tcp_ok_but_dead = 0
    with _preserve_mootdx_bestip() as keep_bestip:
        reachable = _reachable_tdx_servers(_candidate_tdx_servers())

        for ip, port in reachable:
            try:
                candidate = Quotes.factory(market="std", server=(ip, port))
            except Exception as e:
                tcp_ok_but_dead += 1
                logger.debug("mootdx %s:%s 握手失败（%s），换下一台", ip, port, type(e).__name__)
            else:
                if _tdx_client_works(candidate):
                    logger.info("mootdx server selected: %s:%s", ip, port)
                    keep_bestip()
                    _mootdx_client = candidate
                    return _mootdx_client
                tcp_ok_but_dead += 1
                logger.debug("mootdx %s:%s 建连成功但取不到数，换下一台", ip, port)

    try:
        candidate = Quotes.factory(market="std")
    except Exception as e:
        logger.debug("mootdx 裸 factory 失败 — %s", e)
    else:
        if _tdx_client_works(candidate):
            logger.info("mootdx client from 裸 factory（用户已有配置）")
            _mootdx_client = candidate
            return _mootdx_client

    _mootdx_unavailable_until = time.time() + _MOOTDX_RETRY_AFTER_S
    if tcp_ok_but_dead:
        cause = (
            "%d 台服务器端口能连上，但通达信协议握手/取数被拒。"
            "这通常是协议层被拦（代理、防火墙、公司网络对 TCP 7709 的策略），"
            "换服务器解决不了。" % tcp_ok_but_dead
        )
    else:
        cause = "内置服务器表里没有一台的 TCP 7709 能连上，请检查网络连通性。"
    raise RuntimeError(
        "mootdx 通达信服务器不可用：%s"
        "可改用 6 位股票代码直接查询。%.0f 秒内将直接快速失败、不再逐台重探。"
        % (cause, _MOOTDX_RETRY_AFTER_S)
    )


def _mootdx_call(method: str, **kwargs):
    client = _get_mootdx_client()
    try:
        return getattr(client, method)(**kwargs)
    except Exception:
        reset_mootdx_client()
        raise


def _tencent_quote(codes: list[str]) -> dict[str, dict]:
    prefixed = [f"{_get_prefix(c)}{c}" for c in codes]
    url = "https://qt.gtimg.cn/q=" + ",".join(prefixed)
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "Mozilla/5.0")
    resp = urllib.request.urlopen(req, timeout=10)
    raw = resp.read().decode("gbk")

    result = {}
    for line in raw.strip().split(";"):
        if not line.strip() or "=" not in line or '"' not in line:
            continue
        key = line.split("=")[0].split("_")[-1]
        vals = line.split('"')[1].split("~")
        if len(vals) < 53:
            continue
        code = key[2:]
        result[code] = {
            "name": vals[1],
            "price": float(vals[3]) if vals[3] else 0,
            "last_close": float(vals[4]) if vals[4] else 0,
            "open": float(vals[5]) if vals[5] else 0,
            "change_pct": float(vals[32]) if vals[32] else 0,
            "high": float(vals[33]) if vals[33] else 0,
            "low": float(vals[34]) if vals[34] else 0,
            "turnover_pct": float(vals[38]) if vals[38] else 0,
            "pe_ttm": float(vals[39]) if vals[39] else 0,
            "float_mcap_yi": float(vals[44]) if vals[44] else 0,
            "mcap_yi": float(vals[45]) if vals[45] else 0,
            "pb": float(vals[46]) if vals[46] else 0,
            "limit_up": float(vals[47]) if vals[47] else 0,
            "limit_down": float(vals[48]) if vals[48] else 0,
            "pe_static": float(vals[52]) if vals[52] else 0,
        }
    return result


_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


_EM_SESSION = _requests.Session()
_EM_SESSION.headers.update({"User-Agent": _UA})
_EM_MIN_INTERVAL = float(os.environ.get("EM_MIN_INTERVAL", "1.0"))
_em_last_call = [0.0]

_EM_RETRY_ATTEMPTS = int(os.environ.get("EM_RETRY_ATTEMPTS", "3"))
_EM_RETRY_BASE_DELAY = float(os.environ.get("EM_RETRY_BASE_DELAY", "1.0"))
_EM_RETRYABLE = (
    _requests.exceptions.ConnectionError,
    _requests.exceptions.ChunkedEncodingError,
)

_EM_BREAKER_FAILS = int(os.environ.get("EM_BREAKER_FAILS", "2"))
_EM_BREAKER_TTL = float(os.environ.get("EM_BREAKER_TTL", "1800"))
_EM_BREAKER_TTL_MAX = 4 * 3600.0
_EM_BREAKER_DAILY = os.environ.get("EM_BREAKER_DAILY", "1").strip().lower() not in (
    "0", "off", "false"
)
_em_breaker: dict[str, list] = {}
_em_breaker_lock = threading.RLock()
_em_breaker_loaded = [False]


class _EmEndpointBlocked(_requests.exceptions.ConnectionError):
        pass


def _em_breaker_path() -> str:
    return os.environ.get("EM_BREAKER_FILE") or os.path.join(
        os.path.expanduser("~"), ".kgstock", "em_breaker.json"
    )


def _em_breaker_key(url: str) -> str:
    m = _re.match(r"https?://([^/]+)(/[^?#]*)?", url)
    return (m.group(1) + (m.group(2) or "")) if m else url


def _em_breaker_load() -> None:
    if _em_breaker_loaded[0]:
        return
    _em_breaker_loaded[0] = True
    try:
        with open(_em_breaker_path(), encoding="utf-8") as f:
            raw = _json.load(f) or {}
        for key, v in raw.items():
            if isinstance(v, dict):
                _em_breaker.setdefault(
                    str(key),
                    [int(v.get("fails", 0)), float(v.get("opened_at", 0.0)),
                     int(v.get("trips", 1)), False,
                     float(v.get("until", 0.0))],
                )
    except Exception:
        pass


def _em_breaker_deadline(state: list) -> float:
    if state[4] > 0:
        return state[4]
    return state[1] + min(
        _EM_BREAKER_TTL * (2 ** max(int(state[2]) - 1, 0)), _EM_BREAKER_TTL_MAX
    )


def _em_breaker_seconds_until_midnight(now: float) -> float:
    today = datetime.fromtimestamp(now)
    midnight = (today + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return (midnight - today).total_seconds()


def _em_breaker_save() -> None:
    try:
        path = _em_breaker_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            k: {"fails": v[0], "opened_at": v[1], "trips": v[2], "until": v[4]}
            for k, v in _em_breaker.items()
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(payload, f)
        os.replace(tmp, path)
    except Exception:
        pass


def _em_breaker_ttl(state: list) -> float:
    return min(_EM_BREAKER_TTL * (2 ** max(int(state[2]) - 1, 0)), _EM_BREAKER_TTL_MAX)


def _em_breaker_reset() -> None:
    with _em_breaker_lock:
        _em_breaker.clear()
        _em_breaker_loaded[0] = False


def _em_breaker_check(url: str) -> None:
    if _EM_BREAKER_FAILS <= 0:
        return
    key = _em_breaker_key(url)
    with _em_breaker_lock:
        _em_breaker_load()
        state = _em_breaker.get(key)
        if not state or state[1] <= 0 or state[0] < _EM_BREAKER_FAILS:
            return
        left = _em_breaker_deadline(state) - time.time()
        if left > 0:
            daily_hint = (
                "；本次已按「当天额度用尽」封禁，明日自动恢复探测"
                if state[2] >= 2
                else ""
            )
            raise _EmEndpointBlocked(
                f"东财端点 {key} 已被熔断（连续 {state[0]} 次连接被服务端重置，"
                f"约 {left / 60:.0f} 分钟内不再发起请求——这是端点级风控不是抖动，"
                f"请直接用兜底数据源，勿重试{daily_hint}）"
            )
        if state[3]:
            raise _EmEndpointBlocked(
                f"东财端点 {key} 已被熔断（半开探测进行中，其余调用直接走兜底数据源）"
            )
        state[3] = True


def _em_breaker_record_failure(url: str) -> None:
    if _EM_BREAKER_FAILS <= 0:
        return
    key = _em_breaker_key(url)
    with _em_breaker_lock:
        _em_breaker_load()
        state = _em_breaker.setdefault(key, [0, 0.0, 0, False, 0.0])
        state[3] = False
        state[0] += 1
        if state[0] >= _EM_BREAKER_FAILS:
            state[2] = state[2] + 1 if state[1] > 0 else 1
            now = time.time()
            ttl = min(
                _EM_BREAKER_TTL * (2 ** max(state[2] - 1, 0)), _EM_BREAKER_TTL_MAX
            )
            if _EM_BREAKER_DAILY and state[2] >= 2:
                ttl = max(ttl, _em_breaker_seconds_until_midnight(now))
            state[1] = now
            state[4] = now + ttl
        _em_breaker_save()


def _em_breaker_record_success(url: str) -> None:
    with _em_breaker_lock:
        _em_breaker_load()
        if _em_breaker.pop(_em_breaker_key(url), None) is not None:
            _em_breaker_save()


def _em_breaker_release(url: str) -> None:
    with _em_breaker_lock:
        state = _em_breaker.get(_em_breaker_key(url))
        if state and state[3]:
            state[3] = False


def _em_get(url, params=None, headers=None, timeout=15, **kwargs):
    _em_breaker_check(url)
    last_exc = None
    for attempt in range(_EM_RETRY_ATTEMPTS):
        wait = _EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
        if wait > 0:
            time.sleep(wait + random.uniform(0.1, 0.5))
        try:
            resp = _EM_SESSION.get(
                url, params=params, headers=headers, timeout=timeout, **kwargs
            )
        except _EM_RETRYABLE as exc:
            last_exc = exc
            _EM_SESSION.close()
            if attempt < _EM_RETRY_ATTEMPTS - 1:
                time.sleep(
                    _EM_RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0.0, 0.5)
                )
        else:
            _em_breaker_record_success(url)
            return resp
        finally:
            _em_last_call[0] = time.time()

    if url.startswith("https://") and isinstance(
        last_exc, _requests.exceptions.ConnectionError
    ):
        wait = _EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
        if wait > 0:
            time.sleep(wait + random.uniform(0.1, 0.5))
        try:
            resp = _EM_SESSION.get(
                url.replace("https://", "http://", 1),
                params=params,
                headers=headers,
                timeout=timeout,
                **kwargs,
            )
        except _EM_RETRYABLE:
            pass
        else:
            _em_breaker_record_success(url)
            return resp
        finally:
            _em_last_call[0] = time.time()

    if isinstance(last_exc, _requests.exceptions.ConnectionError):
        _em_breaker_record_failure(url)
    elif last_exc is not None:
        _em_breaker_release(url)
    raise last_exc


def _conn_error_brief(exc):
    if isinstance(exc, _EmEndpointBlocked):
        return str(exc)
    if isinstance(exc, _requests.exceptions.Timeout):
        return f"连接超时（{type(exc).__name__}）"
    if isinstance(exc, _requests.exceptions.SSLError):
        return f"TLS 握手失败（{type(exc).__name__}）"
    text = str(exc)
    if isinstance(
        exc, (_requests.exceptions.ConnectionError, ConnectionResetError)
    ) and ("RemoteDisconnected" in text or "Connection aborted" in text
           or "reset" in text.lower() or "refused" in text.lower()):
        return (
            "连接被服务端重置（东财对该接口端点的 TLS 指纹风控，重试已用尽；"
            "实测同主机其它端点常仍可访问，不是封 IP——继续硬重试只会加深风控，"
            "建议改用兜底数据源，或 30 分钟~数小时后再试）"
        )
    if isinstance(exc, _requests.exceptions.ConnectionError):
        return f"连接失败（{type(exc).__name__}: {text[:120]}）"
    return text


def _eastmoney_datacenter(
    report_name: str,
    columns: str = "ALL",
    filter_str: str = "",
    page_size: int = 50,
    sort_columns: str = "",
    sort_types: str = "-1",
    page_number: int = 1,
) -> list[dict]:
    params = {
        "reportName": report_name,
        "columns": columns,
        "filter": filter_str,
        "pageNumber": str(page_number),
        "pageSize": str(page_size),
        "sortColumns": sort_columns,
        "sortTypes": sort_types,
        "source": "WEB",
        "client": "WEB",
    }
    r = _em_get(_DATACENTER_URL, params=params, timeout=15)
    d = r.json()
    if d.get("result") and d["result"].get("data"):
        return d["result"]["data"]
    return []



_NOTICE_LIST_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
_NOTICE_CONTENT_URL = "https://np-cnotice-stock.eastmoney.com/api/content/ann"
_GUARANTEE_KEYWORDS = ("担保", "诉讼", "仲裁")
_GUARANTEE_LOOKBACK_DAYS = int(os.environ.get("GUARANTEE_LOOKBACK_DAYS", "1095"))
_GUARANTEE_MAX_NOTICES = int(os.environ.get("GUARANTEE_MAX_NOTICES", "8"))
_GUARANTEE_CONTENT_KEYS = (
    "担保总额", "担保额度", "担保余额", "累计对外担保", "逾期担保", "违规担保",
    "被担保", "担保对象", "连带责任", "资产负债率", "净资产", "控股子公司",
    "全资子公司", "参股公司", "股东", "第三方", "合并报表外", "反担保", "抵押", "质押",
    "诉讼", "仲裁", "涉案", "判决", "裁定", "调解", "执行", "冻结", "失信",
    "代偿", "或有负债", "预计负债", "现金流", "偿还", "兑付", "授信",
)


def _guarantee_notice_list(code: str, cutoff: str) -> list[dict]:
    end = datetime.strptime(cutoff, "%Y-%m-%d")
    start = end - timedelta(days=_GUARANTEE_LOOKBACK_DAYS)
    headers = {"User-Agent": _UA, "Referer": "https://data.eastmoney.com/"}
    rows: list[dict] = []
    for page in range(1, 11):
        params = {
            "sr": "-1", "page_size": "100", "page_index": str(page), "ann_type": "A",
            "client_source": "web", "stock_list": code, "f_node": "0", "s_node": "0",
            "begin_time": f"{start:%Y-%m-%d}", "end_time": cutoff,
        }
        r = _em_get(_NOTICE_LIST_URL, params=params, headers=headers, timeout=15)
        batch = (r.json().get("data") or {}).get("list") or []
        rows.extend(batch)
        if len(batch) < 100:
            break
    return rows


def _guarantee_notice_content(art_code: str) -> str:
    headers = {"User-Agent": _UA, "Referer": "https://data.eastmoney.com/"}
    parts: list[str] = []
    for page in range(1, 11):
        params = {"art_code": art_code, "client_source": "web", "page_index": str(page)}
        r = _em_get(_NOTICE_CONTENT_URL, params=params, headers=headers, timeout=15)
        data = r.json().get("data") or {}
        text = str(data.get("notice_content") or "")
        clean = _re.sub(r"\s+", " ", _re.sub(r"<[^>]+>", " ", text)).strip()
        if clean:
            parts.append(clean)
        try:
            total_pages = int(data.get("page_size") or 1)
        except (TypeError, ValueError):
            total_pages = 1
        if page >= max(1, min(total_pages, 10)):
            break
    return " ".join(parts)


def _guarantee_evidence(text: str, limit: int = 1500) -> str:
    if not text:
        return ""
    spans: list[tuple[int, int]] = []
    for kw in _GUARANTEE_CONTENT_KEYS:
        pos = text.find(kw)
        if pos >= 0:
            spans.append((max(0, pos - 90), min(len(text), pos + 240)))
    if not spans:
        return text[:limit]
    spans.sort()
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out = " …… ".join(text[a:b] for a, b in merged)
    return (out[:limit] + "……（正文已截断，完整内容见公告原文）") if len(out) > limit else out


def get_guarantee_details(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "Analysis date yyyy-mm-dd (required)"],
) -> str:
    code = _normalize_ticker(ticker)
    cutoff = str(curr_date or "")[:10]
    try:
        datetime.strptime(cutoff, "%Y-%m-%d")
    except ValueError:
        cutoff = ""
    ref_date = cutoff or str(_market_today())
    lines = [
        f"# 对外担保明细 | {code} | 截至 {cutoff or '今日（分析日未提供，未做时点截断）'}",
        f"数据源：东方财富公告大全（近 {_GUARANTEE_LOOKBACK_DAYS} 天「担保/诉讼/仲裁」类公告标题 + 正文摘录）",
    ]
    if _is_historical(cutoff):
        lines.append(
            f"⚠️ 未来函数防护：公告列表按分析日 {cutoff} 往前 {_GUARANTEE_LOOKBACK_DAYS} 天回溯且只留公告日"
            "不晚于分析日的公告；公告正文为披露当日的历史原文。但公告库是此刻的存量，"
            "若期间有补发/更正，须以公告编号与日期核对当时可得性，不得默认当时已知。"
        )
    try:
        rows = _guarantee_notice_list(code, ref_date)
    except Exception as e:
        lines.append(f"担保公告列表查询失败: {_conn_error_brief(e)}")
        lines.append("[数据缺失: 对外担保明细]")
        return "\n".join(lines)

    def _date(row: dict) -> str:
        return str(row.get("notice_date") or "")[:10]

    kept, dropped = [], 0
    for row in rows:
        day = _date(row)
        title = str(row.get("title") or "")
        if cutoff and (not day or day > cutoff):
            dropped += 1
            continue
        if "制度" in title or "管理办法" in title:
            continue
        if any(kw in title for kw in _GUARANTEE_KEYWORDS):
            kept.append(row)
    if dropped:
        lines.append(f"⚠️ 复盘口径：已剔除公告日晚于 {cutoff} 的公告 {dropped} 条（不得当作当时已知事实）。")

    if not kept:
        lines.append(
            f"近 {_GUARANTEE_LOOKBACK_DAYS} 天无「担保/诉讼/仲裁」类公告（列表共 {len(rows)} 条）。"
            "注意：东财数据中心无结构化担保明细表，本接口只覆盖**公告披露**口径——"
            "「无相关公告」不等于「公司无对外担保/无诉讼」，须结合资产负债表「预计负债」与 get_news 交叉验证。"
        )
        lines.append("[数据缺失: 对外担保明细（公告口径无命中）]")
        return "\n".join(lines)

    lines.append(
        f"命中 {len(kept)} 条相关公告；以下按公告日晚→早列出前 {_GUARANTEE_MAX_NOTICES} 条的正文要素摘录。"
        "⚠️ 正文是**公告原文片段**，金额/比例口径以原文为准（多为万元/亿元、占最近一期经审计净资产比例）；"
        "担保额度≠实际发生额，公告中「授信额度」也不等于担保总额，引用时务必区分。"
    )
    total = 0
    for row in kept[:_GUARANTEE_MAX_NOTICES]:
        art = str(row.get("art_code") or "")
        title = str(row.get("title") or "")
        lines.append(f"\n## {_date(row)} | {title}")
        lines.append(f"- 公告编号 {art or '-'}（东财公告正文）")
        if not art:
            continue
        try:
            content = _guarantee_notice_content(art)
        except Exception as e:
            lines.append(f"- 正文取数失败: {_conn_error_brief(e)}")
            continue
        evidence = _guarantee_evidence(content)
        lines.append(f"- 要素摘录：{evidence}" if evidence else "- 正文要素摘录为空（可能为附件型公告）")
        total += 1
    if len(kept) > _GUARANTEE_MAX_NOTICES:
        lines.append(f"\n（另有 {len(kept) - _GUARANTEE_MAX_NOTICES} 条相关公告未展开，标题口径已计入命中数。）")
    lines.append(
        "\n分析引导（基本面模块「担保集中分析」专章用）：从上述摘录中归纳 ① 担保总额/额度/余额及占净资产比例"
        "（分母同时给账面净资产与「资产负债集中分析」章折价后净资产两个口径）；"
        "② 担保对象分类——控股/全资子公司、股东或关联方、合并报表外第三方（含持股比例、资产负债率超 70% 部分）；"
        "③ 风险——有无诉讼/仲裁、逾期担保、违规担保、代偿与反担保、连带责任、担保集中度；"
        "④ 与有息负债、可转债、资产负债率、经营性现金流一起判断偿付压力（引用「资产负债集中分析」「现金流集中分析」两章结论，供整体健康评估汇总），不得把「授信额度」当「担保总额」。"
    )
    return "\n".join(lines)


def _ths_eps_forecast(code: str) -> pd.DataFrame:
    url = f"https://basic.10jqka.com.cn/new/{code}/worth.html"
    headers = {
        "User-Agent": _UA,
        "Referer": "https://basic.10jqka.com.cn/",
    }
    r = _requests.get(url, headers=headers, timeout=15)
    r.encoding = "gbk"
    dfs = pd.read_html(io.StringIO(r.text))
    for df in dfs:
        cols = [str(c) for c in df.columns]
        if any("每股收益" in c or "均值" in c for c in cols):
            return df
    return dfs[0] if dfs else pd.DataFrame()


def _sina_kline_fallback(code: str, start_date: str = None, end_date: str = None) -> pd.DataFrame:
    prefix = "sh" if code.startswith("6") else "sz"
    url = (
        "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        "CN_MarketData.getKLineData"
    )
    params = {
        "symbol": f"{prefix}{code}",
        "scale": "240",
        "ma": "no",
        "datalen": "800",
    }
    r = _requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    data = _json.loads(r.text)

    if not data:
        return pd.DataFrame()

    rows = []
    for item in data:
        rows.append({
            "Date": item["day"],
            "Open": float(item["open"]),
            "High": float(item["high"]),
            "Low": float(item["low"]),
            "Close": float(item["close"]),
            "Volume": int(item["volume"]),
        })

    df = pd.DataFrame(rows)
    df["Date"] = pd.to_datetime(df["Date"])

    if start_date:
        df = df[df["Date"] >= pd.to_datetime(start_date)]
    if end_date:
        df = df[df["Date"] <= pd.to_datetime(end_date)]

    return df


def _daily_kline(
    code: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[pd.DataFrame, str]:
    sina_err: Exception | None = None
    try:
        df = _sina_kline_fallback(code, start_date, end_date)
        if df is not None and not df.empty:
            return df, "sina HTTP"
        sina_err = ValueError(f"No data from sina for {code}")
    except Exception as e:
        sina_err = e

    try:
        df = _mootdx_call("bars", symbol=code, category=4, offset=800)
        if df is None or df.empty:
            raise ValueError(f"No data from mootdx for {code}")
        df = df.drop(
            columns=["datetime", "year", "month", "day", "hour", "minute"],
            errors="ignore",
        )
        df = df.reset_index()
        df = df.rename(
            columns={
                "datetime": "Date",
                "open": "Open",
                "close": "Close",
                "high": "High",
                "low": "Low",
                "volume": "Volume",
                "amount": "Amount",
            },
            errors="ignore",
        )
        df = _normalize_ohlcv_dates(df)
        if "Date" not in df.columns or df.empty:
            raise ValueError(f"mootdx returned no usable dates for {code}")
    except Exception as mootdx_err:
        logger.warning(
            "日K双源均失败 %s: sina(%r); mootdx(%r)", code, sina_err, mootdx_err
        )
        raise ValueError(f"No OHLCV data from sina/mootdx for {code}")

    logger.info(
        "新浪日K不可用(%r)，已降级到 mootdx(TCP) 备选源: %s", sina_err, code
    )
    return df, "mootdx (TCP) (fallback)"


def _last_ohlcv_date(df: pd.DataFrame) -> pd.Timestamp | None:
    if df is None or df.empty or "Date" not in df.columns:
        return None
    dates = pd.to_datetime(df["Date"], errors="coerce")
    if dates.dropna().empty:
        return None
    return dates.max().normalize()


def _normalize_ohlcv_dates(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty or "Date" not in df.columns:
        return df
    df = df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.normalize()
    return df.dropna(subset=["Date"])


def _needs_sina_supplement(df: pd.DataFrame, target_date: str | None) -> bool:
    if not target_date:
        return False
    last_date = _last_ohlcv_date(df)
    if last_date is None:
        return True
    target = pd.to_datetime(target_date).normalize()
    return last_date < target


def _merge_ohlcv(primary: pd.DataFrame, supplement: pd.DataFrame) -> pd.DataFrame:
    frames = [frame for frame in (primary, supplement) if frame is not None and not frame.empty]
    if not frames:
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Volume"])
    combined = pd.concat(frames, ignore_index=True)
    combined = _normalize_ohlcv_dates(combined)
    combined = combined.drop_duplicates(subset=["Date"], keep="last")
    combined = combined.sort_values("Date").reset_index(drop=True)
    return combined


_HS300_SINA_SYMBOL = "sh000300"


def _sina_close_series(full_symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    url = (
        "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        "CN_MarketData.getKLineData"
    )
    params = {"symbol": full_symbol, "scale": "240", "ma": "no", "datalen": "800"}
    r = _requests.get(url, params=params, headers={"User-Agent": _UA}, timeout=15)
    r.raise_for_status()
    text = r.text.strip()
    data = _json.loads(text) if text else []
    if not data:
        return pd.DataFrame(columns=["Date", "Close"])
    df = pd.DataFrame([{"Date": it["day"], "Close": float(it["close"])} for it in data])
    df["Date"] = pd.to_datetime(df["Date"])
    if start_date:
        df = df[df["Date"] >= pd.to_datetime(start_date)]
    if end_date:
        df = df[df["Date"] <= pd.to_datetime(end_date)]
    return df.sort_values("Date").reset_index(drop=True)


def get_astock_close_series(ticker: str, start_date: str, end_date: str) -> pd.DataFrame:
    try:
        code = _normalize_ticker(ticker)
    except Exception:
        return pd.DataFrame(columns=["Date", "Close"])
    prefix = "sh" if code.startswith("6") else "sz"
    return _sina_close_series(f"{prefix}{code}", start_date, end_date)


def get_hs300_close_series(start_date: str, end_date: str) -> pd.DataFrame:
    return _sina_close_series(_HS300_SINA_SYMBOL, start_date, end_date)


def _supplement_stale_ohlcv_with_sina(
    code: str,
    df: pd.DataFrame,
    target_date: str | None,
    start_date: str | None = None,
) -> tuple[pd.DataFrame, bool]:
    if not _needs_sina_supplement(df, target_date):
        return df, False
    try:
        sina_df = _sina_kline_fallback(code, start_date, target_date)
    except Exception as e:
        logger.warning("sina K-line supplement failed for %s: %s", code, e)
        return df, False
    if sina_df.empty:
        return df, False
    merged = _merge_ohlcv(df, sina_df)
    return merged, _last_ohlcv_date(merged) != _last_ohlcv_date(df)


def _load_ohlcv_astock(symbol: str, curr_date: str) -> pd.DataFrame:
    from .config import get_config

    code = _normalize_ticker(symbol)
    config = get_config()
    cache_dir = config.get(
        "data_cache_dir", os.path.expanduser("~/.kgstock/cache")
    )
    os.makedirs(cache_dir, exist_ok=True)

    cache_file = os.path.join(cache_dir, f"{code}-astock-daily.csv")

    if os.path.exists(cache_file):
        mtime = datetime.fromtimestamp(os.path.getmtime(cache_file))
        if mtime.date() == datetime.now().date():
            data = pd.read_csv(cache_file, on_bad_lines="skip", encoding="utf-8")
            data = _normalize_ohlcv_dates(data)
            data, supplemented = _supplement_stale_ohlcv_with_sina(
                code, data, curr_date, start_date=None
            )
            if supplemented:
                data.to_csv(cache_file, index=False, encoding="utf-8")
            cutoff = pd.to_datetime(curr_date)
            return data[data["Date"] <= cutoff]

    try:
        df, source = _daily_kline(code)
    except Exception as e:
        raise ValueError(f"No OHLCV data from sina/mootdx for {code}") from e
    df = df[["Date", "Open", "High", "Low", "Close", "Volume"]]

    if source != "sina HTTP":
        df, _ = _supplement_stale_ohlcv_with_sina(code, df, curr_date, start_date=None)

    df.to_csv(cache_file, index=False, encoding="utf-8")

    cutoff = pd.to_datetime(curr_date)
    return df[df["Date"] <= cutoff]


def _em_daily_turnover(code: str, start_date: str, end_date: str) -> dict[str, float]:
    market_code = 1 if code.startswith("6") else 0
    params = {
        "secid": f"{market_code}.{code}",
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f61",
        "klt": "101",
        "fqt": "1",
        "beg": str(start_date)[:10].replace("-", ""),
        "end": str(end_date)[:10].replace("-", ""),
    }
    r = _em_get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params=params,
        timeout=10,
    )
    klines = ((r.json() or {}).get("data") or {}).get("klines") or []

    out: dict[str, float] = {}
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 2:
            continue
        try:
            out[parts[0][:10]] = round(float(parts[1]), 4)
        except ValueError:
            continue
    return out


def _float_shares_astock(code: str) -> float | None:
    try:
        fin = _mootdx_call("finance", symbol=code)
        if fin is not None and not (isinstance(fin, pd.DataFrame) and fin.empty):
            row = fin.iloc[0] if isinstance(fin, pd.DataFrame) else fin
            value = float(row["liutongguben"])
            if value > 0:
                return value
    except Exception as e:
        logger.warning("mootdx float shares unavailable for %s: %s", code, e)

    try:
        quote = _tencent_quote([code]).get(code)
        if quote:
            price = quote.get("price") or 0
            float_mcap_yi = quote.get("float_mcap_yi") or 0
            if price > 0 and float_mcap_yi > 0:
                return float_mcap_yi * 1e8 / price
    except Exception as e:
        logger.warning("tencent float-share back-calc failed for %s: %s", code, e)
    return None


def _volume_unit_factor_from_source(data_source: str) -> int | None:
    if data_source.startswith("sina"):
        return 1
    if data_source.startswith("mootdx"):
        return 100
    return None


def _infer_volume_unit_factor(volumes, float_shares: float) -> int | None:
    values = [float(v) for v in volumes if v is not None and float(v) > 0]
    if not values or float_shares <= 0:
        return None
    median_volume = sorted(values)[len(values) // 2]
    ratio = median_volume / float_shares

    plausible = lambda r: 5e-4 <= r <= 0.6
    as_shares = plausible(ratio)
    as_lots = plausible(ratio * 100)
    if as_shares and not as_lots:
        return 1
    if as_lots and not as_shares:
        return 100
    return None


def get_stock_data(
    symbol: Annotated[str, "A-stock code (e.g. 688017, SH688017)"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    code = _normalize_ticker(symbol)

    try:
        df, data_source = _daily_kline(code, start_date, end_date)
    except Exception:
        return "K线数据获取失败：mootdx和新浪备用源均不可用，请检查网络连接"

    if data_source != "sina HTTP":
        df, supplemented = _supplement_stale_ohlcv_with_sina(code, df, end_date, start_date)
        if supplemented:
            data_source = f"{data_source} + sina HTTP supplement"
    else:
        supplemented = False

    start_dt = pd.to_datetime(start_date)
    end_dt = pd.to_datetime(end_date)
    df = df[(df["Date"] >= start_dt) & (df["Date"] <= end_dt)]

    if df.empty:
        return (
            f"No data found for A-stock '{code}' "
            f"between {start_date} and {end_date}"
        )

    for col in ["Open", "High", "Low", "Close"]:
        if col in df.columns:
            df[col] = df[col].round(2)

    columns = ["Date", "Open", "High", "Low", "Close", "Volume"]
    date_strs = list(pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d"))
    try:
        turnover_map = _em_daily_turnover(code, start_date, end_date)
    except Exception as e:
        if isinstance(e, _EmEndpointBlocked):
            logger.debug("eastmoney daily turnover skipped (breaker) for %s", code)
        else:
            logger.warning("eastmoney daily turnover failed for %s: %s", code, e)
        turnover_map = {}
    if turnover_map:
        df["Turnover(%)"] = [turnover_map.get(d) for d in date_strs]
        columns.append("Turnover(%)")
        turnover_note = (
            "# Turnover(%): 换手率，来自东财日K f61（官方口径 = 当日成交量/流通股本）\n"
        )
    else:
        float_shares = None if supplemented else _float_shares_astock(code)
        volumes = list(df["Volume"]) if "Volume" in df.columns else []
        unit_factor = None
        if float_shares:
            unit_factor = _volume_unit_factor_from_source(data_source)
            if unit_factor is None:
                unit_factor = _infer_volume_unit_factor(volumes, float_shares)
        if float_shares and unit_factor:
            df["Turnover(%)"] = [
                round(float(v) * unit_factor / float_shares * 100, 4)
                if v is not None and float(v) > 0
                else None
                for v in volumes
            ]
            columns.append("Turnover(%)")
            turnover_note = (
                "# Turnover(%): 换手率，**近似口径**——东财日K未能访问，改按"
                f"成交量/流通股本自算（流通股本取当前值 {float_shares:,.0f} 股；"
                "分析区间若发生过送转/解禁，早期数值会略偏）\n"
            )
        else:
            if supplemented:
                reason = (
                    "本次K线由 mootdx 与新浪两个源拼接而成，Volume 列同时含「手」和「股」两种单位，"
                    "逐行换算必有一半差 100 倍"
                )
            elif not float_shares:
                reason = "流通股本未取到（mootdx finance 与腾讯实时行情都不可用）"
            else:
                reason = (
                    "成交量单位判据未通过（Volume 到底是「股」还是「手」无法确定，"
                    "算出来的换手率会差 100 倍）"
                )
            turnover_note = (
                "# [数据缺失: 换手率] 东财日K未返回 f61，自算兜底也不成立："
                f"{reason}。其余各列不受影响。\n"
            )

    df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")
    csv_out = df[columns].to_csv(index=False)

    header = f"# Stock data for {code} (A-stock) from {start_date} to {end_date}\n"
    header += f"# Total records: {len(df)}\n"
    header += f"# Data source: {data_source}\n"
    header += turnover_note
    header += (
        f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
    )

    return header + csv_out


_INDICATOR_DESCRIPTIONS = {
    "close_50_sma": "50 SMA: Medium-term trend indicator.",
    "close_200_sma": "200 SMA: Long-term trend benchmark.",
    "close_10_ema": "10 EMA: Responsive short-term average.",
    # KG修改 2026-12-26（25日均线规律轮，用户指令；同步自 KGStock-Tui）—— 25日均线规律：
    # 股价（盘中＝实时价，收盘后＝最近收盘价）在 25 日均线上方且 5 日均线由下向上
    # 穿过 25 日均线＝买点提示；股价在 25 日均线下方且 5 日均线由上向下穿过＝卖点提示；
    # 25 日均线斜率＝近期股价升/跌趋势注记（不作信号门槛）。
    # stockstats 对 close_<N>_sma 动态计算，无需额外接线。
    # 【撤销】删本两条（市场分析师提示词同轮撤销，见其 KG修改 块）。
    "close_5_sma": "5 SMA: fast line of the 25-day MA rule (crosses the 25 SMA to time buy/sell points).",
    "close_25_sma": "25 SMA: baseline of the 25-day MA rule (price above + 5 SMA crossing up = buy point; price below + 5 SMA crossing down = sell point; its slope reads the recent trend).",
    "macd": "MACD: Momentum via EMA differences.",
    "macds": "MACD Signal: EMA smoothing of MACD line.",
    "macdh": "MACD Histogram: Gap between MACD and signal.",
    "rsi": "RSI: Momentum overbought/oversold indicator (70/30 thresholds).",
    "boll": "Bollinger Middle: 20 SMA basis for Bollinger Bands.",
    "boll_ub": "Bollinger Upper Band: 2 std devs above middle.",
    "boll_lb": "Bollinger Lower Band: 2 std devs below middle.",
    "atr": "ATR: Average True Range volatility measure.",
    "vwma": "VWMA: Volume-weighted moving average.",
    "mfi": "MFI: Money Flow Index (volume + price momentum).",
}


def get_indicators(
    symbol: Annotated[str, "A-stock code"],
    indicator: Annotated[
        str, "technical indicator (e.g. rsi, macd, close_50_sma)"
    ],
    curr_date: Annotated[str, "Current trading date, YYYY-mm-dd"],
    look_back_days: Annotated[int, "how many days to look back"],
) -> str:
    from stockstats import wrap

    code = _normalize_ticker(symbol)

    if indicator not in _INDICATOR_DESCRIPTIONS:
        raise ValueError(
            f"Indicator {indicator} not supported. "
            f"Choose from: {list(_INDICATOR_DESCRIPTIONS.keys())}"
        )

    try:
        data = _load_ohlcv_astock(code, curr_date)
        df = wrap(data)
        df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")

        df[indicator]

        ind_dict = {}
        for _, row in df.iterrows():
            d = row["Date"]
            v = row[indicator]
            ind_dict[d] = "N/A" if pd.isna(v) else str(round(float(v), 4))

        curr_dt = datetime.strptime(curr_date, "%Y-%m-%d")
        before = curr_dt - relativedelta(days=look_back_days)

        lines = []
        dt = curr_dt
        while dt >= before:
            ds = dt.strftime("%Y-%m-%d")
            val = ind_dict.get(ds, "N/A: Not a trading day (weekend or holiday)")
            lines.append(f"{ds}: {val}")
            dt -= relativedelta(days=1)

        result = (
            f"## {indicator} values for {code} "
            f"from {before.strftime('%Y-%m-%d')} to {curr_date}:\n\n"
            + "\n".join(lines)
            + "\n\n"
            + _INDICATOR_DESCRIPTIONS.get(indicator, "")
        )
        return result

    except Exception as e:
        return f"Error calculating {indicator} for {code}: {str(e)}"


def _fundamentals_info_fallback(code: str, lines: list) -> None:
    prefix = _get_prefix(code).upper()
    rows = _eastmoney_datacenter(
        "RPT_F10_ORG_BASICINFO",
        columns="SECURITY_CODE,BOARD_NAME_2LEVEL,LISTING_DATE",
        filter_str=f'(SECUCODE="{code}.{prefix}")',
        page_size=1,
    )
    if not rows:
        return
    row = rows[0]
    industry = str(row.get("BOARD_NAME_2LEVEL") or "").strip()
    listing = str(row.get("LISTING_DATE") or "")[:10]
    if industry:
        lines.append(f"行业: {industry}（数据中心 F10 兜底，东财个股信息接口本次受限）")
    if len(listing) == 10 and listing != "None":
        lines.append(f"上市日期: {listing}")


def get_fundamentals(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "current date"] = None,
) -> str:
    code = _normalize_ticker(ticker)

    try:
        lines = []
        if _is_historical(curr_date):
            lines.append(_snapshot_notice(curr_date, "估值与行情数据"))

        try:
            tq = _tencent_quote([code])
            if code in tq:
                q = tq[code]
                lines.extend(
                    [
                        f"Name: {q['name']}",
                        f"Price: {q['price']}",
                        f"PE (TTM): {q['pe_ttm']}",
                        f"PE (Static): {q['pe_static']}",
                        f"PB: {q['pb']}",
                        f"Market Cap (100M CNY): {q['mcap_yi']}",
                        f"Float Market Cap (100M CNY): {q['float_mcap_yi']}",
                        f"Turnover Rate: {q['turnover_pct']}%",
                        f"Change: {q['change_pct']}%",
                        f"Limit Up: {q['limit_up']}",
                        f"Limit Down: {q['limit_down']}",
                    ]
                )
        except Exception as e:
            logger.warning("Tencent quote failed for %s: %s", code, e)

        try:
            fin = _mootdx_call("finance", symbol=code)
            if fin is not None and not (
                isinstance(fin, pd.DataFrame) and fin.empty
            ):
                row = fin.iloc[0] if isinstance(fin, pd.DataFrame) else fin
                field_map = {
                    "eps": "EPS (Quarterly)",
                    "bvps": "Book Value Per Share",
                    "roe": "ROE (%)",
                    "profit": "Net Profit",
                    "income": "Revenue",
                    "liutongguben": "Float Shares",
                    "zongguben": "Total Shares",
                }
                idx = row.index if hasattr(row, "index") else []
                for field, label in field_map.items():
                    if field in idx:
                        val = row[field]
                        if val is not None and str(val) != "nan":
                            lines.append(f"{label}: {val}")
        except Exception as e:
            logger.warning("mootdx finance failed for %s: %s", code, e)

        try:
            market_code = 1 if code.startswith("6") else 0
            _info_url = "https://push2.eastmoney.com/api/qt/stock/get"
            _info_params = {
                "fltt": "2",
                "invt": "2",
                "fields": "f57,f58,f84,f85,f127,f116,f117,f189,f43",
                "secid": f"{market_code}.{code}",
            }
            r = _em_get(_info_url, params=_info_params, timeout=10)
            d = r.json().get("data", {})
            if d:
                if d.get("f127"):
                    lines.append(f"行业: {d['f127']}")
                if d.get("f84"):
                    lines.append(f"总股本: {d['f84']}")
                if d.get("f85"):
                    lines.append(f"流通股本: {d['f85']}")
                if d.get("f116"):
                    lines.append(f"总市值: {d['f116']}")
                if d.get("f117"):
                    lines.append(f"流通市值: {d['f117']}")
                if d.get("f189"):
                    lines.append(f"上市日期: {d['f189']}")
        except Exception as e:
            if isinstance(e, _EmEndpointBlocked):
                logger.debug("eastmoney push2 stock info skipped (breaker) for %s", code)
            else:
                logger.warning("eastmoney push2 stock info failed for %s: %s", code, e)
            try:
                _fundamentals_info_fallback(code, lines)
            except Exception as e2:
                logger.warning("fundamentals info fallback failed for %s: %s", code, e2)

        try:
            forecast_df = _ths_eps_forecast(code)
            if forecast_df is not None and not forecast_df.empty:
                lines.append("\n--- Consensus EPS Forecast (同花顺) ---")
                eps_by_year = {}
                for _, row in forecast_df.iterrows():
                    year = str(row.iloc[0]) if len(row) > 0 else ""
                    mean_eps_val = row.iloc[3] if len(row) > 3 else 0
                    count_val = row.iloc[1] if len(row) > 1 else 0
                    min_eps_val = row.iloc[2] if len(row) > 2 else "N/A"
                    max_eps_val = row.iloc[4] if len(row) > 4 else "N/A"
                    try:
                        mean_eps = float(mean_eps_val)
                    except (ValueError, TypeError):
                        mean_eps = 0
                    try:
                        count = int(count_val)
                    except (ValueError, TypeError):
                        count = 0
                    lines.append(
                        f"FY{year}: EPS={mean_eps} "
                        f"(range {min_eps_val}~{max_eps_val}, {count} analysts)"
                    )
                    if count < 3:
                        lines.append("  Warning: low coverage (<3 analysts)")
                    eps_by_year[year] = mean_eps

                try:
                    tq = _tencent_quote([code])
                    if code in tq:
                        price = tq[code]["price"]
                        years_sorted = sorted(eps_by_year.keys())
                        if years_sorted and eps_by_year.get(years_sorted[0], 0) > 0:
                            eps_cur = eps_by_year[years_sorted[0]]
                            fwd_pe = price / eps_cur
                            lines.append(
                                f"\nForward PE (FY{years_sorted[0]}): "
                                f"{fwd_pe:.1f}x (price={price}, EPS={eps_cur})"
                            )
                            if (
                                len(years_sorted) >= 2
                                and eps_by_year.get(years_sorted[1], 0) > 0
                            ):
                                eps_next = eps_by_year[years_sorted[1]]
                                cagr = eps_next / eps_cur - 1
                                if cagr > 0:
                                    peg = fwd_pe / (cagr * 100)
                                    lines.append(
                                        f"PEG: {peg:.2f} "
                                        f"(EPS CAGR={cagr * 100:.0f}%)"
                                    )
                                    if fwd_pe > 30:
                                        digest = math.log(fwd_pe / 30) / math.log(
                                            1 + cagr
                                        )
                                        lines.append(
                                            f"PE Digestion to 30x: {digest:.1f} years"
                                        )
                                    else:
                                        lines.append("PE already below 30x target")
                                else:
                                    lines.append(
                                        f"EPS declining ({cagr * 100:.0f}%), "
                                        f"PEG not applicable"
                                    )
                except Exception as e:
                    logger.warning("Forward PE calc failed for %s: %s", code, e)
        except Exception as e:
            logger.warning("Consensus EPS forecast failed for %s: %s", code, e)

        if not lines:
            return f"No fundamentals data found for A-stock '{code}'"

        header = f"# Company Fundamentals for {code} (A-stock)\n"
        header += (
            f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        )

        return header + "\n".join(lines)

    except Exception as e:
        return f"Error retrieving fundamentals for {code}: {str(e)}"


def _sina_stock_code(code: str) -> str:
    return f"{_get_prefix(code)}{code}"


_SINA_PUBLISHED = "_公告日"
_SINA_UPDATED = "_入库时间"
_SINA_BATCH_IMPORT_DAY = pd.Timestamp("2020-03-13")

_REPORT_DEADLINE_MONTHS = {3: 1, 6: 2, 9: 1, 12: 4}


def _report_deadline(report_date: pd.Series) -> pd.Series:
    deadline = report_date + pd.offsets.MonthEnd(4)
    for month, lag in _REPORT_DEADLINE_MONTHS.items():
        hit = report_date.dt.month == month
        deadline[hit] = report_date[hit] + pd.offsets.MonthEnd(lag)
    return deadline


def _sina_report_num(curr_date: str = None) -> int:
    if not curr_date:
        return 20
    try:
        days_back = (pd.Timestamp.now() - pd.to_datetime(curr_date)).days
    except (ValueError, TypeError):
        return 20
    return min(120, 20 + max(0, days_back) // 91)


def _get_financial_report_sina(
    code: str, report_type: str, freq: str, curr_date: str = None,
) -> pd.DataFrame:
    _report_type_map = {
        "资产负债表": "fzb",
        "利润表": "lrb",
        "现金流量表": "llb",
    }
    source_type = _report_type_map.get(report_type, "lrb")

    prefix = "sh" if code.startswith("6") else "sz"
    paper_code = f"{prefix}{code}"
    url = "https://quotes.sina.cn/cn/api/openapi.php/CompanyFinanceService.getFinanceReport2022"
    params = {
        "paperCode": paper_code,
        "source": source_type,
        "type": "0",
        "page": "1",
        "num": str(_sina_report_num(curr_date)),
    }
    r = _requests.get(url, params=params, headers={"User-Agent": _UA}, timeout=15)
    d = r.json()

    result = d.get("result", {}).get("data", {})
    items = result.get(source_type, [])

    if not isinstance(items, list) or not items:
        report_list = result.get("report_list")
        rows = []
        if isinstance(report_list, dict):
            for report_date, payload in report_list.items():
                if not isinstance(payload, dict):
                    continue
                row = {"报告日": report_date}
                parent = None
                for item in payload.get("data") or []:
                    if not isinstance(item, dict) or not item.get("item_title"):
                        continue
                    title = item["item_title"]
                    if item.get("item_display") != "缩进":
                        parent = title
                    elif title in row and parent:
                        title = f"{parent}-{title}"
                    if title in row:
                        title = f"{title}（{item.get('item_field') or len(row)}）"
                    row[title] = item.get("item_value")
                if len(row) > 1:
                    row[_SINA_PUBLISHED] = payload.get("publish_date")
                    row[_SINA_UPDATED] = payload.get("update_time")
                    rows.append(row)
        elif isinstance(report_list, list):
            rows = [x for x in report_list if isinstance(x, dict)]
        items = rows

    if not items:
        return pd.DataFrame()

    df = pd.DataFrame(items)

    if curr_date:
        if "报告日" not in df.columns:
            logger.warning(
                "新浪财报 %s %s 没有报告日列，无法判断分析日 %s 时是否已公布，按无数据处理",
                code, report_type, curr_date,
            )
            return pd.DataFrame()
        cutoff = pd.to_datetime(curr_date)
        report = pd.to_datetime(df["报告日"], errors="coerce")
        df["报告日"] = report
        nat = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
        published = (
            pd.to_datetime(df[_SINA_PUBLISHED], errors="coerce", format="%Y%m%d")
            if _SINA_PUBLISHED in df.columns else nat
        )
        updated = (
            pd.to_datetime(pd.to_numeric(df[_SINA_UPDATED], errors="coerce"), unit="s", utc=True)
            .dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
            if _SINA_UPDATED in df.columns else nat
        )
        published = published.where(published > report)
        batch = (updated.dt.normalize() == _SINA_BATCH_IMPORT_DAY) & (
            updated.map(updated.value_counts()) >= 3
        )
        year_later = report + pd.DateOffset(years=1)
        original_lost = (published.isna() | (published >= year_later)) & (
            updated.isna() | (updated >= year_later) | batch
        )
        available = (
            (published < cutoff)
            | (updated < cutoff)
            | (original_lost & (_report_deadline(report) < cutoff))
        )
        df = df[available]

    if "报告日" in df.columns:
        order = pd.to_datetime(df["报告日"], errors="coerce").sort_values(
            ascending=False, na_position="last"
        )
        df = df.loc[order.index]

    if freq.lower() == "annual" and "报告日" in df.columns:
        months = pd.to_datetime(df["报告日"], errors="coerce").dt.month
        df = df[months == 12]

    return df.drop(columns=[_SINA_PUBLISHED, _SINA_UPDATED], errors="ignore").head(8)


def get_balance_sheet(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    code = _normalize_ticker(ticker)

    try:
        df = _get_financial_report_sina(code, "资产负债表", freq, curr_date)

        if df.empty:
            return f"No balance sheet data found for A-stock '{code}'"

        csv_string = df.to_csv(index=False)

        header = f"# Balance Sheet for {code} (A-stock, {freq})\n"
        header += "# Data source: sina direct HTTP\n"
        header += (
            f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        )

        return header + csv_string

    except Exception as e:
        return f"Error retrieving balance sheet for {code}: {str(e)}"


def get_cashflow(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    code = _normalize_ticker(ticker)

    try:
        df = _get_financial_report_sina(code, "现金流量表", freq, curr_date)

        if df.empty:
            return f"No cash flow data found for A-stock '{code}'"

        csv_string = df.to_csv(index=False)

        header = f"# Cash Flow for {code} (A-stock, {freq})\n"
        header += "# Data source: sina direct HTTP\n"
        header += (
            f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        )

        return header + csv_string

    except Exception as e:
        return f"Error retrieving cash flow for {code}: {str(e)}"


def get_income_statement(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    code = _normalize_ticker(ticker)

    try:
        df = _get_financial_report_sina(code, "利润表", freq, curr_date)

        if df.empty:
            return f"No income statement data found for A-stock '{code}'"

        csv_string = df.to_csv(index=False)

        header = f"# Income Statement for {code} (A-stock, {freq})\n"
        header += "# Data source: sina direct HTTP\n"
        header += (
            f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        )

        return header + csv_string

    except Exception as e:
        return f"Error retrieving income statement for {code}: {str(e)}"


def _fetch_news_eastmoney(code: str, page_size: int = 20) -> list[dict]:
    url = "https://search-api-web.eastmoney.com/search/jsonp"
    inner_param = {
        "uid": "",
        "keyword": code,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {
            "cmsArticleWebOld": {
                "searchScope": "default",
                "sort": "default",
                "pageIndex": 1,
                "pageSize": page_size,
                "preTag": "",
                "postTag": "",
            }
        },
    }
    params = {
        "cb": "callback",
        "param": _json.dumps(inner_param, ensure_ascii=False),
        "_": "1",
    }
    headers = {
        "Referer": "https://so.eastmoney.com/",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
    }

    resp = _em_get(url, params=params, headers=headers, timeout=15)
    resp.raise_for_status()
    text = resp.text
    text = text[text.index("(") + 1 : text.rindex(")")]
    data = _json.loads(text)

    articles: list[dict] = []
    for item in data.get("result", {}).get("cmsArticleWebOld", []):
        articles.append({
            "title": item.get("title", ""),
            "content": item.get("content", ""),
            "time": item.get("date", ""),
            "source": item.get("mediaName", "东方财富"),
            "url": item.get("url", ""),
        })
    return articles


_SINA_NEWS_MAX_PAGES = int(os.environ.get("SINA_NEWS_MAX_PAGES", "30"))
_NEWS_MAX_ARTICLES = int(os.environ.get("NEWS_MAX_ARTICLES", "60"))


def _fetch_news_sina(
    code: str,
    until: "datetime | None" = None,
    max_pages: int = _SINA_NEWS_MAX_PAGES,
) -> list[dict]:
    prefix = _get_prefix(code)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        "Referer": "https://finance.sina.com.cn/",
    }

    articles: list[dict] = []
    page = 1
    while page <= max(1, max_pages):
        url = (
            f"https://vip.stock.finance.sina.com.cn/corp/view/"
            f"vCB_AllNewsStock.php?symbol={prefix}{code}&Page={page}"
        )
        resp = _requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        resp.encoding = "gb2312"
        rows = _re.findall(
            r"(\d{4}-\d{2}-\d{2})\s*(?:&nbsp;)*(\d{2}:\d{2})\s*(?:&nbsp;)*"
            r"<a[^>]+href='([^']+)'[^>]*>([^<]+)</a>",
            resp.text,
        )
        if not rows:
            break
        page_dates = []
        for date_str, time_str, link, title in rows:
            articles.append({
                "title": title.strip(),
                "content": "",
                "time": f"{date_str} {time_str}",
                "source": "新浪财经",
                "url": link,
            })
            try:
                page_dates.append(datetime.strptime(date_str, "%Y-%m-%d"))
            except ValueError:
                pass
        if until is not None and page_dates and min(page_dates) < until:
            break
        page += 1
    return articles


def get_news(
    ticker: Annotated[str, "A-stock code"],
    start_date: Annotated[str, "Start date yyyy-mm-dd"],
    end_date: Annotated[str, "End date yyyy-mm-dd"],
) -> str:
    code = _normalize_ticker(ticker)

    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")

    def _pub_dt(art: dict):
        try:
            return datetime.strptime(str(art.get("time", ""))[:10], "%Y-%m-%d")
        except (ValueError, TypeError):
            return None

    def _in_window(d) -> bool:
        return d is None or (start_dt <= d <= end_dt)

    articles: list[dict] = []
    source_label = ""

    try:
        articles = _fetch_news_eastmoney(code)
        source_label = "东方财富"
    except Exception as e:
        logger.warning("East Money news fetch failed for %s: %s", code, e)

    if not any(_in_window(_pub_dt(a)) for a in articles):
        try:
            sina_articles = _fetch_news_sina(code, until=start_dt)
            seen_titles = {str(a.get("title", "")).strip() for a in articles}
            for a in sina_articles:
                if str(a.get("title", "")).strip() not in seen_titles:
                    articles.append(a)
            if sina_articles:
                if any(_in_window(_pub_dt(a)) for a in articles):
                    source_label = (source_label + "+新浪财经") if source_label else "新浪财经"
                else:
                    source_label = "新浪财经"
        except Exception as e:
            logger.warning("Sina news fetch failed for %s: %s", code, e)

    if not articles:
        return f"No news found for A-stock '{code}'"

    dated = sorted(
        (a for a in articles if _in_window(_pub_dt(a))),
        key=lambda a: _pub_dt(a) or datetime.min,
        reverse=True,
    )

    truncated = len(dated) > _NEWS_MAX_ARTICLES
    dated = dated[:_NEWS_MAX_ARTICLES]

    news_str = ""
    for art in dated:
        title = art["title"]
        content = art.get("content", "")
        source = art.get("source", source_label)
        link = art.get("url", "")

        pub = _pub_dt(art)
        head = f"### {title} (source: {source}"
        if pub is not None:
            head += f", {pub:%Y-%m-%d}"
        news_str += head + ")\n"
        if content:
            snippet = content[:300] + "..." if len(content) > 300 else content
            news_str += f"{snippet}\n"
        if link and link != "nan":
            news_str += f"Link: {link}\n"
        news_str += "\n"

    if not dated:
        fetched_dates = [d for d in (_pub_dt(a) for a in articles) if d is not None]
        oldest = min(fetched_dates) if fetched_dates else None
        if oldest is not None and oldest > start_dt:
            return (
                f"No news found for A-stock '{code}' "
                f"between {start_date} and {end_date}\n"
                f"⚠️ [数据缺失] 新闻源实际最早只回溯到 {oldest:%Y-%m-%d}"
                f"（新浪列表深度有限、东财搜索近期返回空），早于该日期的区间**无法判定**"
                f"是否真的没有新闻，不得据此推断『当时无消息面』。"
            )
        return (
            f"No news found for A-stock '{code}' "
            f"between {start_date} and {end_date}"
        )

    if truncated:
        news_str += (
            f"\n⚠️ 窗口内稿件超过 {_NEWS_MAX_ARTICLES} 条，已按时间倒序仅保留最近 "
            f"{_NEWS_MAX_ARTICLES} 条（可用环境变量 NEWS_MAX_ARTICLES 调整）。\n"
        )

    return (
        f"## {code} (A-stock) News, from {start_date} to {end_date}:\n\n"
        + news_str
    )


_GLOBAL_NEWS_MAX_PAGES = int(os.environ.get("GLOBAL_NEWS_MAX_PAGES", "10"))


def get_global_news(
    curr_date: Annotated[str, "Current date yyyy-mm-dd"],
    look_back_days: Annotated[int, "Days to look back"] = 7,
    limit: Annotated[int, "Max articles"] = 10,
) -> str:
    start_dt = datetime.strptime(curr_date, "%Y-%m-%d") - relativedelta(
        days=look_back_days
    )
    end_dt = datetime.strptime(curr_date, "%Y-%m-%d")
    start_date = start_dt.strftime("%Y-%m-%d")

    all_news: list[dict] = []
    fetched_times: list[datetime] = []

    try:
        import hashlib

        cls_url = "https://www.cls.cn/v1/roll/get_roll_list"
        cls_params = {
            "app": "CailianpressWeb",
            "os": "web",
            "sv": "8.4.6",
            "rn": str(limit),
            "category": "",
        }
        _cls_query = "&".join(f"{k}={v}" for k, v in sorted(cls_params.items()))
        cls_params["sign"] = hashlib.md5(
            hashlib.sha1(_cls_query.encode()).hexdigest().encode()
        ).hexdigest()
        cls_headers = {"User-Agent": _UA, "Referer": "https://www.cls.cn/"}
        r_cls = _requests.get(cls_url, params=cls_params, headers=cls_headers, timeout=10)
        r_cls.raise_for_status()
        d_cls = r_cls.json()
        for item in (d_cls.get("data") or {}).get("roll_data", []):
            title = item.get("title", "") or item.get("brief", "")
            content = item.get("content", "") or item.get("brief", "")
            ctime = item.get("ctime", "")
            pub_time = ""
            pub_dt = None
            if ctime:
                try:
                    pub_dt = datetime.fromtimestamp(int(ctime))
                    pub_time = pub_dt.strftime("%Y-%m-%d %H:%M")
                except (ValueError, TypeError, OSError):
                    pub_time = str(ctime)
            if pub_dt is not None:
                fetched_times.append(pub_dt)
            all_news.append({
                "title": title,
                "content": content,
                "time": pub_time,
                "source": "CLS Wire",
                "_dt": pub_dt,
            })
    except Exception as e:
        logger.warning("CLS news fetch failed: %s", e)

    try:
        em_url = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
        cursor = ""
        for _page_i in range(_GLOBAL_NEWS_MAX_PAGES):
            em_params = {
                "client": "web",
                "biz": "web_724",
                "fastColumn": "102",
                "sortEnd": cursor,
                "pageSize": "100",
                "req_trace": str(uuid.uuid4()),
            }
            em_headers = {"User-Agent": _UA, "Referer": "https://kuaixun.eastmoney.com/"}
            r_em = _em_get(em_url, params=em_params, headers=em_headers, timeout=10)
            d_em = r_em.json()
            dd_em = d_em.get("data") or {}
            fast_list = dd_em.get("fastNewsList") or []
            if not fast_list:
                break
            page_times: list[datetime] = []
            for item in fast_list:
                title = item.get("title", "")
                summary = item.get("summary", "")[:200]
                pub_time = item.get("showTime", "")
                pub_dt = None
                try:
                    pub_dt = datetime.strptime(str(pub_time)[:19], "%Y-%m-%d %H:%M:%S")
                except (ValueError, TypeError):
                    pass
                if pub_dt is not None:
                    fetched_times.append(pub_dt)
                    page_times.append(pub_dt)
                all_news.append({
                    "title": title,
                    "content": summary,
                    "time": pub_time,
                    "source": "Eastmoney Global",
                    "_dt": pub_dt,
                })
            next_cursor = str(dd_em.get("sortEnd") or "")
            if not next_cursor or next_cursor == cursor:
                break
            if page_times and min(page_times).date() < start_dt.date():
                break
            cursor = next_cursor
    except Exception as e:
        logger.warning("Eastmoney global news fetch failed: %s", e)

    if not all_news:
        return f"No global news found for {curr_date}"

    in_window = [
        n for n in all_news
        if n.get("_dt") is None
        or start_dt.date() <= n["_dt"].date() <= end_dt.date()
    ]
    in_window.sort(key=lambda n: n.get("_dt") or datetime.min, reverse=True)

    seen: set[str] = set()
    unique: list[dict] = []
    for n in in_window:
        if n["title"] not in seen:
            seen.add(n["title"])
            unique.append(n)

    covered_from = min(fetched_times) if fetched_times else None
    partial_cover = (
        covered_from is not None and covered_from.date() > start_dt.date()
    )

    if not unique:
        gap = (
            f"⚠️ [数据缺失] 窗口内未取到任何稿件：CLS/东财7x24 为滚动快讯源、无更早归档接口，"
            f"本次实际只回溯到 {covered_from:%Y-%m-%d}（早于该日的区间**无法判定**是否真的没有"
            f"新闻，不得据此推断『当时无事件』）。宏观政策原文需另行取证。"
            if partial_cover
            else "窗口内无可返回稿件（数据源已覆盖到窗口起点附近，可能确实没有相关快讯）。"
        )
        return (
            f"## China & Global Market News, from {start_date} to {curr_date}:\n\n{gap}"
        )

    news_str = ""
    for n in unique[:limit]:
        news_str += f"### {n['title']} (source: {n['source']})\n"
        if n.get("content"):
            snippet = (
                n["content"][:300] + "..."
                if len(n["content"]) > 300
                else n["content"]
            )
            news_str += f"{snippet}\n"
        news_str += "\n"

    header = f"## China & Global Market News, from {start_date} to {curr_date}:\n\n"
    if partial_cover:
        header += (
            f"⚠️ 回溯覆盖说明：本次稿件最早只到 {covered_from:%Y-%m-%d}，"
            f"{start_date} 至该日之间的内容源端已不可得（滚动快讯无更早归档），"
            f"并非『当时没有新闻』。\n\n"
        )
    return header + news_str


def _fmt_signed_int(v) -> str:
    if v is None:
        return "-"
    try:
        return f"{int(v):+,}"
    except (TypeError, ValueError):
        return str(v)


def _insider_fallback_f10(code: str) -> str:
    try:
        text = _mootdx_call("F10", symbol=code, name="股东研究")

        if text is None:
            return (
                f"No insider/shareholder data found for A-stock '{code}'"
                "（服务器未返回 F10 栏目目录）"
            )
        if isinstance(text, dict):
            hit = next(
                (v for k, v in text.items() if "股东" in str(k) and isinstance(v, str)),
                None,
            )
            if not hit or not hit.strip():
                cats = "、".join(str(k) for k in text) or "（空）"
                return (
                    f"No insider/shareholder data found for A-stock '{code}': 当前通达信服务器的"
                    f" F10 栏目目录仅含 [{cats}]，未包含「股东研究」——这是该服务器栏目下发范围的"
                    "限制，并非该股没有股东数据；换服务器或稍后重试可能恢复。"
                )
            text = hit

        if not text or not text.strip():
            return f"No insider/shareholder data found for A-stock '{code}'"

        header = f"# Shareholder Research for {code} (A-stock)\n"
        header += "# Note: A-stock equivalent of insider transactions\n"
        header += "# Data source: mootdx F10\n"
        header += (
            f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        )

        import re

        sec4_hits = list(re.finditer(r"\r?\n【4\.股东变化】\r?\n", text))
        if sec4_hits:
            sec4_pos = sec4_hits[-1].start()
            before_sec4 = text[:sec4_pos]
            sec4_text = text[sec4_pos:]
            cut_at = 2000
            if len(sec4_text) > cut_at:
                sec4_text = (
                    sec4_text[:cut_at]
                    + "\n\n(... older shareholder history omitted, "
                    f"{len(text) - sec4_pos - cut_at} chars truncated ...)"
                )
            text = before_sec4 + sec4_text

        return header + text

    except Exception as e:
        return f"Error retrieving insider/shareholder data for {code}: {str(e)}"


def get_insider_transactions(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[
        str,
        "Analysis date YYYY-MM-DD; default today. Pass the trade date when replaying history.",
    ] = None,
) -> str:
    code = _normalize_ticker(ticker)

    try:
        ref_dt = (
            datetime.strptime(str(curr_date)[:10], "%Y-%m-%d")
            if curr_date
            else datetime.now()
        )
    except ValueError:
        ref_dt = datetime.now()
    start_str = (ref_dt - relativedelta(months=6)).strftime("%Y-%m-%d")
    end_str = ref_dt.strftime("%Y-%m-%d")

    exec_rows, hold_rows = None, None
    exec_err = hold_err = ""
    try:
        exec_rows = _eastmoney_datacenter(
            "RPT_EXECUTIVE_HOLD_DETAILS",
            filter_str=(
                f"(SECURITY_CODE=\"{code}\")"
                f"(CHANGE_DATE>='{start_str}')(CHANGE_DATE<='{end_str}')"
            ),
            page_size=100,
            sort_columns="CHANGE_DATE",
            sort_types="-1",
        )
    except Exception as e:
        exec_err = _conn_error_brief(e)
    try:
        hold_rows = _eastmoney_datacenter(
            "RPT_SHARE_HOLDER_INCREASE",
            filter_str=(
                f"(SECURITY_CODE=\"{code}\")"
                f"(NOTICE_DATE>='{start_str}')(NOTICE_DATE<='{end_str}')"
            ),
            page_size=100,
            sort_columns="NOTICE_DATE",
            sort_types="-1",
        )
    except Exception as e:
        hold_err = _conn_error_brief(e)

    if exec_rows is None and hold_rows is None:
        return _insider_fallback_f10(code)

    lines = [
        f"# 内部人/股东交易明细 | {code} | 近6个月 ({start_str} ~ {end_str})",
        "# Data source: 东方财富数据中心（高管持股变动 + 股东增减持公告）",
        "",
        "## 高管持股变动（董监高及其关联人直接买卖）",
    ]
    if exec_rows is None:
        lines.append(f"查询失败：{exec_err}")
    elif not exec_rows:
        lines.append(
            f"{start_str} ~ {end_str} 无董监高及其关联人买卖记录"
            "（接口正常返回空，是「无交易」而非数据缺失）。"
        )
    else:
        up = sum(1 for r in exec_rows if (r.get("CHANGE_SHARES") or 0) > 0)
        down = sum(1 for r in exec_rows if (r.get("CHANGE_SHARES") or 0) < 0)
        net_shares = sum(r.get("CHANGE_SHARES") or 0 for r in exec_rows)
        lines.append(
            f"共 {len(exec_rows)} 笔：增持 {up} 笔 / 减持 {down} 笔，"
            f"净变动 {_fmt_signed_int(net_shares)} 股"
        )
        lines.append("变动日期 | 变动人 | 职务(与董监高关系) | 变动股数 | 均价 | 金额(万) | 原因 | 变动后持股")
        for row in exec_rows:
            after_hold = row.get("END_HOLD_NUM")
            if after_hold is None:
                after_hold = row.get("CHANGE_AFTER_HOLDNUM")
            amount = row.get("CHANGE_AMOUNT")
            lines.append(
                f"  {str(row.get('CHANGE_DATE', ''))[:10]} "
                f"| {row.get('PERSON_NAME', '')} "
                f"| {row.get('POSITION_NAME', '')}(关系:{row.get('PERSON_DSE_RELATION') or '未知'}) "
                f"| {_fmt_signed_int(row.get('CHANGE_SHARES'))} "
                f"| {row.get('AVERAGE_PRICE') if row.get('AVERAGE_PRICE') is not None else '-'} "
                f"| {f'{amount / 1e4:.1f}' if isinstance(amount, (int, float)) else '-'} "
                f"| {row.get('CHANGE_REASON', '')} "
                f"| {after_hold if after_hold is not None else '-'}"
            )

    lines.append("")
    lines.append("## 股东增减持公告（持股 5%+ 股东及董监高披露口径）")
    if hold_rows is None:
        lines.append(f"查询失败：{hold_err}")
    elif not hold_rows:
        lines.append(
            f"{start_str} ~ {end_str} 无股东增减持公告"
            "（接口正常返回空，是「无公告」而非数据缺失）。"
        )
    else:
        lines.append(f"共 {len(hold_rows)} 条公告：")
        lines.append("公告日期 | 股东名称 | 方向 | 变动数量(万股) | 变动后持股(万股) | 变动后占总股本(%) | 交易途径")
        for row in hold_rows:
            lines.append(
                f"  {str(row.get('NOTICE_DATE', ''))[:10]} "
                f"| {row.get('HOLDER_NAME', '')} "
                f"| {row.get('DIRECTION', '')} "
                f"| {row.get('CHANGE_NUM_SYMBOL') if row.get('CHANGE_NUM_SYMBOL') is not None else row.get('CHANGE_NUM', '-')} "
                f"| {row.get('AFTER_HOLDER_NUM') if row.get('AFTER_HOLDER_NUM') is not None else '-'} "
                f"| {row.get('HOLD_RATIO') if row.get('HOLD_RATIO') is not None else '-'} "
                f"| {row.get('MARKET', '')}"
            )

    return "\n".join(lines)


def get_profit_forecast(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "current date — 用于判断是否在复盘历史"] = None,
) -> str:
    code = _normalize_ticker(ticker)

    try:
        df = _ths_eps_forecast(code)

        if df is None or df.empty:
            return f"No analyst coverage found for A-stock '{code}'"

        lines = [
            f"# Consensus EPS Forecast for {code} (A-stock)",
            f"# Source: 同花顺 analyst consensus (direct HTTP)",
            f"# Retrieved: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
        ]
        if _is_historical(curr_date):
            lines.insert(0, _snapshot_notice(curr_date, "分析师一致预期"))

        eps_by_year = {}
        for _, row in df.iterrows():
            year = str(row.iloc[0]) if len(row) > 0 else ""
            count_val = row.iloc[1] if len(row) > 1 else 0
            mean_eps_val = row.iloc[3] if len(row) > 3 else 0
            min_eps_val = row.iloc[2] if len(row) > 2 else "N/A"
            max_eps_val = row.iloc[4] if len(row) > 4 else "N/A"
            try:
                count = int(count_val)
            except (ValueError, TypeError):
                count = 0
            try:
                mean_eps = float(mean_eps_val)
            except (ValueError, TypeError):
                mean_eps = 0
            lines.append(
                f"FY{year}: EPS={mean_eps} (range {min_eps_val}~{max_eps_val}), "
                f"analysts={count}"
            )
            if count < 3:
                lines.append("  Warning: low coverage (<3 analysts)")
            eps_by_year[year] = mean_eps

        try:
            tq = _tencent_quote([code])
            if code in tq:
                price = tq[code]["price"]
                pe_ttm = tq[code]["pe_ttm"]
                lines.append(f"\nCurrent: price={price}, PE(TTM)={pe_ttm}")

                years_sorted = sorted(eps_by_year.keys())
                if years_sorted and eps_by_year.get(years_sorted[0], 0) > 0:
                    eps_cur = eps_by_year[years_sorted[0]]
                    fwd_pe = price / eps_cur
                    lines.append(
                        f"Forward PE (FY{years_sorted[0]}): {fwd_pe:.1f}x"
                    )
                    if (
                        len(years_sorted) >= 2
                        and eps_by_year.get(years_sorted[1], 0) > 0
                    ):
                        eps_next = eps_by_year[years_sorted[1]]
                        cagr = eps_next / eps_cur - 1
                        if cagr > 0:
                            peg = fwd_pe / (cagr * 100)
                            lines.append(
                                f"PEG: {peg:.2f} (CAGR={cagr * 100:.0f}%)"
                            )
                            if fwd_pe > 30:
                                digest = math.log(fwd_pe / 30) / math.log(
                                    1 + cagr
                                )
                                lines.append(
                                    f"PE Digestion to 30x: {digest:.1f} years"
                                )
                        else:
                            lines.append(
                                f"EPS declining ({cagr * 100:.0f}%), "
                                f"PEG not applicable"
                            )
        except Exception as e:
            logger.warning("Forward PE calc failed for %s: %s", code, e)

        return "\n".join(lines)

    except Exception as e:
        return f"Error retrieving profit forecast for {code}: {str(e)}"


_THS_SESSION = _requests.Session()
_THS_RETRY_ATTEMPTS = int(os.environ.get("THS_RETRY_ATTEMPTS", "3"))
_THS_RETRY_BASE_DELAY = float(os.environ.get("THS_RETRY_BASE_DELAY", "1.0"))


def _ths_get_json(url, headers=None, timeout=10):
    last_exc = None
    for attempt in range(_THS_RETRY_ATTEMPTS):
        try:
            r = _THS_SESSION.get(url, headers=headers, timeout=timeout)
            body = (r.text or "").strip()
            if r.status_code == 200 and body[:1] in ("{", "["):
                return _json.loads(body)
            last_exc = ValueError(
                f"HTTP {r.status_code} 返回非 JSON body（{len(body)} 字符）"
            )
        except (
            _requests.exceptions.ConnectionError,
            _requests.exceptions.ChunkedEncodingError,
            _json.JSONDecodeError,
        ) as exc:
            last_exc = exc
            if not isinstance(exc, _json.JSONDecodeError):
                _THS_SESSION.close()
        if attempt < _THS_RETRY_ATTEMPTS - 1:
            time.sleep(_THS_RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0.0, 0.5))
    raise ValueError(
        f"同花顺接口连续 {_THS_RETRY_ATTEMPTS} 次失败（空响应/断连），重试已用尽：{last_exc}"
    )


def get_hot_stocks(
    curr_date: Annotated[str, "Date YYYY-MM-DD, empty string for today"] = "",
) -> str:
    if not curr_date or curr_date.strip() == "":
        curr_date = datetime.now().strftime("%Y-%m-%d")

    try:
        url = (
            f"http://zx.10jqka.com.cn/event/api/getharden/"
            f"date/{curr_date}/orderby/date/orderway/desc/charset/GBK/"
        )
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "Chrome/117.0.0.0 Safari/537.36"
            )
        }
        data = _ths_get_json(url, headers=headers, timeout=10)

        if data.get("errocode", 0) != 0:
            return f"同花顺 API error: {data.get('errormsg', 'unknown')}"

        rows = data.get("data") or []
        if not rows:
            return (
                f"No hot stocks data for {curr_date} "
                f"(may be non-trading day or data not yet available)"
            )

        lines = [
            f"# Hot Stocks with Topic Attribution ({curr_date})",
            f"# Source: 同花顺 editorial (human-curated reason tags)",
            f"# Total: {len(rows)} stocks",
            "",
        ]

        from collections import Counter

        all_tags: list[str] = []

        for row in rows:
            code = row.get("code", "")
            name = row.get("name", "")
            reason = row.get("reason", "")
            zhangfu = row.get("zhangfu", "")
            huanshou = row.get("huanshou", "")
            chengjiaoe = row.get("chengjiaoe", "")
            dde = row.get("ddejingliang", "")

            lines.append(
                f"{code} {name}: +{zhangfu}% "
                f"换手{huanshou}% 成交额{chengjiaoe} "
                f"大单净量{dde} | {reason}"
            )

            if reason:
                tags = [t.strip() for t in str(reason).split("+") if t.strip()]
                all_tags.extend(tags)

        if all_tags:
            cnt = Counter(all_tags)
            lines.append(f"\n## Theme Frequency (top 15)")
            for tag, n in cnt.most_common(15):
                lines.append(f"  {tag}: {n} stocks")

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching hot stocks for {curr_date}: {str(e)}"


def _northbound_cache_path() -> str:
    from .config import get_config

    config = get_config()
    cache_dir = config.get(
        "data_cache_dir", os.path.expanduser("~/.kgstock/cache")
    )
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "northbound_daily.csv")


def _save_northbound_snapshot(
    date_str: str, hgt: float | None, sgt: float | None
) -> None:
    import csv

    path = _northbound_cache_path()
    existing: dict[str, tuple[str, str]] = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if len(row) >= 3:
                    existing[row[0]] = (row[1], row[2])
    existing[date_str] = (
        "" if hgt is None else f"{hgt:.2f}",
        "" if sgt is None else f"{sgt:.2f}",
    )

    known_dates = sorted(existing.keys())
    if len(known_dates) > 1:
        previous = known_dates[-2] if known_dates[-1] == date_str else known_dates[-1]
        candidate = existing[date_str]
        if any(candidate) and existing[previous] == candidate:
            logger.warning(
                "northbound snapshot skipped: %s duplicates %s (upstream replaying one session)",
                date_str,
                previous,
            )
            return

    sorted_dates = sorted(existing.keys())
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "hgt", "sgt"])
        for d in sorted_dates:
            writer.writerow([d, existing[d][0], existing[d][1]])


def _load_northbound_history(
    n: int = 20,
) -> list[tuple[str, float | None, float | None]]:
    import csv

    path = _northbound_cache_path()
    if not os.path.exists(path):
        return []

    def _num(value: str) -> float | None:
        try:
            return float(value)
        except ValueError:
            return None

    rows: list[tuple[str, float | None, float | None]] = []
    with open(path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if len(row) >= 3:
                hgt = _num(row[1])
                sgt = _num(row[2])
                if hgt is None and sgt is None:
                    continue
                rows.append((row[0], hgt, sgt))
    return rows[-n:]


_NORTHBOUND_NETBUY_UNDISCLOSED_SINCE = "2024-08-16"


def _hexin_daychart() -> dict:
    import requests

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "Chrome/117.0.0.0 Safari/537.36"
        ),
        "Host": "data.hexin.cn",
        "Referer": "https://data.hexin.cn/",
    }
    r = requests.get(
        "https://data.hexin.cn/market/hsgtApi/method/dayChart/",
        headers=headers,
        timeout=10,
    )
    return r.json()


def _em_northbound_daily(curr_date: str = "", limit: int = 20) -> list[dict]:
    page_size = limit
    if _is_historical(curr_date):
        gap_days = (
            _market_today()
            - datetime.strptime(str(curr_date)[:10], "%Y-%m-%d").date()
        ).days
        page_size = min(500, limit + int(gap_days * 0.7) + 20)

    params = {
        "reportName": "RPT_MUTUAL_DEAL_HISTORY",
        "columns": "TRADE_DATE,NET_DEAL_AMT,DEAL_AMT,DEAL_NUM,INDEX_CHANGE_RATE",
        "single": "0",
        "sortColumns": "TRADE_DATE",
        "sortTypes": "-1",
        "pageSize": str(page_size),
        "pageNumber": "1",
        "filter": '(MUTUAL_TYPE="005")',
    }
    r = _em_get(
        _DATACENTER_URL,
        params=params,
        headers={"Referer": "https://data.eastmoney.com/"},
        timeout=12,
    )
    rows = ((r.json() or {}).get("result") or {}).get("data") or []

    out: list[dict] = []
    for row in rows:
        day = str(row.get("TRADE_DATE") or "")[:10]
        if not day:
            continue
        out.append(
            {
                "date": day,
                "net_amt": row.get("NET_DEAL_AMT"),
                "deal_amt": row.get("DEAL_AMT"),
                "deal_num": row.get("DEAL_NUM"),
                "index_change": row.get("INDEX_CHANGE_RATE"),
            }
        )
    return out


def get_northbound_flow(
    curr_date: Annotated[str, "Date YYYY-MM-DD"],
    include_history: Annotated[
        bool, "Include historical daily data (last 20 trading days)"
    ] = False,
) -> str:
    historical = _is_historical(curr_date)

    lines = [
        f"# Northbound Capital Flow ({curr_date})",
        "# Source: 同花顺 hsgtApi(当日分钟级) + 东财 RPT_MUTUAL_DEAL_HISTORY(每日) + 本地缓存",
        "",
    ]

    try:
        daily = _em_northbound_daily(curr_date, limit=20)
        daily_ok = True
    except Exception as e:
        logger.warning("eastmoney northbound history failed: %s", e)
        daily, daily_ok = [], False
    if historical:
        cutoff = str(curr_date)[:10]
        daily = [row for row in daily if row["date"] <= cutoff]
    daily = sorted(daily, key=lambda row: row["date"])
    session_date = daily[-1]["date"] if daily else None

    hgt_close: float | None = None
    sgt_close: float | None = None
    got_realtime = False
    realtime_ok = False

    if historical:
        lines.append(
            f"⚠️ 已略去实时分钟级流向：同花顺该接口只提供**当天**的分钟序列、"
            f"没有 {curr_date} 的历史时点值，复盘时再取今天的就是未来函数。"
            f"下面只给每日历史。\n"
        )
    else:
        try:
            d = _hexin_daychart()
            realtime_ok = True
        except Exception as e:
            lines.append(
                f"⚠️ 当日分钟级北向流向本次未取到（{type(e).__name__}），下面只给每日历史。"
            )

        if realtime_ok:
            times = d.get("time") or []
            hgt = d.get("hgt") or []
            sgt = d.get("sgt") or []
            hgt_fresh = bool(times) and len(hgt) == len(times)
            sgt_fresh = bool(times) and len(sgt) == len(times)

            if times and (hgt_fresh or sgt_fresh):
                lines.append("## Realtime (当日累计净买入, 亿元)")
                n = len(times)
                for i in range(max(0, n - 10), n):
                    h = f"HGT={hgt[i]}" if hgt_fresh else ""
                    s = f" SGT={sgt[i]}" if sgt_fresh else ""
                    lines.append(f"  {times[i]}:{h}{s}")

                if hgt_fresh:
                    hgt_close = float(hgt[-1])
                if sgt_fresh:
                    sgt_close = float(sgt[-1])
                got_realtime = True

                parts = [
                    f"\nClose({session_date or '当日'}):",
                    (
                        f"HGT(沪股通)={hgt_close:.2f}亿"
                        if hgt_close is not None
                        else "HGT(沪股通)=未取到"
                    ),
                    (
                        f"SGT(深股通)={sgt_close:.2f}亿"
                        if sgt_close is not None
                        else "SGT(深股通)=当日已停更"
                    ),
                ]
                if hgt_close is not None and sgt_close is not None:
                    total = hgt_close + sgt_close
                    parts.append(f"Total={total:.2f}亿")
                    lines.append(" ".join(parts))
                    if total > 0:
                        lines.append("Signal: Net northbound INFLOW (bullish)")
                    elif total < 0:
                        lines.append("Signal: Net northbound OUTFLOW (bearish)")
                else:
                    lines.append(" ".join(parts))
                    if hgt_close is not None:
                        label, value = "沪股通", hgt_close
                    else:
                        label, value = "深股通", sgt_close
                    if value is not None and value != 0:
                        lines.append(
                            f"Signal: {label}{'净流入 (偏多)' if value > 0 else '净流出 (偏空)'}"
                            "；北向合计因另一渠道当日停更**无法计算**"
                        )

            if not times:
                lines.append(
                    "当日无分钟级数据（周末或节假日休市属正常），下面只给每日历史。"
                )

            if times and not sgt_fresh:
                lines.append(
                    "\n⚠️ 深股通(SGT)当日分钟序列不完整（上游盘中即停止更新，末段是冻结的"
                    "常数），因此**不能**给出深股通当日值、也不能计算北向合计。自 "
                    f"{_NORTHBOUND_NETBUY_UNDISCLOSED_SINCE} 起交易所已停止披露北向资金当日"
                    "成交净买额；外资态度请以下面的每日成交总额趋势 + 沪股通口径为准，"
                    "不要引用任何「北向合计净买入」的数字。"
                )

            if got_realtime:
                if session_date:
                    _save_northbound_snapshot(
                        session_date,
                        hgt_close if hgt_fresh else None,
                        sgt_close if sgt_fresh else None,
                    )
                else:
                    logger.warning(
                        "northbound snapshot skipped: session date unknown for %s",
                        curr_date,
                    )

    if include_history:
        lines.append("\n## Historical Daily (亿元)")
        if daily:
            has_net = any(row.get("net_amt") is not None for row in daily)
            if has_net:
                lines.append(
                    "Date       | 净买入   | 成交总额 | 成交笔数 | 指数涨跌"
                )
            else:
                lines.append(
                    "Date       | 成交总额 | 成交笔数 | 指数涨跌"
                )
            for row in daily:
                deal_yi = (
                    f"{float(row['deal_amt']) / 100:.2f}"
                    if row.get("deal_amt") is not None
                    else "N/A"
                )
                num = (
                    f"{int(row['deal_num']):,}"
                    if row.get("deal_num") is not None
                    else "N/A"
                )
                chg = (
                    f"{float(row['index_change']):+.2f}%"
                    if row.get("index_change") is not None
                    else "N/A"
                )
                if has_net:
                    net_yi = (
                        f"{float(row['net_amt']) / 100:+.2f}"
                        if row.get("net_amt") is not None
                        else "未披露"
                    )
                    lines.append(
                        f"  {row['date']}: 净买入={net_yi} 成交总额={deal_yi} "
                        f"笔数={num} 指数={chg}"
                    )
                else:
                    lines.append(
                        f"  {row['date']}: 成交总额={deal_yi} 笔数={num} 指数={chg}"
                    )

            amounts = [
                (row["date"], float(row["deal_amt"]) / 100)
                for row in daily
                if row.get("deal_amt") is not None
            ]
            if amounts:
                avg_deal = sum(v for _, v in amounts) / len(amounts)
                latest_date, latest_deal = amounts[-1]
                lines.append(
                    f"\n{len(amounts)}-day average 成交总额: {avg_deal:.2f}亿"
                )
                lines.append(
                    f"{latest_date} vs avg: {latest_deal - avg_deal:+.2f}亿 "
                    f"({'放量' if latest_deal >= avg_deal else '缩量'}，"
                    f"成交总额是净买入停披后唯一可比的北向活跃度指标)"
                )
            if not has_net:
                lines.append(
                    f"\n⚠️ 口径说明：交易所自 {_NORTHBOUND_NETBUY_UNDISCLOSED_SINCE} 起"
                    "停止披露北向资金**当日成交净买额**（东财该字段为 null），所以这里给的是"
                    "**成交总额/笔数**趋势。它只能说明外资交易活跃度与参与度变化，"
                    "**不能**当作净流入/流出的方向信号；把它写成「北向买入 X 亿」即为编造。"
                )
        else:
            lines.append(
                f"  (每日记录本次未取到：东财 RPT_MUTUAL_DEAL_HISTORY "
                f"{'返回为空' if daily_ok else '未能访问成功'}；分析日 {curr_date} "
                f"及之前没有可用的北向每日数据。)"
            )

        history = _load_northbound_history(20)
        hgt_series = [(d, h) for d, h, _ in history if h is not None]
        if hgt_series:
            lines.append("\n## 本地累积的沪股通当日收盘净买入 (自攒历史, 亿元)")
            values = [h for _, h in hgt_series]
            degenerate = len(values) >= 3 and len(set(values)) == 1
            if degenerate:
                lines.append(
                    f"⚠️ 这 {len(values)} 行的数值**完全相同**：那是上游接口反复回吐同一个"
                    "交易日的快照被旧版本按天存了下来，不是真的天天净流入同一金额。"
                    "**不得**据此判断北向趋势，请以上面的东财每日成交总额趋势为准；"
                    "新版本已停止写入重复值，该 CSV 可手动删除后重新积累。"
                )
            for d, h in hgt_series:
                lines.append(f"  {d}: HGT={h:+.2f}")
            if not degenerate:
                avg_hgt = sum(values) / len(values)
                lines.append(f"\n{len(values)}-day avg HGT net flow: {avg_hgt:+.2f}亿")
                if hgt_close is not None:
                    diff = hgt_close - avg_hgt
                    lines.append(
                        f"Today vs avg: {diff:+.2f}亿 "
                        f"({'above' if diff >= 0 else 'below'} average)"
                    )

    if not realtime_ok and not daily:
        return "Error fetching northbound flow: 同花顺与东财两个北向数据源本次都未返回数据"

    return "\n".join(lines)


_BAIDU_PAE_HEADERS = {
    "Host": "finance.pae.baidu.com",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) "
        "Gecko/20100101 Firefox/110.0"
    ),
    "Accept": "application/vnd.finance-web.v1+json",
    "Origin": "https://gushitong.baidu.com",
    "Referer": "https://gushitong.baidu.com/",
}


def get_concept_blocks(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
) -> str:
    import requests

    code = _normalize_ticker(ticker)

    try:
        url = "https://finance.pae.baidu.com/api/getrelatedblock"
        params = {
            "stock": f'[{{"code":"{code}","market":"ab","type":"stock"}}]',
            "finClientType": "pc",
        }
        r = requests.get(url, params=params, headers=_BAIDU_PAE_HEADERS, timeout=10)
        d = r.json()

        if str(d.get("ResultCode", -1)) != "0":
            return (
                f"Baidu PAE error: ResultCode={d.get('ResultCode')} "
                f"{d.get('ResultMsg', '')}"
            )

        result = d.get("Result", {})
        if isinstance(result, dict) and result.get("code") == 403:
            return (
                f"Baidu PAE 风控拦截（hit risk），{code} 的概念板块本次取不到。"
                "该接口会对 python-requests 的 TLS 指纹做风控（同一时刻 curl 正常），"
                "需 curl_cffi 浏览器指纹伪装才能稳定取数。"
            )
        categories = result.get(code, [])
        if not categories:
            return f"No concept/block data for {code}"

        lines = [
            f"# Concept & Sector Blocks for {code} (A-stock)",
            f"# Source: 百度股市通 (Baidu PAE)",
            f"# Retrieved: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
        ]

        concept_names: list[str] = []

        for cat in categories:
            cat_name = cat.get("name", "")
            items = cat.get("list", [])
            if not items:
                continue
            lines.append(f"## {cat_name}")
            for item in items:
                name = item.get("name", "")
                ratio = item.get("ratio", "")
                desc = item.get("describe", "")
                suffix = f" ({desc})" if desc else ""
                lines.append(f"  {name}{suffix}: {ratio}")
                if cat_name == "概念":
                    concept_names.append(name)

        if concept_names:
            lines.append(f"\nConcept tags: {' / '.join(concept_names)}")

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching concept blocks for {code}: {str(e)}"


def _sina_fund_flow_daily(code: str) -> list[tuple]:
    url = (
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/"
        "json_v2.php/MoneyFlow.ssl_qsfx_lscjfb"
    )
    params = {
        "page": 1, "num": 100, "sort": "opendate", "asc": 0,
        "daima": _sina_stock_code(code),
    }
    headers = {"User-Agent": _UA, "Referer": "https://finance.sina.com.cn/"}
    r = _requests.get(url, params=params, headers=headers, timeout=15)
    r.raise_for_status()
    rows = _json.loads(r.text) or []

    out = []
    for row in reversed(rows):
        try:
            super_ = float(row["r0_net"])
            large = float(row["r1_net"])
            mid = float(row["r2_net"])
            small = float(row["r3_net"])
            out.append(
                (str(row["opendate"])[:10], super_ + large, small, mid, large, super_)
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def get_fund_flow(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "Date YYYY-MM-DD"],
    include_history: Annotated[
        bool, "Include historical daily fund flow (last 20 days)"
    ] = True,
) -> str:
    code = _normalize_ticker(ticker)
    secid = f"1.{code}" if code.startswith("6") else f"0.{code}"
    lines = [
        f"# Fund Flow for {code} (A-stock)",
        f"# Source: 东财 push2/push2his（日级熔断开时兜底新浪）",
        f"# Retrieved: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]

    historical = _is_historical(curr_date)
    if historical:
        lines.append(
            f"（分析日期 {curr_date} 早于今天，已略去实时分钟资金流——"
            f"那是今天的盘中数据，不是 {curr_date} 当天的。）\n"
        )

    rt_err = None
    klines = []
    if not historical:
        try:
            url_rt = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
            params_rt = {
                "secid": secid, "klt": 1,
                "fields1": "f1,f2,f3,f7",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
            }
            r = _em_get(url_rt, params=params_rt, timeout=10)
            d = r.json()
            klines = (d.get("data") or {}).get("klines") or []
        except Exception as e:
            rt_err = _conn_error_brief(e)

    try:
        if klines:
            lines.append(
                "## Realtime Minute Flow "
                "(主力/小单/中单/大单/超大单 净流入, 元)"
            )
            for line in klines[-10:]:
                parts = line.split(",")
                if len(parts) >= 6:
                    lines.append(
                        f"  {parts[0]}: "
                        f"主力={float(parts[1])/1e4:.0f}万 "
                        f"大单={float(parts[4])/1e4:.0f}万 "
                        f"超大单={float(parts[5])/1e4:.0f}万"
                    )

            last_parts = klines[-1].split(",")
            if len(last_parts) >= 2:
                main_net = float(last_parts[1])
                lines.append(
                    f"\nClose: 主力净流入={main_net/1e4:.0f}万元"
                )
                if main_net > 0:
                    lines.append(
                        "Signal: Net main force INFLOW (bullish)"
                    )
                elif main_net < 0:
                    lines.append(
                        "Signal: Net main force OUTFLOW (bearish)"
                    )
        else:
            if rt_err:
                lines.append(f"实时分钟资金流不可用（{rt_err}）")
            else:
                lines.append(
                    "No realtime fund flow (non-trading hours or holiday)"
                )

        hist_rows = []
        hist_source = "东财 push2his"
        hist_err = None
        if include_history:
            try:
                url_hist = (
                    "https://push2his.eastmoney.com"
                    "/api/qt/stock/fflow/daykline/get"
                )
                hist_limit = 20
                if historical:
                    gap_days = (_market_today() - datetime.strptime(
                        str(curr_date)[:10], "%Y-%m-%d").date()).days
                    hist_limit = min(500, 20 + int(gap_days * 0.7) + 20)
                params_hist = {
                    "secid": secid, "lmt": hist_limit, "klt": 101,
                    "fields1": "f1,f2,f3,f7",
                    "fields2": "f51,f52,f53,f54,f55,f56,f57",
                }
                rh = _em_get(url_hist, params=params_hist, timeout=10)
                dh = rh.json()
                for k in (dh.get("data") or {}).get("klines") or []:
                    parts = k.split(",")
                    if len(parts) >= 6:
                        hist_rows.append(
                            (parts[0][:10], *(float(x) for x in parts[1:6]))
                        )
            except Exception as e:
                hist_err = _conn_error_brief(e)

            if hist_err is not None:
                try:
                    sina_rows = _sina_fund_flow_daily(code)
                    if sina_rows:
                        hist_rows = sina_rows
                        hist_source = (
                            "新浪（兜底源，主力=超大单+大单净流入，"
                            "分类阈值与东财略有出入）"
                        )
                        hist_err = None
                    else:
                        hist_err = f"{hist_err}；新浪兜底亦未返回数据"
                except Exception as e2:
                    hist_err = (
                        f"{hist_err}；新浪兜底也失败：{_conn_error_brief(e2)}"
                    )

            if historical and hist_rows:
                cutoff = str(curr_date)[:10]
                hist_rows = [r for r in hist_rows if r[0] <= cutoff][-20:]

            if hist_rows:
                lines.append(
                    f"\n## Historical Daily Fund Flow "
                    f"(last {len(hist_rows)} trading days"
                    + (f", 截至 {str(curr_date)[:10]}" if historical else "")
                    + f"; 来源: {hist_source})"
                )
                lines.append(
                    "Date | 主力净流入(万) | 大单(万) "
                    "| 中单(万) | 小单(万) | 超大单(万)"
                )
                for row in hist_rows:
                    lines.append(
                        f"  {row[0]} "
                        f"| main={row[1]/1e4:.0f} "
                        f"| large={row[4]/1e4:.0f} "
                        f"| mid={row[3]/1e4:.0f} "
                        f"| small={row[2]/1e4:.0f} "
                        f"| super={row[5]/1e4:.0f}"
                    )
            elif hist_err is not None:
                lines.append(
                    f"\n## Historical Daily Fund Flow\n"
                    f"（{str(curr_date)[:10]} 及之前的资金流未能取到：{hist_err}。）"
                )
            elif historical:
                lines.append(
                    f"\n## Historical Daily Fund Flow\n"
                    f"（{str(curr_date)[:10]} 及之前的资金流未能取到：该接口只提供"
                    f"从今天回溯的窗口，分析日过早时可能已超出可回溯范围。）"
                )

            if not historical and not klines and hist_rows:
                last = hist_rows[-1]
                if last[0] == _market_today().isoformat():
                    main_net = last[1]
                    lines.append(
                        f"\nClose: 主力净流入={main_net/1e4:.0f}万元"
                        f"（取自日级当日累计，分钟级不可用）"
                    )
                    if main_net > 0:
                        lines.append(
                            "Signal: Net main force INFLOW (bullish)"
                        )
                    elif main_net < 0:
                        lines.append(
                            "Signal: Net main force OUTFLOW (bearish)"
                        )

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching fund flow for {code}: {_conn_error_brief(e)}"


def get_dragon_tiger_board(
    ticker: str,
    trade_date: str,
    look_back_days: int = 30,
) -> str:
    code = _normalize_ticker(ticker)
    end_dt = datetime.strptime(trade_date, "%Y-%m-%d")
    start_dt = end_dt - pd.Timedelta(days=look_back_days)
    start_date_str = start_dt.strftime("%Y-%m-%d")
    lines = [f"# 龙虎榜数据 | {code} | {trade_date} (近{look_back_days}日)"]

    try:
        data = _eastmoney_datacenter(
            "RPT_DAILYBILLBOARD_DETAILSNEW",
            filter_str=(
                f"(TRADE_DATE>='{start_date_str}')"
                f"(TRADE_DATE<='{trade_date}')"
                f"(SECURITY_CODE=\"{code}\")"
            ),
            page_size=50,
            sort_columns="TRADE_DATE",
            sort_types="-1",
        )
        if not data:
            lines.append(f"\n近{look_back_days}日未上龙虎榜。")
        else:
            lines.append(f"\n## 上榜记录 ({len(data)} 次)")
            lines.append("日期 | 原因 | 净买入(万) | 换手率")
            for row in data:
                net_buy = round((row.get("BILLBOARD_NET_AMT") or 0) / 10000, 1)
                turnover = round(float(row.get("TURNOVERRATE") or 0), 2)
                lines.append(
                    f"  {str(row.get('TRADE_DATE', ''))[:10]} "
                    f"| {row.get('EXPLANATION', '')} "
                    f"| {net_buy:.0f} "
                    f"| {turnover:.2f}%"
                )
    except Exception as e:
        lines.append(f"龙虎榜列表查询失败: {e}")

    try:
        if data:
            latest_date = str(data[0].get("TRADE_DATE", ""))[:10]
            lines.append(f"\n## 最近上榜席位明细 ({latest_date})")

            buy_data = _eastmoney_datacenter(
                "RPT_BILLBOARD_DAILYDETAILSBUY",
                filter_str=f"(TRADE_DATE='{latest_date}')(SECURITY_CODE=\"{code}\")",
                page_size=10,
                sort_columns="BUY",
                sort_types="-1",
            )
            if buy_data:
                lines.append("\n### 买入席位 TOP5")
                lines.append("营业部 | 买入(万) | 卖出(万) | 净额(万)")
                for row in buy_data[:5]:
                    buy_amt = round((row.get("BUY") or 0) / 10000, 1)
                    sell_amt = round((row.get("SELL") or 0) / 10000, 1)
                    net = round((row.get("NET") or 0) / 10000, 1)
                    lines.append(
                        f"  {row.get('OPERATEDEPT_NAME', '')} "
                        f"| {buy_amt:.0f} | {sell_amt:.0f} | {net:.0f}"
                    )

            sell_data = _eastmoney_datacenter(
                "RPT_BILLBOARD_DAILYDETAILSSELL",
                filter_str=f"(TRADE_DATE='{latest_date}')(SECURITY_CODE=\"{code}\")",
                page_size=10,
                sort_columns="SELL",
                sort_types="-1",
            )
            if sell_data:
                lines.append("\n### 卖出席位 TOP5")
                lines.append("营业部 | 买入(万) | 卖出(万) | 净额(万)")
                for row in sell_data[:5]:
                    buy_amt = round((row.get("BUY") or 0) / 10000, 1)
                    sell_amt = round((row.get("SELL") or 0) / 10000, 1)
                    net = round((row.get("NET") or 0) / 10000, 1)
                    lines.append(
                        f"  {row.get('OPERATEDEPT_NAME', '')} "
                        f"| {buy_amt:.0f} | {sell_amt:.0f} | {net:.0f}"
                    )
    except Exception:
        pass

    try:
        inst_buy = 0.0
        inst_sell = 0.0
        for detail, side in [(buy_data, "buy"), (sell_data, "sell")]:
            for row in (detail or []):
                if str(row.get("OPERATEDEPT_CODE", "")) == "0":
                    if side == "buy":
                        inst_buy += (row.get("BUY") or 0)
                    else:
                        inst_sell += (row.get("SELL") or 0)
        if inst_buy > 0 or inst_sell > 0:
            lines.append("\n## 机构动向")
            lines.append(
                f"  机构买入 {inst_buy/1e4:.0f} 万 "
                f"| 卖出 {inst_sell/1e4:.0f} 万 "
                f"| 净额 {(inst_buy - inst_sell)/1e4:.0f} 万"
            )
    except Exception:
        pass

    return "\n".join(lines)


def get_lockup_expiry(
    ticker: str,
    trade_date: str,
    forward_days: int = 90,
) -> str:
    code = _normalize_ticker(ticker)
    lines = [f"# 限售解禁日历 | {code} | {trade_date}"]

    try:
        history_data = _eastmoney_datacenter(
            "RPT_LIFT_STAGE",
            filter_str=f"(SECURITY_CODE=\"{code}\")",
            page_size=15,
            sort_columns="FREE_DATE",
            sort_types="-1",
        )
        if history_data:
            lines.append(f"\n## 个股解禁记录 (共 {len(history_data)} 批)")
            lines.append("解禁时间 | 类型 | 解禁数量 | 占比")
            for row in history_data:
                lines.append(
                    f"  {str(row.get('FREE_DATE', ''))[:10]} "
                    f"| {row.get('LIMITED_STOCK_TYPE', '')} "
                    f"| {row.get('FREE_SHARES_NUM', '')} "
                    f"| {row.get('FREE_RATIO', '')}"
                )
        else:
            lines.append("\n无历史解禁记录。")
    except Exception as e:
        lines.append(f"个股解禁查询失败: {e}")

    try:
        end_dt = datetime.strptime(trade_date, "%Y-%m-%d") + pd.Timedelta(
            days=forward_days
        )
        end_str = end_dt.strftime("%Y-%m-%d")
        upcoming_data = _eastmoney_datacenter(
            "RPT_LIFT_STAGE",
            filter_str=(
                f"(SECURITY_CODE=\"{code}\")"
                f"(FREE_DATE>='{trade_date}')"
                f"(FREE_DATE<='{end_str}')"
            ),
            page_size=20,
            sort_columns="FREE_DATE",
            sort_types="1",
        )
        if upcoming_data:
            lines.append(f"\n## 未来 {forward_days} 天待解禁")
            for row in upcoming_data:
                lines.append(
                    f"  {str(row.get('FREE_DATE', ''))[:10]} "
                    f"| {row.get('LIMITED_STOCK_TYPE', '')} "
                    f"| 数量 {row.get('FREE_SHARES_NUM', '')} "
                    f"| 占比 {row.get('FREE_RATIO', '')}"
                )
        else:
            lines.append(f"\n未来 {forward_days} 天无待解禁。")
    except Exception as e:
        lines.append(f"解禁日历查询失败: {e}")

    return "\n".join(lines)


_INDUSTRY_MAX_PAGES = int(os.environ.get("INDUSTRY_MAX_PAGES", "10"))


_THS_HY_PAGE_SIZE = 50
_THS_HY_MAX_PAGES = int(os.environ.get("THS_HY_MAX_PAGES", "4"))


def _stock_industry_name(code: str) -> str:
    try:
        market_code = 1 if code.startswith("6") else 0
        r = _em_get(
            "https://push2.eastmoney.com/api/qt/stock/get",
            params={
                "fltt": "2",
                "invt": "2",
                "fields": "f57,f127",
                "secid": f"{market_code}.{code}",
            },
            timeout=10,
        )
        return str((r.json().get("data") or {}).get("f127") or "")
    except Exception as e:
        logger.warning("eastmoney push2 industry(f127) failed for %s: %s", code, e)
        return ""


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _em_industry_boards() -> tuple[list[dict], int, Exception | None]:
    url = "https://push2.eastmoney.com/api/qt/clist/get"
    fields = "f2,f3,f4,f6,f12,f13,f14,f62,f104,f105,f128,f136,f140,f141,f207"

    rows: list[dict] = []
    seen_codes: set = set()
    total = 0
    err: Exception | None = None

    for page in range(1, _INDUSTRY_MAX_PAGES + 1):
        params = {
            "pn": str(page),
            "pz": "100",
            "po": "1",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fs": "m:90+t:2",
            "fields": fields,
        }
        try:
            r = _em_get(url, params=params, timeout=15)
            data = (r.json() or {}).get("data") or {}
        except Exception as exc:
            err = exc
            logger.warning("eastmoney industry board page %s failed: %s", page, exc)
            break
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        if page == 1:
            try:
                total = int(data.get("total") or 0)
            except (TypeError, ValueError):
                total = 0
        if not diff:
            break
        for it in diff:
            key = str(it.get("f12") or it.get("f14") or "")
            if key and key in seen_codes:
                continue
            if key:
                seen_codes.add(key)
            amount = _to_float(it.get("f6"))
            inflow = _to_float(it.get("f62"))
            rows.append(
                {
                    "name": str(it.get("f14", "")),
                    "pct": _to_float(it.get("f3")),
                    "amount_yi": amount / 1e8 if amount is not None else None,
                    "inflow_yi": inflow / 1e8 if inflow is not None else None,
                    "up": it.get("f104", 0),
                    "down": it.get("f105", 0),
                    "leader": it.get("f140", ""),
                }
            )
        if total and len(rows) >= total:
            break

    return rows, total, err


def _parse_ths_hy_rows(html: str) -> list[dict]:
    rows: list[dict] = []
    for tr in _re.findall(r"<tr[^>]*>(.*?)</tr>", html, _re.S):
        cells = [
            _re.sub(r"<[^>]+>", "", c).strip()
            for c in _re.findall(r"<td[^>]*>(.*?)</td>", tr, _re.S)
        ]
        if len(cells) < 12:
            continue
        try:
            int(cells[0])
        except ValueError:
            continue
        rows.append(
            {
                "name": cells[1],
                "pct": _to_float(cells[2]),
                "amount_yi": _to_float(cells[4]),
                "inflow_yi": _to_float(cells[5]),
                "up": cells[6],
                "down": cells[7],
                "leader": cells[9],
            }
        )
    return rows


def _ths_industry_boards() -> list[dict]:
    headers = {"User-Agent": _UA, "Referer": "http://q.10jqka.com.cn/thshy/"}
    rows: list[dict] = []
    seen_names: set = set()
    for page in range(1, _THS_HY_MAX_PAGES + 1):
        url = f"http://q.10jqka.com.cn/thshy/index/page/{page}/"
        try:
            r = _requests.get(url, headers=headers, timeout=15)
            r.encoding = "gbk"
            page_rows = _parse_ths_hy_rows(r.text)
        except Exception as e:
            logger.warning("ths industry board page %s failed: %s", page, e)
            page_rows = []
        if not page_rows:
            break
        for row in page_rows:
            name = str(row.get("name") or "")
            if name and name in seen_names:
                continue
            if name:
                seen_names.add(name)
            rows.append(row)
        if len(page_rows) < _THS_HY_PAGE_SIZE:
            break
        time.sleep(0.3)
    return rows


def _render_industry_table(
    lines: list,
    rows: list,
    *,
    source: str,
    total_n: int,
    target_name: str,
    inflow_label: str = "主力净流入",
    exact_only: bool = False,
    truncated: bool = False,
    err: Exception | None = None,
    top_n: int = 20,
) -> None:

    def _sort_key(row):
        pct = row.get("pct")
        return pct if pct is not None else float("-inf")

    rows.sort(key=_sort_key, reverse=True)

    names = [str(r.get("name", "")) for r in rows]
    target_idx = None
    if target_name:
        if target_name in names:
            target_idx = names.index(target_name)
        elif not exact_only:
            for i, nm in enumerate(names):
                if nm and (nm in target_name or target_name in nm):
                    target_idx = i
                    break

    def _fmt_yi(val, signed=False):
        v = _to_float(val)
        if v is None:
            return "-"
        return f"{v:+.2f}亿" if signed else f"{v:.2f}亿"

    def _fmt_pct(val):
        v = _to_float(val)
        return "-" if v is None else f"{v:g}"

    def _row(rank_i, row, mark=""):
        return (
            f"  {rank_i}. {mark}{row.get('name', '')} "
            f"| {_fmt_pct(row.get('pct'))}% "
            f"| {_fmt_yi(row.get('amount_yi'))} "
            f"| {_fmt_yi(row.get('inflow_yi'), signed=True)} "
            f"| {row.get('up', 0)} "
            f"| {row.get('down', 0)} "
            f"| {row.get('leader', '')}"
        )

    fetched = len(rows)
    header = f"\n## 全行业表现 ({source} {total_n} 个行业，按当日涨跌幅排名)"
    if truncated:
        header += (
            f"\n⚠️ 仅取回 {fetched}/{total_n} 个（翻页上限 {_INDUSTRY_MAX_PAGES} 页），"
            f"榜单不完整，下方排名仅代表已取回部分"
        )
        if err is not None:
            header += f"；翻页中断原因：{_conn_error_brief(err)}"
    lines.append(header)
    lines.append(
        f"排名 | 行业 | 涨跌幅 | 成交额 | {inflow_label} | 上涨 | 下跌 | 领涨股"
    )

    try:
        n = max(1, int(top_n))
    except (TypeError, ValueError):
        n = 20
    shown = list(range(min(n, fetched)))
    if fetched > n:
        shown += list(range(max(fetched - n, 0), fetched))
    shown = sorted(set(shown))
    prev = None
    for i in shown:
        if prev is not None and i > prev + 1:
            lines.append(f"  ... (中间省略 {i - prev - 1} 个)")
        mark = "⭐目标行业 " if i == target_idx else ""
        lines.append(_row(i + 1, rows[i], mark))
        prev = i

    if target_idx is not None and target_idx not in shown:
        lines.append("  ... (中间省略，以下为目标所属行业补列)")
        lines.append(_row(target_idx + 1, rows[target_idx], "⭐目标行业 "))
    elif target_name and target_idx is None:
        if exact_only:
            lines.append(
                f"\n⚠️ [数据缺失: 目标所属行业在同花顺口径下的对应板块] 东财行业名"
                f"「{target_name}」在同花顺 {fetched} 个行业里没有同名板块（两套分类不是一套），"
                f"不做近似匹配，故本表不含目标行业排名行"
            )
        elif truncated:
            lines.append(
                f"\n⚠️ [数据缺失] 目标股票所属行业「{target_name}」不在已取回的 "
                f"{fetched} 个板块内（榜单截断），无法给出其排名行"
            )
        else:
            lines.append(
                f"\n⚠️ 目标股票所属行业「{target_name}」未匹配到任何板块名"
                f"（东财板块命名差异），无对应排名行"
            )


def get_industry_comparison(
    ticker: str,
    trade_date: str,
    top_n: int = 20,
) -> str:
    code = _normalize_ticker(ticker)
    lines = [f"# 行业横向对比 | {code} | {trade_date}"]

    if _is_historical(trade_date):
        lines.append(_snapshot_notice(trade_date, "行业板块涨跌幅排名"))

    rows, total, err = _em_industry_boards()
    complete = err is None and (not total or len(rows) >= total)
    target_name = _stock_industry_name(code)
    if not target_name:
        lines.append(
            "\n⚠️ 目标股票所属行业名本次没取到（东财个股信息接口未响应），"
            "下方榜单不含目标行业标注"
        )

    if not complete:
        ths_rows = _ths_industry_boards()
        if ths_rows:
            reason = (
                _conn_error_brief(err)
                if err is not None
                else f"仅取回 {len(rows)}/{total} 个板块（翻页上限 {_INDUSTRY_MAX_PAGES} 页）"
            )
            lines.append(
                f"\n⚠️ 东财行业板块接口本次受限：{reason}。已改用**同花顺行业板块**完整榜单兜底"
                f"（{len(ths_rows)} 个行业；两套行业分类不完全一致，「净流入」是同花顺口径，"
                "与东财「主力净流入」不同）。目标行业行只在板块同名时标注。"
            )
            _render_industry_table(
                lines,
                ths_rows,
                source="同花顺",
                total_n=len(ths_rows),
                target_name=target_name,
                inflow_label="净流入",
                exact_only=True,
                truncated=False,
                top_n=top_n,
            )
            return "\n".join(lines)

    if not rows:
        if err is not None:
            lines.append(f"行业对比查询失败: {_conn_error_brief(err)}")
        else:
            lines.append("行业数据获取为空。")
        return "\n".join(lines)

    _render_industry_table(
        lines,
        rows,
        source="东财",
        total_n=max(total, len(rows)),
        target_name=target_name,
        exact_only=False,
        truncated=bool(total and len(rows) < total) or err is not None,
        err=err,
        top_n=top_n,
    )
    return "\n".join(lines)


def _fmt_hold_num_shares(num) -> str:
    try:
        n = float(num)
    except (TypeError, ValueError):
        return "-"
    if abs(n) >= 1e8:
        return f"{n / 1e8:.2f}亿股"
    return f"{n / 1e4:.0f}万股"


def _fmt_hold_change(change) -> str:
    text = str(change or "").strip()
    if not text or text in ("不变", "增持", "减持", "新进", "-"):
        return text or "-"
    try:
        n = float(text)
    except ValueError:
        return text
    sign = "+" if n > 0 else ""
    if abs(n) >= 1e8:
        return f"{sign}{n / 1e8:.2f}亿股"
    return f"{sign}{n / 1e4:.0f}万股"


def get_top_shareholders(
    ticker: str,
    curr_date: Annotated[str, "Analysis date yyyy-mm-dd"] = None,
    periods: int = 4,
) -> str:
    code = _normalize_ticker(ticker)
    try:
        periods = int(periods)
    except (TypeError, ValueError):
        periods = 4
    if periods <= 0:
        periods = 4
    historical = curr_date is not None and _is_historical(curr_date)
    lines = [f"# 前十大股东名册 | {code} | 截至 {curr_date or '今日'}"]

    def _rows_of(report_name: str) -> list[dict]:
        return _eastmoney_datacenter(
            report_name,
            filter_str=f'(SECURITY_CODE="{code}")',
            page_size=300,
            sort_columns="END_DATE,HOLDER_RANK",
            sort_types="-1,1",
        )

    try:
        holders = _rows_of("RPT_F10_EH_HOLDERS")
        free_holders = _rows_of("RPT_F10_EH_FREEHOLDERS")
    except Exception as e:
        lines.append(f"股东名册查询失败: {_conn_error_brief(e)}")
        return "\n".join(lines)

    if not holders and not free_holders:
        lines.append("股东名册数据为空（东财数据中心未返回该代码的记录）。")
        return "\n".join(lines)

    notice_map: dict[str, str] = {}
    for rows in (holders, free_holders):
        for r in rows:
            end = str(r.get("END_DATE", ""))[:10]
            notice = str(r.get("NOTICE_DATE") or r.get("UPDATE_DATE") or "")[:10]
            if end and notice:
                prev_notice = notice_map.get(end)
                if not prev_notice or notice < prev_notice:
                    notice_map[end] = notice

    def _disclosed(end_str: str) -> bool:
        if not historical:
            return True
        try:
            cutoff = pd.Timestamp(str(curr_date)[:10])
            end_ts = pd.Timestamp(end_str)
        except (ValueError, TypeError):
            return False
        notice = notice_map.get(end_str)
        if notice:
            try:
                return pd.Timestamp(notice) <= cutoff
            except (ValueError, TypeError):
                pass
        if end_str[5:] in ("03-31", "06-30", "09-30", "12-31"):
            return bool(_report_deadline(pd.Series([end_ts]))[0] <= cutoff)
        return False

    excluded = sorted(
        {str(r.get("END_DATE", ""))[:10] for r in holders + free_holders} - set(notice_map),
        reverse=True,
    )
    _QUARTER_ENDS = ("03-31", "06-30", "09-30", "12-31")
    dropped_undisclosed = (
        {
            e
            for e in excluded
            if e and e[5:] not in _QUARTER_ENDS and not _disclosed(e)
        }
        if historical
        else set()
    )

    def _render(rows: list[dict], title: str, ratio_key: str) -> None:
        periods_seen: list[str] = []
        by_period: dict[str, list[dict]] = {}
        for r in rows:
            end = str(r.get("END_DATE", ""))[:10]
            if not end or not _disclosed(end):
                continue
            if end not in by_period:
                by_period[end] = []
                periods_seen.append(end)
            by_period[end].append(r)
        periods_seen.sort(reverse=True)
        shown_periods = periods_seen[:periods]
        lines.append(f"\n## {title}")
        if not shown_periods:
            lines.append("（无可披露期数据）")
            return
        for end in shown_periods:
            recs = sorted(by_period[end], key=lambda x: x.get("HOLDER_RANK") or 0)
            notice = notice_map.get(end)
            head = f"\n### 报告期 {end}"
            if notice:
                head += f"（公告日 {notice}）"
            lines.append(head)
            lines.append("排名 | 股东 | 持股 | 占比 | 较上期 | 股份类型")
            cr10 = 0.0
            for r in recs[:10]:
                try:
                    cr10 += float(r.get(ratio_key) or 0)
                except (TypeError, ValueError):
                    pass
                lines.append(
                    f"  {r.get('HOLDER_RANK', '-')}. {r.get('HOLDER_NAME', '')} "
                    f"| {_fmt_hold_num_shares(r.get('HOLD_NUM'))} "
                    f"| {r.get(ratio_key, '-')}% "
                    f"| {_fmt_hold_change(r.get('HOLD_NUM_CHANGE') or r.get('HOLD_CHANGE'))} "
                    f"| {r.get('SHARES_TYPE', '')}"
                )
            lines.append(f"  CR10 合计: {cr10:.2f}%")

    _render(holders, "前十大股东（占总股本比例）", "HOLD_NUM_RATIO")
    _render(free_holders, "前十大流通股东（占流通股比例）", "FREE_HOLDNUM_RATIO")

    if dropped_undisclosed:
        lines.append(
            f"\n⚠️ 复盘模式（curr_date={curr_date}）下已剔除公告日不可考的临时名册期："
            f"{'、'.join(sorted(dropped_undisclosed, reverse=True)[:6])}；这些期在分析日当天"
            f"是否已披露无法证实，不得当作当时已知事实。"
        )

    return "\n".join(lines)


def get_dividend_history(
    ticker: str,
    curr_date: Annotated[str, "Analysis date yyyy-mm-dd"] = None,
    years: int = 6,
) -> str:
    code = _normalize_ticker(ticker)
    historical = curr_date is not None and _is_historical(curr_date)
    cutoff = str(curr_date)[:10] if historical else ""
    lines = [f"# 现金分红明细 | {code} | 截至 {curr_date or '今日'}"]

    try:
        rows = _eastmoney_datacenter(
            "RPT_SHAREBONUS_DET",
            filter_str=f'(SECURITY_CODE="{code}")',
            page_size=100,
            sort_columns="REPORT_DATE",
            sort_types="-1",
        )
    except Exception as e:
        lines.append(f"分红明细查询失败: {_conn_error_brief(e)}")
        return "\n".join(lines)

    if not rows:
        lines.append(
            "无分红送转记录：可能是上市以来从未实施利润分配（此时减持新规第③条『分红不达标』"
            "应视为触发，控股股东竞价/大宗减持路径被封死），也可能是东财数据中心无该代码记录，"
            "请结合上市年限与年报核实。"
        )
        return "\n".join(lines)

    def _date_str(v) -> str:
        text = str(v or "")[:10]
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return ""
        return text

    parsed: list[dict] = []
    dropped_future = 0
    for r in rows:
        plan_date = _date_str(r.get("PLAN_NOTICE_DATE") or r.get("PUBLISH_DATE"))
        notice_date = _date_str(r.get("NOTICE_DATE"))
        ex_date = _date_str(r.get("EX_DIVIDEND_DATE"))
        known_dates = [d for d in (plan_date, notice_date) if d]
        if historical:
            if not known_dates or min(known_dates) > cutoff:
                dropped_future += 1
                continue
        try:
            cash_per_10 = float(r.get("PRETAX_BONUS_RMB") or 0)
        except (TypeError, ValueError):
            cash_per_10 = 0.0
        try:
            total_shares = float(r.get("TOTAL_SHARES") or 0)
        except (TypeError, ValueError):
            total_shares = 0.0
        if not ex_date:
            implemented = False
        elif historical:
            implemented = ex_date <= cutoff
        else:
            implemented = True
        parsed.append({
            "year": _date_str(r.get("REPORT_DATE"))[:4],
            "report_date": _date_str(r.get("REPORT_DATE")),
            "plan": str(r.get("IMPL_PLAN_PROFILE") or "").strip(),
            "cash_per_10": cash_per_10,
            "total_shares": total_shares,
            "eps": r.get("BASIC_EPS"),
            "progress": str(r.get("ASSIGN_PROGRESS") or "").strip(),
            "plan_date": plan_date,
            "notice_date": notice_date,
            "ex_date": ex_date,
            "implemented": implemented,
        })

    by_year: dict[str, list[dict]] = {}
    for p in parsed:
        if p["year"]:
            by_year.setdefault(p["year"], []).append(p)
    shown_years = sorted(by_year, reverse=True)[: max(1, int(years))]

    lines.append("\n## 年度汇总（减持新规第③条核对用）")
    lines.append("年度 | 现金分红总额(估) | 每股股息合计 | 年报基本EPS | 估算分红率")
    for year in shown_years:
        recs = by_year[year]
        paid = [p for p in recs if p["implemented"]]
        est_total = sum(p["cash_per_10"] / 10 * p["total_shares"] for p in paid)
        dps = sum(p["cash_per_10"] / 10 for p in paid)
        annual_eps = next(
            (p["eps"] for p in recs if p["report_date"][5:] == "12-31" and p["eps"]), None
        )
        annual_shares = next(
            (p["total_shares"] for p in recs
             if p["report_date"][5:] == "12-31" and p["total_shares"]), 0.0
        )
        try:
            eps_val = float(annual_eps) if annual_eps is not None else None
        except (TypeError, ValueError):
            eps_val = None
        est_profit = eps_val * annual_shares if eps_val and annual_shares else 0.0
        ratio = f"{est_total / est_profit * 100:.1f}%" if est_profit > 0 else "-"
        pending = [p for p in recs if not p["implemented"]]
        head = (
            f"{year} | {est_total / 1e8:.2f}亿元 | {dps:.3f}元/股 "
            f"| {eps_val if eps_val is not None else '-'} | {ratio}"
        )
        if pending:
            head += f"（另有 {len(pending)} 期已公告未实施，未计入合计）"
        lines.append(head)

    for year in shown_years:
        lines.append(f"\n## {year} 年度分配方案")
        for p in sorted(by_year[year], key=lambda x: x["report_date"], reverse=True):
            if p["implemented"]:
                status = f"已实施（除息 {p['ex_date']}）"
            elif historical:
                status = "待实施（分析日当天尚未除息，未计入年度合计）"
            else:
                status = f"未实施/待实施（{p['progress'] or '无进展记录'}）"
            plan_txt = p["plan"] or (
                f"每10股派 {p['cash_per_10']:.2f} 元(含税)" if p["cash_per_10"] else "无现金分红"
            )
            est = (
                f" | 估派现总额 {p['cash_per_10'] / 10 * p['total_shares'] / 1e8:.2f}亿元"
                if p["cash_per_10"] and p["total_shares"] else ""
            )
            lines.append(
                f"- 报告期 {p['report_date']}：{plan_txt} | 方案公告 {p['plan_date'] or '-'} "
                f"| 实施公告 {p['notice_date'] or '-'} | {status}{est}"
            )

    if dropped_future:
        lines.append(
            f"\n⚠️ 复盘模式（curr_date={curr_date}）下已剔除公告日晚于分析日或公告日不可考的"
            f"{dropped_future} 条分配记录——它们在分析日当天尚未披露，不得当作当时已知事实。"
        )

    lines.append(
        "\n📐 口径说明：年度按报告期年份归组（中期/特别分红计入所属年度）；「现金分红总额(估)」"
        "＝Σ(每10股派息÷10×该期总股本)，为估算值且只含**已实施**部分，与经审计年报披露的"
        "派现总额可能略有出入（送转/回购致股本变动、A+H 股份口径），判断第③条时以年报审计数为准；"
        "净利润为负的年度不计入达标分母。"
    )

    return "\n".join(lines)


def get_margin_trading(
    ticker: str,
    curr_date: Annotated[str, "Analysis date yyyy-mm-dd"],
) -> str:
    code = _normalize_ticker(ticker)
    cutoff = str(curr_date or "")[:10]
    try:
        datetime.strptime(cutoff, "%Y-%m-%d")
    except ValueError:
        cutoff = ""

    filter_str = f'(SCODE="{code}")'
    if cutoff:
        filter_str += f"(DATE<='{cutoff}')"
    lines = [f"# 融资融券明细 | {code} | 截至 {cutoff or '今日（分析日未提供，未做时点截断）'}"]

    try:
        rows = _eastmoney_datacenter(
            "RPTA_WEB_RZRQ_GGMX",
            filter_str=filter_str,
            page_size=25,
            sort_columns="DATE",
            sort_types="-1",
        )
    except Exception as e:
        lines.append(f"两融明细查询失败: {_conn_error_brief(e)}")
        return "\n".join(lines)

    if not rows:
        lines.append(
            f"无两融数据：{code} 不是融资融券标的（或该资格已被暂停/调整），也可能分析日之前"
            "从未有两融交易记录。注意「非两融标的」本身即是信号：杠杆资金无法参与，"
            "多空博弈只剩现货方向，不得与查询失败混为一谈。"
        )
        return "\n".join(lines)

    rows = list(reversed(rows[:20]))

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _num(row: dict, key: str, scale: float = 1.0, digits: int = 0) -> str:
        v = _f(row.get(key))
        return f"{v / scale:.{digits}f}" if v is not None else "-"

    lines.append("")
    lines.append(f"## 近 {len(rows)} 个交易日明细（T 日两融数据于 T 日盘后披露）")
    lines.append(
        "日期 | 融资余额(亿) | 融资买入(万) | 融资净买入(万) | 融券余额(万) "
        "| 融券卖出量(股) | 收盘 | 涨跌幅%"
    )
    for r in rows:
        lines.append(
            f"  {str(r.get('DATE', ''))[:10]}"
            f" | {_num(r, 'RZYE', 1e8, 2)}"
            f" | {_num(r, 'RZMRE', 1e4)}"
            f" | {_num(r, 'RZJME', 1e4)}"
            f" | {_num(r, 'RQYE', 1e4)}"
            f" | {_num(r, 'RQMCL')}"
            f" | {_num(r, 'SPJ', 1.0, 2)}"
            f" | {_num(r, 'ZDF', 1.0, 2)}"
        )

    first, last = rows[0], rows[-1]

    def _val(row: dict, key: str) -> float:
        return _f(row.get(key)) or 0.0

    lines.append("\n## 多空杠杆汇总")
    span = f"{str(first.get('DATE', ''))[:10]} → {str(last.get('DATE', ''))[:10]}"
    rz0, rz1 = _val(first, "RZYE"), _val(last, "RZYE")
    delta_rz = rz1 - rz0
    pct_rz = f"（{delta_rz / rz0 * 100:+.2f}%）" if rz0 else ""
    lines.append(f"- 区间 {span}：融资余额变动 {delta_rz / 1e8:+.2f}亿元{pct_rz}")

    net_rz = sum(v for v in (_f(r.get("RZJME")) for r in rows) if v is not None)
    lines.append(f"- 区间融资净买入合计 {net_rz / 1e4:+.0f}万元")

    rq0, rq1 = _val(first, "RQYE"), _val(last, "RQYE")
    delta_rq = rq1 - rq0
    pct_rq = f"（{delta_rq / rq0 * 100:+.2f}%）" if rq0 else ""
    lines.append(f"- 融券余额变动 {delta_rq / 1e4:+.0f}万元{pct_rq}")

    mcl = sum(v for v in (_f(r.get("RQMCL")) for r in rows) if v is not None)
    chl = sum(v for v in (_f(r.get("RQCHL")) for r in rows) if v is not None)
    lines.append(
        f"- 区间融券卖出 {mcl:.0f} 股、偿还 {chl:.0f} 股，净新增空头 {mcl - chl:.0f} 股"
    )

    jme5, jme10 = _f(last.get("RZJME5D")), _f(last.get("RZJME10D"))
    if jme5 is not None or jme10 is not None:
        seg5 = f"{jme5 / 1e4:+.0f}万" if jme5 is not None else "-"
        seg10 = f"{jme10 / 1e4:+.0f}万" if jme10 is not None else "-"
        lines.append(f"- 最新交易日口径：5 日融资净买入 {seg5}、10 日 {seg10}")

    if rq1 > 0:
        lines.append(
            f"- 融资/融券余额比 {rz1 / rq1:.0f}"
            "（比值极高＝空头几乎缺席，多头拥挤时警惕反转；比值回落＝多空分歧加大）"
        )
    else:
        lines.append("- 融券余额为 0：无券可融或无人做空，空头情绪缺位")

    lines.append(
        "\n📐 口径：融资余额＝借钱买股票的存量仓位（上升＝杠杆多头进场）；融资净买入＝当日"
        "买入额−偿还额；融券余额＝欠券做空的存量（上升＝空头加仓）。T 日数据 T 日盘后披露，"
        "盘中调用时最新一行可能仍是 T-1。非两融标的返回空属正常，不是接口故障。"
    )

    return "\n".join(lines)


def get_convertible_bonds(
    ticker: str,
    curr_date: Annotated[str, "Analysis date yyyy-mm-dd"],
) -> str:
    code = _normalize_ticker(ticker)
    cutoff = str(curr_date or "")[:10]
    try:
        datetime.strptime(cutoff, "%Y-%m-%d")
    except ValueError:
        cutoff = ""
    historical = bool(cutoff) and _is_historical(cutoff)
    ref_date = cutoff or str(_market_today())

    lines = [f"# 可转债明细 | {code} | 截至 {cutoff or '今日（分析日未提供，未做时点截断）'}"]
    try:
        rows = _eastmoney_datacenter(
            "RPT_BOND_CB_LIST",
            filter_str=f'(CONVERT_STOCK_CODE="{code}")',
            page_size=20,
            sort_columns="PUBLIC_START_DATE",
            sort_types="-1",
        )
    except Exception as e:
        lines.append(f"可转债明细查询失败: {_conn_error_brief(e)}")
        return "\n".join(lines)

    if not rows:
        lines.append(
            "无可转债发行记录：该公司迄今未实际发行过可转债。注意本接口只覆盖**已发行**的转债——"
            "若新闻中出现转债预案/董事会通过/证监会注册等字样，须另用 get_news 核实进展，"
            "不得据此断言「公司没有转债融资意愿」。"
        )
        return "\n".join(lines)

    def _d(v) -> str:
        text = str(v or "")[:10]
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return ""
        return text

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _clip(text, limit: int = 360) -> str:
        t = str(text or "").replace("\r\n", " ").replace("\n", " ").strip()
        return (t[:limit] + "……（条款全文以募集说明书为准）") if len(t) > limit else t

    kept, dropped_future = [], 0
    for r in rows:
        sub_date = _d(r.get("PUBLIC_START_DATE")) or _d(r.get("LISTING_DATE"))
        if cutoff:
            if not sub_date or sub_date > cutoff:
                dropped_future += 1
                continue
        kept.append(r)

    if not kept:
        lines.append(
            f"东财共有 {dropped_future} 条转债记录，但申购日均晚于 {cutoff} 或不可考——"
            "分析日当天尚未发行，不得当作当时已知事实。"
        )
        return "\n".join(lines)

    def _status(r: dict) -> str:
        listing, delist = _d(r.get("LISTING_DATE")), _d(r.get("DELIST_DATE"))
        if delist and delist <= ref_date:
            return f"已退市（{_d(r.get('CEASE_DATE')) or delist} 摘牌）"
        if listing and listing > ref_date:
            return f"已发行未上市（{listing} 上市）"
        if listing:
            return "已上市存续"
        return "已发行（上市信息缺失）"

    for r in reversed(kept):
        scale = _f(r.get("ACTUAL_ISSUE_SCALE"))
        init_tp = _f(r.get("INITIAL_TRANSFER_PRICE"))
        cur_tp = _f(r.get("TRANSFER_PRICE"))
        status = _status(r)
        lines.append(f"\n## {r.get('SECURITY_CODE')} {str(r.get('SECURITY_NAME_ABBR') or '').strip()} | {status}")
        lines.append(
            f"- 申购 {_d(r.get('PUBLIC_START_DATE')) or '-'} | 上市 {_d(r.get('LISTING_DATE')) or '-'}"
            f" | 起息 {_d(r.get('VALUE_DATE')) or '-'} | 到期 {_d(r.get('EXPIRE_DATE')) or '-'}"
            f" | 评级 {r.get('RATING') or '-'}"
        )
        scale_txt = f"{scale:.2f}亿元" if scale is not None else "-"
        lines.append(f"- 实际发行规模 {scale_txt}（面值100元）")
        rate_txt = _clip(r.get("INTEREST_RATE_EXPLAIN"), 200)
        if rate_txt:
            lines.append(f"- 票面利率：{rate_txt}")
        tp_txt = f"{init_tp:.2f}元" if init_tp is not None else "-"
        lines.append(
            f"- 初始转股价 {tp_txt} | 转股期 {_d(r.get('TRANSFER_START_DATE')) or '-'}"
            f" ~ {_d(r.get('TRANSFER_END_DATE')) or '-'}"
        )
        redeem = _clip(r.get("REDEEM_CLAUSE"))
        resale = _clip(r.get("RESALE_CLAUSE"))
        if redeem:
            lines.append(f"- 赎回条款：{redeem}")
        if resale:
            lines.append(f"- 回售条款：{resale}")

        tp_for_dilution = cur_tp or init_tp
        if status == "已上市存续" and scale is not None and tp_for_dilution:
            est_shares = scale * 1e8 / tp_for_dilution
            lines.append(
                f"- 全转股摊薄估算：按转股价 {tp_for_dilution:.2f} 元计，全额转股"
                f"≈新增 {est_shares / 1e8:.2f} 亿股（÷当前总股本＝最大摊薄比例）"
            )
        if not historical and status == "已上市存续":
            snap = []
            for label, key in (
                ("转债现价", "CURRENT_BOND_PRICE"),
                ("正股现价", "CONVERT_STOCK_PRICE"),
                ("现转股价", "TRANSFER_PRICE"),
                ("转股价值", "TRANSFER_VALUE"),
                ("转股溢价率%", "TRANSFER_PREMIUM_RATIO"),
            ):
                v = _f(r.get(key))
                if v is not None:
                    snap.append(f"{label}={v:.2f}")
            if snap:
                lines.append("- 转债实时快照（今日盘中值）：" + " | ".join(snap))

    if dropped_future:
        lines.append(
            f"\n⚠️ 复盘模式（curr_date={curr_date}）下已剔除申购日晚于分析日或申购日不可考的"
            f"{dropped_future} 条转债记录——它们在分析日当天尚未发行，不得当作当时已知事实。"
        )
    if historical:
        lines.append(
            "（复盘模式已隐藏转债现价/转股价值/溢价率等实时快照字段：数据源只提供今天的快照，"
            "没有分析日当天的时点值。）"
        )

    lines.append(
        "\n📐 影响路径参考：① **现金流**——申购时一次募集到位（筹资活动现金流入），票面利率通常"
        "远低于信用债；存续期不转股到期须还本付息，股价低迷触发回售时会形成集中兑付压力。"
        "② **股本摊薄**——转股按面值附近转成新股（类增发），摊薄 EPS/ROE；存续转债的全转股股数"
        "应计入远期供给。③ **股价博弈**——转股卖出套利、股价下跌触发下修转股价、130% 触发强制"
        "赎回逼迫持有人转股（压制上涨但加速摊薄）都会改变正股供需。会计上转股前记负债/其他权益"
        "工具，转股后转入股本与资本公积；判断资产负债率与利息负担时把转债算进有息负债。"
    )

    return "\n".join(lines)


def _emweb_f10_company(code: str) -> dict:
    prefix = _get_prefix(code).upper()
    r = _em_get(
        "https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax",
        params={"code": f"{prefix}{code}"},
        timeout=15,
    )
    d = r.json()
    jb = d.get("jbzl") or []
    return jb[0] if isinstance(jb, list) and jb else {}


def _tencent_hk_quote(hcode: str) -> dict:
    req = urllib.request.Request("https://qt.gtimg.cn/q=hk" + hcode)
    req.add_header("User-Agent", _UA)
    raw = urllib.request.urlopen(req, timeout=10).read().decode("gbk")
    out: dict[str, dict] = {}
    for line in raw.strip().split(";"):
        if "=" not in line or '"' not in line:
            continue
        vals = line.split('"')[1].split("~")
        if len(vals) < 46:
            continue
        key = line.split("=")[0].split("_")[-1]

        def _f(i: int):
            try:
                return float(vals[i])
            except (TypeError, ValueError):
                return None

        out[key[2:]] = {
            "name": vals[1],
            "price": _f(3),
            "last_close": _f(4),
            "change_pct": _f(32),
            "float_mcap_hkd_yi": _f(44),
            "mcap_hkd_yi": _f(45),
        }
    return out


def _tencent_fx_hkdcny() -> tuple[float, str]:
    try:
        req = urllib.request.Request("https://qt.gtimg.cn/q=whHKDCNY")
        req.add_header("User-Agent", _UA)
        raw = urllib.request.urlopen(req, timeout=10).read().decode("gbk")
        vals = raw.split('"')[1].split("~")
        rate = float(vals[3])
        quote_date = ""
        for token in reversed(vals):
            try:
                datetime.strptime(token[:10], "%Y-%m-%d")
                quote_date = token[:10]
                break
            except (ValueError, TypeError):
                continue
        return rate, quote_date
    except Exception:
        return 0.0, ""


def _tencent_kline_closes(market_code: str, days: int = 120, hk: bool = False) -> list[dict]:
    app = "hkfqkline" if hk else "fqkline"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/{app}/get"
    req = urllib.request.Request(url + f"?param={market_code},day,,,{days},qfq")
    req.add_header("User-Agent", _UA)
    raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8")
    d = _json.loads(raw)
    node = (d.get("data") or {}).get(market_code) or {}
    rows = node.get("qfqday") or node.get("day") or []
    out = []
    for row in rows:
        try:
            out.append({"date": str(row[0])[:10], "close": float(row[2])})
        except (TypeError, ValueError, IndexError):
            continue
    return out


def get_ah_shares(
    ticker: str,
    curr_date: Annotated[str, "Analysis date yyyy-mm-dd"],
) -> str:
    code = _normalize_ticker(ticker)
    cutoff = str(curr_date or "")[:10]
    try:
        datetime.strptime(cutoff, "%Y-%m-%d")
    except ValueError:
        cutoff = ""
    historical = bool(cutoff) and _is_historical(cutoff)

    lines = [f"# A+H股详情 | {code} | 截至 {cutoff or '今日（分析日未提供，未做时点截断）'}"]

    try:
        jbzl = _emweb_f10_company(code)
    except Exception as e:
        lines.append(f"F10 公司概况查询失败: {_conn_error_brief(e)}")
        return "\n".join(lines)

    h_raw = str(jbzl.get("STR_CODEH") or "").strip()
    if not h_raw or "." not in h_raw:
        lines.append(
            "无 H 股上市：该公司为纯 A 股公司。注意这只说明**当前未发行 H 股**——已通过备案但"
            "尚未发行的待发 H 股不会出现在这里，若新闻里出现「H股上市备案/通过港交所聆讯」等字样，"
            "须另用 get_news 核实进展。"
        )
        return "\n".join(lines)

    hcode = h_raw.split(".")[0]
    hname = str(jbzl.get("STR_NAMEH") or "").strip()

    if not historical:
        try:
            q = _tencent_hk_quote(hcode).get(hcode) or {}
        except Exception as e:
            q = {}
            lines.append(f"\nH股行情获取失败: {_conn_error_brief(e)}")
        if q.get("price"):
            lines.append("\n## H股实时行情（今日快照）")
            lines.append(
                f"- {h_raw}（{q.get('name') or hname or code}，腾讯口径）："
                f"现价 {q['price']:.2f} 港元 | 涨跌 {q.get('change_pct') if q.get('change_pct') is not None else '-'}%"
                f" | 昨收 {q['last_close']:.2f}"
            )
            if q.get("mcap_hkd_yi"):
                float_txt = (
                    f" | 流通 ≈{q['float_mcap_hkd_yi']:.1f} 亿港元"
                    if q.get("float_mcap_hkd_yi") else ""
                )
                lines.append(f"- H股总市值 ≈{q['mcap_hkd_yi']:.1f} 亿港元{float_txt}（港元计价，勿与A股市值直接比大小）")

        fx, fx_date = _tencent_fx_hkdcny()
        a_price = None
        try:
            aq = _tencent_quote([code]).get(code) or {}
            a_price = aq.get("price")
        except Exception:
            aq = {}
        if a_price and q.get("price") and fx:
            premium = (a_price / (q["price"] * fx) - 1) * 100
            lines.append("\n## AH 溢价（今日快照）")
            lines.append(
                f"- A股现价 {a_price:.2f} 元 | H股现价 {q['price']:.2f} 港元 ×"
                f" 中间价 {fx:.4f}{'（' + fx_date + '）' if fx_date else ''}"
            )
            lines.append(
                f"- **现时 AH 溢价率 ≈ {premium:+.1f}%**（A股相对H股的溢价，未扣税费与流动性差异；"
                "AH 不同价因投资者结构/股息税/流动性而长期存在，不是无风险套利空间）"
            )
        elif fx == 0.0:
            lines.append("\n## AH 溢价\n- 港元中间价获取失败，未计算溢价率（缺汇率不得硬算）")
    else:
        lines.append(
            "\n（复盘模式已隐藏 H股现价/AH溢价/港元中间价等实时快照字段：数据源只提供今天的"
            "快照，没有分析日当天的时点值；下方 K线已按分析日截断。）"
        )

    kline_days = 400 if cutoff else 120
    hk_rows, a_rows = [], []
    try:
        hk_rows = _tencent_kline_closes(f"hk{hcode}", days=kline_days, hk=True)
    except Exception:
        pass
    try:
        a_rows = _tencent_kline_closes(_get_prefix(code) + code, days=kline_days, hk=False)
    except Exception:
        pass

    if cutoff:
        hk_rows = [r for r in hk_rows if r["date"] <= cutoff]
        a_rows = [r for r in a_rows if r["date"] <= cutoff]
    hk_win = hk_rows[-20:]
    lines.append(f"\n## H股近 {len(hk_win)} 个交易日（前复权，截至 {cutoff or '今日'}）")
    if not hk_win and hk_rows == []:
        lines.append(
            f"- K线窗口内无 {h_raw} 记录：或该股龄不足回溯窗口，或 H 股上市晚于分析日——"
            "无法证实分析日当天已上市，不得当作当时已知事实。"
        )
    elif not hk_win:
        lines.append("- 截断后窗口内无行情（H 股可能上市晚于分析日）。")
    else:
        head = " | ".join(f"{r['date'][5:]} {r['close']:.2f}" for r in hk_win[-10:])
        lines.append(f"- 收盘序列（近{min(10, len(hk_win))}日，HKD）：{head}")
        first, last = hk_win[0], hk_win[-1]
        if first["close"] > 0:
            h_cum = (last["close"] / first["close"] - 1) * 100
            line = f"- H股区间累计 {h_cum:+.1f}%（{first['date']} → {last['date']}）"
            a_win = [r for r in a_rows if first["date"] <= r["date"] <= last["date"]]
            if len(a_win) >= 2 and a_win[0]["close"] > 0:
                a_cum = (a_win[-1]["close"] / a_win[0]["close"] - 1) * 100
                line += f" | 同期A股 {a_cum:+.1f}%（差 {h_cum - a_cum:+.1f}pp，H{'跑赢' if h_cum > a_cum else '跑输'}）"
            lines.append(line)

    lines.append(
        "\n📐 影响路径参考：① **估值锚与溢价**——H股由机构/空头可参与的自由流通市场定价，"
        "AH 溢价持续走阔常意味着 A 股相对偏贵（收敛风险），溢价快速收窄则可能 H 股先反映了利好；"
        "② **跟涨跟跌**——业绩修正、行业政策在外资定价体系里的反应常领先于 A 股情绪，H股大涨而"
        "A股滞涨时警惕补涨/轮动，反之亦然；③ **H股增发/配售**——按市价折价向国际机构配售，短期"
        "摊薄股本与 EPS（偏空），但若募资投向产能/研发且价格未过度折价则中期可能是经营利好；"
        "④ **治理与信息透明**——双重监管+国际审计长期降低造假概率（正面），H股披露的卖空比例、"
        "国际投行评级可作为 A 股多空判断的交叉验证源。"
    )

    return "\n".join(lines)


_INDEX_TYPE_NAMES = {
    "1": "沪深300",
    "2": "上证50",
    "4": "科创50",
    "6": "深证成指",
}
_ORG_HOLD_MAX_PERIODS = 8


def _fmt_hold_value(value) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "-"
    if abs(v) >= 1e8:
        return f"{v / 1e8:.2f}亿元"
    return f"{v / 1e4:.0f}万元"


def _fmt_hold_ratio(value) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "-"
    return f"{v:.2f}%" if math.isfinite(v) else "-"


def get_institutional_holdings(
    ticker: str,
    curr_date: Annotated[str, "Analysis date yyyy-mm-dd"] = None,
) -> str:
    code = _normalize_ticker(ticker)
    historical = curr_date is not None and _is_historical(curr_date)
    lines = [f"# 机构持股与指数归属 | {code} | 截至 {curr_date or '今日'}"]

    try:
        rows = _eastmoney_datacenter(
            "RPT_MAIN_ORGHOLD",
            filter_str=f'(SECURITY_CODE="{code}")',
            page_size=400,
            sort_columns="REPORT_DATE",
            sort_types="-1",
        )
    except Exception as e:
        lines.append(f"机构持股查询失败: {_conn_error_brief(e)}")
        rows = []

    def _disclosed(report_str: str) -> bool:
        if not historical:
            return True
        try:
            cutoff = pd.Timestamp(str(curr_date)[:10])
            end_ts = pd.Timestamp(report_str)
        except (ValueError, TypeError):
            return False
        if report_str[5:] in ("03-31", "06-30", "09-30", "12-31"):
            return bool(_report_deadline(pd.Series([end_ts]))[0] <= cutoff)
        return False

    by_period: dict[str, list[dict]] = {}
    seen_dates = set()
    for r in rows:
        rd = str(r.get("REPORT_DATE", ""))[:10]
        if not rd:
            continue
        seen_dates.add(rd)
        if _disclosed(rd):
            by_period.setdefault(rd, []).append(r)
    periods = sorted(by_period, reverse=True)[:_ORG_HOLD_MAX_PERIODS]

    lines.append(f"\n## 机构持股结构（近 {len(periods)} 期）")
    if not periods:
        lines.append(
            "机构持股数据为空（该代码无机构持仓记录，或复盘时点前尚无已过法定披露截止日的报告期）。"
        )
    for rd in periods:
        lines.append(f"\n### 报告期 {rd}")
        for r in by_period[rd]:
            lines.append(
                f"  {r.get('ORG_TYPE_NAME', '')} | 家数 {r.get('HOULD_NUM', '-')}"
                f" | 持股 {_fmt_hold_num_shares(r.get('TOTAL_SHARES'))}"
                f" | 市值 {_fmt_hold_value(r.get('HOLD_VALUE'))}"
                f" | 占总股本 {_fmt_hold_ratio(r.get('TOTALSHARES_RATIO'))}"
                f" | 占流通盘 {_fmt_hold_ratio(r.get('FREESHARES_RATIO'))}"
                f" | 较上期 {_fmt_hold_change(r.get('HOLDCHA'))}"
            )

    dropped_interim = (
        {d for d in seen_dates if d[5:] not in ("03-31", "06-30", "09-30", "12-31")}
        if historical
        else set()
    )
    if dropped_interim:
        lines.append(
            f"\n⚠️ 复盘模式（curr_date={curr_date}）下已剔除非季度末报告期："
            f"{'、'.join(sorted(dropped_interim, reverse=True)[:6])}；本表没有公告日字段，"
            "这些期在分析日当天是否已披露无法证实，不得当作当时已知事实。"
        )

    lines.append("\n## 指数归属")
    if historical:
        lines.append(_snapshot_notice(curr_date, "指数归属"))
    try:
        idx_rows = _eastmoney_datacenter(
            "RPT_INDEX_TS_COMPONENT",
            filter_str=f'(SECURITY_CODE="{code}")',
            page_size=20,
        )
    except Exception as e:
        lines.append(f"指数归属查询失败: {_conn_error_brief(e)}")
        idx_rows = []

    def _weight(r):
        try:
            w = float(r.get("WEIGHT"))
        except (TypeError, ValueError):
            return float("-inf")
        return w if math.isfinite(w) else float("-inf")

    if not idx_rows:
        lines.append("（无指数成分记录：不在该数据源覆盖的主要宽基样本空间，本身也是信息）")
    for r in sorted(idx_rows, key=_weight, reverse=True):
        t = str(r.get("TYPE", ""))
        name = _INDEX_TYPE_NAMES.get(t) or f"TYPE={t}（未识别）"
        w = _weight(r)
        weight_str = f"{w:.2f}%" if w != float("-inf") else "-"
        lines.append(f"- {name} | 权重 {weight_str}")

    lines.append(
        "\n⚠️ 覆盖限制：本工具按机构类别汇总，具名国家队（汇金/证金/社保等）需看前十大股东名册"
        "（get_top_shareholders）；低于披露门槛的持仓在本工具与前十大名册中都不可见。"
    )

    return "\n".join(lines)


_DC_TABLE_PAGE_SIZE = 500


def _market_cache_dir() -> str:
    return os.environ.get("KGSTOCK_CACHE_DIR") or os.path.join(
        os.path.expanduser("~"), ".kgstock", "cache"
    )


def _write_json_atomic(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        _json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _em_datacenter_table(
    report_name: str,
    columns: str = "ALL",
    filter_expr: str = "",
    sort_columns: str = "",
    page_size: int = _DC_TABLE_PAGE_SIZE,
    max_pages: int = 40,
) -> tuple[pd.DataFrame, Exception | None]:
    rows: list[dict] = []
    err: Exception | None = None
    for page in range(1, max_pages + 1):
        params = {
            "reportName": report_name,
            "columns": columns,
            "filter": filter_expr,
            "pageNumber": str(page),
            "pageSize": str(page_size),
            "sortColumns": sort_columns,
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
        }
        try:
            r = _em_get(_DATACENTER_URL, params=params, timeout=15)
            d = r.json()
        except Exception as exc:
            err = exc
            logger.warning("datacenter table %s page %s failed: %s", report_name, page, exc)
            break
        if not d.get("success"):
            err = RuntimeError(f"报表 {report_name} 返回失败: {d.get('message')!r}")
            break
        result = d.get("result") or {}
        batch = result.get("data") or []
        if page == 1 and "data" not in result:
            err = RuntimeError(
                f"报表 {report_name} 首页返回空 result（疑似东财风控/限流的 HTTP-200 拦截形状）"
            )
            break
        rows.extend(batch)
        count = result.get("count")
        if isinstance(count, int) and len(rows) >= count:
            break
        if len(batch) < page_size:
            break
        if page == max_pages:
            err = RuntimeError(
                f"报表 {report_name} 翻页达到上限 {max_pages} 页，数据可能被截断"
            )
    return pd.DataFrame(rows), err


_SNAPSHOT_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
_SNAPSHOT_FIELDS = "f2,f3,f8,f9,f12,f14,f20,f21,f23,f100,f115"
_SNAPSHOT_PAGE_SIZE = 200
_SNAPSHOT_MAX_PAGES = 80


_SNAPSHOT_FALLBACK_MIN_ROWS = int(os.environ.get("SNAPSHOT_FALLBACK_MIN_ROWS", "4800"))
_QUOTE_BATCH_SIZE = 50


def _snapshot_via_clist() -> pd.DataFrame:
    url = "https://push2.eastmoney.com/api/qt/clist/get"
    rows: list[dict] = []
    seen: set = set()
    total = 0
    for page in range(1, _SNAPSHOT_MAX_PAGES + 1):
        params = {
            "pn": str(page),
            "pz": str(_SNAPSHOT_PAGE_SIZE),
            "po": "0",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fs": _SNAPSHOT_FS,
            "fields": _SNAPSHOT_FIELDS,
        }
        try:
            r = _em_get(url, params=params, timeout=15)
            data = (r.json() or {}).get("data") or {}
        except Exception as exc:
            if not rows:
                raise
            raise RuntimeError(f"全市场快照翻页中断（已取 {len(rows)} 只）: {exc}") from exc
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        if page == 1:
            try:
                total = int(data.get("total") or 0)
            except (TypeError, ValueError):
                total = 0
        if not diff:
            break
        for it in diff:
            code = str(it.get("f12") or "")
            if not code or code in seen:
                continue
            seen.add(code)
            mcap = _to_float(it.get("f20"))
            fmcap = _to_float(it.get("f21"))
            rows.append(
                {
                    "code": code,
                    "name": str(it.get("f14") or ""),
                    "price": _to_float(it.get("f2")),
                    "pct_chg": _to_float(it.get("f3")),
                    "pe_ttm": _to_float(it.get("f115")),
                    "pb": _to_float(it.get("f23")),
                    "turnover": _to_float(it.get("f8")),
                    "mcap_yi": mcap / 1e8 if mcap is not None else None,
                    "float_mcap_yi": fmcap / 1e8 if fmcap is not None else None,
                    "industry": str(it.get("f100") or ""),
                }
            )
        if total and len(rows) >= total:
            break
    if not rows:
        raise RuntimeError("全市场快照返回空（疑似东财风控/限流的 HTTP-200 拦截形状）")
    if total and len(rows) < total:
        raise RuntimeError(f"全市场快照不完整（{len(rows)}/{total}），拒绝当作全市场使用")
    return pd.DataFrame(
        rows,
        columns=[
            "code", "name", "price", "pct_chg", "pe_ttm", "pb", "turnover",
            "mcap_yi", "float_mcap_yi", "industry",
        ],
    )


def _snapshot_via_datacenter_tencent() -> pd.DataFrame:
    df, err = _em_datacenter_table(
        "RPT_F10_ORG_BASICINFO",
        columns="SECURITY_CODE,SECURITY_NAME_ABBR,BOARD_NAME_2LEVEL",
        filter_expr='(LISTING_STATE="0")',
        max_pages=40,
    )
    if err is not None:
        raise RuntimeError(f"兜底基础表(F10 基本信息)拉取不完整: {err}") from err
    base: dict[str, tuple[str, str]] = {}
    for row in df.to_dict("records"):
        code = str(row.get("SECURITY_CODE") or "")
        if not _re.fullmatch(r"(?:[0368]\d|4[34]|92)\d{4}", code):
            continue
        base.setdefault(
            code,
            (str(row.get("SECURITY_NAME_ABBR") or ""), str(row.get("BOARD_NAME_2LEVEL") or "")),
        )

    codes = sorted(base)
    quotes: dict[str, dict] = {}
    for i in range(0, len(codes), _QUOTE_BATCH_SIZE):
        chunk = codes[i : i + _QUOTE_BATCH_SIZE]
        for attempt in (0, 1):
            try:
                quotes.update(_tencent_quote(chunk))
                break
            except Exception as exc:
                if attempt:
                    raise RuntimeError(
                        f"兜底行情批次失败({len(chunk)}只): {_conn_error_brief(exc)}"
                    ) from exc
                time.sleep(0.5)

    rows = []
    for code in codes:
        name, industry = base[code]
        q = quotes.get(code)
        if q is None and _get_prefix(code) == "bj":
            continue
        rows.append(
            {
                "code": code,
                "name": (q or {}).get("name") or name,
                "price": (q or {}).get("price"),
                "pct_chg": (q or {}).get("change_pct"),
                "pe_ttm": (q or {}).get("pe_ttm"),
                "pb": (q or {}).get("pb"),
                "turnover": (q or {}).get("turnover_pct"),
                "mcap_yi": (q or {}).get("mcap_yi"),
                "float_mcap_yi": (q or {}).get("float_mcap_yi"),
                "industry": industry,
            }
        )
    if len(rows) < _SNAPSHOT_FALLBACK_MIN_ROWS:
        raise RuntimeError(
            f"兜底快照仅 {len(rows)} 只，低于下限 {_SNAPSHOT_FALLBACK_MIN_ROWS}，拒绝当作全市场使用"
        )
    return pd.DataFrame(
        rows,
        columns=[
            "code", "name", "price", "pct_chg", "pe_ttm", "pb", "turnover",
            "mcap_yi", "float_mcap_yi", "industry",
        ],
    )


def get_market_snapshot(force_refresh: bool = False) -> pd.DataFrame:
    today = str(_market_today())[:10]
    cache_file = os.path.join(_market_cache_dir(), f"snapshot_{today}.json")
    if not force_refresh and os.path.exists(cache_file):
        try:
            with open(cache_file, encoding="utf-8") as f:
                cached = pd.DataFrame(_json.load(f))
            if "turnover" in cached.columns:
                return cached
        except Exception:
            logger.warning("snapshot cache unreadable, refetching: %s", cache_file)

    try:
        df = _snapshot_via_clist()
    except Exception as exc:
        logger.warning("东财快照主源失败(%s)，改用兜底源（数据中心 F10 × 腾讯行情）", _conn_error_brief(exc))
        try:
            df = _snapshot_via_datacenter_tencent()
        except Exception as fb_exc:
            raise RuntimeError(
                f"全市场快照主源与兜底源均失败（主源：{_conn_error_brief(exc)}；兜底：{fb_exc}）。"
                "请稍后重试或改用单票工具。"
            ) from exc
    try:
        _write_json_atomic(cache_file, df.to_dict("records"))
    except Exception as exc:
        logger.warning("snapshot cache write failed: %s", exc)
    return df


_NATURE_CENTRAL_WORDS = (
    "国务院国资委", "财政部", "中国人民银行", "中央汇金", "国家外汇管理局",
    "中国科学院", "社会科学院", "国务院", "中央军委", "中国烟草",
)
_NATURE_LOCAL_STATE_WORDS = (
    "国资委", "国有资产", "国资", "国有", "人民政府", "财政局", "财政厅",
    "汇金", "社保基金", "农村信用", "事业部", "铁路局", "机场集团", "交通投资",
)
_NATURE_CORP_WORDS = (
    "公司", "集团", "厂", "中心", "研究所", "研究院", "委员会", "工作室",
    "协会", "基金会", "联社", "大学", "学校", "医院", "办公室", "管理局",
)


def _classify_enterprise_nature(control_holder, real_controler) -> str:
    holder = str(control_holder or "").strip()
    ctrl = str(real_controler or "").strip()
    text = f"{holder}{ctrl}"
    if not text:
        return "其他"
    if any(w in text for w in _NATURE_CENTRAL_WORDS):
        return "中央企业"
    if any(w in text for w in _NATURE_LOCAL_STATE_WORDS):
        return "国有企业"
    if ctrl and len(ctrl) <= 4 and not any(w in ctrl for w in _NATURE_CORP_WORDS):
        return "民营企业"
    if holder or ctrl:
        return "民营企业"
    return "其他"


def get_enterprise_nature_map() -> dict[str, str]:
    today = str(_market_today())[:10]
    cache_file = os.path.join(_market_cache_dir(), f"nature_map_{today}.json")
    if os.path.exists(cache_file):
        try:
            with open(cache_file, encoding="utf-8") as f:
                return _json.load(f)
        except Exception:
            logger.warning("nature cache unreadable, refetching: %s", cache_file)

    df, err = _em_datacenter_table(
        "RPT_F10_ORG_BASICINFO", page_size=_DC_TABLE_PAGE_SIZE, max_pages=60
    )
    if df.empty:
        raise RuntimeError(f"企业性质表拉取失败: {err or '空表'}")
    out: dict[str, str] = {}
    for row in df.to_dict("records"):
        code = str(row.get("SECURITY_CODE") or "")
        if not _re.fullmatch(r"(?:[0368]\d|4[34]|92)\d{4}", code):
            continue
        out[code] = _classify_enterprise_nature(
            row.get("CONTROL_HOLDER"), row.get("REAL_CONTROLER")
        )
    try:
        _write_json_atomic(cache_file, out)
    except Exception as exc:
        logger.warning("nature cache write failed: %s", exc)
    return out


_LOCKUP_MARKET_COLUMNS = ["code", "name", "batch_date", "free_shares", "lift_cap_yi", "type"]


def get_lockup_expiry_market(curr_date: str = "") -> tuple[pd.DataFrame, Exception | None]:
    ref = str(curr_date or _market_today())[:10]
    raw, err = _em_datacenter_table(
        "RPT_LIFT_STAGE",
        filter_expr=f"(FREE_DATE>='{ref}')",
        page_size=_DC_TABLE_PAGE_SIZE,
        max_pages=40,
    )
    empty = pd.DataFrame(columns=_LOCKUP_MARKET_COLUMNS)
    if raw.empty:
        return (empty, err) if err is not None else (empty, None)

    rows: list[dict] = []
    for row in raw.to_dict("records"):
        batch = str(row.get("FREE_DATE") or "")[:10]
        if len(batch) != 10 or batch < ref:
            continue
        lift_cap = _to_float(row.get("LIFT_MARKET_CAP"))
        rows.append(
            {
                "code": str(row.get("SECURITY_CODE") or ""),
                "name": str(row.get("SECURITY_NAME_ABBR") or ""),
                "batch_date": batch,
                "free_shares": _to_float(row.get("CURRENT_FREE_SHARES")),
                "lift_cap_yi": lift_cap / 1e4 if lift_cap is not None else None,
                "type": str(row.get("FREE_SHARES_TYPE") or ""),
            }
        )
    df = pd.DataFrame(rows, columns=_LOCKUP_MARKET_COLUMNS)
    if not df.empty:
        df = df.sort_values("batch_date", kind="stable").reset_index(drop=True)
    return df, err
