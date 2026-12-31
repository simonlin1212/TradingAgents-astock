"""未来函数防护（point-in-time）。

在历史日期上跑分析时，数据层不能把"今天"的数据当成"分析日当天"的事实交给模型
——报告里完全看不出来，但结论已经被污染了。上游 TradingAgents 把这类问题统称为
backtesting date fidelity（#475）。

本仓库审出三个函数收了日期参数却完全没用：`get_fund_flow`（今天的分钟资金流 +
从今天回溯 20 日）、`get_fundamentals`（腾讯实时估值）、`get_profit_forecast`
（当前一致预期）。前者能真正做时点截断；后两者的数据源根本不提供历史时点值，
补不上就必须**说出来**，而不是静默把今天的数字当历史事实。

v0.5.24（#123）起两者复盘历史时不再打实时快照：`get_fundamentals` 改为按分析日
重算估值（见 test_historical_valuation.py），`get_profit_forecast` 整段略去并说明原因。
"""

from datetime import datetime, timedelta

import pytest

from tradingagents.dataflows import a_stock


TODAY = datetime.now().strftime("%Y-%m-%d")
PAST = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")


@pytest.fixture
def northbound_realtime(monkeypatch):
    from datetime import date
    import requests

    calls, saves = [], []
    monkeypatch.setattr(a_stock, "_market_today", lambda: date(2026, 10, 22))

    def fake_get(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeResp({"time": ["15:00"], "hgt": [123.45], "sgt": [67.89]})

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(a_stock, "_save_northbound_snapshot", lambda *args: saves.append(args))
    return calls, saves


def _write_northbound_cache(monkeypatch, tmp_path, rows):
    import csv

    path = tmp_path / "northbound_daily.csv"
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "hgt", "sgt"])
        writer.writerows(rows)
    monkeypatch.setattr(a_stock, "_northbound_cache_path", lambda: str(path))


@pytest.mark.parametrize("include_history", [False, True])
def test_northbound_historical_omits_realtime(
    monkeypatch, tmp_path, northbound_realtime, include_history
):
    from datetime import date

    analysis_day = date(2025, 6, 13)
    rows = [((analysis_day - timedelta(days=24-i)).isoformat(), i, i * 2)
            for i in range(25)]
    rows += [((analysis_day + timedelta(days=i)).isoformat(), 9999, 9999)
             for i in range(1, 26)]
    _write_northbound_cache(monkeypatch, tmp_path, rows)

    out = a_stock.get_northbound_flow("2025-06-13", include_history=include_history)

    calls, saves = northbound_realtime
    assert calls == []
    assert saves == []
    assert "略去" in out and "实时北向资金" in out and "历史" in out
    for forbidden in ("123.45", "67.89", "191.34", "Close:", "Signal:", "Today vs avg:"):
        assert forbidden not in out
    if include_history:
        kept = [line for line in out.splitlines() if line.startswith("  2025-")]
        assert len(kept) == 20
        assert "2025-06-13: HGT=24.00 SGT=48.00 Total=72.00" in out
        assert "2025-05-25: HGT=5.00" in out
        assert "2025-05-24:" not in out
        assert "20-day avg net flow: 43.50亿" in out
        assert "9999" not in out and "2025-06-14:" not in out
    else:
        assert "Historical Daily Close" not in out


def test_northbound_historical_has_no_eligible_cache(monkeypatch, tmp_path, northbound_realtime):
    _write_northbound_cache(monkeypatch, tmp_path, [("2025-06-14", 9999, 9999)])
    out = a_stock.get_northbound_flow("2025-06-13", include_history=True)
    assert "No cached data" in out
    assert "9999" not in out
    assert northbound_realtime == ([], [])


@pytest.mark.parametrize("include_history", [False, True])
def test_northbound_today_preserves_realtime(monkeypatch, tmp_path, northbound_realtime, include_history):
    _write_northbound_cache(monkeypatch, tmp_path, [("2026-10-22", 2, 3)])
    out = a_stock.get_northbound_flow("2026-10-22", include_history=include_history)
    calls, saves = northbound_realtime
    assert len(calls) == 1
    assert len(saves) == 1 and saves[0][1:] == (123.45, 67.89)
    assert "HGT(沪股通)=123.45亿 SGT(深股通)=67.89亿 Total=191.34亿" in out
    assert "Signal: Net northbound INFLOW (bullish)" in out
    assert ("Historical Daily Close" in out) is include_history
    assert ("Today vs avg: +186.34亿" in out) is include_history


