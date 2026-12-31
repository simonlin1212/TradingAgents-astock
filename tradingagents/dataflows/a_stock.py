"""A-stock (China mainland) data vendor for TradingAgents.

Zero third-party data dependency (no akshare). All sources are direct HTTP APIs
or mootdx TCP.

Data sources:
- mootdx (TCP 7709): OHLCV K-lines, financial snapshots, F10 text
- Tencent Finance (HTTP GBK): PE/PB/market cap/turnover
- 东方财富 push2 / datacenter-web (direct HTTP): stock info, dragon-tiger, lockup
- 新浪财经 (direct HTTP): K-line fallback, financial statements
- 同花顺 (direct HTTP): consensus EPS, hot stocks, northbound capital flow
- 财联社 (direct HTTP): global news wire
"""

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
import time
import uuid
from collections import Counter
import urllib.request

import pandas as pd
import requests as _requests

from .utils import safe_ticker_component

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers: ticker format & market detection
# ---------------------------------------------------------------------------

def _get_prefix(code: str) -> str:
    """6-digit A-stock code -> market prefix for Tencent API.

    The 92 prefix must be checked before the leading-9 rule: the Beijing Stock
    Exchange started issuing 920xxx codes for new listings in October 2024, and
    a bare ``startswith("9")`` routes them to Shanghai, where the Tencent quote
    endpoint returns an empty payload (issue #85).  Only 900xxx (Shanghai B
    shares) legitimately belongs to ``sh``.
    """
    if code.startswith("92"):
        return "bj"
    if code.startswith(("6", "9")):
        return "sh"
    elif code.startswith("8"):
        return "bj"
    return "sz"


def _reject_non_a_share(original: str, code: str) -> None:
    """港股/美股代码走到 A 股数据层时当场报错，而不是拿去查 A 股（#43）。

    A 股代码恒为 6 位数字。港股是 4~5 位（`00700`）或带 `.HK` 后缀，美股是字母。
    这些代码此前会被**原样放行**，然后拿去问 mootdx / 腾讯 / 东财——而这些源对
    不存在的代码往往不报错，只返回空值或僵尸报价（北交所 920 号段就踩过，见
    `_normalize_ticker` 上游的 `_get_prefix`）。于是模型会拿着一份看起来正常、
    实际属于别的市场或根本不存在的数据写完整篇报告，报告里完全看不出来。
    """
    if code.isdigit() and len(code) == 6:
        return
    upper = original.strip().upper()
    if upper.endswith(".HK") or (code.isdigit() and len(code) in (4, 5)):
        raise ValueError(
            f"'{original}' 是港股代码。本数据层只支持 A 股（6 位数字代码，"
            f"如 600519 / 000001）。港股数据请用姊妹项目 global-stock-data，"
            f"多 Agent 港股分析仍在 roadmap（issue #43）。"
        )
    if code and not code.isdigit():
        raise ValueError(
            f"'{original}' 不是 A 股代码。本数据层只支持 A 股 6 位数字代码"
            f"（如 600519）；美股/港股请用姊妹项目 global-stock-data。"
        )
    raise ValueError(
        f"'{original}' 不是有效的 A 股代码：A 股代码恒为 6 位数字（如 600519），"
        f"这里解析出的是 '{code}'。"
    )


