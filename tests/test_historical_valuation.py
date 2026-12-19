"""复盘历史日期时按分析日重算估值（#123）。

腾讯、通达信财务、东财 push2、同花顺都只有此刻的快照。#123 里 2025-04-18 的招商银行
拿到的是 2026 年的 PB，报告据此写「PB 约 0.88」。现在历史分析不打快照，改用分析日
（含）之前的收盘价、分析日之前的股本记录和分析日之前已公布的财报自己算。

招行的例子用报告人手算的数核对：(12260.14 − 274.68 − 1529.78) 亿 / 252.20 亿股
= 每股净资产 41.46 元，收盘价 42.75 元 → PB ≈ 1.03。网络全部打桩。
"""

from datetime import datetime

import pandas as pd
import pytest

from tradingagents.dataflows import a_stock, missing_data
from tradingagents.dataflows.missing_data import _diagnose_result


ANALYSIS_DATE = "2025-04-18"


def _ts(text: str) -> int:
    """北京时间 → Unix 秒（新浪 update_time 的格式）。"""
    return int(pd.Timestamp(text, tz="Asia/Shanghai").timestamp())


def _report(fields: dict, publish_date: str, update_time: str) -> dict:
    return {
        "rType": "合并期末",
        "publish_date": publish_date,
        "update_time": str(_ts(update_time)),
        "data": [{"item_field": "", "item_title": "表头", "item_value": ""}]
        + [
            {"item_field": k, "item_title": k, "item_value": v}
            for k, v in fields.items()
        ],
    }


def _payload(report_list: dict) -> dict:
    return {"result": {"status": {"code": 0}, "data": {"report_list": report_list}}}


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


# 招商银行（银行模板）：归母权益是 PARECOMPSHARRIGHT、归母净利润是 NETPARECOMPPROF。
# 2024 年报的公告日被 2025 年报改写成 20260328，入库时间 2025-03-25 还在；
# 2025 一季报 04-30 才公布，分析日 04-18 不能用。
CMB_BALANCE = {
    "20250331": _report(
        {
            "PARECOMPSHARRIGHT": "1246207000000",
            "OTHEQUIN": "180446000000",
            "PREST": "27468000000",
            "PERBOND": "152978000000",
        },
        "20250430",
        "2025-04-29 20:00",
    ),
    "20241231": _report(
        {
            "PARECOMPSHARRIGHT": "1226014000000",
            "OTHEQUIN": "180446000000",
            "PREST": "27468000000",
            "PERBOND": "152978000000",
            "OTHEQUININVEST": "99999000000",  # 资产科目（其他权益工具投资），不能混进来
        },
        "20260328",
        "2025-03-25 18:35",
    ),
}
CMB_INCOME = {
    "20250331": _report({"NETPARECOMPPROF": "37286000000"}, "20250430", "2025-04-29 20:00"),
    "20241231": _report({"NETPARECOMPPROF": "148391000000"}, "20260328", "2025-03-25 18:35"),
    "20240930": _report({"NETPARECOMPPROF": "113666000000"}, "20251029", "2024-10-29 18:00"),
}
CMB_XDXR = pd.DataFrame(
    {
        "year": [2013, 2024, 2025],
        "month": [10, 7, 7],
        "day": [2, 11, 10],
        "category": [5, 1, 1],
        "fenhong": [None, 19.72, 20.0],
        "songzhuangu": [None, None, None],
        "houzongguben": [2521984.5, None, None],
    }
)


def _bars(*rows):
    return pd.DataFrame(
        {"Date": pd.to_datetime([d for d, _ in rows]), "Close": [c for _, c in rows]}
    )


CMB_BARS = _bars(("2025-04-16", 42.1), ("2025-04-17", 42.3), (ANALYSIS_DATE, 42.75))