# ---------------------------------------------------------------------------
# 判定本身
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (PAST, True),
        (TODAY, False),
        ((datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d"), False),
        ("", False),
        (None, False),
        ("not-a-date", False),          # 解析不了不能当成历史，否则误伤实时分析
        (f"{PAST} 09:30:00", True),     # 带时分秒也要认得
    ],
)
def test_is_historical(value, expected):
    assert a_stock._is_historical(value) is expected


def test_snapshot_notice_names_the_date_and_says_do_not_use():
    notice = a_stock._snapshot_notice(PAST, "估值")

    assert PAST in notice
    assert "实时快照" in notice
    assert "不得" in notice   # 必须给模型明确指令，光提示"这是实时的"不够


# ---------------------------------------------------------------------------
# get_fund_flow：真正的时点截断
# ---------------------------------------------------------------------------


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture
def fake_em(monkeypatch):
    """假的东财返回：历史段跨越分析日前后，用来验证截断。"""
    calls = []

    def fake_get(url, params=None, timeout=10):
        calls.append(url)
        if "push2his" in url:
            return FakeResp({"data": {"klines": [
                "2026-05-01,1000,0,0,0,0,0",
                f"{PAST},2000,0,0,0,0,0",
                "2099-01-01,999999,0,0,0,0,0",   # 分析日之后 → 必须被剔除
            ]}})
        return FakeResp({"data": {"klines": [
            "2099-01-01 09:31,111,0,0,0,0,0",     # 实时段 → 复盘时整段不该取
        ]}})

    monkeypatch.setattr(a_stock, "_em_get", fake_get)
    return calls


def test_fund_flow_drops_rows_after_analysis_date(fake_em):
    out = a_stock.get_fund_flow("600519", PAST)

    assert "2099-01-01" not in out, "分析日之后的资金流泄漏了（未来函数）"
    assert PAST in out


def test_fund_flow_skips_realtime_when_historical(fake_em):
    a_stock.get_fund_flow("600519", PAST)

    assert not any("push2.eastmoney.com/api/qt/stock/fflow/kline" in u for u in fake_em), (
        "复盘历史日期时不该再去取今天的分钟资金流"
    )


def test_fund_flow_says_why_realtime_is_missing(fake_em):
    """略去实时段要说明原因，否则用户以为接口坏了。"""
    out = a_stock.get_fund_flow("600519", PAST)

    assert "略去实时分钟资金流" in out


def test_fund_flow_keeps_realtime_for_today(fake_em):
    """当天分析仍然要有实时资金流——防护不能误伤正常用法。"""
    a_stock.get_fund_flow("600519", TODAY)

    assert any("fflow/kline" in u for u in fake_em)


# ---------------------------------------------------------------------------
# 只有实时快照的两个：补不上就必须明说
# ---------------------------------------------------------------------------


def test_fundamentals_omits_live_snapshot_on_historical_date(monkeypatch):
    """复盘历史时实时快照整段不取，并说明为什么没有（#123）。"""
    def live_source(*a, **k):
        raise AssertionError("历史分析不该再取实时快照")

    def no_bars(*a, **k):
        raise ValueError("No OHLCV data")

    import pandas as pd

    monkeypatch.setattr(a_stock, "_tencent_quote", live_source)
    monkeypatch.setattr(a_stock, "_em_get", live_source)
    monkeypatch.setattr(a_stock, "_ths_eps_forecast", live_source)
    monkeypatch.setattr(a_stock, "_mootdx_call", lambda *a, **k: None)
    monkeypatch.setattr(a_stock, "_load_ohlcv_astock", no_bars)
    monkeypatch.setattr(
        a_stock, "_get_financial_report_sina", lambda *a, **k: pd.DataFrame()
    )

    out = a_stock.get_fundamentals("600519", PAST)

    assert "已略去实时行情、估值、财务快照和机构一致预期" in out
    assert "上游仅提供当前快照" in out
    assert PAST in out


def test_fundamentals_silent_for_today(monkeypatch):
    monkeypatch.setattr(a_stock, "_tencent_quote", lambda codes: {})
    monkeypatch.setattr(a_stock, "_mootdx_call", lambda *a, **k: None)
    monkeypatch.setattr(a_stock, "_em_get", lambda *a, **k: FakeResp({}))

    out = a_stock.get_fundamentals("600519", TODAY)

    assert "未来函数警告" not in out


def test_profit_forecast_omitted_on_historical_date(monkeypatch):
    """一致预期没有历史版本：复盘历史时不取、不打，说明原因（#123）。"""
    def live_source(*a, **k):
        raise AssertionError("历史分析不该再取当前一致预期")

    monkeypatch.setattr(a_stock, "_ths_eps_forecast", live_source)
    monkeypatch.setattr(a_stock, "_tencent_quote", live_source)

    out = a_stock.get_profit_forecast("600519", PAST)

    assert "历史分析已略去机构一致预期和前向估值" in out
    assert PAST in out
    assert "1.23" not in out