def _normalize_ticker(symbol: str) -> str:
    """Strip exchange prefix/suffix, return pure 6-digit code.

    Handles: '688017', 'SH688017', '688017.SH', 'sh688017'

    非 A 股代码（港股 `00700` / `0700.HK`、美股 `AAPL`）会直接报错，不再原样
    放行去查 A 股数据源（#43）。
    """
    s = symbol.strip().upper()
    # Remove .SH / .SZ / .BJ suffix
    for suffix in (".SH", ".SZ", ".BJ"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    # Remove SH / SZ / BJ prefix
    for prefix in ("SH", "SZ", "BJ"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    code = safe_ticker_component(s)
    _reject_non_a_share(symbol, code)
    return code


# ---------------------------------------------------------------------------
# Stock name <-> code mapping (cached)
# ---------------------------------------------------------------------------

_name_to_code: dict[str, str] | None = None
_code_to_name: dict[str, str] | None = None


def _build_name_code_map() -> tuple[dict[str, str], dict[str, str]]:
    """Build name→code and code→name maps via mootdx (both SH & SZ markets)."""
    global _name_to_code, _code_to_name
    if _name_to_code is not None:
        return _name_to_code, _code_to_name

    n2c: dict[str, str] = {}
    c2n: dict[str, str] = {}

    try:
        for market in (0, 1):  # 0=SZ, 1=SH
            stocks = _mootdx_call("stocks", market=market)
            if stocks is None or stocks.empty:
                continue
            for _, row in stocks.iterrows():
                code = str(row["code"]).strip()
                name = str(row["name"]).strip()
                if not _re.match(r"^[036]\d{5}$", code):
                    continue
                clean_name = name.replace(" ", "").replace("　", "")
                n2c[clean_name] = code
                c2n[code] = clean_name
    except Exception as e:
        # 网络抖动/通达信不可达时给出明确提示，而非冒泡成风马牛不相及的报错（#46/#66）
        raise ValueError(
            "无法通过 mootdx 解析股票名称（通达信服务暂时不可达）：%s。"
            "请稍后重试，或直接输入 6 位股票代码。" % e
        ) from e

    _name_to_code = n2c
    _code_to_name = c2n
    logger.info("Built stock name-code map: %d entries", len(n2c))
    return _name_to_code, _code_to_name


def resolve_ticker(user_input: str) -> str:
    """Resolve user input (code or Chinese name) to a 6-digit A-stock code.

    Accepts: '600379', 'SH600379', '600379.SH', '宝光股份'
    Returns: '600379'
    Raises: ValueError if not resolvable.
    """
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

    # LLM 有时会把行业/概念名（如 '游戏'、'白酒'）当 ticker 传进来（#76）。
    # 报错必须写明原因和正确用法，让模型能在下一次工具调用中自我纠正。
    raise ValueError(
        f"找不到股票 '{s}'。ticker 参数只接受 6 位股票代码（如 '600519'）"
        f"或完整股票名称（如 '贵州茅台'）；行业/概念/板块名（如 '游戏'）不是"
        f"有效的股票标识。请改用目标个股的 6 位股票代码重试。"
    )


# ---------------------------------------------------------------------------
# 未来函数防护（point-in-time）
# ---------------------------------------------------------------------------


# A 股市场时区。判"今天"必须按市场所在地算，不能用主机本地时区——
# 主机在 UTC+9 以东（如新西兰 UTC+13）时，当地已过零点而上海还在前一天，
# 当天的分析会被判成"复盘历史"：实时资金流被略去、快照工具打出莫须有的未来函数
# 警告。反过来主机在西半球也会把已经过去的交易日当成"今天"。
_MARKET_TZ = timezone(timedelta(hours=8))


def _market_today() -> "date":
    """A 股市场当前日期（Asia/Shanghai），与主机时区无关。"""
    return datetime.now(_MARKET_TZ).date()


def _is_historical(curr_date) -> bool:
    """分析日期是否早于市场当天。早于 = 这次是在复盘历史，不能拿实时数据当事实。"""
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
    """实时快照被用在历史日期上时，在正文顶部明说。

    有些数据源只提供"此刻"的值（腾讯实时行情、同花顺当前一致预期），拿不到
    某个历史日的原值。既然补不上，就必须**说出来**——否则模型会把今天的估值
    当成分析日当天的事实写进报告，而这种污染在报告里完全看不出来。
    """
    return (
        f"⚠️ 未来函数警告：以下{what}是**此刻的实时快照**，不是 {curr_date} 当天的值。"
        f"本数据源不提供历史时点数据。在复盘历史日期时，**不得**把这些数字当作"
        f"{curr_date} 当天已知的事实，也不要据此推断当时的判断。\n"
    )


# ---------------------------------------------------------------------------
# mootdx client (singleton)
# ---------------------------------------------------------------------------

_mootdx_client = None

# 实测可用的通达信备选服务器（按延迟排序，2026-06 验证）。用于规避 mootdx
# 0.11.x 全新安装时 BESTIP.HQ 为空串导致的 `ValueError: not enough values to unpack`。
_TDX_SERVERS = [
    ("119.97.185.59", 7709), ("124.70.133.119", 7709), ("116.205.183.150", 7709),
    ("123.60.73.44", 7709), ("116.205.163.254", 7709), ("121.36.225.169", 7709),
    ("123.60.70.228", 7709), ("124.71.9.153", 7709), ("110.41.147.114", 7709),
    ("124.71.187.122", 7709),
]


# 探测用的探针股票：主板老票，任何通达信服务器都应能返回它的日线。
_TDX_CANARY_SYMBOL = "600519"

# 全部服务器都验不过之后，隔多久才允许再探一轮（秒）。没有这个负缓存，
# 每一次取数都会把整张服务器表重探一遍（10 台 × TCP 超时），把"取不到数"
# 放大成"每个请求卡几十秒"。
#
# 该结论还会**跨进程持久化**（见 `_mootdx_state_path`）：单进程内的变量挡不住
# "每个新进程都要重探一遍整表"，而那正是每次分析的固定开场等待。
# 已经确认自己网络封了 TCP 7709 的用户可以调大它，例如
# `TRADINGAGENTS_MOOTDX_RETRY_AFTER_S=3600`，把整表探测挪到一小时一次；
# 设成 0 就是不记这个结论，每次都重探。
_MOOTDX_RETRY_AFTER_DEFAULT_S = 300.0


def _read_mootdx_retry_after_s() -> float:
    """读环境变量；留空或写错时用默认值，别让一个加速开关把整个模块的导入弄崩。"""
    raw = os.environ.get("TRADINGAGENTS_MOOTDX_RETRY_AFTER_S", "").strip()
    if not raw:
        return _MOOTDX_RETRY_AFTER_DEFAULT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0:
        return value
    logger.warning(
        "TRADINGAGENTS_MOOTDX_RETRY_AFTER_S=%r 不是有效的秒数，按默认 %.0f 秒处理",
        raw, _MOOTDX_RETRY_AFTER_DEFAULT_S,
    )
    return _MOOTDX_RETRY_AFTER_DEFAULT_S


_MOOTDX_RETRY_AFTER_S = _read_mootdx_retry_after_s()
_mootdx_unavailable_until = 0.0

# 命中上一个进程留下的"整表不可用"结论时，先试这么几台精选服务器再决定信不信它。
_TDX_RECHECK_SERVERS = 3

# 失败得比这快的服务器（秒）才值得再试一次：断线是立刻报错的；等到超时才失败的
# 再试只会再等一遍超时。
_TDX_FAST_FAIL_S = 2.0

# ⚠️ 曾经加过「连续 N 台协议失败就停手」的提前退出，已移除：三台远端拒绝**证明不了**
# 本地网络封了协议，而列表里靠后的服务器完全可能是好的。提前收手会让那台可用服务器
# 永远试不到，还顺手记下 5 分钟负缓存。省下的十几秒不值得换这个风险——真正的耗时
# 大头是 bestip 全表测速，那个已经单独规避了。


def _candidate_tdx_servers() -> list[tuple[str, int]]:
    """待试的通达信服务器：先用实测精选的 `_TDX_SERVERS`，再补 mootdx 自带的完整主机表。

    只试精选的那 10 台是不够的——它们要是恰好都不可用，而 mootdx 自带表里还有活着的
    主机，就会被判成"全网不可达"并记 5 分钟负缓存。这里把两张表合起来去重后逐台验证，
    覆盖面等同 `bestip`，但不做它那套要跑几分钟的全表测速。
    """
    servers = list(_TDX_SERVERS)
    seen = set(servers)
    try:
        from mootdx.consts import HQ_HOSTS
        for entry in HQ_HOSTS:
            # 形如 ("深圳双线主站1", "110.41.147.114", 7709)
            host = (entry[1], entry[2]) if len(entry) >= 3 else None
            if host and host not in seen:
                seen.add(host)
                servers.append(host)
    except Exception as e:  # mootdx 版本变动导致取不到就只用精选表，不影响主流程
        logger.debug("读取 mootdx HQ_HOSTS 失败，仅使用内置精选表：%s", e)
    return servers


def _reachable_tdx_servers(servers, timeout: float = 2.0):
    """并发做 TCP 预筛，返回可连的那些（保持原顺序）。

    只是把"等超时"这件事并行化，不改变优先级：返回顺序仍是候选表顺序，所以实测
    精选的服务器依旧排在前面、依旧第一个被真实验证。
    """
    from concurrent.futures import ThreadPoolExecutor

    if not servers:
        return []
    with ThreadPoolExecutor(max_workers=min(16, len(servers))) as pool:
        flags = list(pool.map(lambda s: _probe_tdx(s[0], s[1], timeout), servers))
    return [srv for srv, ok in zip(servers, flags) if ok]


def _probe_tdx(ip: str, port: int, timeout: float = 2.0) -> bool:
    """TCP 握手探测通达信服务器端口是否开着。

    ⚠️ 只是**廉价预筛**，通过不代表能取到数：实测存在大量"TCP 三次握手成功、
    通达信协议握手立刻被 RST"的服务器。选服务器必须再走 `_tdx_client_works()`
    做一次真实取数验证（#90）。
    """
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tdx_client_works(client) -> bool:
    """真实拉一根 K 线来验证这个 client 确实能取数。"""
    try:
        df = client.bars(symbol=_TDX_CANARY_SYMBOL, category=4, offset=1)
        return df is not None and not df.empty
    except Exception:
        return False


def _mootdx_state_path() -> str:
    """跨进程负缓存文件的位置（与 northbound_daily.csv 同目录）。"""
    from .config import get_config

    config = get_config()
    cache_dir = config.get(
        "data_cache_dir", os.path.expanduser("~/.tradingagents/cache")
    )
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "mootdx_unavailable.json")


def _load_mootdx_unavailable_until() -> float:
    """读取跨进程的 mootdx 负缓存；文件缺失、损坏或已过期一律当作"没有缓存"。

    有效期同时受**当前**的 `_MOOTDX_RETRY_AFTER_S` 约束：把它调小（或设 0）之后，
    按旧设置写下的长结论要立刻跟着失效，否则改了设置也没有用。
    """
    now = time.time()
    try:
        with open(_mootdx_state_path(), "r", encoding="utf-8") as f:
            data = _json.load(f)
        checked_at = float(data["checked_at"])
        until = min(float(data["unavailable_until"]), checked_at + _MOOTDX_RETRY_AFTER_S)
    except FileNotFoundError:
        return 0.0
    except Exception as e:  # 坏文件不该拦住取数，按"没有缓存"处理
        logger.debug("读取 mootdx 负缓存失败（按无缓存处理）：%s", e)
        return 0.0
    # checked_at 在将来说明系统时间被往回调过，这条记录的有效期已经算不准了
    return until if checked_at <= now < until else 0.0


def _save_mootdx_unavailable_until(until: float) -> None:
    """"整张服务器表都验不过"的结论落盘，供后续进程复用。"""
    try:
        with open(_mootdx_state_path(), "w", encoding="utf-8") as f:
            _json.dump({"unavailable_until": until, "checked_at": time.time()}, f)
    except Exception as e:  # 落盘失败只影响加速，不能影响主流程
        logger.debug("写入 mootdx 负缓存失败（忽略）：%s", e)


def _clear_mootdx_unavailable_state() -> None:
    """选出可用服务器后清掉落盘的负缓存。

    否则一份尚未过期的旧结论会压住一个已经恢复的网络——那正是"缓存比探测更糟"的情形。
    """
    try:
        os.remove(_mootdx_state_path())
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.debug("清除 mootdx 负缓存失败（忽略）：%s", e)


def reset_mootdx_client() -> None:
    """丢弃缓存的 client，让下一次调用重新选服务器。

    单例一旦钉在一台"当时能用、后来挂了"的服务器上，之后每次取数都失败降级且
    永远不会重选。数据调用发现 mootdx 出错时调它，下一次就能换一台（#90）。
    """
    global _mootdx_client, _mootdx_unavailable_until
    _mootdx_client = None
    _mootdx_unavailable_until = 0.0


@contextlib.contextmanager
def _preserve_mootdx_bestip():
    """探测期间保护 mootdx 的持久化服务器配置，退出时按需还原。

    `StdQuotes.__init__` 里有 `config.set('BESTIP', {'HQ': self.server})`——**每建一次
    带 server 的 client 都会写进 mootdx 的配置文件**。逐台探测 38 个候选就等于把用户
    原本配好的服务器一路覆写，最后留下的是最后一台**失败的**服务器，还会连累同一台
    机器上其它用 mootdx 的程序。

    🔴 必须先 `setup()` 再快照：新进程里 `config.get("BESTIP")` 返回的是模块默认空值，
    用户持久化的值要等 `BaseQuotes.__init__` 调 `setup()` 才读进来。快照到空值的话，
    "还原"反而会把真实配置抹成空——比不还原更糟。
    实测（mootdx 0.11.7）：setup 前 `{'HQ': ''}`，setup 后 `{'HQ': ['218.6.x.x', 7709]}`。

    用法：`with _preserve_mootdx_bestip() as keep:` —— 选出可用服务器时调 `keep()`
    表示"这次的覆写是我们想要的，别还原"；不调就在退出时还原。

    ⚠️ **做成上下文管理器而不是手动调还原函数**：此前是在两处分别调 `_restore_bestip()`，
    再加一条提前返回就会漏掉一处，而漏掉的后果是静默留下一台死服务器。
    """
    saved = None
    try:
        from mootdx import config as _cfg
        _cfg.setup()
        saved = _cfg.get("BESTIP")
        if isinstance(saved, dict):
            saved = dict(saved)
    except Exception as e:  # 版本差异导致取不到就跳过保护，别影响主流程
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


def _enable_tdx_auto_retry(client) -> None:
    """探测通过、准备缓存复用之前，把 tdxpy 的断线重连重试打开。

    探测用的 client 是 `auto_retry=False` 建的，而它会被整个进程一直复用。长连接闲置后
    被服务器掐断很常见，tdxpy 的重试会重连再取一次；关着的话这次取数直接落空。
    `_mootdx_call` 兜不住这种情况：`raise_exception=False` 时 tdxpy 失败返回 None、不抛异常，
    走不到 `reset_mootdx_client`，之后每次都落在同一条断掉的连接上。

    tdxpy 每次请求时才读 `auto_retry`，直接改属性即可，不用重建连接。
    """
    api = getattr(client, "client", None)
    if api is not None:
        api.auto_retry = True


def _open_verified_tdx_client(server):
    """建一条连接并真实取一次数，取得到才返回 client，否则返回 None。

    server 为 None 时用 mootdx 配置文件里已有的服务器。

    「TCP 通但通达信协议不通」有两种表现：factory 建连时握手就被拒，或者建出来了
    但取不到数，两种在这里都算失败。
    """
    from mootdx.quotes import Quotes

    label = "%s:%s" % server if server else "用户已有配置"
    kwargs = {"server": server} if server else {}
    try:
        # auto_retry=False：mootdx 的 StdQuotes 默认 auto_retry=True，重试退避是
        # 0.1/0.5/1/2s。对一台"端口通、但协议被 stub"的服务器，这 3.6s 只是在反复
        # 确认同一个**确定性**失败——实测逐台验证因此从 ~0.1s 变成 ~4.2s，
        # 14 台可达服务器就是 59s（整轮 63s），而分析每次冷启动都要付一遍。
        # 只在探测阶段关掉；选中之后由 `_enable_tdx_auto_retry` 打开，正式取数仍要靠它。
        candidate = Quotes.factory(market="std", auto_retry=False, **kwargs)
    except Exception as e:
        logger.debug("mootdx %s 握手失败（%s）", label, type(e).__name__)
        return None
    if _tdx_client_works(candidate):
        logger.info("mootdx server selected: %s", label)
        return candidate
    logger.debug("mootdx %s 建连成功但取不到数", label)
    return None


def _first_working_tdx_client(servers):
    """按顺序返回第一台真能取数的 client，都不行返回 None。

    跑两轮，第二轮只补试第一轮里很快就失败的：探测时关了 tdxpy 的断线重连，一台好
    服务器正巧在那一次请求上断线也会落选；它若是唯一可用的，就会误判成"整表不可用"
    并落盘。每台多花约 0.1s，比每台都开着重试的 4.2s 便宜得多。
    """
    failed_fast = []
    for servers_to_try, is_first_pass in ((servers, True), (failed_fast, False)):
        for server in servers_to_try:
            started = time.monotonic()
            client = _open_verified_tdx_client(server)
            if client is not None:
                return client
            if is_first_pass and time.monotonic() - started < _TDX_FAST_FAIL_S:
                failed_fast.append(server)
    return None


def _select_tdx_client(servers):
    """TCP 预筛后逐台验证，返回 (client 或 None, TCP 可连的台数)。"""
    # 探测会覆写 mootdx 的持久化配置——包在这里，只有真选出可用服务器时才 keep()，
    # 其余每条退出路径（含异常）都自动还原。
    with _preserve_mootdx_bestip() as keep_bestip:
        # TCP 预筛并发跑：38 台里多数是"连都连不上"，串行每台要等满超时（实测整轮
        # 73.7s，首次调用像卡死）。预筛纯粹是等 IO，并发不改变选取语义——下面仍按
        # 原顺序、逐台做真实取数验证，精选表依旧优先。
        reachable = _reachable_tdx_servers(servers)
        client = _first_working_tdx_client(reachable)
        if client is not None:
            keep_bestip()   # 这次的覆写正是我们想要的，别还原
    return client, len(reachable)


def _adopt_mootdx_client(client):
    """把验证过的 client 设为本进程复用的单例。"""
    global _mootdx_client
    _clear_mootdx_unavailable_state()
    _enable_tdx_auto_retry(client)
    _mootdx_client = client
    return client


def _get_mootdx_client():
    """Lazy-init 健壮版 mootdx Quotes client（TCP 连接，可复用）。

    选服务器的顺序：内置服务器表（TCP 预筛 + 真实取数验证）→
    裸 factory（老用户 config 里已有 IP）。每一级都必须真正取到数据才会被采用，
    避免把 client 钉死在一台"端口开着但协议不通"的服务器上（#90）。
    全部失败时抛 RuntimeError，并在 `_MOOTDX_RETRY_AFTER_S` 内直接快速失败，
    不再逐台重探——这个"整表都不可用"的结论同时**落盘**，所以后续新进程也不必
    重付一遍探测开销（见 `_mootdx_state_path`）。
    """
    global _mootdx_unavailable_until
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

    # 跨进程负缓存。没有它，每个新进程的**首次**取数都要把整张服务器表重探一遍
    # （实测 38 台候选 / 14 台可达 / 59s 用于逐台真实取数），而那正是每次分析的
    # 固定开场等待——单进程变量只能让同一进程里的后续调用省下这笔钱。
    # 但换个网络再启动是很平常的事，旧结论这时是错的，所以先拿几台精选的试一下：
    # 仍不通才采信它，能取到数就直接用。
    persisted_until = _load_mootdx_unavailable_until()
    if now < persisted_until:
        client, _ = _select_tdx_client(_TDX_SERVERS[:_TDX_RECHECK_SERVERS])
        if client is not None:
            return _adopt_mootdx_client(client)
        _mootdx_unavailable_until = persisted_until
        raise RuntimeError(
            "mootdx 通达信服务器暂不可用（%.0f 秒内不再重试；结论来自上一个进程，"
            "刚抽查 %d 台仍不通，已跳过整表探测）。请检查网络环境（代理/防火墙/"
            "公司网络常拦 TCP 7709），或改用 6 位股票代码直接查询。想立刻整表重探，"
            "设 TRADINGAGENTS_MOOTDX_RETRY_AFTER_S=0 再运行。"
            % (persisted_until - now, _TDX_RECHECK_SERVERS)
        )

    client, tcp_ok_but_dead = _select_tdx_client(_candidate_tdx_servers())
    if client is None:
        # 走到这里说明逐台探测都没成——BESTIP 已经还原成用户原本的配置，
        # 裸 factory 读的正是它，这个兜底才有意义。
        # ⚠️ 刻意**不用** `bestip=True`：它会把整张主机表做一遍测速，实测要几分钟。
        # `_candidate_tdx_servers()` 已经把 mootdx 自带的完整主机表逐台验证过了，
        # 覆盖面不比 bestip 差，而且每台都是"真取到数才算通过"。
        client = _first_working_tdx_client([None])
    if client is not None:
        return _adopt_mootdx_client(client)

    _mootdx_unavailable_until = time.time() + _MOOTDX_RETRY_AFTER_S
    _save_mootdx_unavailable_until(_mootdx_unavailable_until)
    if tcp_ok_but_dead:
        # 说清楚是"协议被拒"而不是"连不上"——这两者的排查方向完全不同。
        cause = (
            "%d 台服务器端口能连上，但通达信协议握手/取数被拒。"
            "这通常是协议层被拦（代理、防火墙、公司网络对 TCP 7709 的策略），"
            "换服务器解决不了。" % tcp_ok_but_dead
        )
    else:
        cause = "内置服务器表里没有一台的 TCP 7709 能连上，请检查网络连通性。"
    raise RuntimeError(
        "mootdx 通达信服务器不可用：%s"
        "可改用 6 位股票代码直接查询。%s"
        % (
            cause,
            "%.0f 秒内将直接快速失败、不再逐台重探。" % _MOOTDX_RETRY_AFTER_S
            if _MOOTDX_RETRY_AFTER_S else "",
        )
    )


def _mootdx_call(method: str, **kwargs):
    """调用 mootdx 的某个方法，失败就弃用当前服务器。

    选中的服务器随时可能挂掉；不弃用的话单例会一直指着它，之后每次取数都失败降级
    且永不重选（#90 的「反复降级」）。取 client 本身失败时不清缓存——那条路径已经
    在 `_get_mootdx_client` 里做了负缓存，清掉等于取消快速失败。
    """
    client = _get_mootdx_client()
    try:
        return getattr(client, method)(**kwargs)
    except Exception:
        reset_mootdx_client()
        raise


# ---------------------------------------------------------------------------
# Tencent Finance API
# ---------------------------------------------------------------------------

def _tencent_quote(codes: list[str]) -> dict[str, dict]:
    """Batch real-time quotes from Tencent Finance (qt.gtimg.cn).

    Returns dict[code] -> {name, price, pe_ttm, pb, mcap_yi, ...}
    """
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
        code = key[2:]  # strip sh/sz/bj prefix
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
            "mcap_yi": float(vals[44]) if vals[44] else 0,
            "float_mcap_yi": float(vals[45]) if vals[45] else 0,
            "pb": float(vals[46]) if vals[46] else 0,
            "limit_up": float(vals[47]) if vals[47] else 0,
            "limit_down": float(vals[48]) if vals[48] else 0,
            "pe_static": float(vals[52]) if vals[52] else 0,
        }
    return result


