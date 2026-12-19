"""Tests for the east-money HTTP fallback of ``get_insider_transactions``.

mootdx F10 rides the TDX TCP 7709 channel, which several servers currently
answer with a 2-byte count stub (see issue #98) — so F10 used to be the only
core data item with **no** fallback: the 解禁监控师 always lost its
"内部人交易" input. These tests pin the fallback behaviour and the unit
handling (高管增减持以股计, 股东增减持以万股计).
"""

from unittest.mock import MagicMock, patch

import pytest

from tradingagents.dataflows import a_stock, missing_data

AJAX_PAYLOAD = {
    "sjkzr": [{"HOLDER_NAME": "贵州省人民政府国有资产监督管理委员会"}],
    "gdrs": [
        {
            "END_DATE": "2026-06-30 00:00:00",
            "HOLDER_TOTAL_NUM": 296404,
            "TOTAL_NUM_RATIO": 21.8972,
            "AVG_FREE_SHARES": 4217,
            "HOLD_FOCUS": "非常分散",
        }
    ],
    "sdgd": [
        {
            "END_DATE": "2026-06-30 00:00:00",
            "HOLDER_RANK": 1,
            "HOLDER_NAME": "中国贵州茅台酒厂(集团)有限责任公司",
            "HOLD_NUM": 681282935,
            "HOLD_NUM_RATIO": 54.5,
            "HOLD_NUM_CHANGE": None,
            "CHANGE_RATIO": None,
        }
    ],
    "sdltgd": [
        {
            "END_DATE": "2026-06-30 00:00:00",
            "HOLDER_RANK": 3,
            "HOLDER_NAME": "香港中央结算有限公司",
            "HOLD_NUM": 53711700,
            "FREE_HOLDNUM_RATIO": 4.3,
            "HOLD_NUM_CHANGE": -5021400,
            "CHANGE_RATIO": -8.55,
        }
    ],
}

EXEC_ROWS = [
    {
        "CHANGE_DATE": "2025-06-04 00:00:00",
        "EXECUTIVE_NAME": "邹伟民",
        "POSITION": "董事长",
        "CHANGE_NUM": -300000,  # 单位：股
        "CHANGE_RATIO": None,
        "AVERAGE_PRICE": 17.64,
        "CHANGE_REASON": "竞价交易",
        "PERSON_DSE_RELATION": "本人",
        "SOURCES": "交易所网站",
    }
]


def _exec_row(day, num, source, name="万波", relation="本人", holder=None):
    return {
        "CHANGE_DATE": f"{day} 00:00:00",
        "EXECUTIVE_NAME": name,
        "HOLDER_NAME": holder or name,
        "POSITION": None,  # 离任高管常见
        "CHANGE_NUM": num,
        "CHANGE_RATIO": -25,
        "AVERAGE_PRICE": None,
        "CHANGE_REASON": "二级市场买卖",
        "PERSON_DSE_RELATION": relation,
        "SOURCES": source,
    }

HOLDER_ROWS = [
    {
        "NOTICE_DATE": "2020-11-12 00:00:00",
        "HOLDER_NAME": "扬州承源投资咨询部(有限合伙)",
        "DIRECTION": "减持",
        "CHANGE_NUM": 44.35,  # 单位：万股，恒为正，方向看 DIRECTION
        "AFTER_HOLDER_NUM": 544.65,
        "HOLD_RATIO": 1.9,
        "TRADE_AVERAGE_PRICE": 17.13,
    }
]


def _ajax_response(payload):
    resp = MagicMock()
    resp.json.return_value = payload
    return resp


def _fake_datacenter(report_name, **kwargs):
    if report_name == "RPT_EXECUTIVE_HOLD_CHANGE":
        return EXEC_ROWS
    if report_name == "RPT_SHARE_HOLDER_INCREASE":
        return HOLDER_ROWS
    return []


