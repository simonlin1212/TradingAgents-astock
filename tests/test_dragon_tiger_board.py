"""龙虎榜：机构净额要算席位的完整买卖额，同一天多个上榜原因不能混在一起。

买入榜、卖出榜的每一行都同时带买入额和卖出额；同一席位两边都上榜时会各出现一次。
"""

import pytest

from tradingagents.dataflows import a_stock

DAY = "2026-12-30 00:00:00"


def _listing(trade_id, reason, day=DAY):
    return {
        "TRADE_ID": trade_id, "TRADE_DATE": day, "EXPLANATION": reason,
        "BILLBOARD_NET_AMT": 1e7, "TURNOVERRATE": 10,
    }


def _seat(buy, sell, trade_id="1", name="机构专用", code="0"):
    return {
        "TRADE_ID": trade_id, "OPERATEDEPT_CODE": code, "OPERATEDEPT_NAME": name,
        "BUY": buy * 1e4, "SELL": sell * 1e4, "NET": (buy - sell) * 1e4,
    }


@pytest.fixture
def board(monkeypatch):
    def run(listings, buys, sells):
        tables = {
            "RPT_DAILYBILLBOARD_DETAILSNEW": listings,
            "RPT_BILLBOARD_DAILYDETAILSBUY": buys,
            "RPT_BILLBOARD_DAILYDETAILSSELL": sells,
        }

        def fake(report_name, **kwargs):
            result = tables[report_name]
            if isinstance(result, Exception):
                raise result
            return result[:kwargs["page_size"]]

        monkeypatch.setattr(a_stock, "_eastmoney_datacenter", fake)
        return a_stock.get_dragon_tiger_board("002212", "2026-12-30")

    return run


def test_institution_net_counts_both_sides_of_every_seat(board):
    # 002212 2026-12-30 的真实机构席位（万元）
    text = board(
        [_listing("1", "日换手率达到20%的前5只证券")],
        [_seat(17442, 1643), _seat(5435, 3903)],
        [_seat(952, 11595)],
    )
    assert "机构买入 23829 万 | 卖出 17141 万 | 净额 6688 万" in text


def test_seat_on_both_lists_is_counted_once(board):
    text = board([_listing("1", "原因")], [_seat(300, 200)], [_seat(300, 200)])
    assert "机构买入 300 万 | 卖出 200 万 | 净额 100 万" in text


def test_identical_seats_on_the_same_list_are_both_counted(board):
    text = board([_listing("1", "原因")], [_seat(300, 0), _seat(300, 0)], [])
    assert "机构买入 600 万 | 卖出 0 万 | 净额 600 万" in text


def test_reasons_on_the_same_day_are_not_mixed(board):
    text = board(
        [_listing(1, "单日涨幅"), _listing(2, "三日累计")],
        [_seat(500, 0, "2"), _seat(100, 0, "1")],
        [_seat(0, 50, "2"), _seat(0, 10, "1")],
    )
    one_day, three_day = text.split("上榜原因：单日涨幅")[1].split("上榜原因：三日累计")
    assert "机构买入 100 万 | 卖出 10 万 | 净额 90 万" in one_day
    assert "机构买入 500 万 | 卖出 50 万 | 净额 450 万" in three_day


def test_only_latest_day_seats_are_listed(board):
    text = board(
        [_listing("2", "最近"), _listing("1", "较早", "2026-12-28 00:00:00")],
        [_seat(100, 0, "2")], [],
    )
    assert "上榜原因：最近" in text
    assert "上榜原因：较早" not in text


def test_seat_failure_is_reported(board):
    text = board([_listing("1", "原因")], RuntimeError("超时"), [])
    assert "席位明细查询失败: 超时" in text


def test_not_listed(board):
    text = board([], [], [])
    assert "未上龙虎榜" in text
    assert "席位" not in text
