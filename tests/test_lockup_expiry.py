"""限售解禁：东财 RPT_LIFT_STAGE 的类型、数量字段改过名，读旧字段会静默得到空值。"""

import re

from tradingagents.dataflows import a_stock

# 真实返回（节选）
ROWS = [
    {   # 688981
        "FREE_DATE": "2027-06-23 00:00:00", "FREE_SHARES_TYPE": "定向增发机构配售股份",
        "ABLE_FREE_SHARES": 54718.2073, "CURRENT_FREE_SHARES": 54718.2073,
        "FREE_RATIO": 0.273509816529, "TOTAL_RATIO": 0.063904337332,
    },
    {   # 002572：整批解除限售，但眼下没有能卖的
        "FREE_DATE": "2026-12-30 00:00:00", "FREE_SHARES_TYPE": "定向增发机构配售股份",
        "ABLE_FREE_SHARES": 5067.7126, "CURRENT_FREE_SHARES": 0, "FREE_RATIO": 0, "TOTAL_RATIO": 0,
    },
    {   # 301578：公告写明解除限售 7533.513 万股，实际可上市流通 4296.92 万股
        "FREE_DATE": "2026-12-28 00:00:00", "FREE_SHARES_TYPE": "首发原股东限售股份",
        "ABLE_FREE_SHARES": 7533.513, "CURRENT_FREE_SHARES": 4296.92,
        "FREE_RATIO": 0.587893813756, "TOTAL_RATIO": 0.406362697234,
    },
]


def _run(monkeypatch, rows):
    """按查询条件里的日期筛，和东财一样。"""
    def fake(report, filter_str="", **_):
        bounds = re.findall(r"FREE_DATE([<>]=)'([\d-]+)'", filter_str)
        return [r for r in rows if all((r["FREE_DATE"][:10] <= day) if op == "<=" else (r["FREE_DATE"][:10] >= day)
                                       for op, day in bounds)]
    monkeypatch.setattr(a_stock, "_eastmoney_datacenter", fake)
    return a_stock.get_lockup_expiry("688981", "2026-12-30", forward_days=200)


def test_released_and_tradable_shares_are_both_shown(monkeypatch):
    history, upcoming = _run(monkeypatch, ROWS).split("## 未来")
    assert "首发原股东限售股份 | 7533.51 万股 | 4296.92 万股 | 58.79% | 40.64%" in history
    assert "定向增发机构配售股份 | 54718.21 万股 | 54718.21 万股 | 27.35% | 6.39%" in upcoming
    assert "定向增发机构配售股份 | 5067.71 万股 | 0.00 万股 | 0.00% | 0.00%" in upcoming


def test_each_batch_is_listed_once_and_the_day_itself_is_upcoming(monkeypatch):
    history, upcoming = _run(monkeypatch, ROWS).split("## 未来")
    assert re.findall(r"^  (\d{4}-\d\d-\d\d)", history, re.M) == ["2026-12-28"]
    assert sorted(re.findall(r"^  (\d{4}-\d\d-\d\d)", upcoming, re.M)) == ["2026-12-30", "2027-06-23"]


def test_missing_values_are_marked_not_blank(monkeypatch):
    text = _run(monkeypatch, [{"FREE_DATE": "2027-06-23 00:00:00", "FREE_RATIO": None}])
    assert "2027-06-23 | N/A | N/A | N/A | N/A | N/A" in text


def test_no_records(monkeypatch):
    text = _run(monkeypatch, [])
    assert "无历史解禁记录" in text
    assert "无待解禁" in text