@pytest.mark.unit
@patch("tradingagents.dataflows.a_stock._eastmoney_datacenter", _fake_datacenter)
@patch("tradingagents.dataflows.a_stock._em_get")
@patch("tradingagents.dataflows.a_stock._mootdx_call")
def test_falls_back_to_eastmoney_when_mootdx_fails(mock_mootdx, mock_em_get):
    mock_mootdx.side_effect = RuntimeError("通达信服务器不可用")
    mock_em_get.return_value = _ajax_response(AJAX_PAYLOAD)

    out = a_stock.get_insider_transactions("600519")

    assert "东方财富" in out
    assert mock_mootdx.called
    # 每个分节都要有
    for section in ("实际控制人", "股东户数变化", "十大股东", "十大流通股东",
                    "高管增减持", "股东增减持"):
        assert section in out, section
    # 值与单位
    assert "贵州省人民政府国有资产监督管理委员会" in out
    assert "296404" in out
    assert "+21.90%" in out
    assert "6.81亿股" in out
    assert "54.50%" in out
    assert "减持 502.14万股" in out  # sdltgd HOLD_NUM_CHANGE 以股为单位
    assert "减持 30.00万股" in out  # 高管 -300000 股
    assert "减持 44.35万股" in out  # 股东增减持本来就是万股，不能再换算


@pytest.mark.unit
@patch("tradingagents.dataflows.a_stock._em_get")
@patch("tradingagents.dataflows.a_stock._eastmoney_datacenter", _fake_datacenter)
@patch("tradingagents.dataflows.a_stock._mootdx_call")
def test_mootdx_text_is_preferred_when_available(mock_mootdx, mock_em_get):
    mock_mootdx.return_value = "【1.股东研究】\n中国贵州茅台酒厂(集团)有限责任公司"

    out = a_stock.get_insider_transactions("600519")

    assert "mootdx F10" in out
    assert "中国贵州茅台酒厂" in out
    mock_em_get.assert_not_called()


@pytest.mark.unit
@patch("tradingagents.dataflows.a_stock._eastmoney_datacenter", _fake_datacenter)
@patch("tradingagents.dataflows.a_stock._em_get")
@patch("tradingagents.dataflows.a_stock._mootdx_call")
def test_empty_mootdx_text_also_falls_back(mock_mootdx, mock_em_get):
    """mootdx 返回空字符串（而不是抛异常）时同样要兜底。"""
    mock_mootdx.return_value = "   "
    mock_em_get.return_value = _ajax_response(AJAX_PAYLOAD)

    out = a_stock.get_insider_transactions("600519")

    assert "东方财富" in out
    assert "十大股东" in out


@pytest.mark.unit
@patch("tradingagents.dataflows.a_stock._eastmoney_datacenter", lambda *a, **k: [])
@patch("tradingagents.dataflows.a_stock._em_get")
@patch("tradingagents.dataflows.a_stock._mootdx_call")
def test_all_sections_missing_reports_no_data(mock_mootdx, mock_em_get):
    mock_mootdx.side_effect = RuntimeError("down")
    mock_em_get.return_value = _ajax_response({})

    out = a_stock.get_insider_transactions("600519")

    assert "No insider/shareholder data found" in out


@pytest.mark.unit
@patch("tradingagents.dataflows.a_stock._em_get")
@patch("tradingagents.dataflows.a_stock._mootdx_call")
def test_fallback_failure_is_reported_not_raised(mock_mootdx, mock_em_get):
    mock_mootdx.side_effect = RuntimeError("down")
    mock_em_get.side_effect = RuntimeError("proxy exploded")

    out = a_stock.get_insider_transactions("600519")

    assert "Error retrieving insider/shareholder data" in out


def _section(out, title):
    """取某个「## 标题」到下一节之间的文字。"""
    return out.split(f"## {title}", 1)[1].split("\n## ", 1)[0]


def _fallback_output(ajax=None, exec_rows=(), holder_rows=()):
    def datacenter(report_name, **kwargs):
        if report_name == "RPT_EXECUTIVE_HOLD_CHANGE":
            return list(exec_rows)[: kwargs["page_size"]]
        if report_name == "RPT_SHARE_HOLDER_INCREASE":
            return list(holder_rows)[: kwargs["page_size"]]
        return []

    with patch.object(a_stock, "_mootdx_call", side_effect=RuntimeError("down")), \
            patch.object(a_stock, "_em_get", return_value=_ajax_response(ajax or {})), \
            patch.object(a_stock, "_eastmoney_datacenter", datacenter):
        return a_stock.get_insider_transactions("600519")


@pytest.mark.unit
@pytest.mark.parametrize("raw, expected", [
    ("不变", "不变"),
    ("新进", "新进"),
    ("-455206", "减持 45.52万股（-8.15%）"),  # 东财实际给的是字符串数字
    (None, "N/A"),
])
def test_top_holder_change_keeps_text_values(raw, expected):
    """十大股东的变动列多数是「不变」「新进」，不能吞成 N/A。"""
    holder = {
        "END_DATE": "2026-06-30 00:00:00",
        "HOLDER_RANK": 1,
        "HOLDER_NAME": "某股东",
        "HOLD_NUM": 681282935,
        "HOLD_NUM_RATIO": 54.5,
        "HOLD_NUM_CHANGE": raw,
        "CHANGE_RATIO": -8.15 if raw == "-455206" else None,
    }

    out = _fallback_output(ajax={"sdgd": [holder]})

    assert f"1 | 某股东 | 6.81亿股 | 54.50% | {expected}" in out.splitlines()