# ---------------------------------------------------------------------------
# Eastmoney Datacenter unified helper (龙虎榜/解禁 etc.)
# ---------------------------------------------------------------------------

_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


# ---------------------------------------------------------------------------
# 东财防封：全局节流 + 会话复用 (Eastmoney anti-ban: throttle + Keep-Alive)
# ---------------------------------------------------------------------------
# 东财系 HTTP 接口（push2 / push2his / datacenter-web / search-api / np-weblist）
# 有风控：每秒 >5 次 / 单 IP 并发 ≥10 / 1 分钟 ≥200 次 / 5 分钟 ≥300 次 → 临时封 IP。
# 多 Agent 投研跑批量分析时会高频请求东财，是被封的头号元凶。所有 eastmoney.com
# 请求一律走 _em_get()：串行限流（最小间隔 + 随机抖动）+ 复用 Keep-Alive 会话 + 默认 UA。
# 注意：仅东财接口走此入口；mootdx(TCP) / 腾讯 / 新浪 / 同花顺 / 财联社 / 百度 等
# 不限流（实测不封 IP 或风控极弱）。批量任务可调大 EM_MIN_INTERVAL 进一步降速。
_EM_SESSION = _requests.Session()
_EM_SESSION.headers.update({"User-Agent": _UA})
# 两次东财请求最小间隔(秒)；批量多 Agent 场景可设环境变量 EM_MIN_INTERVAL=1.5~2 降速。
_EM_MIN_INTERVAL = float(os.environ.get("EM_MIN_INTERVAL", "1.0"))
_em_last_call = [0.0]  # 模块级上次东财请求时间戳


def _em_get(url, params=None, headers=None, timeout=15, **kwargs):
    """东财统一请求入口：自动节流 + 复用 session + 默认 UA。

    所有 eastmoney.com 接口都应通过它请求，避免多 Agent 高频拉数据被封 IP。
    串行限流：与上次东财请求间隔 < EM_MIN_INTERVAL 时 sleep 补足 + 0.1~0.5s 随机抖动。
    传入的 headers 会覆盖 session 默认 UA（用于保留各端点自己的 Referer/Origin）。
    """
    wait = _EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
    if wait > 0:
        time.sleep(wait + random.uniform(0.1, 0.5))
    try:
        return _EM_SESSION.get(
            url, params=params, headers=headers, timeout=timeout, **kwargs
        )
    finally:
        _em_last_call[0] = time.time()


def _eastmoney_datacenter(
    report_name: str,
    columns: str = "ALL",
    filter_str: str = "",
    page_size: int = 50,
    sort_columns: str = "",
    sort_types: str = "-1",
    strict: bool = False,
) -> list[dict]:
    """东财数据中心统一查询 — 龙虎榜/解禁/高管与股东增减持 共用.

    默认出错和没数据都返回 ``[]``。``strict=True`` 时把两者分开：确实没数据
    （code 9201）仍是 ``[]``，接口报错则抛异常 —— 东财报错时 HTTP 也是 200。
    """
    params = {
        "reportName": report_name,
        "columns": columns,
        "filter": filter_str,
        "pageNumber": "1",
        "pageSize": str(page_size),
        "sortColumns": sort_columns,
        "sortTypes": sort_types,
        "source": "WEB",
        "client": "WEB",
    }
    r = _em_get(_DATACENTER_URL, params=params, timeout=15)
    if strict:
        r.raise_for_status()
    d = r.json()
    if d.get("result") and d["result"].get("data"):
        return d["result"]["data"]
    if strict and not d.get("success") and d.get("code") != 9201:
        raise RuntimeError(f"东财 {report_name} 返回错误：{d.get('code')} {d.get('message')}")
    return []


# ---------------------------------------------------------------------------
# 同花顺 EPS forecast helper (direct HTTP, no akshare)
# ---------------------------------------------------------------------------


def _ths_eps_forecast(code: str) -> pd.DataFrame:
    """Fetch consensus EPS forecast from 同花顺 (direct HTTP).

    Returns DataFrame with columns roughly: 年度, 预测机构数, 最小值, 均值, 最大值.
    """
    url = f"https://basic.10jqka.com.cn/new/{code}/worth.html"
    headers = {
        "User-Agent": _UA,
        "Referer": "https://basic.10jqka.com.cn/",
    }
    r = _requests.get(url, headers=headers, timeout=15)
    r.encoding = "gbk"
    dfs = pd.read_html(io.StringIO(r.text))
    # Find the table containing EPS data
    for df in dfs:
        cols = [str(c) for c in df.columns]
        if any("每股收益" in c or "均值" in c for c in cols):
            return df
    # Fallback: return first table if exists
    return dfs[0] if dfs else pd.DataFrame()


# ---------------------------------------------------------------------------
# Sina K-line fallback helper (direct HTTP, no akshare)
# ---------------------------------------------------------------------------