@pytest.fixture
def stub(monkeypatch):
    """打桩全部取数；实时快照来源一旦被调用就报错。"""
    state = {
        "balance": CMB_BALANCE,
        "income": CMB_INCOME,
        "xdxr": CMB_XDXR,
        "bars": CMB_BARS,
        "sina_calls": [],
    }

    def fake_get(url, params=None, headers=None, timeout=None):
        state["sina_calls"].append(params)
        source = params["source"]
        if source == "fzb":
            return _Resp(_payload(state["balance"]))
        if source == "lrb":
            return _Resp(_payload(state["income"]))
        raise AssertionError(f"unexpected source {source}")

    def fake_mootdx(method, **kwargs):
        if method == "xdxr":
            xdxr = state["xdxr"]
            if isinstance(xdxr, Exception):
                raise xdxr
            return xdxr
        raise AssertionError(f"historical path must not call mootdx {method}")

    def fake_bars(symbol, curr_date):
        bars = state["bars"]
        if isinstance(bars, Exception):
            raise bars
        return bars[bars["Date"] <= pd.to_datetime(curr_date)]

    def live_source(*args, **kwargs):
        raise AssertionError("历史分析不该再取实时快照")

    monkeypatch.setattr(a_stock._requests, "get", fake_get)
    monkeypatch.setattr(a_stock, "_mootdx_call", fake_mootdx)
    monkeypatch.setattr(a_stock, "_load_ohlcv_astock", fake_bars)
    monkeypatch.setattr(a_stock, "_tencent_quote", live_source)
    monkeypatch.setattr(a_stock, "_em_get", live_source)
    monkeypatch.setattr(a_stock, "_ths_eps_forecast", live_source)
    return state


def _line(out: str, label: str) -> str:
    hits = [x for x in out.splitlines() if x.startswith(label)]
    assert len(hits) == 1, f"{label} 应该只有一行：{hits}"
    return hits[0]


# ---------------------------------------------------------------------------
# 招商银行 2025-04-18（#123 报告人的例子）
# ---------------------------------------------------------------------------


def test_bank_pb_matches_reporters_hand_calculation(stub):
    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    pb = _line(out, "PB（MRQ）")
    assert pb.startswith("PB（MRQ）: 1.03（")
    assert "每股净资产 41.46 元" in pb
    assert "减优先股 274.68 亿元、永续债 1529.78 亿元" in pb
    assert "2024-12-31 期资产负债表" in pb


def test_bank_close_shares_and_market_cap(stub):
    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert _line(out, "收盘价").startswith("收盘价: 42.75 元（2025-04-18 收盘，不复权）")
    assert "252.20 亿股" in _line(out, "总股本")
    assert "2013-10-02" in _line(out, "总股本")
    # 42.75 × 25,219,845,000 股 = 10,781.48 亿元
    assert _line(out, "总市值").startswith("总市值: 10781.48 亿元")


def test_bank_pe_uses_last_published_annual_report(stub):
    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    # 2025 一季报 04-30 才公布，04-18 时最近的利润表是 2024 年报：10,781.48 / 1,483.91 = 7.27
    assert _line(out, "PE（TTM）").startswith("PE（TTM）: 7.27（滚动四季归母净利润 1483.91 亿元：2024 年报）")
    assert _line(out, "PE（静）").startswith("PE（静）: 7.27（2024 年报归母净利润 1483.91 亿元）")


def test_unpublished_quarter_is_not_used(stub):
    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "2025-03-31" not in out
    assert "12462.07" not in out  # 一季报的归母权益


def test_historical_output_omits_live_snapshot_and_says_why(stub):
    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "已略去实时行情、估值、财务快照和机构一致预期" in out
    assert "上游仅提供当前快照" in out
    assert ANALYSIS_DATE in out
    assert "Consensus EPS" not in out
    assert "Forward PE" not in out


def test_complete_valuation_is_not_flagged_as_missing_data(stub):
    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "[数据缺失" not in out
    assert _diagnose_result(out) is None


