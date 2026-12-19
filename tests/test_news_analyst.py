"""Offline regressions for news reports without retrieved evidence (#124)."""

import json
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from tradingagents.agents.analysts.news_analyst import create_news_analyst
from tradingagents.agents.utils import news_data_tools
from tradingagents.agents.researchers.bear_researcher import create_bear_researcher
from tradingagents.agents.researchers.bull_researcher import create_bull_researcher


FABRICATED_EVENTS = ["虚构签约", "虚构获批", "虚构处罚", "虚构停产", "虚构减持"]
FABRICATED_REPORT = "\n".join(
    f"2024-06-{day}: {event}（{'利好' if day < 23 else '利空'}）"
    for day, event in enumerate(FABRICATED_EVENTS, 21)
)
STOCK_NEWS = "## 个股新闻\n### 2024-06-27 公司发布股东大会决议 (source: 测试来源)"
GLOBAL_NEWS = "## 宏观新闻\n### 2024-06-28 公开市场操作公告 (source: 测试来源)"
NEWS_FEED = {
    "items": "1",
    "feed": [{"title": "公司回应无法获取新订单", "time_published": "20240627T093000"}],
}
EMPTY_FEED = {"items": "0", "feed": []}



def _tool_message(name, content, **kwargs):
    return ToolMessage(name=name, content=content, tool_call_id=name, **kwargs)


def _run_analyst(messages, result=None, invoke_tools=None):
    if result is None:
        result = AIMessage(
            content=FABRICATED_REPORT,
            id="news-result",
            additional_kwargs={"reasoning_content": FABRICATED_REPORT},
        )
    captured = {}

    def bind_tools(tools):
        def respond(prompt):
            captured["prompt"] = prompt.to_messages()
            if invoke_tools is not None:
                invoke_tools(tools)
            return result

        return RunnableLambda(respond)

    llm = MagicMock()
    llm.bind_tools.side_effect = bind_tools
    state = {
        "company_of_interest": "600519",
        "trade_date": "2024-06-28",
        "messages": [HumanMessage(content="分析新闻"), *messages],
    }
    return create_news_analyst(llm)(state), captured, result


@pytest.mark.parametrize("messages", [
    [
        _tool_message("get_news", "No news found for A-stock '600519'"),
        _tool_message("get_global_news", "No global news found for 2024-06-28"),
    ],
    [
        _tool_message("get_news", "No news found for A-stock '600519' between 2024-06-21 and 2024-06-28"),
        _tool_message("get_global_news", "No global news found for 2024-06-28"),
    ],
    [
        _tool_message("get_news", [{"type": "text", "text": " \n"}]),
        _tool_message(
            "get_global_news", f"{GLOBAL_NEWS}\n[数据缺失: 摘要]", status="error"
        ),
    ],
    [
        _tool_message("get_news", "[数据缺失: 个股新闻]"),
        _tool_message("get_global_news", "Error fetching global news: timeout"),
    ],
    [_tool_message("get_stock_data", "这不是新闻证据")],
    [],
])
def test_no_news_replaces_report_and_message_before_debate(messages):
    updates, _, result = _run_analyst(messages)
    report = updates["news_report"]

    assert "历史新闻不可用" in report
    assert "2024-06-28" in report
    assert "600519" in report
    assert "[数据缺失: 个股新闻]" in report
    assert "[数据缺失: 宏观新闻]" in report
    assert updates["messages"][0].content == report
    assert updates["messages"][0].id == result.id
    assert not updates["messages"][0].additional_kwargs
    assert not updates["messages"][0].tool_calls
    assert all(event not in str(updates) for event in FABRICATED_EVENTS)

    other, _, _ = _run_analyst(messages, AIMessage(content="另一份无依据的模型正文"))
    assert other["news_report"] == report

    # Capture the actual downstream debate prompts, without invoking a model.
    for factory in (create_bull_researcher, create_bear_researcher):
        llm = MagicMock()
        llm.invoke.return_value = AIMessage(content="记录新闻数据限制")
        factory(llm)({
            **updates,
            "market_report": "",
            "sentiment_report": "",
            "fundamentals_report": "",
            "investment_debate_state": {"count": 0},
        })
        prompt = llm.invoke.call_args.args[0]
        assert report in prompt
        assert all(event not in prompt for event in FABRICATED_EVENTS)


