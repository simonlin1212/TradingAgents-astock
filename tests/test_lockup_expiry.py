"""限售解禁：东财 RPT_LIFT_STAGE 的类型、数量字段改过名，读旧字段会静默得到空值。"""

from tradingagents.dataflows import a_stock

# 688981 的真实返回（节选）
ROW = {
    "FREE_DATE": "2027-06-23 00:00:00",
    "FREE_SHARES_TYPE": "定向增发机构配售股份",
    "CURRENT_FREE_SHARES": 54718.2073,
    "FREE_RATIO": 0.273509816529,
    "TOTAL_RATIO": 0.063904337332,
}


def _run(monkeypatch, rows):
    monkeypatch.setattr(a_stock, "_eastmoney_datacenter", lambda *a, **k: rows)
    return a_stock.get_lockup_expiry("688981", "2026-12-30", forward_days=200)


def test_type_quantity_and_ratios_with_units(monkeypatch):
    history, upcoming = _run(monkeypatch, [ROW]).split("## 未来")
    for section in (history, upcoming):
        assert "2027-06-23" in section
        assert "定向增发机构配售股份" in section
        assert "54718.21 万股" in section
        assert "27.35%" in section
        assert "6.39%" in section


def test_missing_values_are_marked_not_blank(monkeypatch):
    text = _run(monkeypatch, [{"FREE_DATE": "2027-06-23 00:00:00", "FREE_RATIO": None}])
    assert "2027-06-23 | N/A | N/A | N/A | N/A" in text


def test_no_records(monkeypatch):
    text = _run(monkeypatch, [])
    assert "无历史解禁记录" in text
    assert "无待解禁" in text