def _sina_kline_fallback(code: str, start_date: str = None, end_date: str = None) -> pd.DataFrame:
    """Fetch daily K-line from Sina HTTP API as mootdx fallback.

    Returns DataFrame with columns: Date, Open, High, Low, Close, Volume.
    """
    url = (
        "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        "CN_MarketData.getKLineData"
    )
    params = {
        "symbol": _sina_stock_code(code),
        "scale": "240",  # daily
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


def csi300_closes(start_date: str) -> pd.Series:
    """沪深 300 从 ``start_date`` 起的日收盘价，索引是 ``YYYY-MM-DD``（新浪）。

    雅虎的 ``000300.SS`` 现在只剩最近一天，历史一律为空（2026-12-14 实测，``399300.SZ``
    也一样），所以基准不能再从那里取。
    """
    start = pd.Timestamp(start_date)
    # 一年约 245 个交易日，按自然日数要只会多不会少。
    bars = max(30, (pd.Timestamp(datetime.now()) - start).days + 5)
    r = _requests.get(
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
        params={"symbol": "sh000300", "scale": "240", "ma": "no", "datalen": str(bars)},
        timeout=15,
    )
    r.raise_for_status()
    closes = pd.Series({b["day"][:10]: float(b["close"]) for b in _json.loads(r.text) or []}, dtype=float)
    return closes[closes.index >= start.strftime("%Y-%m-%d")].sort_index()


def _last_ohlcv_date(df: pd.DataFrame) -> pd.Timestamp | None:
    """Return the latest OHLCV Date in a normalized dataframe."""
    if df is None or df.empty or "Date" not in df.columns:
        return None
    dates = pd.to_datetime(df["Date"], errors="coerce")
    if dates.dropna().empty:
        return None
    return dates.max().normalize()


def _normalize_ohlcv_dates(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize OHLCV Date values to daily granularity."""
    if df is None or df.empty or "Date" not in df.columns:
        return df
    df = df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.normalize()
    return df.dropna(subset=["Date"])


def _needs_sina_supplement(df: pd.DataFrame, target_date: str | None) -> bool:
    """True when mootdx/cache data is older than the requested cutoff date."""
    if not target_date:
        return False
    last_date = _last_ohlcv_date(df)
    if last_date is None:
        return True
    target = pd.to_datetime(target_date).normalize()
    return last_date < target


def _merge_ohlcv(primary: pd.DataFrame, supplement: pd.DataFrame) -> pd.DataFrame:
    """Merge OHLCV frames, preferring supplement rows on duplicate dates."""
    frames = [frame for frame in (primary, supplement) if frame is not None and not frame.empty]
    if not frames:
        return pd.DataFrame(columns=["Date", "Open", "High", "Low", "Close", "Volume"])
    combined = pd.concat(frames, ignore_index=True)
    combined = _normalize_ohlcv_dates(combined)
    combined = combined.drop_duplicates(subset=["Date"], keep="last")
    combined = combined.sort_values("Date").reset_index(drop=True)
    return combined


def _supplement_stale_ohlcv_with_sina(
    code: str,
    df: pd.DataFrame,
    target_date: str | None,
    start_date: str | None = None,
) -> tuple[pd.DataFrame, bool]:
    """Use Sina daily K-line to fill dates missing from mootdx/cache data."""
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


# ---------------------------------------------------------------------------
# OHLCV loading with cache (mootdx -> CSV)
# ---------------------------------------------------------------------------

def _load_ohlcv_astock(symbol: str, curr_date: str) -> pd.DataFrame:
    """Fetch OHLCV via mootdx, cache to CSV, filter by curr_date.

    Mirrors stockstats_utils.load_ohlcv but uses mootdx instead of yfinance.
    Returns DataFrame with columns: Date, Open, High, Low, Close, Volume
    """
    from .config import get_config

    code = _normalize_ticker(symbol)
    config = get_config()
    cache_dir = config.get(
        "data_cache_dir", os.path.expanduser("~/.tradingagents/cache")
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

    # Fetch from mootdx — 800 daily bars (~3 years of trading days)
    try:
        df = _mootdx_call("bars", symbol=code, category=4, offset=800)

        if df is None or df.empty:
            raise ValueError(f"No OHLCV data from mootdx for {code}")

        # mootdx returns index named 'datetime' AND a column named 'datetime'
        # (plus year/month/day/hour/minute/volume). Drop duplicates before reset.
        df = df.drop(columns=["datetime", "year", "month", "day", "hour", "minute"], errors="ignore")
        df = df.reset_index()  # moves index 'datetime' → column 'datetime'
        rename_map = {
            "datetime": "Date",
            "open": "Open",
            "close": "Close",
            "high": "High",
            "low": "Low",
            "volume": "Volume",
        }
        df = df.rename(columns=rename_map)
        df = df[["Date", "Open", "High", "Low", "Close", "Volume"]]
        df = _normalize_ohlcv_dates(df)
    except Exception as e:
        logger.warning("mootdx OHLCV failed for %s: %s, trying sina HTTP fallback", code, e)
        # Fallback: Sina direct HTTP API
        try:
            df = _sina_kline_fallback(code)
            if df.empty:
                raise ValueError(f"No OHLCV data from sina for {code}")
        except Exception:
            raise ValueError(f"No OHLCV data from mootdx/sina for {code}")

    df, _ = _supplement_stale_ohlcv_with_sina(code, df, curr_date, start_date=None)

    # Cache to disk
    df.to_csv(cache_file, index=False, encoding="utf-8")

    # Filter by curr_date to prevent look-ahead bias
    cutoff = pd.to_datetime(curr_date)
    return df[df["Date"] <= cutoff]


# ===========================================================================
# 9 Vendor Methods (matching interface.py VENDOR_METHODS signatures)
# ===========================================================================


# ---- 1. get_stock_data ----


def get_stock_data(
    symbol: Annotated[str, "A-stock code (e.g. 688017, SH688017)"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """Get OHLCV stock price data via mootdx."""
    code = _normalize_ticker(symbol)

    data_source = "mootdx (TCP)"
    try:
        df = _mootdx_call("bars", symbol=code, category=4, offset=800)

        if df is None or df.empty:
            raise ValueError(f"No data from mootdx for {code}")

        # Drop duplicate datetime column + extra columns before reset_index
        df = df.drop(
            columns=["datetime", "year", "month", "day", "hour", "minute"],
            errors="ignore",
        )
        df = df.reset_index()  # index 'datetime' → column 'datetime'
        df = df.rename(
            columns={
                "datetime": "Date",
                "open": "Open",
                "close": "Close",
                "high": "High",
                "low": "Low",
                "volume": "Volume",
                "amount": "Amount",
            }
        )
        df = _normalize_ohlcv_dates(df)

    except Exception as e:
        logger.warning("mootdx K-line failed for %s: %s, trying sina HTTP fallback", code, e)
        # Fallback: Sina direct HTTP API
        try:
            df = _sina_kline_fallback(code, start_date, end_date)
            if df.empty:
                return "K线数据获取失败：mootdx和新浪备用源均不可用，请检查网络连接"
            data_source = "sina HTTP (fallback)"
        except Exception:
            return "K线数据获取失败：mootdx和新浪备用源均不可用，请检查网络连接"

    df, supplemented = _supplement_stale_ohlcv_with_sina(code, df, end_date, start_date)
    if supplemented:
        data_source = f"{data_source} + sina HTTP supplement"

    # Filter by date range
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

    df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")
    csv_out = df[["Date", "Open", "High", "Low", "Close", "Volume"]].to_csv(
        index=False
    )

    header = f"# Stock data for {code} (A-stock) from {start_date} to {end_date}\n"
    header += f"# Total records: {len(df)}\n"
    header += f"# Data source: {data_source}\n"
    header += (
        f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
    )

    return header + csv_out


# ---- 2. get_indicators ----

# Supported technical indicators with descriptions
_INDICATOR_DESCRIPTIONS = {
    "close_50_sma": "50 SMA: Medium-term trend indicator.",
    "close_200_sma": "200 SMA: Long-term trend benchmark.",
    "close_10_ema": "10 EMA: Responsive short-term average.",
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
    """Get technical indicators using stockstats on mootdx OHLCV data."""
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

        # Trigger stockstats calculation
        df[indicator]

        # Build date -> value lookup
        ind_dict = {}
        for _, row in df.iterrows():
            d = row["Date"]
            v = row[indicator]
            ind_dict[d] = "N/A" if pd.isna(v) else str(round(float(v), 4))

        # Generate output for look_back window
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


# ---- 3. get_fundamentals ----


# ---------------------------------------------------------------------------
# 复盘历史日期：按分析日当时已知的数据重算估值（#123）
# ---------------------------------------------------------------------------
# 腾讯行情、通达信财务、东财 push2、同花顺一致预期都只有「此刻」的快照。复盘历史时
# 打印它们，模型会把今天的 PE/PB/市值写成分析日的事实（#123：2025-04-18 的招行拿到
# 2026 年的 PB）。所以历史分析不打印快照，改用分析日当时已知的数据自己算：
# - 收盘价：分析日（含）之前最后一个交易日的不复权收盘价；
# - 总股本：通达信股本变动记录里分析日（含）之前最近的一条（含 H 股等全部股份）；
# - 财报：新浪财报里分析日之前已公布的各期（沿用 _get_financial_report_sina 的公布判断）。
# 各类公司的报表模板（一般企业 / 银行 / 保险 / 券商）科目代码不同，归母权益和归母净利润
# 按下面的顺序取第一个有值的。

_PARENT_EQUITY_FIELDS = ("PARESHARRIGH", "PARECOMPSHARRIGHT", "PARECOMPTOTEQUI")
_PARENT_PROFIT_FIELDS = ("PARENETP", "NETPARECOMPPROF", "NETPARESHARPROF")
# 收盘价离分析日超过这么多天，多半是停牌或行情有缺口，照用但要标出来
_STALE_CLOSE_DAYS = 7


def _finite_float(value) -> float | None:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _first_value(row, fields) -> float | None:
    for field in fields:
        value = _finite_float(row.get(field))
        if value is not None:
            return value
    return None


def _yi(value: float) -> str:
    return f"{value / 1e8:.2f}"


def _historical_close(code: str, curr_date: str):
    """分析日（含）之前最后一个交易日的 (日期, 收盘价)；没有就返回 None。"""
    df = _load_ohlcv_astock(code, curr_date)
    if df is None or df.empty or "Close" not in df.columns:
        return None
    df = df.assign(Close=pd.to_numeric(df["Close"], errors="coerce"))
    df = df[df["Close"] > 0].sort_values("Date")
    if df.empty:
        return None
    last = df.iloc[-1]
    return pd.Timestamp(last["Date"]), float(last["Close"])


def _ex_rights_dates(df: pd.DataFrame, cutoff) -> list:
    """分析日（含）之前送转股或配股的除权日，从早到晚。

    这两种除权会让每股价格按比例变，除权日前后的收盘价不能和同一个总股本相乘。
    只派现金的除息不算。
    """
    if "category" not in df.columns:
        return []
    ratio = pd.Series(0.0, index=df.index)
    for col in ("songzhuangu", "peigu"):
        if col in df.columns:
            ratio = ratio + pd.to_numeric(df[col], errors="coerce").fillna(0).clip(lower=0)
    hits = df[
        (pd.to_numeric(df["category"], errors="coerce") == 1)
        & (ratio > 0)
        & (df["_date"] <= cutoff)
    ]
    return [pd.Timestamp(d) for d in sorted(hits["_date"].dropna().unique())]


def _historical_total_shares(code: str, curr_date: str):
    """分析日（含）之前最近一次股本变动后的总股本。

    返回 (股数, 记录日期, 说明, 送转股和配股的除权日)；拿不到时股数为 None，说明写原因。
    通达信 xdxr 的 houzongguben 单位是万股。送转股、配股的除权日在新股本记录之前时，
    那几天的股本还是除权前的数，不能拿来乘除权后的价格，宁可不给。
    """
    xdxr = _mootdx_call("xdxr", symbol=code)
    if xdxr is None or not isinstance(xdxr, pd.DataFrame) or xdxr.empty:
        return None, None, "通达信没有这只股票的股本变动记录", []
    needed = {"year", "month", "day", "houzongguben"}
    if not needed.issubset(xdxr.columns):
        return None, None, "通达信股本变动记录缺少日期或总股本列", []
    df = xdxr.copy()
    df["_date"] = pd.to_datetime(df[["year", "month", "day"]], errors="coerce")
    df["_shares"] = pd.to_numeric(df["houzongguben"], errors="coerce") * 1e4
    cutoff = pd.to_datetime(curr_date)
    known = df[(df["_date"] <= cutoff) & (df["_shares"] > 0)].sort_values(
        "_date", kind="stable"
    )
    ex_dates = _ex_rights_dates(df, cutoff)
    if known.empty:
        return None, None, f"{curr_date} 之前没有股本记录", ex_dates
    latest = known.iloc[-1]
    share_date = latest["_date"]
    pending = [d for d in ex_dates if d > share_date]
    if pending:
        return None, None, (
            f"{pending[-1]:%Y-%m-%d} 送转股或配股除权后还没有新的股本记录，分析日的总股本不确定"
        ), ex_dates
    return float(latest["_shares"]), share_date, "", ex_dates


def _ttm_parent_profit(income: pd.DataFrame):
    """滚动四季归母净利润。返回 (数值, 说明)；算不出时数值为 None、说明写原因。

    新浪利润表各期是年初至今累计数：年报直接用；其余各期 = 本期累计 + 上年年报 − 上年同期累计。
    """
    if income.empty:
        return None, "分析日之前没有已公布的利润表"
    values = {}
    for _, row in income.iterrows():
        period = pd.Timestamp(row["报告日"])
        if pd.isna(period) or period in values:
            continue
        values[period] = _first_value(row, _PARENT_PROFIT_FIELDS)
    latest_period = pd.Timestamp(income.iloc[0]["报告日"])
    latest = values.get(latest_period)
    if latest is None:
        return None, f"{latest_period:%Y-%m-%d} 期利润表没有归母净利润"
    if latest_period.month == 12:
        return latest, f"{latest_period:%Y} 年报"
    prev_annual_period = pd.Timestamp(year=latest_period.year - 1, month=12, day=31)
    prev_same_period = latest_period - pd.DateOffset(years=1)
    prev_annual = values.get(prev_annual_period)
    prev_same = values.get(prev_same_period)
    if prev_annual is None or prev_same is None:
        return None, (
            f"缺 {prev_annual_period:%Y-%m-%d} 或 {prev_same_period:%Y-%m-%d} 期归母净利润，"
            f"凑不出 {latest_period:%Y-%m-%d} 的滚动四季"
        )
    return latest + prev_annual - prev_same, (
        f"{latest_period:%Y-%m-%d} 累计 + {prev_annual_period:%Y} 年报 − "
        f"{prev_same_period:%Y-%m-%d} 累计"
    )


def _historical_valuation_lines(code: str, curr_date: str) -> list[str]:
    """复盘历史日期时的估值段落：收盘价、总股本、总市值、PB(MRQ)、PE(TTM)、PE(静)。"""
    lines = [f"## 分析日估值（按 {curr_date} 当时已知的数据计算）"]

    close = None
    close_failed = False
    try:
        close = _historical_close(code, curr_date)
    except Exception as e:
        logger.warning("historical close failed for %s @ %s: %s", code, curr_date, e)
        close_failed = True
    if close_failed:
        lines.append(
            f"收盘价: [数据缺失: {curr_date} 及之前的收盘价"
            "（通达信和新浪日线都没取到，可能是接口临时不通）]"
        )
    elif close is None:
        lines.append(
            f"收盘价: [数据缺失: {curr_date} 及之前的收盘价"
            "（日线只取最近约 800 个交易日，分析日早于这段或那时还没上市）]"
        )
    else:
        close_date, price = close
        note = f"{close_date:%Y-%m-%d} 收盘，不复权"
        gap = (pd.to_datetime(curr_date) - close_date).days
        if gap > _STALE_CLOSE_DAYS:
            note += f"；比分析日早 {gap} 天，可能停牌或行情有缺口"
        lines.append(f"收盘价: {price:g} 元（{note}）")

    shares = None
    ex_dates = []
    try:
        shares, share_date, reason, ex_dates = _historical_total_shares(code, curr_date)
    except Exception as e:
        logger.warning("historical shares failed for %s @ %s: %s", code, curr_date, e)
        reason = "通达信股本变动记录取数出错"
    if shares is None:
        lines.append(f"总股本: [数据缺失: 分析日总股本（{reason}）]")
    else:
        lines.append(
            f"总股本: {shares / 1e8:.2f} 亿股（通达信股本变动 {share_date:%Y-%m-%d} 的记录，"
            "含 H 股等全部股份）"
        )

    mcap = None
    mcap_gap = "缺收盘价或总股本"
    if close is not None and shares is not None:
        # 停牌或行情缺口跨过了除权日：收盘价是除权前的，股本已是除权后的
        later = [d for d in ex_dates if d > close[0]]
        if later:
            mcap_gap = (
                f"{later[-1]:%Y-%m-%d} 送转股或配股除权，最近的收盘价是 "
                f"{close[0]:%Y-%m-%d} 除权前的，和现在的股本对不上"
            )
        else:
            mcap = close[1] * shares
    if mcap is not None:
        lines.append(f"总市值: {_yi(mcap)} 亿元（收盘价 × 总股本）")
    else:
        lines.append(f"总市值: [数据缺失: 分析日总市值（{mcap_gap}）]")

    # --- PB（MRQ）：分析日之前已公布的最近一期资产负债表 ---
    try:
        balance = _get_financial_report_sina(
            code, "资产负债表", "quarterly", curr_date, by_field=True, limit=1
        )
    except Exception as e:
        logger.warning("historical balance sheet failed for %s @ %s: %s", code, curr_date, e)
        balance = None
    if balance is None or balance.empty:
        lines.append("PB（MRQ）: [数据缺失: 分析日之前已公布的资产负债表]")
    else:
        row = balance.iloc[0]
        period = pd.Timestamp(row["报告日"])
        parent_equity = _first_value(row, _PARENT_EQUITY_FIELDS)
        if parent_equity is None:
            lines.append(
                f"PB（MRQ）: [数据缺失: {period:%Y-%m-%d} 期资产负债表的归母权益]"
            )
        else:
            preferred_raw = _finite_float(row.get("PREST"))
            perpetual_raw = _finite_float(row.get("PERBOND"))
            preferred = preferred_raw or 0.0
            perpetual = perpetual_raw or 0.0
            common = parent_equity - preferred - perpetual
            basis = f"{period:%Y-%m-%d} 期资产负债表：归母权益 {_yi(parent_equity)} 亿元"
            deductions = [
                f"{name} {_yi(value)} 亿元"
                for name, value in (("优先股", preferred), ("永续债", perpetual))
                if value
            ]
            if deductions:
                basis += f"，减{'、'.join(deductions)}，普通股权益 {_yi(common)} 亿元"
            other = _finite_float(row.get("OTHEQUIN"))
            unlabelled = (other or 0.0) - preferred - perpetual
            # 优先股、永续债两项都列了，剩下的才能断定不是它们；有一项没列，就不知道该扣多少
            unsure = unlabelled > 0 and (preferred_raw is None or perpetual_raw is None)
            if unsure:
                basis += (
                    f"；其他权益工具 {_yi(unlabelled)} 亿元没有分出优先股、永续债，"
                    "不知道该从归母权益里扣多少"
                )
            elif unlabelled > 0:
                basis += (
                    f"；另有 {_yi(unlabelled)} 亿元其他权益工具不是优先股、永续债"
                    "（多半是可转债的权益部分），未扣除"
                )
            if shares is not None:
                basis += f"；每股净资产 {common / shares:.2f} 元"
                if unsure:
                    basis += "（没扣这部分）"
            if common <= 0:
                lines.append(f"PB（MRQ）: 不适用，普通股权益不为正（{basis}）")
            elif unsure:
                if mcap is not None:
                    basis += f"；不扣是 {mcap / common:.2f} 倍"
                    if common - unlabelled > 0:
                        basis += f"，全扣是 {mcap / (common - unlabelled):.2f} 倍"
                lines.append(
                    f"PB（MRQ）: [数据缺失: 分析日PB（其他权益工具没有分项，普通股权益不确定）]（{basis}）"
                )
            elif mcap is None:
                lines.append(f"PB（MRQ）: [数据缺失: 分析日PB（{mcap_gap}）]（{basis}）")
            else:
                lines.append(f"PB（MRQ）: {mcap / common:.2f}（{basis}）")

    # --- PE（TTM）和 PE（静）：分析日之前已公布的利润表 ---
    try:
        income = _get_financial_report_sina(
            code, "利润表", "quarterly", curr_date, by_field=True, limit=None
        )
    except Exception as e:
        logger.warning("historical income statement failed for %s @ %s: %s", code, curr_date, e)
        income = None
    if income is None or income.empty:
        lines.append("PE（TTM）: [数据缺失: 分析日之前已公布的利润表]")
        lines.append("PE（静）: [数据缺失: 分析日之前已公布的年报]")
    else:
        ttm, ttm_basis = _ttm_parent_profit(income)
        if ttm is None:
            lines.append(f"PE（TTM）: [数据缺失: 分析日PE(TTM)（{ttm_basis}）]")
        elif ttm <= 0:
            lines.append(
                f"PE（TTM）: 不适用，滚动四季归母净利润为 {_yi(ttm)} 亿元"
                f"（{'亏损' if ttm < 0 else '为零'}；{ttm_basis}）"
            )
        elif mcap is None:
            lines.append(
                f"PE（TTM）: [数据缺失: 分析日PE(TTM)（{mcap_gap}）]"
                f"（滚动四季归母净利润 {_yi(ttm)} 亿元：{ttm_basis}）"
            )
        else:
            lines.append(
                f"PE（TTM）: {mcap / ttm:.2f}（滚动四季归母净利润 {_yi(ttm)} 亿元：{ttm_basis}）"
            )

        annual = income[pd.to_datetime(income["报告日"]).dt.month == 12]
        annual_profit = _first_value(annual.iloc[0], _PARENT_PROFIT_FIELDS) if not annual.empty else None
        if annual_profit is None:
            lines.append("PE（静）: [数据缺失: 分析日之前已公布年报的归母净利润]")
        else:
            year = pd.Timestamp(annual.iloc[0]["报告日"]).year
            if annual_profit <= 0:
                lines.append(
                    f"PE（静）: 不适用，{year} 年报归母净利润为 {_yi(annual_profit)} 亿元"
                    f"（{'亏损' if annual_profit < 0 else '为零'}）"
                )
            elif mcap is None:
                lines.append(
                    f"PE（静）: [数据缺失: 分析日PE(静)（{mcap_gap}）]"
                    f"（{year} 年报归母净利润 {_yi(annual_profit)} 亿元）"
                )
            else:
                lines.append(
                    f"PE（静）: {mcap / annual_profit:.2f}（{year} 年报归母净利润 {_yi(annual_profit)} 亿元）"
                )

    lines.append(
        "说明: 财报只用分析日之前已公布的各期，但较早各期的数字可能是后来更正过的口径；"
        "A+H 股公司的总市值按 A 股收盘价 × 全部股份估算。"
    )
    return lines


def _historical_fundamentals(code: str, curr_date: str) -> str:
    lines = [
        f"# Company Fundamentals for {code} (A-stock)",
        f"# 分析日期: {curr_date}（复盘历史）",
        f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "历史分析已略去实时行情、估值、财务快照和机构一致预期（腾讯、通达信、东财、同花顺）："
        f"上游仅提供当前快照，不能作为 {curr_date} 当天的事实。下面的估值按分析日当时已知的数据重新计算。",
        "",
    ]
    lines.extend(_historical_valuation_lines(code, curr_date))
    return "\n".join(lines)


def get_fundamentals(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "current date"] = None,
) -> str:
    """Get company fundamentals from Tencent + mootdx + Eastmoney + 同花顺.

    复盘历史日期时这几家都只有此刻的快照，改为按分析日重算估值（见 _historical_fundamentals）。
    """
    code = _normalize_ticker(ticker)

    try:
        # 腾讯行情只有"此刻"的 PE/PB/市值，拿不到历史时点值；打出来模型会把今天的估值
        # 写成分析日当天的事实（未来函数，#123）。复盘历史时不打快照，按分析日重算。
        if _is_historical(curr_date):
            return _historical_fundamentals(code, curr_date)

        lines = []

        # --- Tencent: real-time valuation ---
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

        # --- mootdx: financial snapshot (quarterly) ---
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

        # --- Eastmoney push2: basic stock info (direct HTTP) ---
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
            logger.warning("eastmoney push2 stock info failed for %s: %s", code, e)

        # --- 同花顺 direct HTTP: consensus EPS forecast ---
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

                # Forward PE / PEG / PE digestion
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


# ---- 4. get_balance_sheet ----


def _sina_stock_code(code: str) -> str:
    """Pure 6-digit code → sina format (sh688017 / sz000001 / bj832000)."""
    return f"{_get_prefix(code)}{code}"


# 新浪每期报表附带的公告日 / 入库时间，只在内部判断是否已公布，不返回
_SINA_PUBLISHED = "_公告日"
_SINA_UPDATED = "_入库时间"
# 新浪给全市场做批量入库的那一天，之前的各期共用这一天的一个入库时间（见下面的筛选）
_SINA_BATCH_IMPORT_DAY = pd.Timestamp("2020-03-13")

# 定期报告法定披露截止：一季报、三季报在报告期结束后 1 个月内，半年报 2 个月内，年报 4 个月内
_REPORT_DEADLINE_MONTHS = {3: 1, 6: 2, 9: 1, 12: 4}


def _report_deadline(report_date: pd.Series) -> pd.Series:
    """报告期 → 法定披露截止日（报告期都是月末，按月末顺延）；非标准报告期保守按 4 个月。"""
    deadline = report_date + pd.offsets.MonthEnd(4)
    for month, lag in _REPORT_DEADLINE_MONTHS.items():
        hit = report_date.dt.month == month
        deadline[hit] = report_date[hit] + pd.offsets.MonthEnd(lag)
    return deadline


def _sina_report_num(curr_date: str = None) -> int:
    """要取的期数：接口按最新在前返回，20 期只覆盖最近 5 年，回看越早要取得越多，否则过滤后是空表。"""
    if not curr_date:
        return 20
    try:
        days_back = (pd.Timestamp.now() - pd.to_datetime(curr_date)).days
    except (ValueError, TypeError):
        return 20
    return min(120, 20 + max(0, days_back) // 91)


def _get_financial_report_sina(
    code: str, report_type: str, freq: str, curr_date: str = None,
    *, by_field: bool = False, limit: int | None = 8,
) -> pd.DataFrame:
    """Shared helper: fetch financial report via Sina direct HTTP API.

    report_type: '资产负债表' | '利润表' | '现金流量表'
    by_field: 列名用新浪的字段代码（如 PARENETP），不用中文科目名。各模板（一般企业 /
        银行 / 保险 / 券商）同一科目的中文名不同、代码稳定，程序取数用这个；没有代码的
        标题行跳过，重复的代码留第一个。只对 report_list 形状生效。
    limit: 最多返回几期（最新在前）；None 表示筛选后的全部。
    """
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

    # 这个接口的财报在 data.report_list{报告期: {publish_date, update_time, ...,
    # data: [{item_title, item_value}]}} 里；v0.2.5 起的解析只认 data.<fzb|lrb|llb>
    # 行列表，三张财报表因此一直静默返回空表（"No balance sheet data found"，#116）。
    # 行列表的写法保留兼容。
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
                    if by_field:
                        field = item.get("item_field") if isinstance(item, dict) else None
                        if field and field not in row:
                            row[field] = item.get("item_value")
                        continue
                    if not isinstance(item, dict) or not item.get("item_title"):
                        continue
                    title = item["item_title"]
                    # 同名科目不能互相覆盖：利润表里营业总收入下、财务费用下各有一个「利息收入」
                    if item.get("item_display") != "缩进":
                        parent = title
                    elif title in row and parent:
                        title = f"{parent}-{title}"
                    if title in row:
                        title = f"{title}（{item.get('item_field') or len(row)}）"
                    row[title] = item.get("item_value")
                if len(row) > 1:
                    # 这两列只用于下面按分析日判断是否已公布，返回前去掉
                    row[_SINA_PUBLISHED] = payload.get("publish_date")
                    row[_SINA_UPDATED] = payload.get("update_time")
                    rows.append(row)
        elif isinstance(report_list, list):
            rows = [x for x in report_list if isinstance(x, dict)]
        items = rows

    if not items:
        return pd.DataFrame()

    df = pd.DataFrame(items)

    # Filter by curr_date：报告期在分析日之前还不够，财报还得在分析日之前已经公布。
    # 例：分析日 07-15 时 06-30 的半年报要到 8 月才公布，只按报告期筛会提前看到它。
    # 新浪每期给两个日期，都不会早于这期数字公布的时间，但都可能被后来的报表改写：
    # publish_date 是最近一次刊出这期数字的报表日期（次年同期报表把它当对比数再刊出
    # 时会改写），update_time 是入库 / 最近改数的时间（多数是公布前一晚）。所以：
    # - 公告日早于分析日，或入库时间早于分析日当天 → 已公布（公告日当天收盘后才发的也有，
    #   所以要严格早于）；
    # - 两个日期都晚于报告期一年以上（或都没有，如行列表）→ 原始公布日已被改写丢失，只能
    #   假定按时披露，过了法定截止日才算已公布。逾期披露的公司两个日期都还在一年内，
    #   不走这条，否则截止日一过就提前看到它还没发的财报。
    # - 新浪 2020-03-13 给全市场做过一次批量入库，之前的各期共用这一个入库时间（茅台利润表
    #   76 期）。它能证明这些期那时已公布，但不是原始入库时间，判断原始日期是否丢失时不算数，
    #   否则 2019 年前三季的报表要到 2020-03-14 才放行。只认这一天、且 3 期及以上共用：
    #   正常情况下共用同一入库时间的最多两期（年报和一季报同一天发、重述对比数）；别的日期
    #   多期共用可能是逾期公司一次补发几期，按截止日放行会提前露出，宁可等入库时间。
    # - 公告日不晚于报告期的（上市前的数据有写成报告期当天的）不可信，当作没有。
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

    # 最新的报告期在前（不依赖接口返回的顺序），下面只取前 8 期
    if "报告日" in df.columns:
        order = pd.to_datetime(df["报告日"], errors="coerce").sort_values(
            ascending=False, na_position="last"
        )
        df = df.loc[order.index]

    # Filter by frequency (annual = month 12 reports only)
    if freq.lower() == "annual" and "报告日" in df.columns:
        months = pd.to_datetime(df["报告日"], errors="coerce").dt.month
        df = df[months == 12]

    # 两个日期列只用于上面的筛选；较早报告期的日期是后来改写的，放进表里会误导分析师
    df = df.drop(columns=[_SINA_PUBLISHED, _SINA_UPDATED], errors="ignore")
    return df.head(limit) if limit is not None else df


def get_balance_sheet(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    """Get balance sheet via Sina direct HTTP API."""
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


# ---- 5. get_cashflow ----


def get_cashflow(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    """Get cash flow statement via Sina direct HTTP API."""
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


# ---- 6. get_income_statement ----


def get_income_statement(
    ticker: Annotated[str, "A-stock code"],
    freq: Annotated[str, "frequency: 'annual' or 'quarterly'"] = "quarterly",
    curr_date: Annotated[str, "current date in YYYY-MM-DD format"] = None,
) -> str:
    """Get income statement via Sina direct HTTP API."""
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


# ---- 7. get_news ----


def _fetch_news_eastmoney(code: str, page_size: int = 20) -> list[dict]:
    """Direct East Money search API for individual stock news."""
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


def _fetch_news_sina(code: str, page_size: int = 20) -> list[dict]:
    """Sina Finance stock news API (backup source)."""
    prefix = _get_prefix(code)
    url = (
        f"https://vip.stock.finance.sina.com.cn/corp/view/"
        f"vCB_AllNewsStock.php?symbol={prefix}{code}&Page=1"
    )
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        "Referer": "https://finance.sina.com.cn/",
    }

    resp = _requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    resp.encoding = "gb2312"
    html = resp.text

    articles: list[dict] = []
    rows = _re.findall(
        r"(\d{4}-\d{2}-\d{2})\s*(?:&nbsp;)*(\d{2}:\d{2})\s*(?:&nbsp;)*"
        r"<a[^>]+href='([^']+)'[^>]*>([^<]+)</a>",
        html,
    )
    for date_str, time_str, link, title in rows[:page_size]:
        articles.append({
            "title": title.strip(),
            "content": "",
            "time": f"{date_str} {time_str}",
            "source": "新浪财经",
            "url": link,
        })
    return articles


def get_news(
    ticker: Annotated[str, "A-stock code"],
    start_date: Annotated[str, "Start date yyyy-mm-dd"],
    end_date: Annotated[str, "End date yyyy-mm-dd"],
) -> str:
    """Get stock-specific news via East Money direct API (Sina as fallback)."""
    code = _normalize_ticker(ticker)

    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")

    articles: list[dict] = []
    source_label = ""

    try:
        articles = _fetch_news_eastmoney(code)
        source_label = "东方财富"
    except Exception as e:
        logger.warning("East Money news fetch failed for %s: %s", code, e)

    if not articles:
        try:
            articles = _fetch_news_sina(code)
            source_label = "新浪财经"
        except Exception as e:
            logger.warning("Sina news fetch failed for %s: %s", code, e)

    if not articles:
        return f"No news found for A-stock '{code}'"

    news_str = ""
    count = 0
    for art in articles:
        pub_time = art.get("time", "")
        try:
            pub_dt = datetime.strptime(pub_time[:10], "%Y-%m-%d")
            if pub_dt < start_dt or pub_dt > end_dt:
                continue
        except (ValueError, IndexError):
            pass

        title = art["title"]
        content = art.get("content", "")
        source = art.get("source", source_label)
        link = art.get("url", "")

        news_str += f"### {title} (source: {source})\n"
        if content:
            snippet = content[:300] + "..." if len(content) > 300 else content
            news_str += f"{snippet}\n"
        if link and link != "nan":
            news_str += f"Link: {link}\n"
        news_str += "\n"
        count += 1

    if count == 0:
        return (
            f"No news found for A-stock '{code}' "
            f"between {start_date} and {end_date}"
        )

    return (
        f"## {code} (A-stock) News, from {start_date} to {end_date}:\n\n"
        + news_str
    )


# ---- 8. get_global_news ----


def get_global_news(
    curr_date: Annotated[str, "Current date yyyy-mm-dd"],
    look_back_days: Annotated[int, "Days to look back"] = 7,
    limit: Annotated[int, "Max articles"] = 10,
) -> str:
    """Get China/global financial news via direct HTTP (CLS + Eastmoney)."""
    start_dt = datetime.strptime(curr_date, "%Y-%m-%d") - relativedelta(
        days=look_back_days
    )
    start_date = start_dt.strftime("%Y-%m-%d")

    all_news: list[dict] = []

    # Source 1: CLS wire (财联社快讯) — direct HTTP
    try:
        cls_url = "https://www.cls.cn/nodeapi/telegraphList"
        cls_params = {"rn": str(limit), "page": "1"}
        cls_headers = {"User-Agent": _UA, "Referer": "https://www.cls.cn/"}
        r_cls = _requests.get(cls_url, params=cls_params, headers=cls_headers, timeout=10)
        d_cls = r_cls.json()
        for item in d_cls.get("data", {}).get("roll_data", []):
            title = item.get("title", "") or item.get("brief", "")
            content = item.get("content", "") or item.get("brief", "")
            ctime = item.get("ctime", "")
            # ctime is unix timestamp
            pub_time = ""
            if ctime:
                try:
                    pub_time = datetime.fromtimestamp(int(ctime)).strftime("%Y-%m-%d %H:%M")
                except (ValueError, TypeError, OSError):
                    pub_time = str(ctime)
            all_news.append({
                "title": title,
                "content": content,
                "time": pub_time,
                "source": "CLS Wire",
            })
    except Exception as e:
        logger.warning("CLS news fetch failed: %s", e)

    # Source 2: Eastmoney global (东财7x24资讯) — direct HTTP
    try:
        em_url = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
        em_params = {
            "client": "web",
            "biz": "web_724",
            "fastColumn": "102",
            "sortEnd": "",
            "pageSize": str(limit),
            "req_trace": str(uuid.uuid4()),
        }
        em_headers = {"User-Agent": _UA, "Referer": "https://kuaixun.eastmoney.com/"}
        r_em = _em_get(em_url, params=em_params, headers=em_headers, timeout=10)
        d_em = r_em.json()
        for item in d_em.get("data", {}).get("fastNewsList", []):
            title = item.get("title", "")
            summary = item.get("summary", "")[:200]
            pub_time = item.get("showTime", "")
            all_news.append({
                "title": title,
                "content": summary,
                "time": pub_time,
                "source": "Eastmoney Global",
            })
    except Exception as e:
        logger.warning("Eastmoney global news fetch failed: %s", e)

    if not all_news:
        return f"No global news found for {curr_date}"

    # Deduplicate by title
    seen: set[str] = set()
    unique: list[dict] = []
    for n in all_news:
        if n["title"] not in seen:
            seen.add(n["title"])
            unique.append(n)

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

    return (
        f"## China & Global Market News, from {start_date} to {curr_date}:\n\n"
        + news_str
    )


# ---- 9. get_insider_transactions ----

_SHAREHOLDER_RESEARCH_URL = (
    "https://emweb.securities.eastmoney.com/PC_HSF10/ShareholderResearch/PageAjax"
)


def _fmt_shares(value) -> str:
    """股数格式化（输入单位为「股」）：亿股 / 万股。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if abs(n) >= 1e8:
        return f"{n / 1e8:.2f}亿股"
    if abs(n) >= 1e4:
        return f"{n / 1e4:.2f}万股"
    return f"{n:.0f}股"


def _fmt_pct(value, signed: bool = False) -> str:
    try:
        return f"{float(value):{'+' if signed else ''}.2f}%"
    except (TypeError, ValueError):
        return "N/A"


def _fmt_hold_change(change, ratio=None, unit: str = "股") -> str:
    """持股变动：增持/减持 + 数量 + 比例。

    东财的「高管增减持」以股为单位，「股东增减持」以万股为单位，两者不能共用
    一套换算，所以单位由调用方显式传入。

    十大股东的变动列除了数字还会给「不变」「新进」这样的文字，原样保留。
    """
    if change in (None, ""):
        return "N/A"
    try:
        n = float(change)
    except (TypeError, ValueError):
        return str(change)
    if n == 0:
        return "未变"
    qty = _fmt_shares(abs(n)) if unit == "股" else f"{abs(n):.2f}{unit}"
    pct = f"（{_fmt_pct(ratio, signed=True)}）" if ratio not in (None, "") else ""
    return f"{'增持' if n > 0 else '减持'} {qty}{pct}"


def _fmt_day(value) -> str:
    """'2026-06-30 00:00:00' -> '2026-06-30'。"""
    return str(value)[:10] if value else "N/A"


def _merge_shared_holder_rows(rows: list[dict]) -> list[list[dict]]:
    """把同一笔变动的多行并成一组，每组是一笔。

    持股平台、亲属的一笔变动，东财会给每位关联高管各记一行，除高管姓名外完全相同；
    逐行列出会被当成好几笔。同一位高管名下两行相同的，是两笔，不并。
    """
    groups: list[list[dict]] = []
    by_key: dict[tuple, list[list[dict]]] = {}
    for row in rows:
        key = tuple(row.get(k) for k in (
            "CHANGE_DATE", "HOLDER_NAME", "CHANGE_NUM", "AVERAGE_PRICE",
            "CHANGE_AFTER_HOLDNUM", "SOURCES", "CHANGE_REASON",
        ))
        name = row.get("EXECUTIVE_NAME")
        same = by_key.setdefault(key, [])
        for group in same:
            if row.get("HOLDER_NAME") and all(r.get("EXECUTIVE_NAME") != name for r in group):
                group.append(row)
                break
        else:
            same.append([row])
            groups.append(same[-1])
    return groups


def _fmt_related_executive(row: dict) -> str:
    """变动人对应哪位高管、是什么关系；高管自己的变动写「本人」。"""
    name, holder = row.get("EXECUTIVE_NAME"), row.get("HOLDER_NAME")
    relation = row.get("PERSON_DSE_RELATION")
    if relation == "本人" or (not relation and name == holder):
        return "本人"
    return f"{name or 'N/A'}（{relation or '关系未提供'}）"


def _truncated_note(total: int, shown: int) -> list[str]:
    return [f"注：取到 {total} 条，只列最近 {shown} 条。"] if total > shown else []


def _em_shareholder_research(code: str, max_changes: int = 10) -> str:
    """东财 HTTP 版股东研究 —— mootdx F10 的兜底（不依赖通达信 TCP）。

    覆盖：实际控制人 / 股东户数变化 / 十大股东 / 十大流通股东 / 高管增减持 /
    股东增减持。所有请求都走 `_em_get()`，与其它东财接口共享节流与 Keep-Alive。

    三个请求各管各的：一个失败不丢掉另外两个，失败的那部分写明「数据缺失」，
    不能让它看起来像「没有变动」。一点内容都没取到又有失败时抛异常。
    """
    market = _get_prefix(code).upper()  # SH / SZ / BJ
    lines: list[str] = []
    failures: list[str] = []
    missing: list[str] = []

    def fetch(section: str, request):
        try:
            return request()
        except Exception as e:
            logger.warning("eastmoney %s failed for %s: %s", section, code, e)
            failures.append(f"{section}：{e}")
            missing.extend([
                f"## {section}",
                f"[数据缺失: {section}，东财接口请求失败（{type(e).__name__}），不代表没有相关记录]",
                "",
            ])
            return None

    def request_f10() -> dict:
        r = _em_get(
            _SHAREHOLDER_RESEARCH_URL,
            params={"code": f"{market}{code}"},
            headers={"Referer": "https://emweb.securities.eastmoney.com/"},
            timeout=15,
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("status") == -1:  # 报错时 HTTP 也是 200
            raise RuntimeError(f"东财 F10 返回错误：{payload.get('message')}")
        return payload

    d = fetch("实际控制人、股东户数、十大股东、十大流通股东", request_f10) or {}

    sjkzr = d.get("sjkzr") or []
    if sjkzr:
        lines += ["## 实际控制人", f"- {sjkzr[0].get('HOLDER_NAME') or '东财未提供'}", ""]

    gdrs = d.get("gdrs") or []
    if gdrs:
        lines += [
            "## 股东户数变化",
            "报告期 | 股东户数 | 户数环比 | 户均持股 | 筹码集中度",
        ]
        for row in gdrs:
            lines.append(
                f"{_fmt_day(row.get('END_DATE'))} | "
                f"{row.get('HOLDER_TOTAL_NUM', 'N/A')} | "
                f"{_fmt_pct(row.get('TOTAL_NUM_RATIO'), signed=True)} | "
                f"{_fmt_shares(row.get('AVG_FREE_SHARES'))} | "
                f"{row.get('HOLD_FOCUS', 'N/A')}"
            )
        lines.append("")

    for key, title in (
        ("sdgd", "十大股东（最新一期）"),
        ("sdltgd", "十大流通股东（最新一期）"),
    ):
        rows = d.get(key) or []
        if not rows:
            continue
        lines += [
            f"## {title} — {_fmt_day(rows[0].get('END_DATE'))}",
            "排名 | 股东名称 | 持股 | 占比 | 较上期变动",
        ]
        for row in rows[:10]:
            ratio = row.get("HOLD_NUM_RATIO")
            if ratio in (None, ""):
                ratio = row.get("FREE_HOLDNUM_RATIO")
            lines.append(
                f"{row.get('HOLDER_RANK', '')} | {row.get('HOLDER_NAME', '')} | "
                f"{_fmt_shares(row.get('HOLD_NUM'))} | {_fmt_pct(ratio)} | "
                f"{_fmt_hold_change(row.get('HOLD_NUM_CHANGE'), row.get('CHANGE_RATIO'))}"
            )
        lines.append("")

    # 高管增减持：CHANGE_NUM 单位为「股」；CHANGE_RATIO 不是占总股本，东财各期算法
    # 也不一致（有的除以变动前持股，有的不是），只标「东财披露口径」。
    # 同一个接口里混着两种行，要分开列：
    # - 「中(年)报」：报告期内的净变动合计（含股权激励、分红送转），日期是报告期末；
    # - 其余来源（交易所网站 / 临时公告 / 招股及上市等）：日期是变动日。
    # 混在一张表里，同一笔减持会出现两次，合计行还会被当成报告期末那天的交易。
    # 多取一些再分，免得年报行把其余记录挤掉。
    exec_changes = fetch("高管增减持", lambda: _eastmoney_datacenter(
        "RPT_EXECUTIVE_HOLD_CHANGE",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=200,
        sort_columns="CHANGE_DATE",
        sort_types="-1",
        strict=True,
    )) or []
    for periodic, title, day_label, note in (
        (
            False, "高管增减持（按变动日）", "变动日",
            "注：来源为公告的可能是一段时间的累计数，也可能与交易所网站的记录"
            "指同一笔，不要直接相加。",
        ),
        (
            True, "高管持股变动（定期报告期内合计）", "报告期末",
            "注：每行是该报告期内的净变动合计，不是报告期末当天的交易；"
            "与上一张表、同年的中报和年报之间互有重叠，不要相加。",
        ),
    ):
        groups = _merge_shared_holder_rows([
            row for row in exec_changes
            if (row.get("SOURCES") == "中(年)报") is periodic
        ])
        if not groups:
            continue
        lines += [f"## {title}", note, *_truncated_note(len(groups), max_changes)]
        lines.append(
            f"{day_label} | 变动人 | 对应高管（变动人与其关系） | 高管职务 | 变动 | "
            "变动比例（东财披露口径，非占总股本） | 均价(元) | 原因 | 来源"
        )
        for group in groups[:max_changes]:
            row = group[0]
            price = row.get("AVERAGE_PRICE")
            # 亲属、员工持股计划、持股平台的变动也登记在高管名下，变动人单列一栏，
            # 别算到高管本人头上
            related = [_fmt_related_executive(r) for r in group]
            holder = row.get("HOLDER_NAME") or (
                row.get("EXECUTIVE_NAME") if related == ["本人"] else None
            )
            lines.append(
                f"{_fmt_day(row.get('CHANGE_DATE'))} | {holder or 'N/A'} | "
                f"{'；'.join(related)} | "
                f"{'；'.join(r.get('POSITION') or 'N/A' for r in group)} | "
                f"{_fmt_hold_change(row.get('CHANGE_NUM'))} | "
                f"{_fmt_pct(row.get('CHANGE_RATIO'), signed=True)} | "
                f"{price if price not in (None, '') else 'N/A'} | "
                f"{row.get('CHANGE_REASON') or 'N/A'} | "
                f"{row.get('SOURCES') or 'N/A'}"
            )
        lines.append("")

    # 股东增减持：CHANGE_NUM 单位是「万股」且恒为正，方向由 DIRECTION 给出；
    # CHANGE_RATE 的符号与方向不自洽（实测增持也可能为负），故不予展示。
    holder_changes = fetch("股东增减持", lambda: _eastmoney_datacenter(
        "RPT_SHARE_HOLDER_INCREASE",
        filter_str=f'(SECURITY_CODE="{code}")',
        page_size=200,
        sort_columns="NOTICE_DATE",
        sort_types="-1",
        strict=True,
    )) or []
    if holder_changes:
        # 公告日可能比实际变动晚很久（实测有隔两年才公告的），两个日期都要列
        lines += [
            "## 股东增减持",
            *_truncated_note(len(holder_changes), max_changes),
            "公告日 | 变动期间 | 股东 | 变动 | 变动后持股 | 变动后占比 | 交易均价(元)",
        ]
        for row in holder_changes[:max_changes]:
            num = row.get("CHANGE_NUM")
            qty = f"{float(num):.2f}万股" if num not in (None, "") else "N/A"
            after = row.get("AFTER_HOLDER_NUM")
            after_txt = f"{float(after):.2f}万股" if after not in (None, "") else "N/A"
            price = row.get("TRADE_AVERAGE_PRICE")
            lines.append(
                f"{_fmt_day(row.get('NOTICE_DATE'))} | "
                f"{_fmt_day(row.get('START_DATE'))} 至 {_fmt_day(row.get('END_DATE'))} | "
                f"{row.get('HOLDER_NAME', '')} | "
                f"{row.get('DIRECTION') or ''} {qty} | {after_txt} | "
                f"{_fmt_pct(row.get('HOLD_RATIO'))} | "
                f"{price if price not in (None, '') else 'N/A'}"
            )
        lines.append("")

    if not lines:
        if failures:
            raise RuntimeError("；".join(failures))
        return f"No insider/shareholder data found for A-stock '{code}'"

    lines += missing
    header = f"# Shareholder Research for {code} (A-stock)\n"
    header += "# Note: A-stock equivalent of insider transactions\n"
    header += (
        "# Data source: 东方财富 F10 HTTP"
        "（mootdx/通达信不可用时的兜底，不含历史全文）\n"
    )
    header += (
        f"# Data retrieved on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
    )
    return header + "\n".join(lines)


def get_insider_transactions(
    ticker: Annotated[str, "A-stock code"],
) -> str:
    """Get shareholder/insider activity (F10), with an HTTP fallback.

    Note: A-stock insider transaction data differs from US markets. The closest
    equivalent is F10 shareholder research（十大股东/流通股东、股东户数、高管与
    大股东增减持）。mootdx F10 优先（含历史全文）；通达信 TCP 不可用时由
    `_em_shareholder_research` 用东财 HTTP 重建同一组信息。
    """
    code = _normalize_ticker(ticker)

    try:
        text = _mootdx_call("F10", symbol=code, name="股东研究")

        if text and text.strip():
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
        logger.warning(
            "mootdx F10 failed for %s: %s, trying eastmoney HTTP fallback", code, e
        )

    # mootdx 不可用（或返回空）时走东财 HTTP。此前这里直接返回 "No ... data found"，
    # 而 K 线/指标早已有新浪兜底 —— F10 曾是唯一没有备用源的核心数据，导致
    # 「解禁监控师」在通达信被 stub 的环境下必然缺失「内部人交易」这一必采项。
    try:
        return _em_shareholder_research(code)
    except Exception as e:
        return f"Error retrieving insider/shareholder data for {code}: {str(e)}"


# ---- 10. get_profit_forecast ----


def get_profit_forecast(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "current date — 用于判断是否在复盘历史"] = None,
) -> str:
    """Get consensus EPS forecasts with forward valuation (同花顺 direct HTTP)."""
    code = _normalize_ticker(ticker)

    # 一致预期是"当前"的分析师预测，没有历史时点版本；前向 PE/PEG 用的又是此刻的股价。
    # 复盘历史时都不能当分析日的事实，整段略去（#123，做法同 #121 的北向和资金流）。
    if _is_historical(curr_date):
        return (
            f"# Consensus EPS Forecast for {code} (A-stock)\n"
            f"# 分析日期: {curr_date}（复盘历史）\n\n"
            "历史分析已略去机构一致预期和前向估值（前向 PE、PEG）：同花顺只提供当前的一致预期，"
            f"没有历史版本，前向估值用的也是此刻的股价，都不能作为 {curr_date} 当天的事实。"
        )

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

        # Forward valuation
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


# ---- 11. get_hot_stocks ----


def get_hot_stocks(
    curr_date: Annotated[str, "Date YYYY-MM-DD, empty string for today"] = "",
) -> str:
    """Get strong stocks with topic attribution from 同花顺 editorial team.

    Returns stocks that hit limit-up with human-curated reason tags
    explaining WHY they surged (e.g. '算力租赁+AI政务').
    """
    import requests

    if not curr_date or curr_date.strip() == "":
        curr_date = _market_today().isoformat()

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
        r = requests.get(url, headers=headers, timeout=10)
        data = r.json()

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


# ---- 12. get_northbound_flow ----


def _northbound_cache_path() -> str:
    """Path to local CSV cache for northbound daily close snapshots."""
    from .config import get_config

    config = get_config()
    cache_dir = config.get(
        "data_cache_dir", os.path.expanduser("~/.tradingagents/cache")
    )
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "northbound_daily.csv")


def _save_northbound_snapshot(date_str: str, hgt: float, sgt: float) -> None:
    """Append today's northbound close to local CSV cache (dedup by date)."""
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
    existing[date_str] = (f"{hgt:.2f}", f"{sgt:.2f}")
    sorted_dates = sorted(existing.keys())
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "hgt", "sgt"])
        for d in sorted_dates:
            writer.writerow([d, existing[d][0], existing[d][1]])


