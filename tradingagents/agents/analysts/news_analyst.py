import json

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from tradingagents.agents.utils.agent_utils import (
    build_instrument_context,
    get_global_news,
    get_language_instruction,
    get_news,
)
from tradingagents.dataflows.missing_data import (
    TOOL_LABELS,
    _ERROR_PREFIX_RE,
    _EXPLICIT_MISSING_RE,
    _FAILURE_PATTERNS,
)


class _NewsToolResults(BaseCallbackHandler):
    def __init__(self):
        self.by_tool: dict[str, list[str]] = {
            get_news.name: [],
            get_global_news.name: [],
        }

    def _add(self, name, output):
        if name not in self.by_tool:
            return
        if isinstance(output, ToolMessage):
            if output.status == "error":
                return
            output = output.content if isinstance(output.content, str) else output.text
            if not isinstance(output, str):
                output = output()

        if isinstance(output, str):
            text = output.strip()
        elif isinstance(output, dict):
            text = json.dumps(output, ensure_ascii=False)
        else:
            return

        evidence = _EXPLICIT_MISSING_RE.sub("", text).strip()
        if not evidence:
            return

        if text.startswith("{"):
            try:
                payload = output if isinstance(output, dict) else json.loads(text)
            except json.JSONDecodeError:
                return
            feed = payload.get("feed")
            available = isinstance(feed, list) and any(
                isinstance(article, dict) and article for article in feed
            )
        elif evidence.startswith("## "):
            # A-stock and Yahoo use level-three headings for the actual articles.
            available = any(
                line.startswith("### ") and line[4:].strip()
                for line in evidence.splitlines()
            )
        else:
            available = not (
                _ERROR_PREFIX_RE.match(evidence)
                or any(pattern.match(evidence) for pattern in _FAILURE_PATTERNS)
            )

        if available:
            self.by_tool[name].append(text)

    def on_tool_end(self, output, *, name, **kwargs):
        # The subscription SDK invokes the bound tools inside its own tool loop.
        self._add(name, output)

    def add_messages(self, messages):
        tools_by_call = {}
        for message in messages:
            if isinstance(message, AIMessage):
                tools_by_call.update(
                    (call["id"], call["name"]) for call in message.tool_calls
                )
            elif isinstance(message, ToolMessage):
                name = message.name or tools_by_call.get(message.tool_call_id)
                self._add(name, message)

    def missing_report(self, ticker, trade_date):
        if all(self.by_tool.values()):
            return None
        heading = "新闻记录（部分来源缺失）" if any(self.by_tool.values()) else "历史新闻不可用"
        sections = [f"## {heading}", f"标的 {ticker}，分析日 {trade_date}。"]
        for name, records in self.by_tool.items():
            if records:
                sections.extend(records)
            else:
                sections.append(f"[数据缺失: {TOOL_LABELS[name]}]")
        return "\n\n".join(sections)


def create_news_analyst(llm):
    def news_analyst_node(state):
        current_date = state["trade_date"]
        ticker = state["company_of_interest"]
        instrument_context = build_instrument_context(ticker)

        news_results = _NewsToolResults()
        tools = [
            tool.model_copy(update={"callbacks": [news_results]})
            for tool in (get_news, get_global_news)
        ]

        system_message = (
            "你是一位专注于 A 股市场的新闻与政策分析师。你的任务是分析近期新闻动态，评估其对目标公司和 A 股市场的影响。"
            "\n\n⚠️ A 股新闻分析框架："
            "\n- **政策敏感度**：A 股是典型的「政策市」，国务院/证监会/央行/发改委的政策发布对市场影响巨大。重点关注：货币政策（降准降息）、产业政策（扶持/限制）、监管政策（IPO 节奏、再融资、减持新规）。"
            "\n- **消息来源权重**：财联社快讯（最快）> 新华财经/证券时报（权威）> 东方财富/同花顺（广泛）。注意区分官方消息与市场传闻。"
            "\n- **行业轮动**：A 股板块轮动特征明显，一个行业利好政策可能带动整个板块，分析时需关注产业链上下游联动。"
            "\n- **事件驱动**：关注财报预告/业绩快报、股东大会决议、重大合同公告、机构调研记录等公司层面事件。"
            "\n\n请使用以下工具："
            "\n- `get_news(ticker, start_date, end_date)`：获取公司相关的个股新闻，ticker 必须使用目标股票的 6 位代码"
            "\n- `get_global_news(curr_date, look_back_days, limit)`：获取宏观经济和市场整体新闻"
            "\n\n撰写全面的新闻分析报告，区分利好/利空/中性消息，评估影响程度和持续时间。报告末尾附 Markdown 表格汇总关键新闻事件及其影响评级。"
            "\n\n📋 必采清单 — 以下数据点必须出现在报告中，无法获取时标注 [数据缺失: xxx]："
            "\n1. 个股新闻条数和时间范围"
            "\n2. 宏观新闻条数和时间范围"
            "\n3. 关键事件时间线（仅列出工具检索到且可核实的事件和日期，不得编造）"
            "\n4. 利好/利空/中性事件分类统计"
            "\n5. 风险事件清单（如有）"
            + get_language_instruction()
        )

        prompt = ChatPromptTemplate.from_messages(
            [
                (
                    "system",
                    "You are a helpful AI assistant, collaborating with other assistants."
                    " Use the provided tools to progress towards answering the question."
                    " If you are unable to fully answer, that's OK; another assistant with different tools"
                    " will help where you left off. Execute what you can to make progress."
                    " If you or any other assistant has the FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** or deliverable,"
                    " prefix your response with FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** so the team knows to stop."
                    " You have access to the following tools: {tool_names}.\n{system_message}"
                    "For your reference, the current date is {current_date}. {instrument_context}",
                ),
                MessagesPlaceholder(variable_name="messages"),
            ]
        )

        prompt = prompt.partial(system_message=system_message)
        prompt = prompt.partial(tool_names=", ".join([tool.name for tool in tools]))
        prompt = prompt.partial(current_date=current_date)
        prompt = prompt.partial(instrument_context=instrument_context)

        chain = prompt | llm.bind_tools(tools)
        result = chain.invoke(state["messages"])

        report = ""

        if not result.tool_calls:
            news_results.add_messages(state["messages"])
            report = news_results.missing_report(ticker, current_date)
            if report is None:
                report = result.content
            else:
                result = AIMessage(content=report, id=result.id)

        return {
            "messages": [result],
            "news_report": report,
        }

    return news_analyst_node