def test_profit_forecast_today_still_fetches_consensus(monkeypatch):
    import pandas as pd

    # 同花顺表的列序：年度、机构数、最小值、均值、最大值
    monkeypatch.setattr(
        a_stock, "_ths_eps_forecast",
        lambda code: pd.DataFrame([["2026", 5, 1.1, 1.23, 1.4]]),
    )
    monkeypatch.setattr(a_stock, "_tencent_quote", lambda codes: {})

    out = a_stock.get_profit_forecast("600519", TODAY)

    assert "1.23" in out
    assert "已略去" not in out


# ---------------------------------------------------------------------------
# codex 复审补：防护要在**生产调用路径**上真的生效
# ---------------------------------------------------------------------------


def test_profit_forecast_tool_exposes_curr_date():
    """工具不把 curr_date 传下去，数据层的未来函数告警就是死代码。

    v0.5.1 给 get_profit_forecast 加了告警，但 @tool 只暴露 ticker，
    curr_date 恒为 None → 告警永远不触发，模型照样把今天的一致预期当历史事实。
    """
    from tradingagents.agents.utils.agent_utils import get_profit_forecast

    assert "curr_date" in get_profit_forecast.args


def test_every_date_aware_tool_forwards_its_date():
    """凡是数据层按 curr_date 做时点处理的工具，@tool 都必须暴露并转发它。"""
    import inspect

    from tradingagents.agents.utils import signal_data_tools

    src = inspect.getsource(signal_data_tools)
    for name in ("get_profit_forecast", "get_fund_flow"):
        call = f'route_to_vendor("{name}", '
        idx = src.find(call)
        assert idx != -1, f"找不到 {name} 的路由调用"
        line = src[idx:src.find(")", idx)]
        assert "curr_date" in line, f"{name} 没有把 curr_date 转发给数据层"


def test_fund_flow_widens_window_for_older_dates(fake_em, monkeypatch):
    """分析日早于最近 20 个交易日时，必须放大回溯窗口。

    接口只提供"从今天回溯 lmt 天"，仍只要 20 天的话过滤后一行不剩——
    把"数据不对"变成"没有数据"，比不过滤更糟（codex P2）。
    """
    captured = {}
    orig = a_stock._em_get

    def spy(url, params=None, timeout=10):
        if "push2his" in url:
            captured["lmt"] = params.get("lmt")
        return orig(url, params=params, timeout=timeout)

    monkeypatch.setattr(a_stock, "_em_get", spy)
    a_stock.get_fund_flow("600519", PAST)      # PAST = 90 天前

    assert captured["lmt"] > 20, f"回溯窗口没有放大，仍是 {captured.get('lmt')}"


def test_fund_flow_says_when_history_is_unavailable(monkeypatch):
    """过滤后为空要说明原因，不能让正文凭空少一段。"""
    def empty_hist(url, params=None, timeout=10):
        return FakeResp({"data": {"klines": []}})

    monkeypatch.setattr(a_stock, "_em_get", empty_hist)
    out = a_stock.get_fund_flow("600519", PAST)

    assert "未能取到" in out


def test_profit_forecast_curr_date_is_required():
    """给默认值等于没设防：模型按 {"ticker": "600519"} 调用时 curr_date 为空串，
    判定为"非历史"，告警永远不触发（codex 终轮指出）。"""
    from tradingagents.agents.utils.agent_utils import get_profit_forecast

    required = get_profit_forecast.args_schema.model_json_schema().get("required", [])
    assert "curr_date" in required


def test_fundamentals_prompt_tells_the_model_to_pass_the_date():
    """工具签名要求了还不够——提示词不提，模型也不会主动传。"""
    import inspect

    from tradingagents.agents.analysts import fundamentals_analyst

    src = inspect.getsource(fundamentals_analyst.create_fundamentals_analyst)
    assert "get_profit_forecast(ticker, curr_date)" in src
    assert "curr_date 必须传" in src


def test_fund_flow_history_trimmed_to_twenty_rows(monkeypatch):
    """窗口为够回溯才放大，过滤后要裁回承诺的 20 个交易日（codex 终轮指出）。

    不裁的话复盘 90 天前会返回约 40 行，既改变了请求的趋势窗口，又把返回体撑大一倍。
    """
    rows = [f"2026-{m:02d}-{d:02d},1000,0,0,0,0,0"
            for m in (3, 4, 5) for d in range(1, 16)]   # 45 行，全部早于 PAST

    def fake_get(url, params=None, timeout=10):
        if "push2his" in url:
            return FakeResp({"data": {"klines": rows}})
        return FakeResp({"data": {"klines": []}})

    monkeypatch.setattr(a_stock, "_em_get", fake_get)
    out = a_stock.get_fund_flow("600519", PAST)

    kept = [ln for ln in out.splitlines() if ln.strip().startswith("2026-")]
    assert len(kept) == 20, f"应裁到 20 行，实际 {len(kept)} 行"