def _load_northbound_history(n: int = 20, curr_date=None) -> list[tuple[str, float, float]]:
    """Load last N cached northbound closes on or before curr_date."""
    import csv

    path = _northbound_cache_path()
    if not os.path.exists(path):
        return []
    rows: list[tuple[str, float, float]] = []
    with open(path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            if len(row) >= 3:
                if curr_date and row[0] > str(curr_date)[:10]:
                    continue
                try:
                    rows.append((row[0], float(row[1]), float(row[2])))
                except ValueError:
                    continue
    return rows[-n:]


def get_northbound_flow(
    curr_date: Annotated[str, "Date YYYY-MM-DD"],
    include_history: Annotated[
        bool, "Include historical daily data (last 20 trading days)"
    ] = False,
) -> str:
    """Get northbound capital flow (沪深股通) from 同花顺 hsgtApi.

    Realtime: minute-level cumulative net buying for HGT(沪股通) + SGT(深股通).
    History: self-cached daily close snapshots (upstream APIs stopped updating
    northbound history since 2024-08).
    """
    import requests

    hsgt_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "Chrome/117.0.0.0 Safari/537.36"
        ),
        "Host": "data.hexin.cn",
        "Referer": "https://data.hexin.cn/",
    }

    lines = [
        f"# Northbound Capital Flow ({curr_date})",
        "# Source: 同花顺 hsgtApi (沪深股通) + local cache",
        "",
    ]

    hgt_close = 0.0
    sgt_close = 0.0
    got_realtime = False

    try:
        if _is_historical(curr_date):
            lines.append(
                "历史分析已略去实时北向资金：上游仅提供当前快照，不能作为分析日当天的事实。"
            )
        else:
            url_rt = "https://data.hexin.cn/market/hsgtApi/method/dayChart/"
            r = requests.get(url_rt, headers=hsgt_headers, timeout=10)
            d = r.json()

            times = d.get("time", [])
            hgt = d.get("hgt", [])
            sgt = d.get("sgt", [])

            if times:
                lines.append("## Realtime (cumulative net buying, 亿元)")
                n = len(times)
                start_idx = max(0, n - 10)
                for i in range(start_idx, n):
                    t = times[i]
                    h = hgt[i] if i < len(hgt) else "N/A"
                    s = sgt[i] if i < len(sgt) else "N/A"
                    lines.append(f"  {t}: HGT={h} SGT={s}")

                hgt_close = float(hgt[-1]) if hgt else 0
                sgt_close = float(sgt[-1]) if sgt else 0
                total = hgt_close + sgt_close
                lines.append(
                    f"\nClose: HGT(沪股通)={hgt_close:.2f}亿 "
                    f"SGT(深股通)={sgt_close:.2f}亿 "
                    f"Total={total:.2f}亿"
                )
                if total > 0:
                    lines.append("Signal: Net northbound INFLOW (bullish)")
                elif total < 0:
                    lines.append("Signal: Net northbound OUTFLOW (bearish)")
                got_realtime = True
            else:
                lines.append("No realtime data (non-trading hours or holiday)")

            if got_realtime:
                today_str = _market_today().isoformat()
                _save_northbound_snapshot(today_str, hgt_close, sgt_close)

        if include_history:
            history = _load_northbound_history(20, curr_date=curr_date)
            if history:
                lines.append("\n## Historical Daily Close (local cache, 亿元)")
                lines.append("Date       | HGT(沪股通) | SGT(深股通) | Total")
                for date, h, s in history:
                    lines.append(f"  {date}: HGT={h:.2f} SGT={s:.2f} Total={h + s:.2f}")
                avg_total = sum(h + s for _, h, s in history) / len(history)
                lines.append(
                    f"\n{len(history)}-day avg net flow: {avg_total:.2f}亿"
                )
                if got_realtime:
                    today_total = hgt_close + sgt_close
                    diff = today_total - avg_total
                    lines.append(
                        f"Today vs avg: {'+' if diff >= 0 else ''}{diff:.2f}亿 "
                        f"({'above' if diff >= 0 else 'below'} average)"
                    )
            else:
                lines.append(
                    "\n## Historical Daily: No cached data on or before the analysis date. "
                    "History accumulates automatically with each call."
                )

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching northbound flow: {str(e)}"


