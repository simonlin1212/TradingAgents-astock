"""模型填了晚于分析日的日期时，取数一律截到分析日（复盘不许偷看未来）。"""

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from tradingagents.agents.utils.agent_states import AgentState
from tradingagents.dataflows import missing_data
from tradingagents.dataflows.analysis_date import clamp_tool_args, with_analysis_date
from tradingagents.llm_clients import claude_agent_sdk_client as sdk

seen = []


@tool
def prices(symbol: str, start_date: str, end_date: str) -> str:
    """行情"""
    seen.append((start_date, end_date))
    return "ok"


@tool
def hot(curr_date: str = "") -> str:
    """热点"""
    seen.append(curr_date)
    return "ok"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    seen.clear()
    monkeypatch.setattr(missing_data, "_MISSING_DATA_TASKS_FILE", tmp_path / "tasks.json")
    monkeypatch.setattr(missing_data, "_MISSING_DATA_CACHE_DIR", tmp_path / "cache")


@pytest.mark.parametrize("asked, used", [
    ("2026-12-31", "2025-06-13"), ("2026/12/31", "2025-06-13"), ("20261231", "2025-06-13"),
    ("2025-06-13 15:00", "2025-06-13 15:00"), ("2025-06-13", "2025-06-13"), ("2025-06-01", "2025-06-01"),
    ("", "2025-06-13"), (None, "2025-06-13"), ("上周五", "上周五"),
])
def test_cutoff_is_never_later_than_the_analysis_date(asked, used):
    args = {"symbol": "600519", "start_date": "2025-05-01", "end_date": asked}
    assert clamp_tool_args(prices, args, "2025-06-13") == {**args, "end_date": used}
    assert args["end_date"] == asked, "不能改掉原来那份参数"


def test_only_arguments_the_tool_accepts_are_filled():
    assert clamp_tool_args(hot, {}, "2025-06-13") == {"curr_date": "2025-06-13"}
    assert clamp_tool_args(prices, {"end_date": "2025-06-01"}, "2025-06-13") == {"end_date": "2025-06-01"}


def test_without_an_analysis_date_nothing_changes():
    assert clamp_tool_args(hot, {"curr_date": "2026-12-31"}) == {"curr_date": "2026-12-31"}


def _run(name, args):
    graph = StateGraph(AgentState)
    graph.add_node("tools", ToolNode([prices, hot], wrap_tool_call=missing_data.make_tool_call_recorder("market")))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    call = AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "1"}])
    return graph.compile().invoke(
        {"messages": [call], "company_of_interest": "600519", "trade_date": "2025-06-13"}
    )


def test_tool_node_clamps_what_the_model_asked_for():
    out = _run("prices", {"symbol": "600519", "start_date": "2025-05-01", "end_date": "2026-12-31"})
    assert seen == [("2025-05-01", "2025-06-13")]
    assert out["messages"][-1].content == "ok"


def test_tool_node_fills_a_missing_date():
    _run("hot", {})
    assert seen == ["2025-06-13"]


def test_retry_clamps_too(monkeypatch):
    monkeypatch.setattr(missing_data, "_tool_registry", lambda: {"prices": prices})
    monkeypatch.setattr(missing_data, "get_missing_tasks", lambda *a, **k: [{
        "id": "1", "tool_name": "prices", "stage": "market",
        "args": {"symbol": "600519", "start_date": "2025-05-01", "end_date": "2026-12-31"},
    }])
    missing_data.retry_missing_tasks("600519", "2025-06-13")
    assert seen == [("2025-05-01", "2025-06-13")]


@pytest.mark.parametrize("marked", [False, True], ids=["旧版补的", "新版补的"])
def test_output_cached_before_the_cutoff_existed_is_fetched_again(monkeypatch, marked):
    args = {"symbol": "600519", "start_date": "2025-05-01", "end_date": "2026-12-31"}
    key = {"ticker": "600519", "trade_date": "2025-06-13", "stage": "market", "tool_name": "prices", "args": args}
    missing_data.record_tool_result(**key, content="", status="error")
    missing_data.record_tool_result(**key, content="cached", retry_attempt=True)
    if not marked:
        entries = missing_data._load_index()
        for entry in entries:
            entry.pop("output_as_of")
        missing_data._save_index(entries)

    out = _run("prices", args)["messages"][-1].content
    assert (out, seen) == (("cached", []) if marked else ("ok", [("2025-05-01", "2025-06-13")]))


def test_other_vendors_include_the_analysis_day_itself(monkeypatch):
    """雅虎的 end 不含当天；Alpha Vantage 把光秃秃的日期当 00:00。截到分析日后不能把当天也截没了。"""
    from tradingagents.dataflows import alpha_vantage_news, y_finance

    calls = []
    history = lambda **kw: calls.append(kw["end"]) or y_finance.pd.DataFrame()   # noqa: E731
    monkeypatch.setattr(y_finance.yf, "Ticker", lambda s: SimpleNamespace(history=history))
    y_finance.get_YFin_data_online("AAPL", "2025-06-01", "2025-06-13")
    monkeypatch.setattr(alpha_vantage_news, "_make_api_request", lambda fn, params: calls.append(params["time_to"]))
    alpha_vantage_news.get_news("AAPL", "2025-06-01", "2025-06-13")
    alpha_vantage_news.get_global_news("2025-06-13")
    assert calls == ["2025-06-14", "20250613T1559", "20250613T1559"]   # UTC，即北京时间当天 23:59


def test_claude_agent_sdk_schema_lets_the_date_be_filled(monkeypatch):
    schemas = []
    monkeypatch.setattr(sdk, "_sdk_tool", lambda name, desc, schema: schemas.append(schema) or (lambda fn: fn), raising=False)
    sdk._sdk_tools_from_langchain([prices])
    assert schemas[0]["required"] == ["symbol", "start_date"]
    assert "end_date" in schemas[0]["properties"]


@pytest.mark.parametrize("join_timeout", [None, 30], ids=["同一线程", "工作线程"])
def test_claude_agent_sdk_tools_know_the_analysis_date(monkeypatch, join_timeout):
    """SDK 在自己内部循环里调工具，不经过 ToolNode，看不到图状态。"""
    monkeypatch.setattr(
        sdk, "_sdk_tool", lambda *a: lambda fn: SimpleNamespace(handler=fn), raising=False
    )
    [wrapped] = sdk._sdk_tools_from_langchain([prices])
    args = {"symbol": "600519", "start_date": "2025-05-01", "end_date": "2026-12-31"}

    with_analysis_date(lambda state: sdk._run_async(wrapped.handler(args), join_timeout))(
        {"trade_date": "2025-06-13"}
    )
    assert seen == [("2025-05-01", "2025-06-13")]

    sdk._run_async(wrapped.handler(args), join_timeout)
    assert seen[-1] == ("2025-05-01", "2026-12-31"), "节点跑完要还原，不能影响下一次"