def test_is_historical_uses_market_timezone_not_host(monkeypatch):
    """"今天"必须按 A 股市场时区算，不能用主机本地时区（codex 第四轮）。

    主机在 UTC+9 以东（如新西兰 UTC+13）时，当地已过零点而上海还在前一天——
    当天的分析会被判成"复盘历史"，实时资金流被略去、快照工具打出莫须有的
    未来函数警告。
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    class FakeDatetime(_dt):
        @classmethod
        def now(cls, tz=None):
            # 奥克兰已是 8-10 凌晨，上海仍是 8-09 晚间
            aware = _dt(2026, 8, 9, 23, 30, tzinfo=_tz(_td(hours=8)))
            return aware.astimezone(tz) if tz else aware.astimezone(_tz(_td(hours=13))).replace(tzinfo=None)

    monkeypatch.setattr(a_stock, "datetime", FakeDatetime)

    assert a_stock._market_today().isoformat() == "2026-08-09"
    # 市场当天不该被判成历史，哪怕主机日历已经翻页
    assert a_stock._is_historical("2026-08-09") is False
    assert a_stock._is_historical("2026-08-08") is True


def test_northbound_snapshot_is_filed_under_the_market_date(northbound_realtime, monkeypatch):
    """收盘值按交易日存档；主机日历比上海早一天或晚一天时，不能存到别的日期下。"""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    class Auckland(_dt):
        @classmethod
        def now(cls, tz=None):
            aware = _dt(2026, 10, 22, 22, 0, tzinfo=_tz(_td(hours=8)))
            return aware.astimezone(tz) if tz else aware.astimezone(_tz(_td(hours=13))).replace(tzinfo=None)

    monkeypatch.setattr(a_stock, "datetime", Auckland)
    a_stock.get_northbound_flow("2026-10-22", include_history=False)

    _, saves = northbound_realtime
    assert [args[0] for args in saves] == ["2026-10-22"]


def test_statement_tools_require_curr_date():
    """三张财报表按分析日筛已公布的报表；curr_date 可选时模型漏传就整段不筛（v0.5.21 复核指出）。"""
    from tradingagents.agents.utils.agent_utils import (
        get_balance_sheet,
        get_cashflow,
        get_income_statement,
    )

    for tool in (get_balance_sheet, get_cashflow, get_income_statement):
        required = tool.args_schema.model_json_schema().get("required", [])
        assert "curr_date" in required, tool.name


def test_statement_tools_forward_curr_date():
    import inspect

    from tradingagents.agents.utils import fundamental_data_tools

    src = inspect.getsource(fundamental_data_tools)
    for name in ("get_balance_sheet", "get_cashflow", "get_income_statement"):
        call = f'route_to_vendor("{name}", ticker, freq, curr_date)'
        assert call in src, f"{name} 没有把 curr_date 转发给数据层"


def test_fundamentals_prompt_asks_for_date_on_statement_tools():
    import inspect

    from tradingagents.agents.analysts import fundamentals_analyst

    src = inspect.getsource(fundamentals_analyst.create_fundamentals_analyst)
    for name in ("get_balance_sheet", "get_cashflow", "get_income_statement"):
        assert f"{name}(ticker, curr_date)" in src, name
    assert "三张财报表的 **curr_date 也必须传" in src


def test_statement_tools_refuse_an_empty_date(monkeypatch):
    """curr_date 必填但模型仍可能传空字符串；数据层收到空日期会整段不筛，所以工具层直接要求重传。"""
    from tradingagents.agents.utils import fundamental_data_tools as tools

    calls = []
    monkeypatch.setattr(tools, "route_to_vendor", lambda *args: calls.append(args) or "data")
    for tool in (tools.get_balance_sheet, tools.get_cashflow, tools.get_income_statement):
        for empty in ("", "  "):
            out = tool.invoke({"ticker": "600519", "curr_date": empty})
            assert out.startswith("Error:") and "curr_date" in out, (tool.name, out)
        assert tool.invoke({"ticker": "600519", "curr_date": "2026-09-30"}) == "data"
    assert [c[0] for c in calls] == ["get_balance_sheet", "get_cashflow", "get_income_statement"]