# ---------------------------------------------------------------------------
# Baidu PAE (百度股市通) helpers
# ---------------------------------------------------------------------------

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


# ---- 13. get_concept_blocks ----


def get_concept_blocks(
    ticker: Annotated[str, "A-stock code (e.g. 688017)"],
) -> str:
    """Get concept/sector/region blocks that a stock belongs to (百度股市通).

    Returns industry classification (申万), concept themes, and region.
    Each block includes current day's change percentage.
    """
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
        # 百度风控会回 HTTP 403 + {"ResultCode": 0(整数), "Result": {"code": 403,
        # "isCaptchaEnabled": true, "msg": "hit risk"}}。外层 ResultCode 是**整数** 0，
        # 上面那句 str() 比较放它过关，于是被风控当成"该股没有概念板块"——一个错的事实
        # 喂给模型。这里必须单独识别，把失败如实报出来。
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


# ---- 14. get_fund_flow ----


def get_fund_flow(
    ticker: Annotated[str, "A-stock code"],
    curr_date: Annotated[str, "Date YYYY-MM-DD"],
    include_history: Annotated[
        bool, "Include historical daily fund flow (last 20 days)"
    ] = True,
) -> str:
    """Get individual stock fund flow from 东财 push2.

    Realtime: minute-level main/large/medium/small/super order net inflow.
    History: daily net inflow for 20 trading days (push2his).

    V0.2.7: replaced 百度 PAE (fundflow/fundsortlist, offline since 2026-05)
    with 东财 push2 fund flow API.
    """
    code = _normalize_ticker(ticker)
    secid = f"1.{code}" if code.startswith("6") else f"0.{code}"
    lines = [
        f"# Fund Flow for {code} (A-stock)",
        f"# Source: 东财 push2 (Eastmoney)",
        f"# Retrieved: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]

    historical = _is_historical(curr_date)
    if historical:
        # 分钟级资金流只有"今天"的，复盘历史日期时整段都是未来数据，直接不取。
        lines.append(
            f"（分析日期 {curr_date} 早于今天，已略去实时分钟资金流——"
            f"那是今天的盘中数据，不是 {curr_date} 当天的。）\n"
        )

    try:
        # Realtime minute-level fund flow
        url_rt = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
        params_rt = {
            "secid": secid, "klt": 1,
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
        }
        klines = []
        if not historical:
            r = _em_get(url_rt, params=params_rt, timeout=10)
            d = r.json()
            klines = d.get("data", {}).get("klines", [])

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
            lines.append(
                "No realtime fund flow (non-trading hours or holiday)"
            )

        # Historical daily fund flow (push2his)
        if include_history:
            url_hist = (
                "https://push2his.eastmoney.com"
                "/api/qt/stock/fflow/daykline/get"
            )
            # 接口返回的是"从今天回溯 lmt 个交易日"，没有 end_date 参数。复盘一个
            # 较早的日期时，若仍只要 20 天，过滤后会**一行不剩**——把"数据不对"
            # 变成"没有数据"，比不过滤更糟。按分析日与今天的间隔把窗口放大到能
            # 覆盖到那一段（上限 500，够回溯约两年）。
            hist_limit = 20
            if historical:
                gap_days = (_market_today() - datetime.strptime(
                    str(curr_date)[:10], "%Y-%m-%d").date()).days
                # 日历日 → 交易日约 ×0.7，再多留 20 天余量
                hist_limit = min(500, 20 + int(gap_days * 0.7) + 20)
            params_hist = {
                "secid": secid, "lmt": hist_limit, "klt": 101,
                "fields1": "f1,f2,f3,f7",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
            }
            rh = _em_get(url_hist, params=params_hist, timeout=10)
            dh = rh.json()
            hist_klines = dh.get("data", {}).get("klines", [])

            # 逐行按分析日截断：接口返回的是"从今天回溯 20 个交易日"，
            # 在历史日期上直接打印等于把未来的资金流喂给模型（未来函数）。
            if historical:
                cutoff = str(curr_date)[:10]
                hist_klines = [
                    k for k in hist_klines if k.split(",")[0][:10] <= cutoff
                ]
                # 窗口是为了"够回溯到分析日"才放大的，过滤完要裁回承诺的 20 个交易日。
                # 不裁的话，复盘 90 天前会返回约 40 行——既改变了请求的趋势窗口，
                # 又把每次情绪工具的返回体撑大一倍。
                hist_klines = hist_klines[-20:]

            if historical and not hist_klines:
                # 说清楚是"这个日期取不到"，而不是让正文里凭空少一段
                lines.append(
                    f"\n## Historical Daily Fund Flow\n"
                    f"（{str(curr_date)[:10]} 及之前的资金流未能取到：该接口只提供"
                    f"从今天回溯的窗口，分析日过早时可能已超出可回溯范围。）"
                )
            elif hist_klines:
                lines.append(
                    f"\n## Historical Daily Fund Flow "
                    f"(last {len(hist_klines)} trading days"
                    + (f", 截至 {str(curr_date)[:10]}" if historical else "")
                    + ")"
                )
                lines.append(
                    "Date | 主力净流入(万) | 大单(万) "
                    "| 中单(万) | 小单(万) | 超大单(万)"
                )
                for line in hist_klines:
                    parts = line.split(",")
                    if len(parts) >= 6:
                        lines.append(
                            f"  {parts[0]} "
                            f"| main={float(parts[1])/1e4:.0f} "
                            f"| large={float(parts[4])/1e4:.0f} "
                            f"| mid={float(parts[3])/1e4:.0f} "
                            f"| small={float(parts[2])/1e4:.0f} "
                            f"| super={float(parts[5])/1e4:.0f}"
                        )

        return "\n".join(lines)

    except Exception as e:
        return f"Error fetching fund flow for {code}: {str(e)}"


# ---------------------------------------------------------------------------
# 15. Dragon Tiger Board (龙虎榜)
# ---------------------------------------------------------------------------

def get_dragon_tiger_board(
    ticker: str,
    trade_date: str,
    look_back_days: int = 30,
) -> str:
    """Get dragon-tiger board (龙虎榜) appearances and seat details.

    Args:
        ticker: 6-digit A-share code, e.g. '000858'
        trade_date: YYYY-MM-DD
        look_back_days: how many days back to search (default 30)

    Returns:
        Formatted text with LHB appearances, top buyer/seller seats,
        and institutional activity.
    """
    code = _normalize_ticker(ticker)
    end_dt = datetime.strptime(trade_date, "%Y-%m-%d")
    start_dt = end_dt - pd.Timedelta(days=look_back_days)
    start_date_str = start_dt.strftime("%Y-%m-%d")
    lines = [f"# 龙虎榜数据 | {code} | {trade_date} (近{look_back_days}日)"]

    # 1. 上榜记录 — eastmoney datacenter direct HTTP
    data = []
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

    if not data:
        return "\n".join(lines)

    # 2. 最近上榜的买卖席位 — eastmoney datacenter direct HTTP
    latest_date = str(data[0].get("TRADE_DATE", ""))[:10]
    lines.append(f"\n## 最近上榜席位明细 ({latest_date})")
    try:
        filter_str = f"(TRADE_DATE='{latest_date}')(SECURITY_CODE=\"{code}\")"
        buy_data = _eastmoney_datacenter(
            "RPT_BILLBOARD_DAILYDETAILSBUY", filter_str=filter_str,
            page_size=50, sort_columns="BUY", sort_types="-1",
        )
        sell_data = _eastmoney_datacenter(
            "RPT_BILLBOARD_DAILYDETAILSSELL", filter_str=filter_str,
            page_size=50, sort_columns="SELL", sort_types="-1",
        )
    except Exception as e:
        lines.append(f"席位明细查询失败: {e}")
        return "\n".join(lines)

    # 同一天可能因多个原因上榜，各有一套席位，统计区间也不同（单日 / 连续三日），
    # 混在一起会重复计算，所以按 TRADE_ID 分开列。
    for listing in data:
        if str(listing.get("TRADE_DATE", ""))[:10] != latest_date:
            continue
        trade_id = str(listing.get("TRADE_ID"))
        buys = [r for r in buy_data if str(r.get("TRADE_ID")) == trade_id]
        sells = [r for r in sell_data if str(r.get("TRADE_ID")) == trade_id]
        if not buys and not sells:
            continue
        lines.append(f"\n上榜原因：{listing.get('EXPLANATION', '')}")
        for title, rows in (("买入", buys), ("卖出", sells)):
            if not rows:
                continue
            lines.append(f"\n### {title}席位 TOP5")
            lines.append("营业部 | 买入(万) | 卖出(万) | 净额(万)")
            for row in rows[:5]:
                lines.append(
                    f"  {row.get('OPERATEDEPT_NAME', '')} "
                    f"| {(row.get('BUY') or 0) / 1e4:.0f} "
                    f"| {(row.get('SELL') or 0) / 1e4:.0f} "
                    f"| {(row.get('NET') or 0) / 1e4:.0f}"
                )

        # 3. 机构动向 — 机构专用席位 (OPERATEDEPT_CODE="0")
        # 两张榜的每一行都同时有买入额和卖出额，都要算；同一席位两边都上榜时只算一次。
        # 机构席位都叫「机构专用」，只能用买卖额辨认；同一张榜里金额相同的是不同席位。
        inst_buys, inst_sells = (
            Counter(
                (r.get("BUY") or 0, r.get("SELL") or 0)
                for r in rows if str(r.get("OPERATEDEPT_CODE", "")) == "0"
            )
            for rows in (buys, sells)
        )
        seats = list((inst_buys | inst_sells).elements())
        if seats:
            inst_buy = sum(seat[0] for seat in seats)
            inst_sell = sum(seat[1] for seat in seats)
            lines.append("\n### 机构动向")
            lines.append(
                f"  机构买入 {inst_buy/1e4:.0f} 万 "
                f"| 卖出 {inst_sell/1e4:.0f} 万 "
                f"| 净额 {(inst_buy - inst_sell)/1e4:.0f} 万"
            )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 16. Lockup Expiry Calendar (限售解禁日历)
# ---------------------------------------------------------------------------

_LOCKUP_HEADER = "解禁时间 | 类型 | 解除限售 | 其中实际可流通 | 实际可流通占流通股 | 实际可流通占总股本"


def _lockup_row(row: dict) -> str:
    """一批解禁，列见 _LOCKUP_HEADER。取不到的写 N/A，不留空。

    解除限售的股份里有一部分可能暂时还不能卖（质押、董监高减持限制等），两个数都给；两项占比按实际可流通的算。
    """
    released, tradable = (_finite_float(row.get(key)) for key in ("ABLE_FREE_SHARES", "CURRENT_FREE_SHARES"))  # 万股
    ratios = [_finite_float(row.get(key)) for key in ("FREE_RATIO", "TOTAL_RATIO")]
    return "  " + " | ".join([
        str(row.get("FREE_DATE", ""))[:10],
        row.get("FREE_SHARES_TYPE") or "N/A",
        *("N/A" if shares is None else f"{shares:.2f} 万股" for shares in (released, tradable)),
        *("N/A" if ratio is None else f"{ratio * 100:.2f}%" for ratio in ratios),
    ])


def get_lockup_expiry(
    ticker: str,
    trade_date: str,
    forward_days: int = 90,
) -> str:
    """Get lockup expiry schedule for a stock.

    Args:
        ticker: 6-digit A-share code
        trade_date: YYYY-MM-DD
        forward_days: how many days forward to check (default 90)

    Returns:
        Formatted text with historical unlock records and upcoming
        expiry calendar with impact metrics.
    """
    code = _normalize_ticker(ticker)
    lines = [f"# 限售解禁日历 | {code} | {trade_date}"]

    # 1. 历史解禁记录 — eastmoney datacenter direct HTTP
    # 取最近 15 批之前就限定日期：不限的话，还没到的批次会算成历史，并把真正的历史挤掉。当天的归到待解禁。
    try:
        before = (datetime.strptime(trade_date, "%Y-%m-%d") - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        history_data = _eastmoney_datacenter(
            "RPT_LIFT_STAGE",
            filter_str=f"(SECURITY_CODE=\"{code}\")(FREE_DATE<='{before}')",
            page_size=15,
            sort_columns="FREE_DATE",
            sort_types="-1",
        )
        if history_data:
            lines.append(f"\n## 历史解禁记录 (最近 {len(history_data)} 批)")
            lines.append(_LOCKUP_HEADER)
            lines.extend(_lockup_row(row) for row in history_data)
        else:
            lines.append("\n无历史解禁记录。")
    except Exception as e:
        lines.append(f"个股解禁查询失败: {e}")

    # 2. 未来待解禁 — eastmoney datacenter direct HTTP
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
            lines.append(_LOCKUP_HEADER)
            lines.extend(_lockup_row(row) for row in upcoming_data)
        else:
            lines.append(f"\n未来 {forward_days} 天无待解禁。")
    except Exception as e:
        lines.append(f"解禁日历查询失败: {e}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 17. Industry Comparison (行业横向对比)
# ---------------------------------------------------------------------------

def get_industry_comparison(
    ticker: str,
    trade_date: str,
    top_n: int = 20,
) -> str:
    """Get industry sector performance comparison.

    Args:
        ticker: 6-digit A-share code (used to identify relevant sector)
        trade_date: YYYY-MM-DD
        top_n: number of top/bottom industries to show (default 20)

    Returns:
        Formatted text with sector performance ranking, highlighting
        the sector the target stock belongs to.
    """
    code = _normalize_ticker(ticker)
    lines = [f"# 行业横向对比 | {code} | {trade_date}"]

    # 接口只有此刻的涨跌幅，复盘历史时不能当分析日的事实，整段略去（做法同一致预期、北向和资金流）
    if _is_historical(trade_date):
        lines.append(
            "\n历史分析已略去行业涨跌幅排名：东财只提供当前的行业行情，没有历史版本，"
            f"不能作为 {trade_date} 当天的事实。"
        )
        return "\n".join(lines)

    # 东财 push2 行业板块排名 (direct HTTP, replaces 同花顺 which has 401)
    page_size = 100  # 接口单页上限

    def fetch(page: int) -> tuple[int, list[dict]]:
        # fid=f3 不能省：不传时接口不按涨跌幅排序。po=1 为降序。
        params = {
            "pn": str(page),
            "pz": str(page_size),
            "po": "1",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fid": "f3",
            "fs": "m:90+t:2",
            "fields": "f2,f3,f4,f12,f13,f14,f104,f105,f128,f136,f140,f141,f207",
        }
        r = _em_get(
            "https://push2.eastmoney.com/api/qt/clist/get", params=params, timeout=15
        )
        data = r.json().get("data") or {}
        return int(data.get("total") or 0), data.get("diff") or []

    def quoted(items: list[dict]) -> list[dict]:
        # 没有行情的板块涨跌幅是 "-"，不参与排名
        return [item for item in items if _finite_float(item.get("f3")) is not None]

    def fetch_laggards(total: int, first_page: list[dict]) -> tuple[int, list[dict]]:
        """从降序榜末页往前取，返回 (有行情的行业数, 末尾至少 top_n 个行业)。

        接口的 total 含无行情的板块，它们排在榜尾；往前翻时数出条数并扣掉，
        名次才和参与排名的行业数一致。
        """
        tail: list[dict] = []
        unquoted = 0
        for page in range((total + page_size - 1) // page_size, 0, -1):
            items = first_page if page == 1 else fetch(page)[1]
            if not items:
                raise ValueError(f"第 {page} 页为空")
            valid = quoted(items)
            unquoted += len(items) - len(valid)
            tail = valid + tail
            if len(tail) >= top_n:
                break
        return total - unquoted, tail

    def row(rank: int, item: dict) -> str:
        return (
            f"  {rank}. {item.get('f14', '')} "
            f"| {item.get('f3')}% "
            f"| {item.get('f104', 0)} "
            f"| {item.get('f105', 0)} "
            f"| {item.get('f140', '')}"
        )

    try:
        total, first_page = fetch(1)
        leaders = quoted(first_page)[:top_n]
        if not leaders:
            lines.append("行业数据获取为空。")
            return "\n".join(lines)

        laggards: list[dict] = []
        error = None
        try:
            ranked, laggards = fetch_laggards(total, first_page)
            scope = f"{ranked} 个行业"
        except Exception as e:
            error = e
            scope = f"共 {total} 个行业，含无行情的"

        header = "排名 | 行业 | 涨跌幅 | 上涨 | 下跌 | 领涨股"
        lines.append(f"\n## 全行业表现 (东财 {scope}，按涨跌幅排名)")
        lines.append(f"\n### 领涨前 {len(leaders)}")
        lines.append(header)
        lines.extend(row(i, item) for i, item in enumerate(leaders, 1))

        if error is not None:
            lines.append(f"\n领跌行业查询失败: {error}")
            return "\n".join(lines)

        # 行业总数不足 2 * top_n 时两端会重叠，已列出的不再重复
        shown = {item.get("f14") for item in leaders}
        tail = [
            (rank, item)
            for rank, item in enumerate(laggards, ranked - len(laggards) + 1)
            if item.get("f14") not in shown
        ][-top_n:]
        if tail:
            lines.append(f"\n### 领跌后 {len(tail)}")
            lines.append(header)
            lines.extend(row(rank, item) for rank, item in tail)
    except Exception as e:
        lines.append(f"行业对比查询失败: {e}")

    return "\n".join(lines)