@pytest.mark.unit
def test_periodic_report_totals_are_listed_apart_from_trades():
    """年报行是期间合计，日期是报告期末；和逐笔混排会把同一笔减持数两遍。"""
    out = _fallback_output(exec_rows=[
        _exec_row("2018-12-31", -700, "中(年)报"),
        _exec_row("2018-09-26", -700, "交易所网站"),
        _exec_row("2018-09-20", -900, "临时公告", name="李四", relation="配偶", holder="王五"),
    ])

    trades = _section(out, "高管增减持（按变动日）")
    totals = _section(out, "高管持股变动（定期报告期内合计）")
    assert "2018-09-26 | 万波 |" in trades
    assert "2018-12-31" not in trades
    assert "2018-12-31 | 万波 |" in totals
    assert "2018-09" not in totals
    assert "不要相加" in totals
    for table in (trades, totals):
        assert "非占总股本" in table
    # 公告行可能是累计数，来源要写出来
    assert "可能是一段时间的累计数" in trades
    assert "| 交易所网站" in trades and "| 临时公告" in trades
    # 亲属、持股平台的变动不能记成高管本人的
    assert "2018-09-26 | 万波 | 本人 | N/A |" in trades
    assert "2018-09-20 | 王五 | 李四（配偶） | N/A |" in trades


@pytest.mark.unit
def test_periodic_rows_do_not_crowd_out_trades():
    """年报行再多，逐笔记录也要列得出来；每张表各自最多 10 行。"""
    rows = [_exec_row("2026-06-30", i, "中(年)报") for i in range(1, 61)]
    rows += [_exec_row("2026-01-06", -i, "交易所网站") for i in range(1, 13)]

    out = _fallback_output(exec_rows=rows)

    assert _section(out, "高管增减持（按变动日）").count("2026-01-06 |") == 10
    assert _section(out, "高管持股变动（定期报告期内合计）").count("2026-06-30 |") == 10


@pytest.mark.unit
def test_one_trade_reported_under_several_executives_is_listed_once():
    """持股平台的一笔变动，东财给每位关联高管各记一行；逐行列出会放大好几倍。

    形状取自华仁药业 300110（2026-12-15，6 位高管 6 行）。
    """
    fund = "某股权投资合伙企业(有限合伙)"
    names = ["甲", "乙", "丙", "丁", "戊", "己"]
    rows = [_exec_row("2026-12-15", 4177600, "临时公告", name=n,
                      relation="受控法人" if n == "甲" else "其他关系", holder=fund)
            for n in names]
    # 合并要在截断之前做，否则后面的记录会被同一笔的重复行挤掉
    rows += [_exec_row(f"2026-01-{d:02d}", -d, "交易所网站") for d in range(1, 10)]

    trades = _section(_fallback_output(exec_rows=rows), "高管增减持（按变动日）")

    assert trades.count(fund) == 1
    assert f"{fund} | 甲（受控法人）；乙（其他关系）；" in trades
    assert all(f"{n}（" in trades for n in names)
    assert trades.count("2026-01-") == 9
    assert "只列最近" not in trades


@pytest.mark.unit
def test_two_identical_trades_of_one_person_are_both_kept():
    row = _exec_row("2026-06-01", -1000, "交易所网站")
    pair = [_exec_row("2026-05-01", -500, "交易所网站", name=n, relation="其他关系", holder="某平台")
            for n in ("甲", "乙")]

    trades = _section(_fallback_output(exec_rows=[row, dict(row), *pair, *pair]),
                      "高管增减持（按变动日）")

    assert trades.count("2026-06-01 | 万波 |") == 2
    assert trades.count("2026-05-01 | 某平台 | 甲（其他关系）；乙（其他关系） |") == 2