def test_balance_and_income_requests_reach_back_to_the_analysis_date(stub):
    a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert {p["source"] for p in stub["sina_calls"]} == {"fzb", "lrb"}
    assert all(p["paperCode"] == "sh600036" for p in stub["sina_calls"])


# ---------------------------------------------------------------------------
# 滚动四季（TTM）
# ---------------------------------------------------------------------------


def _income(**periods):
    rows = [
        {"报告日": pd.Timestamp(k[1:]), "PARENETP": v}
        for k, v in periods.items()
    ]
    return pd.DataFrame(rows).sort_values("报告日", ascending=False, ignore_index=True)


def test_ttm_from_third_quarter():
    value, basis = a_stock._ttm_parent_profit(
        _income(d20240930="100", d20231231="120", d20230930="90")
    )

    assert value == pytest.approx(130.0)
    assert basis == "2024-09-30 累计 + 2023 年报 − 2023-09-30 累计"


def test_ttm_needs_prior_same_period():
    value, basis = a_stock._ttm_parent_profit(_income(d20240930="100", d20231231="120"))

    assert value is None
    assert "2023-09-30" in basis


def test_ttm_end_to_end_with_quarterly_report(stub):
    stub["income"] = {
        "20240930": _report({"PARENETP": "30000000000"}, "20241025", "2024-10-24 20:00"),
        "20231231": _report({"PARENETP": "36000000000"}, "20240330", "2024-03-29 20:00"),
        "20230930": _report({"PARENETP": "27000000000"}, "20231025", "2023-10-24 20:00"),
    }
    stub["balance"] = {
        "20240930": _report({"PARESHARRIGH": "200000000000"}, "20241025", "2024-10-24 20:00"),
    }
    stub["xdxr"] = pd.DataFrame(
        {"year": [2020], "month": [1], "day": [2], "category": [5],
         "songzhuangu": [None], "houzongguben": [100000.0]}  # 10 亿股
    )
    stub["bars"] = _bars(("2024-11-15", 39.0))

    out = a_stock.get_fundamentals("600519", "2024-11-15")

    # 滚动四季 = 300 + 360 − 270 = 390 亿；市值 390 亿 → PE 1.00；静态 390/360 = 1.08
    assert _line(out, "PE（TTM）").startswith(
        "PE（TTM）: 1.00（滚动四季归母净利润 390.00 亿元：2024-09-30 累计 + 2023 年报 − 2023-09-30 累计）"
    )
    assert _line(out, "PE（静）").startswith("PE（静）: 1.08（2023 年报归母净利润 360.00 亿元）")
    assert _line(out, "PB（MRQ）").startswith("PB（MRQ）: 0.20（")


def test_missing_prior_period_is_marked_missing(stub):
    stub["income"] = {
        "20240930": _report({"PARENETP": "30000000000"}, "20241025", "2024-10-24 20:00"),
    }
    stub["bars"] = _bars(("2024-11-15", 39.0))

    out = a_stock.get_fundamentals("600036", "2024-11-15")

    assert "[数据缺失: 分析日PE(TTM)（缺 2023-12-31 或 2023-09-30 期归母净利润" in out
    assert "PE（静）: [数据缺失" in out
    diag = _diagnose_result(out)
    assert diag["severity"] == "partial"