@pytest.mark.parametrize("available,missing,available_label,missing_label,content", [
    ("get_news", "get_global_news", "个股新闻", "宏观新闻", STOCK_NEWS),
    ("get_global_news", "get_news", "宏观新闻", "个股新闻", GLOBAL_NEWS),
])
@pytest.mark.parametrize("missing_content", ["No news found", None])
def test_partial_news_keeps_real_records_and_marks_missing_source(
    available, missing, available_label, missing_label, content, missing_content
):
    messages = [_tool_message(available, content)]
    if missing_content is not None:
        messages.append(_tool_message(missing, missing_content))
    updates, _, _ = _run_analyst(messages)

    assert content in updates["news_report"]
    assert f"[数据缺失: {missing_label}]" in updates["news_report"]
    assert f"[数据缺失: {available_label}]" not in updates["news_report"]
    assert "历史新闻不可用" not in updates["news_report"]
    assert updates["messages"][0].content == updates["news_report"]
    assert all(event not in str(updates) for event in FABRICATED_EVENTS)


def test_successful_news_preserves_normal_report_without_event_minimum():
    result = AIMessage(content="仅有两条已检索事件的分析")
    updates, captured, _ = _run_analyst([
        _tool_message("get_news", STOCK_NEWS),
        _tool_message("get_global_news", GLOBAL_NEWS),
    ], result)

    assert updates == {"news_report": result.content, "messages": [result]}
    assert updates["messages"][0] is result
    system = captured["prompt"][0].content
    assert "至少" not in system
    assert "不得编造" in system


def test_tool_call_round_is_not_replaced_by_missing_report():
    result = AIMessage(content="", tool_calls=[{
        "name": "get_news",
        "args": {"ticker": "600519", "start_date": "2024-06-21", "end_date": "2024-06-28"},
        "id": "news-call",
        "type": "tool_call",
    }])
    updates, _, _ = _run_analyst([], result)

    assert updates == {"news_report": "", "messages": [result]}


def test_successful_retry_is_kept_even_if_other_attempts_are_empty():
    updates, _, _ = _run_analyst([
        AIMessage(content="", tool_calls=[{
            "name": "get_news",
            "args": {"ticker": "600519", "start_date": "2024-06-21", "end_date": "2024-06-28"},
            "id": "successful-news-call",
            "type": "tool_call",
        }]),
        ToolMessage(
            content=[{"type": "text", "text": f"{STOCK_NEWS}\n[数据缺失: 摘要]"}],
            tool_call_id="successful-news-call",
        ),
        _tool_message("get_news", "No news found for A-stock '600519'"),
        _tool_message("get_global_news", "No global news found for 2024-06-28"),
    ])

    assert STOCK_NEWS in updates["news_report"]
    assert "[数据缺失: 宏观新闻]" in updates["news_report"]
    assert "[数据缺失: 个股新闻]" not in updates["news_report"]



@pytest.mark.parametrize("content,available", [
    pytest.param(
        "## China & Global Market News, from 2024-06-21 to 2024-06-28:\n\n"
        "### 公司回应无法获取新订单 (source: 东方财富)",
        True,
        id="article-with-failure-word",
    ),
    pytest.param(
        "## Global Market News, from 2024-06-21 to 2024-06-28:\n\n",
        False,
        id="heading-only",
    ),
    pytest.param(json.dumps(NEWS_FEED, ensure_ascii=False), True, id="json-news"),
    pytest.param(json.dumps(EMPTY_FEED), False, id="empty-json-feed"),
    pytest.param('{"Error Message": "Invalid API request"}', False, id="missing-json-feed"),
])
def test_news_report_checks_vendor_records(content, available):
    updates, _, _ = _run_analyst([_tool_message("get_global_news", content)])
    report = updates["news_report"]

    assert "[数据缺失: 个股新闻]" in report
    if available:
        assert content in report
        assert "[数据缺失: 宏观新闻]" not in report
    else:
        assert "历史新闻不可用" in report
        assert "[数据缺失: 宏观新闻]" in report


@pytest.mark.parametrize("stock,macro,available", [
    (STOCK_NEWS, GLOBAL_NEWS, True),
    pytest.param(NEWS_FEED, GLOBAL_NEWS, True, id="internal-news-feed"),
    pytest.param(EMPTY_FEED, "No global news found", False, id="internal-empty-feed"),
    ("No news found for A-stock '600519'", "No global news found for 2024-06-28", False),
])
def test_internal_news_tool_results_are_checked(monkeypatch, stock, macro, available):
    responses = {"get_news": stock, "get_global_news": macro}
    monkeypatch.setattr(
        news_data_tools, "route_to_vendor", lambda name, *args: responses[name]
    )

    def invoke_tools(tools):
        stock_tool, macro_tool = tools
        assert stock_tool.invoke({
            "ticker": "600519", "start_date": "2024-06-21", "end_date": "2024-06-28"
        }) == stock
        assert macro_tool.invoke({"curr_date": "2024-06-28"}) == macro

    result = AIMessage(content="新闻分析")
    updates, _, _ = _run_analyst([], result, invoke_tools=invoke_tools)

    if available:
        assert updates == {"news_report": result.content, "messages": [result]}
    else:
        assert "历史新闻不可用" in updates["news_report"]
        assert updates["messages"][0].content == updates["news_report"]