@pytest.mark.unit
def test_holder_changes_show_trading_period_and_truncation():
    """公告可能比变动晚两年；只列一部分时要说清楚总共多少条。"""
    rows = [
        {**HOLDER_ROWS[0], "NOTICE_DATE": "2026-03-04 00:00:00",
         "START_DATE": "2024-03-08 00:00:00", "END_DATE": "2024-04-08 00:00:00"}
    ] * 12

    out = _fallback_output(holder_rows=rows)
    table = _section(out, "股东增减持")

    assert table.count("2026-03-04 | 2024-03-08 至 2024-04-08 |") == 10
    assert "取到 12 条，只列最近 10 条" in table


@pytest.mark.unit
def test_unnamed_controller_is_not_shown_as_none():
    out = _fallback_output(ajax={"sjkzr": [{"HOLDER_NAME": None}]})

    assert "- 东财未提供" in out
    assert "None" not in out


# ---- 接口报错 ≠ 没有数据 ----

_EMPTY = {"success": False, "code": 9201, "message": "返回数据为空", "result": None}
_BROKEN = {"success": False, "code": 9501, "message": "报表配置不存在", "result": None}


def _ok(rows):
    return {"success": True, "code": 0, "message": "ok", "result": {"data": rows}}


def _run_with(f10, executives, holders):
    """每个接口各给一个返回；给异常就抛出。走真实的 ``_eastmoney_datacenter``。"""
    def em_get(url, params=None, **kwargs):
        reply = {
            None: f10,
            "RPT_EXECUTIVE_HOLD_CHANGE": executives,
            "RPT_SHARE_HOLDER_INCREASE": holders,
        }[params.get("reportName")]
        if isinstance(reply, Exception):
            raise reply
        return _ajax_response(reply)

    with patch.object(a_stock, "_mootdx_call", side_effect=RuntimeError("down")), \
            patch.object(a_stock, "_em_get", side_effect=em_get):
        return a_stock.get_insider_transactions("600519")


@pytest.mark.unit
@pytest.mark.parametrize("failure", [_BROKEN, TimeoutError("read timed out [x]")])
@pytest.mark.parametrize("broken, marker, kept", [
    (0, "实际控制人、股东户数、十大股东、十大流通股东", ("高管增减持（按变动日）", "股东增减持\n公告日")),
    (1, "高管增减持", ("十大股东（", "股东增减持\n公告日")),
    (2, "股东增减持", ("十大股东（", "高管增减持（按变动日）")),
])
def test_one_failed_request_keeps_the_rest_and_is_flagged(failure, broken, marker, kept):
    replies = [AJAX_PAYLOAD, _ok(EXEC_ROWS), _ok(HOLDER_ROWS)]
    if broken == 0 and isinstance(failure, dict):
        failure = {"status": -1, "message": "股票代码不合法"}  # F10 报错的样子
    replies[broken] = failure

    out = _run_with(*replies)

    assert f"[数据缺失: {marker}，" in out
    assert out.count("[数据缺失:") == 1
    for section in kept:
        assert f"## {section}" in out
    issue = missing_data._diagnose_result(out)
    assert issue["severity"] == "partial"
    assert len(issue["missing_items"]) == 1 and marker in issue["missing_items"][0]


@pytest.mark.unit
def test_empty_reply_is_not_reported_as_missing():
    out = _run_with(AJAX_PAYLOAD, _EMPTY, _EMPTY)

    assert "十大股东" in out
    assert "数据缺失" not in out


@pytest.mark.unit
def test_nothing_retrieved_with_a_failure_is_an_error_not_no_data():
    assert "No insider/shareholder data found" in _run_with({}, _EMPTY, _EMPTY)

    out = _run_with({}, _EMPTY, _BROKEN)

    assert out.startswith("Error retrieving insider/shareholder data")
    assert "9501" in out


@pytest.mark.unit
def test_http_error_status_counts_as_a_failure():
    bad = _ajax_response({})
    bad.raise_for_status.side_effect = RuntimeError("502 Bad Gateway")

    with patch.object(a_stock, "_mootdx_call", side_effect=RuntimeError("down")), \
            patch.object(a_stock, "_em_get", return_value=bad):
        out = a_stock.get_insider_transactions("600519")

    assert out.startswith("Error retrieving insider/shareholder data")
    assert out.count("502") == 3


@pytest.mark.unit
def test_datacenter_default_mode_is_unchanged():
    """龙虎榜、解禁仍按原来的约定：报错也返回空列表。"""
    with patch.object(a_stock, "_em_get", return_value=_ajax_response(_BROKEN)):
        assert a_stock._eastmoney_datacenter("RPT_X") == []
        with pytest.raises(RuntimeError, match="9501"):
            a_stock._eastmoney_datacenter("RPT_X", strict=True)