def test_loss_makes_pe_not_applicable_not_missing(stub):
    stub["income"] = {
        "20241231": _report({"NETPARECOMPPROF": "-5000000000"}, "20250328", "2025-03-27 20:00"),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert _line(out, "PE（TTM）").startswith("PE（TTM）: 不适用，滚动四季归母净利润为 -50.00 亿元（亏损")
    assert _line(out, "PE（静）").startswith("PE（静）: 不适用")
    assert "[数据缺失" not in out


def test_zero_profit_is_not_called_a_loss(stub):
    stub["income"] = {
        "20241231": _report({"NETPARECOMPPROF": "0"}, "20250328", "2025-03-27 20:00"),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert _line(out, "PE（TTM）").startswith("PE（TTM）: 不适用，滚动四季归母净利润为 0.00 亿元（为零；")
    assert _line(out, "PE（静）") == "PE（静）: 不适用，2024 年报归母净利润为 0.00 亿元（为零）"
    assert "亏损" not in out


@pytest.mark.parametrize(
    "equity_field, profit_field",
    [
        ("PARESHARRIGH", "PARENETP"),            # 一般企业
        ("PARECOMPSHARRIGHT", "NETPARECOMPPROF"),  # 银行
        ("PARESHARRIGH", "NETPARESHARPROF"),     # 保险
        ("PARECOMPTOTEQUI", "PARENETP"),         # 券商
    ],
)
def test_each_statement_template_is_recognised(stub, equity_field, profit_field):
    stub["balance"] = {
        "20241231": _report({equity_field: "1000000000000"}, "20250328", "2025-03-27 20:00"),
    }
    stub["income"] = {
        "20241231": _report({profit_field: "100000000000"}, "20250328", "2025-03-27 20:00"),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "[数据缺失" not in out
    assert "归母权益 10000.00 亿元" in out
    assert "归母净利润 1000.00 亿元" in out


def test_unlabelled_other_equity_instruments_make_pb_unsure(stub):
    # 东方财富 2021 中报这类：其他权益工具 20 亿，优先股、永续债两项都没列，不知道该不该扣
    stub["balance"] = {
        "20241231": _report(
            {"PARESHARRIGH": "100000000000", "OTHEQUIN": "2000000000"},
            "20250328",
            "2025-03-27 20:00",
        ),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    pb = _line(out, "PB（MRQ）")
    assert pb.startswith(
        "PB（MRQ）: [数据缺失: 分析日PB（其他权益工具没有分项，普通股权益不确定）]（"
    )
    assert "归母权益 1000.00 亿元" in pb
    assert "其他权益工具 20.00 亿元没有分出优先股、永续债" in pb
    assert "每股净资产 3.97 元（没扣这部分）" in pb
    # 总市值 10781.48 亿：不扣 / 1000 亿 = 10.78，全扣 / 980 亿 = 11.00
    assert "不扣是 10.78 倍，全扣是 11.00 倍" in pb
    assert "减优先股" not in pb
    assert _diagnose_result(out)["severity"] == "partial"


def test_other_equity_beyond_listed_preferred_and_perpetual_is_noted(stub):
    # 兴业银行这类：优先股、永续债都列了，其他权益工具还多出一块（可转债的权益部分）
    stub["balance"] = {
        "20241231": _report(
            {
                "PARECOMPSHARRIGHT": "100000000000",
                "OTHEQUIN": "12000000000",
                "PREST": "5000000000",
                "PERBOND": "6000000000",
            },
            "20250328",
            "2025-03-27 20:00",
        ),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    pb = _line(out, "PB（MRQ）")
    # 10781.48 亿 / (1000 − 50 − 60) 亿 = 12.11
    assert pb.startswith("PB（MRQ）: 12.11（")
    assert "减优先股 50.00 亿元、永续债 60.00 亿元，普通股权益 890.00 亿元" in pb
    assert "另有 10.00 亿元其他权益工具不是优先股、永续债（多半是可转债的权益部分），未扣除" in pb
    assert "[数据缺失" not in out


def test_perpetual_bond_covering_all_other_equity_needs_no_preferred_line(stub):
    # 中信证券这类：没有优先股这一项（None），永续债就是全部其他权益工具，不算不确定
    stub["balance"] = {
        "20241231": _report(
            {
                "PARECOMPTOTEQUI": "100000000000",
                "OTHEQUIN": "10000000000",
                "PERBOND": "10000000000",
            },
            "20250328",
            "2025-03-27 20:00",
        ),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    pb = _line(out, "PB（MRQ）")
    # 10781.48 亿 / 900 亿 = 11.98
    assert pb.startswith("PB（MRQ）: 11.98（")
    assert "其他权益工具" not in pb


def test_only_nonzero_deductions_are_listed(stub):
    # 中信证券这类只有永续债、没有优先股的，不写「减优先股 0.00 亿元」
    stub["balance"] = {
        "20241231": _report(
            {
                "PARECOMPTOTEQUI": "100000000000",
                "OTHEQUIN": "10000000000",
                "PREST": "0",
                "PERBOND": "10000000000",
            },
            "20250328",
            "2025-03-27 20:00",
        ),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    pb = _line(out, "PB（MRQ）")
    assert "，减永续债 100.00 亿元，普通股权益 900.00 亿元" in pb
    assert "优先股" not in pb
    assert "没有分项" not in pb


def test_negative_common_equity_makes_pb_not_applicable(stub):
    stub["balance"] = {
        "20241231": _report({"PARESHARRIGH": "-100000000"}, "20250328", "2025-03-27 20:00"),
    }

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert _line(out, "PB（MRQ）").startswith("PB（MRQ）: 不适用，普通股权益不为正")


# ---------------------------------------------------------------------------
# 收盘价、股本拿不到或不可靠
# ---------------------------------------------------------------------------


def test_close_load_failure_is_marked_missing(stub):
    stub["bars"] = ValueError("No OHLCV data from mootdx/sina for 600036")

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert f"收盘价: [数据缺失: {ANALYSIS_DATE} 及之前的收盘价（通达信和新浪日线都没取到" in out
    assert "约 800 个交易日" not in out
    assert "总市值: [数据缺失" in out
    assert "PB（MRQ）: [数据缺失: 分析日PB（缺收盘价或总股本）]" in out
    # 每股净资产不依赖收盘价，照样给
    assert "每股净资产 41.46 元" in out
    assert _diagnose_result(out)["severity"] == "partial"


def test_analysis_date_before_the_daily_bars_window_says_so(stub):
    stub["bars"] = _bars(("2025-05-06", 40.0))   # 只剩分析日之后的日线

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    close = _line(out, "收盘价")
    assert close.startswith(f"收盘价: [数据缺失: {ANALYSIS_DATE} 及之前的收盘价（日线只取最近约 800 个交易日")
    assert "接口临时不通" not in close


def test_close_far_before_analysis_date_is_flagged(stub):
    stub["bars"] = _bars(("2025-04-03", 40.0))

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    close = _line(out, "收盘价")
    assert close.startswith("收盘价: 40 元（2025-04-03 收盘")
    assert "比分析日早 15 天，可能停牌或行情有缺口" in close


def test_bonus_shares_without_new_share_record_are_not_guessed(stub):
    stub["xdxr"] = pd.DataFrame(
        {
            "year": [2020, 2025, 2025],
            "month": [1, 4, 4],
            "day": [2, 15, 22],
            "category": [5, 1, 2],
            "songzhuangu": [None, 4.0, None],
            "houzongguben": [100000.0, None, 140000.0],
        }
    )

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    shares = _line(out, "总股本")
    assert "[数据缺失: 分析日总股本（2025-04-15 送转股或配股除权后还没有新的股本记录" in shares
    assert "总市值: [数据缺失" in out


def test_rights_issue_without_new_share_record_is_not_guessed(stub):
    # 中信证券 2022-01-27 配股除权，新股本 02-15 才入通达信；中间这几天的股本不能用旧数
    stub["xdxr"] = pd.DataFrame(
        {
            "year": [2020, 2025, 2025],
            "month": [1, 4, 4],
            "day": [2, 15, 25],
            "category": [5, 1, 5],
            "songzhuangu": [None, None, None],
            "peigu": [None, 1.5, None],
            "houzongguben": [100000.0, None, 115000.0],
        }
    )

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    shares = _line(out, "总股本")
    assert "[数据缺失: 分析日总股本（2025-04-15 送转股或配股除权后还没有新的股本记录" in shares
    assert "总市值: [数据缺失" in out
    assert _diagnose_result(out)["severity"] == "partial"


def test_cash_dividend_only_is_not_an_ex_rights_date(stub):
    # 只派现金（peigu 列有、但是空）：不影响股本，照常给
    stub["xdxr"] = pd.DataFrame(
        {
            "year": [2020, 2025],
            "month": [1, 4],
            "day": [2, 15],
            "category": [5, 1],
            "fenhong": [None, 10.0],
            "songzhuangu": [None, 0.0],
            "peigu": [None, None],
            "houzongguben": [100000.0, None],
        }
    )

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "10.00 亿股" in _line(out, "总股本")
    assert _line(out, "总市值").startswith("总市值: 427.50 亿元")


_BONUS_THEN_NEW_SHARES = pd.DataFrame(
    {
        "year": [2020, 2025, 2025],
        "month": [1, 4, 4],
        "day": [2, 15, 16],
        "category": [5, 1, 5],
        "songzhuangu": [None, 4.0, None],
        "houzongguben": [100000.0, None, 140000.0],
    }
)


def test_close_before_ex_rights_date_is_not_multiplied_by_new_shares(stub):
    # 停牌跨过了除权日：最近的收盘价 04-10 是除权前的，股本 04-16 已经是送转后的
    stub["xdxr"] = _BONUS_THEN_NEW_SHARES
    stub["bars"] = _bars(("2025-04-09", 50.0), ("2025-04-10", 50.5))

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    gap = "2025-04-15 送转股或配股除权，最近的收盘价是 2025-04-10 除权前的，和现在的股本对不上"
    assert "14.00 亿股" in _line(out, "总股本")
    assert _line(out, "总市值") == f"总市值: [数据缺失: 分析日总市值（{gap}）]"
    assert _line(out, "PB（MRQ）").startswith(f"PB（MRQ）: [数据缺失: 分析日PB（{gap}）]（")
    assert _line(out, "PE（TTM）").startswith(f"PE（TTM）: [数据缺失: 分析日PE(TTM)（{gap}）]（")
    assert _line(out, "PE（静）").startswith(f"PE（静）: [数据缺失: 分析日PE(静)（{gap}）]（")
    assert _diagnose_result(out)["severity"] == "partial"


def test_close_on_the_ex_rights_date_is_already_adjusted(stub):
    # 除权日当天的收盘价已经是除权后的，可以和新股本相乘：50 × 14 亿 = 700 亿
    stub["xdxr"] = _BONUS_THEN_NEW_SHARES
    stub["bars"] = _bars(("2025-04-10", 70.0), ("2025-04-15", 50.0))

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert _line(out, "总市值").startswith("总市值: 700.00 亿元")


def test_bonus_with_same_day_share_record_is_fine(stub):
    stub["xdxr"] = pd.DataFrame(
        {
            "year": [2020, 2025, 2025],
            "month": [1, 4, 4],
            "day": [2, 15, 15],
            "category": [5, 1, 9],
            "songzhuangu": [None, 4.0, None],
            "houzongguben": [100000.0, None, 140000.0],
        }
    )

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "14.00 亿股" in _line(out, "总股本")
    assert "2025-04-15" in _line(out, "总股本")


def test_share_record_after_analysis_date_is_ignored(stub):
    stub["xdxr"] = pd.DataFrame(
        {
            "year": [2020, 2025],
            "month": [1, 6],
            "day": [2, 1],
            "category": [5, 5],
            "songzhuangu": [None, None],
            "houzongguben": [100000.0, 999999.0],
        }
    )

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "10.00 亿股" in _line(out, "总股本")


def test_empty_share_history_is_marked_missing(stub):
    stub["xdxr"] = pd.DataFrame()

    out = a_stock.get_fundamentals("430047", ANALYSIS_DATE)

    assert "[数据缺失: 分析日总股本（通达信没有这只股票的股本变动记录）]" in out


def test_no_published_reports_are_marked_missing(stub):
    stub["balance"] = {}
    stub["income"] = {}

    out = a_stock.get_fundamentals("600036", ANALYSIS_DATE)

    assert "PB（MRQ）: [数据缺失: 分析日之前已公布的资产负债表]" in out
    assert "PE（TTM）: [数据缺失: 分析日之前已公布的利润表]" in out


# ---------------------------------------------------------------------------
# 新浪财报按字段代码取数
# ---------------------------------------------------------------------------


def test_sina_report_by_field_keys_columns_by_code(stub):
    df = a_stock._get_financial_report_sina(
        "600036", "资产负债表", "quarterly", ANALYSIS_DATE, by_field=True, limit=None
    )

    assert list(df["报告日"]) == [pd.Timestamp("2024-12-31")]
    assert df.iloc[0]["PARECOMPSHARRIGHT"] == "1226014000000"
    assert "表头" not in df.columns
    assert "" not in df.columns


def test_sina_report_by_field_keeps_first_duplicate_code(stub):
    report = _report({"PARENETP": "1"}, "20250328", "2025-03-27 20:00")
    report["data"].append({"item_field": "PARENETP", "item_title": "重复", "item_value": "2"})
    stub["income"] = {"20241231": report}

    df = a_stock._get_financial_report_sina(
        "600036", "利润表", "quarterly", ANALYSIS_DATE, by_field=True
    )

    assert df.iloc[0]["PARENETP"] == "1"


def test_sina_report_limit_none_returns_every_published_period(stub):
    stub["income"] = {
        f"{y}1231": _report({"PARENETP": str(y)}, f"{y + 1}0328", f"{y + 1}-03-27 20:00")
        for y in range(2010, 2024)
    }

    default = a_stock._get_financial_report_sina("600036", "利润表", "quarterly", ANALYSIS_DATE)
    every = a_stock._get_financial_report_sina(
        "600036", "利润表", "quarterly", ANALYSIS_DATE, limit=None
    )

    assert len(default) == 8
    assert len(every) == 14


# ---------------------------------------------------------------------------
# v0.5.23 补回来的缓存是按旧口径取的
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name, stored_rule, reused",
    [
        ("get_fundamentals", None, False),       # v0.5.23 补的，没有口径标记
        ("get_fundamentals", 1, False),
        ("get_fundamentals", "now", True),       # 这一版补的
        ("get_profit_forecast", None, False),
        ("get_stock_data", None, True),          # 口径没改过的工具不受影响
    ],
)
def test_backfill_cached_under_the_old_rule_is_fetched_again(
    monkeypatch, tmp_path, tool_name, stored_rule, reused
):
    monkeypatch.setattr(missing_data, "_MISSING_DATA_TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(missing_data, "_MISSING_DATA_CACHE_DIR", tmp_path / "cache")
    key = {
        "ticker": "600036",
        "trade_date": ANALYSIS_DATE,
        "stage": "fundamentals",
        "tool_name": tool_name,
        "args": {"ticker": "600036", "curr_date": ANALYSIS_DATE},
    }
    missing_data.record_tool_result(**key, content="", status="error")
    missing_data.record_tool_result(**key, content="PB: 0.88", retry_attempt=True)
    if stored_rule != "now":
        entries = missing_data._load_index()
        for entry in entries:
            entry.pop("output_rule")
            if stored_rule is not None:
                entry["output_rule"] = stored_rule
        missing_data._save_index(entries)

    assert missing_data.cached_retry_output(**key) == ("PB: 0.88" if reused else None)


def _backfill_on(monkeypatch, tmp_path, tool_name, *, fetched, curr_date=ANALYSIS_DATE, old_version=False):
    """在 fetched 那个市场日补回一份缓存；old_version=True 模拟 v0.5.23 补的（没有口径、补数日标记）。"""
    monkeypatch.setattr(missing_data, "_MISSING_DATA_TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(missing_data, "_MISSING_DATA_CACHE_DIR", tmp_path / "cache")
    day = datetime.strptime(fetched, "%Y-%m-%d").date()
    monkeypatch.setattr(missing_data, "_market_today", lambda: day)
    key = {
        "ticker": "600036",
        "trade_date": ANALYSIS_DATE,
        "stage": "fundamentals",
        "tool_name": tool_name,
        "args": {"ticker": "600036", "curr_date": curr_date},
    }
    missing_data.record_tool_result(**key, content="", status="error")
    missing_data.record_tool_result(**key, content="PB: 1.20", retry_attempt=True)
    if old_version:
        noon = datetime.strptime(fetched + " 12:00 +0800", "%Y-%m-%d %H:%M %z").timestamp()
        entries = missing_data._load_index()
        for entry in entries:
            entry.pop("output_rule")
            entry.pop("output_market_day")
            entry["last_retry_at"] = noon
        missing_data._save_index(entries)
    return key


@pytest.mark.parametrize("old_version", [False, True], ids=["这一版补的", "v0.5.23补的"])
@pytest.mark.parametrize("tool_name", ["get_fundamentals", "get_profit_forecast"])
def test_live_backfill_is_not_reused_once_the_day_has_passed(monkeypatch, tmp_path, tool_name, old_version):
    """分析日当天补回的是当天的实时数；第二天再复盘同一天，要按历史口径重新取。"""
    key = _backfill_on(monkeypatch, tmp_path, tool_name, fetched=ANALYSIS_DATE, old_version=old_version)

    assert missing_data.cached_retry_output(**key) == "PB: 1.20"     # 同一个市场日：照用
    monkeypatch.setattr(missing_data, "_market_today", lambda: datetime(2025, 4, 21).date())
    assert missing_data.cached_retry_output(**key) is None           # 过了这天：重新取


@pytest.mark.parametrize("old_version, reused", [(False, True), (True, False)], ids=["这一版补的", "v0.5.23补的"])
def test_backfill_fetched_while_replaying_follows_the_rule_version(monkeypatch, tmp_path, old_version, reused):
    """补数时分析日已经过去（模型填的日期还更早），按补数那一版的历史口径判断。"""
    key = _backfill_on(
        monkeypatch, tmp_path, "get_fundamentals",
        fetched=ANALYSIS_DATE, curr_date="2025-04-10", old_version=old_version,
    )
    assert missing_data.cached_retry_output(**key) == ("PB: 1.20" if reused else None)


# ---------------------------------------------------------------------------
# 当天分析不受影响
# ---------------------------------------------------------------------------


def test_today_still_uses_live_quote(monkeypatch):
    today = datetime.now().strftime("%Y-%m-%d")
    monkeypatch.setattr(a_stock, "_is_historical", lambda d: False)
    monkeypatch.setattr(
        a_stock,
        "_tencent_quote",
        lambda codes: {
            "600036": {
                "name": "招商银行", "price": 45.0, "pe_ttm": 7.5, "pe_static": 7.6,
                "pb": 0.95, "mcap_yi": 11000, "float_mcap_yi": 9000,
                "turnover_pct": 0.3, "change_pct": 1.0, "limit_up": 49.5, "limit_down": 40.5,
            }
        },
    )
    monkeypatch.setattr(a_stock, "_mootdx_call", lambda *a, **k: None)
    monkeypatch.setattr(a_stock, "_em_get", lambda *a, **k: _Resp({}))
    monkeypatch.setattr(a_stock, "_ths_eps_forecast", lambda code: None)

    out = a_stock.get_fundamentals("600036", today)

    assert "PB: 0.95" in out
    assert "已略去" not in out
    assert "分析日估值" not in out
