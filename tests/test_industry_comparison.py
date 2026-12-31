"""行业横向对比：排名必须按涨跌幅排，且领涨、领跌两端都要给到模型。

东财 clist 接口不传 ``fid`` 时不按涨跌幅排序；单页最多 100 条，而行业板块有 400 多个，
所以领跌的一端要从最后一页往前取。
"""

from datetime import date

import pytest

from tradingagents.dataflows import a_stock


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _board(name, change):
    return {"f14": name, "f3": change, "f104": 1, "f105": 2, "f140": "600000"}


def _fake_clist(boards, calls=None, fail_later_pages=False):
    """按东财的规则应答：带 fid=f3 才按涨跌幅排，po=1 降序、po=0 升序，单页最多 100 条。"""

    def fake_get(url, params=None, **kwargs):
        if calls is not None:
            calls.append(dict(params))
        if fail_later_pages and params["pn"] != "1":
            raise RuntimeError("连接被重置")
        rows = list(boards)
        if params.get("fid") == "f3":
            quoted = [b for b in rows if b["f3"] != "-"]
            unquoted = [b for b in rows if b["f3"] == "-"]
            quoted.sort(key=lambda b: b["f3"], reverse=params["po"] == "1")
            rows = quoted + unquoted
        size = min(int(params["pz"]), 100)
        start = (int(params["pn"]) - 1) * size
        return _Resp({"data": {"total": len(boards), "diff": rows[start:start + size]}})

    return fake_get


def _ranked(text):
    """正文里的 [(名次, 行业, 涨跌幅)]。"""
    out = []
    for line in text.splitlines():
        head, _, rest = line.strip().partition(". ")
        if head.isdigit():
            name, change = [part.strip() for part in rest.split("|")[:2]]
            out.append((int(head), name, float(change.rstrip("%"))))
    return out


@pytest.fixture(autouse=True)
def _today_is_the_analysis_date(monkeypatch):
    monkeypatch.setattr(a_stock, "_market_today", lambda: date(2026, 12, 30))


@pytest.fixture
def boards():
    # 300 个行业，原始顺序与涨跌幅无关；涨跌幅 -14.9% ~ +15.0%，各不相同
    changes = [round((i * 7 % 300) / 10 - 14.9, 2) for i in range(300)]
    return [_board(f"行业{i}", change) for i, change in enumerate(changes)]


def test_shows_real_leaders_and_laggards(monkeypatch, boards):
    monkeypatch.setattr(a_stock, "_em_get", _fake_clist(boards))
    text = a_stock.get_industry_comparison("600519", "2026-12-30", top_n=20)

    rows = _ranked(text)
    changes = sorted((b["f3"] for b in boards), reverse=True)
    assert [r[2] for r in rows[:20]] == changes[:20]
    assert [r[2] for r in rows[20:]] == changes[-20:]
    assert [r[0] for r in rows] == [*range(1, 21), *range(281, 301)]
    assert "300 个行业" in text


def test_no_duplicates_when_boards_fewer_than_two_pages(monkeypatch, boards):
    monkeypatch.setattr(a_stock, "_em_get", _fake_clist(boards[:30]))
    rows = _ranked(a_stock.get_industry_comparison("600519", "2026-12-30", top_n=20))

    assert [r[0] for r in rows] == list(range(1, 31))
    assert len({r[1] for r in rows}) == 30


def test_boards_without_quote_are_not_ranked(monkeypatch, boards):
    monkeypatch.setattr(
        a_stock, "_em_get", _fake_clist([_board("无行情", "-"), *boards[:5]])
    )
    text = a_stock.get_industry_comparison("600519", "2026-12-30")

    assert "无行情" not in text
    assert len(_ranked(text)) == 5


def test_unquoted_board_does_not_shift_laggard_ranks(monkeypatch, boards):
    """30 个有效行业 + 1 个无行情行业：名次按有效行业数算，不能跳过第 21 名。"""
    valid = boards[:30]
    monkeypatch.setattr(
        a_stock, "_em_get", _fake_clist([_board("无行情", "-"), *valid])
    )
    text = a_stock.get_industry_comparison("600519", "2026-12-30", top_n=20)

    rows = _ranked(text)
    assert "无行情" not in text
    assert [r[0] for r in rows] == list(range(1, 31))
    assert len({r[1] for r in rows}) == 30
    assert [r[2] for r in rows] == sorted((b["f3"] for b in valid), reverse=True)
    assert "30 个行业" in text


@pytest.mark.parametrize("unquoted", [3, 105])
def test_unquoted_boards_across_pages(monkeypatch, boards, unquoted):
    """总数超过一页时同样如此；105 个无行情会占满最后几页，要继续往前翻。"""
    blanks = [_board(f"无行情{i}", "-") for i in range(unquoted)]
    monkeypatch.setattr(a_stock, "_em_get", _fake_clist([*blanks, *boards]))
    text = a_stock.get_industry_comparison("600519", "2026-12-30", top_n=20)

    rows = _ranked(text)
    changes = sorted((b["f3"] for b in boards), reverse=True)
    assert "无行情" not in text
    assert [r[0] for r in rows] == [*range(1, 21), *range(281, 301)]
    assert [r[2] for r in rows] == changes[:20] + changes[-20:]
    assert "300 个行业" in text


def test_laggards_failure_is_reported_and_leaders_kept(monkeypatch, boards):
    monkeypatch.setattr(a_stock, "_em_get", _fake_clist(boards, fail_later_pages=True))
    text = a_stock.get_industry_comparison("600519", "2026-12-30", top_n=20)

    assert len(_ranked(text)) == 20
    assert "领跌行业查询失败" in text


def test_empty_response(monkeypatch):
    monkeypatch.setattr(a_stock, "_em_get", lambda *a, **k: _Resp({"data": None}))
    assert "行业数据获取为空" in a_stock.get_industry_comparison("600519", "2026-12-30")


def test_historical_date_does_not_get_todays_ranking(monkeypatch, boards):
    """接口只有此刻的涨跌幅；复盘昨天时给出今天的排名就是用了未来数据。"""
    calls = []
    monkeypatch.setattr(a_stock, "_em_get", _fake_clist(boards, calls))
    text = a_stock.get_industry_comparison("600519", "2026-12-29")
    assert "历史分析已略去行业涨跌幅排名" in text
    assert not _ranked(text) and not calls
