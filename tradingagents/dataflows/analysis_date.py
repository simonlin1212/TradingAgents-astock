"""分析日兜底：模型给工具传了晚于分析日的日期时，一律截到分析日。

行情、新闻这些工具的日期是模型自己填的。复盘历史某天时，模型只要把 `end_date` 写成
更晚的日子（或者干脆漏填），分析日之后的 K 线和新闻就会混进报告，而报告里看不出来。
提示词里写着「当前日期」只是请求，这里是保证。
"""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional

import pandas as pd

#: 当前这次分析的分析日。ToolNode 那条路从图状态里拿得到，用不着它；Claude Agent SDK
#: 在自己内部循环里调工具，看不到图状态，靠它知道分析日。
_current: ContextVar[str] = ContextVar("tradingagents_analysis_date", default="")

#: 表示「看到哪天为止」的参数。`start_date` 不用管：晚于分析日时区间自然为空。
CUTOFF_ARGS = ("end_date", "curr_date")


@contextmanager
def analysis_date(trade_date: Any):
    token = _current.set(str(trade_date or "").strip())
    try:
        yield
    finally:
        _current.reset(token)


def with_analysis_date(node):
    """包一层图节点：节点运行期间，分析日取自图状态的 ``trade_date``。"""

    def _node(state):
        with analysis_date(state.get("trade_date")):
            return node(state)

    return _node


def clamp_tool_args(tool: Any, args: Any, trade_date: Optional[str] = None) -> Any:
    """返回截断后的参数（不改原来那份）。``trade_date`` 不给就用当前节点的分析日。

    没有分析日、或日期认不出来时原样返回——格式错误该由工具自己报，不在这里猜。
    """
    limit = pd.to_datetime(trade_date or _current.get(), errors="coerce")
    if not isinstance(args, dict) or pd.isna(limit):
        return args
    limit_text = limit.strftime("%Y-%m-%d")
    accepted = getattr(tool, "args", None) or args
    fixed = dict(args)
    for name in CUTOFF_ARGS:
        if name not in accepted:
            continue
        value = fixed.get(name)
        if value is None or not str(value).strip():
            fixed[name] = limit_text   # 漏填时有的工具会默认取今天
            continue
        asked = pd.to_datetime(str(value), errors="coerce")
        if not pd.isna(asked) and asked.tz_localize(None).normalize() > limit:
            fixed[name] = limit_text
    return fixed
