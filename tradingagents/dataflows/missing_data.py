"""Track data tool calls that returned missing or failed data.

The analysis graph can continue even when a vendor endpoint returns an error or
partial result.  This module keeps those gaps visible after the LLM report is
finished, and lets the Web UI retry the exact tool calls later.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from langchain_core.messages import ToolMessage

from tradingagents.default_config import DEFAULT_CONFIG
from tradingagents.dataflows.analysis_date import CUTOFF_ARGS, clamp_tool_args
from tradingagents.dataflows.utils import safe_ticker_component


_MISSING_DATA_TASKS_FILE = Path.home() / ".tradingagents" / "missing_data_tasks.json"
_MISSING_DATA_CACHE_DIR = Path.home() / ".tradingagents" / "missing_data_cache"
_INDEX_LOCK = threading.RLock()
# Keep the parsed index in memory between ToolNode calls.  The cache is
# invalidated after writes and also notices external changes through the file
# stat signature, so a long-running Streamlit process does not repeatedly parse
# the same JSON file while still seeing edits made by another process.
_INDEX_CACHE: dict[Path, tuple[tuple[int, int] | None, list[dict[str, Any]]]] = {}


STAGE_LABELS = {
    "market": ("技术分析", "market_report"),
    "social": ("情绪分析", "sentiment_report"),
    "news": ("新闻舆情", "news_report"),
    "fundamentals": ("基本面", "fundamentals_report"),
    "policy": ("政策分析", "policy_report"),
    "hot_money": ("游资追踪", "hot_money_report"),
    "lockup": ("解禁监控", "lockup_report"),
}

TOOL_LABELS = {
    "get_stock_data": "K线行情",
    "get_indicators": "技术指标",
    "get_fundamentals": "综合基本面",
    "get_balance_sheet": "资产负债表",
    "get_cashflow": "现金流量表",
    "get_income_statement": "利润表",
    "get_news": "个股新闻",
    "get_global_news": "宏观新闻",
    "get_insider_transactions": "股东/内部人交易",
    "get_profit_forecast": "机构一致预期",
    "get_hot_stocks": "热门股题材",
    "get_northbound_flow": "北向资金",
    "get_concept_blocks": "概念板块",
    "get_fund_flow": "个股资金流",
    "get_dragon_tiger_board": "龙虎榜",
    "get_lockup_expiry": "限售解禁",
    "get_industry_comparison": "行业对比",
}

_EXPLICIT_MISSING_RE = re.compile(r"\[数据缺失:\s*([^\]]+?)\s*\]")

_ERROR_PREFIX_RE = re.compile(
    r"^Error\s*(?:[:：]|(?:retrieving|fetching|loading|reading|requesting|"
    r"calling|connecting|getting|accessing)\b)",
    re.IGNORECASE,
)

_FAILURE_PATTERNS = [
    re.compile(r"\bError (?:retrieving|fetching)\b", re.IGNORECASE),
    re.compile(r"^\s*No (?:global )?news found\b", re.IGNORECASE),
    re.compile(r"^\s*Invalid ticker for `get_news`:", re.IGNORECASE),
    re.compile(r"\bNo data found\b", re.IGNORECASE),
    re.compile(r"\bNo data from\b", re.IGNORECASE),
    re.compile(r"\bNo realtime data\b", re.IGNORECASE),
    re.compile(r"\bNo OHLCV data\b", re.IGNORECASE),
    re.compile(r"\bAPI error\b", re.IGNORECASE),
    re.compile(r"查询失败"),
    re.compile(r"获取失败"),
    re.compile(r"获取为空"),
    re.compile(r"工具调用失败"),
    re.compile(r"无法获取"),
]


def _index_transaction(func):
    """Serialize read-modify-write operations from parallel graph nodes."""

    @wraps(func)
    def _locked(*args, **kwargs):
        with _INDEX_LOCK:
            return func(*args, **kwargs)

    return _locked


def _cache_path(task_id: str) -> Path:
    return _MISSING_DATA_CACHE_DIR / f"{task_id}.txt"


def _write_cached_output(task_id: str, content: Any) -> Path:
    path = _cache_path(task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("" if content is None else str(content))
    tmp.replace(path)
    return path


def _read_cached_output(task_id: str) -> str | None:
    path = _cache_path(task_id)
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _index_file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _load_index() -> list[dict[str, Any]]:
    path = _MISSING_DATA_TASKS_FILE
    signature = _index_file_signature(path)
    cached = _INDEX_CACHE.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1]

    if signature is None:
        entries: list[dict[str, Any]] = []
    else:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            data = []

        entries = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                ticker = str(item.get("ticker", "")).strip().upper()
                trade_date = str(item.get("trade_date", "")).strip()
                task_id = str(item.get("id", "")).strip()
                if not ticker or not trade_date or not task_id:
                    continue
                item["ticker"] = ticker
                item["trade_date"] = trade_date
                item["id"] = task_id
                entries.append(item)

    _INDEX_CACHE[path] = (signature, entries)
    return entries


def _save_index(entries: list[dict[str, Any]]) -> None:
    path = _MISSING_DATA_TASKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2, default=str)
    tmp.replace(path)
    # The next read can reuse the just-written in-memory list without parsing
    # the JSON again.  Copy the list so callers cannot mutate the cache behind
    # the index lock.
    _INDEX_CACHE[path] = (_index_file_signature(path), list(entries))


def _normalize_args(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return dict(args)
    return {"value": args}


def _task_id(
    ticker: str,
    trade_date: str,
    stage: str,
    tool_name: str,
    args: dict[str, Any],
) -> str:
    raw = json.dumps(
        {
            "ticker": ticker.upper(),
            "trade_date": trade_date,
            "stage": stage,
            "tool_name": tool_name,
            "args": args,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return "md_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _text_preview(text: str, limit: int = 500) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _diagnose_result(content: Any, *, status: str = "success") -> dict[str, Any] | None:
    text = "" if content is None else str(content)
    markers = sorted({m.strip() for m in _EXPLICIT_MISSING_RE.findall(text) if m.strip()})
    stripped = text.strip()
    # A successful tool may return a news article whose title starts with
    # ``Error``.  Treat that prefix as a failure only for short, structured
    # error responses; actual ToolMessage errors are covered by ``status`` and
    # the more specific patterns below.
    error_prefix = bool(
        stripped
        and len(stripped) <= 200
        and _ERROR_PREFIX_RE.search(stripped)
    )
    failed = (
        status == "error"
        or error_prefix
        or any(pattern.search(text) for pattern in _FAILURE_PATTERNS)
    )

    if not markers and not failed:
        return None

    if not markers:
        markers = ["接口返回失败或空数据"]

    severity = "failed" if failed and not _EXPLICIT_MISSING_RE.search(text) else "partial"
    return {
        "severity": severity,
        "missing_items": markers,
        "message": _text_preview(text) or "工具调用没有返回可用内容",
    }


def _same_run(entry: dict[str, Any], ticker: str, trade_date: str) -> bool:
    return (
        str(entry.get("ticker", "")).upper() == ticker.upper()
        and str(entry.get("trade_date", "")) == trade_date
    )


@_index_transaction
def reset_missing_tasks_for_run(ticker: str, trade_date: str) -> None:
    """Clear prior active tasks when a fresh full analysis starts.

    Resolved retry outputs are preserved so the next full reanalysis can reuse
    the data that was just recovered from flaky endpoints.
    """
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    entries = [
        entry
        for entry in _load_index()
        if not _same_run(entry, ticker, trade_date) or entry.get("status") == "resolved"
    ]
    _save_index(entries)


# 取数口径改过的工具：之前补回来的缓存是按旧口径取的，版本对不上就重新取。
# v0.5.24（#123）起复盘历史日期时 get_fundamentals 不再给实时估值、get_profit_forecast 整段略去，
# 而 v0.5.23 补回来的缓存里还是今天的数。以后再改哪个工具的历史口径，就把它的版本加一。
_TOOL_OUTPUT_RULES = {"get_fundamentals": 2, "get_profit_forecast": 2}


def _output_rule(tool_name: str) -> int:
    return _TOOL_OUTPUT_RULES.get(tool_name, 1)


# A 股市场日（北京时间），和 a_stock._is_historical 判断「是不是复盘历史」用的是同一个。
_MARKET_TZ = timezone(timedelta(hours=8))


def _market_today() -> date:
    return datetime.now(_MARKET_TZ).date()


def _parse_day(value: Any) -> date | None:
    try:
        return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _tool_as_of(args: dict[str, Any], trade_date: str) -> date | None:
    """工具实际看到哪天为止：模型填的截止日截到分析日（见 clamp_tool_args），漏填按分析日。"""
    limit = _parse_day(trade_date)
    if limit is None:
        return None
    asked = [_parse_day(args.get(name)) for name in CUTOFF_ARGS if args.get(name)]
    return min([limit, *(day for day in asked if day is not None)])


def _fetched_day(entry: dict[str, Any]) -> date | None:
    """这份补数是哪个市场日取的。旧版没记，按补数时间换算。"""
    day = _parse_day(entry.get("output_market_day") or "")
    if day is not None:
        return day
    stamp = entry.get("last_retry_at") or entry.get("resolved_at")
    try:
        return datetime.fromtimestamp(float(stamp), _MARKET_TZ).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@_index_transaction
def record_tool_result(
    *,
    ticker: str,
    trade_date: str,
    stage: str,
    tool_name: str,
    args: Any,
    content: Any,
    status: str = "success",
    retry_attempt: bool = False,
) -> dict[str, Any] | None:
    """Record or resolve a missing-data task based on one tool result."""
    ticker = (ticker or "").strip().upper()
    trade_date = (trade_date or "").strip()
    if not ticker or not trade_date or not tool_name:
        return None

    normalized_args = _normalize_args(args)
    task_id = _task_id(ticker, trade_date, stage, tool_name, normalized_args)
    diagnosis = _diagnose_result(content, status=status)
    entries = _load_index()
    now = time.time()

    if diagnosis is None:
        changed = False
        for entry in entries:
            if entry.get("id") != task_id or entry.get("status") != "active":
                continue
            entry["status"] = "resolved"
            entry["resolved_at"] = now
            entry["updated_at"] = now
            entry["last_result_preview"] = _text_preview(str(content))
            if retry_attempt:
                cached_path = _write_cached_output(task_id, content)
                entry["resolved_output_path"] = str(cached_path)
                entry["output_as_of"] = trade_date   # 取数时已截到分析日，见 cached_retry_output
                entry["output_rule"] = _output_rule(tool_name)
                entry["output_market_day"] = _market_today().isoformat()
                entry["resolved_output_chars"] = len("" if content is None else str(content))
                entry["retry_attempts"] = int(entry.get("retry_attempts", 0)) + 1
                entry["last_retry_at"] = now
            changed = True
        if changed:
            _save_index(entries)
        return None

    stage_label, report_key = STAGE_LABELS.get(
        stage, (stage or "未知分析段", "")
    )
    existing = next((entry for entry in entries if entry.get("id") == task_id), None)
    task = existing or {
        "id": task_id,
        "ticker": ticker,
        "trade_date": trade_date,
        "stage": stage,
        "stage_label": stage_label,
        "report_key": report_key,
        "tool_name": tool_name,
        "tool_label": TOOL_LABELS.get(tool_name, tool_name),
        "args": normalized_args,
        "first_seen": now,
        "retry_attempts": 0,
    }

    task.update(
        {
            "status": "active",
            "severity": diagnosis["severity"],
            "missing_items": diagnosis["missing_items"],
            "message": diagnosis["message"],
            "updated_at": now,
            "resolved_at": None,
        }
    )
    if retry_attempt:
        task["retry_attempts"] = int(task.get("retry_attempts", 0)) + 1
        task["last_retry_at"] = now

    if existing is None:
        entries.append(task)

    entries.sort(key=lambda item: float(item.get("updated_at", 0)), reverse=True)
    _save_index(entries)
    return task


@_index_transaction
def cached_retry_output(
    *,
    ticker: str,
    trade_date: str,
    stage: str,
    tool_name: str,
    args: Any,
) -> str | None:
    """Return a successful retry output for the exact tool call, if any."""
    ticker = (ticker or "").strip().upper()
    trade_date = (trade_date or "").strip()
    if not ticker or not trade_date or not tool_name:
        return None

    normalized_args = _normalize_args(args)
    task_id = _task_id(ticker, trade_date, stage, tool_name, normalized_args)
    entries = _load_index()
    for entry in entries:
        if entry.get("id") != task_id or entry.get("status") != "resolved":
            continue
        # 没有这个标记的是旧版补回来的，里面可能有分析日以后的数据，重新取
        if entry.get("output_as_of") != trade_date:
            continue
        if tool_name in _TOOL_OUTPUT_RULES:
            fetched = _fetched_day(entry)
            as_of = _tool_as_of(normalized_args, trade_date)
            if fetched is None or as_of is None:
                continue
            if as_of >= fetched:
                # 补数那天就是分析日，拿到的是那天的实时数：同一个市场日里照用（不管哪一版补的），
                # 过了这天再复盘就按历史口径重新取
                if fetched != _market_today():
                    continue
            elif entry.get("output_rule", 1) != _output_rule(tool_name):
                # 补数时已在复盘历史，按旧口径取的（没有标记的算第 1 版），重新取
                continue
        output = _read_cached_output(task_id)
        if output is not None:
            entry["used_in_reanalysis_at"] = time.time()
            _save_index(entries)
            return output
    return None


def _request_context(stage: str, request: Any) -> tuple[str, str, str, dict[str, Any], str]:
    state = getattr(request, "state", None) or {}
    ticker = str(state.get("company_of_interest", "")).strip().upper()
    trade_date = str(state.get("trade_date", "")).strip()
    tool_call = getattr(request, "tool_call", {}) or {}
    tool_name = str(tool_call.get("name", ""))
    args = tool_call.get("args", {})
    tool_call_id = str(tool_call.get("id", ""))
    return ticker, trade_date, tool_name, _normalize_args(args), tool_call_id


def make_tool_call_recorder(stage: str):
    """Create a ToolNode wrapper that records missing data after execution."""

    def _wrapper(request: Any, execute: Any) -> Any:
        ticker, trade_date, tool_name, args, tool_call_id = _request_context(stage, request)
        cached = (
            cached_retry_output(
                ticker=ticker,
                trade_date=trade_date,
                stage=stage,
                tool_name=tool_name,
                args=args,
            )
            if tool_call_id
            else None
        )
        if cached is not None and tool_call_id:
            return ToolMessage(
                content=cached,
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )

        # 模型填的日期不得晚于分析日；记账仍用原参数，才能对上同一条任务。
        tool_call = getattr(request, "tool_call", None)
        if isinstance(tool_call, dict):
            fixed = clamp_tool_args(getattr(request, "tool", None), tool_call.get("args"), trade_date)
            if fixed != tool_call.get("args"):
                request = request.override(tool_call={**tool_call, "args": fixed})

        response = execute(request)
        try:
            for item in response if isinstance(response, list) else [response]:
                record_tool_result(
                    ticker=ticker,
                    trade_date=trade_date,
                    stage=stage,
                    tool_name=tool_name,
                    args=args,
                    content=getattr(item, "content", ""),
                    status=getattr(item, "status", "success"),
                )
        except Exception:
            # Missing-data bookkeeping must never break the analysis graph.
            pass
        return response

    return _wrapper


@_index_transaction
def get_missing_tasks(
    ticker: str,
    trade_date: str,
    *,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    """Return missing-data tasks for one ticker/date."""
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    tasks = [
        entry
        for entry in _load_index()
        if _same_run(entry, ticker, trade_date)
        and (not active_only or entry.get("status") == "active")
    ]
    tasks.sort(key=lambda item: (str(item.get("stage", "")), str(item.get("tool_name", ""))))
    return tasks


@_index_transaction
def mark_resolved_tasks_consumed(ticker: str, trade_date: str) -> None:
    """Archive resolved retry outputs after a fresh full analysis completes."""
    ticker = ticker.strip().upper()
    trade_date = trade_date.strip()
    entries = _load_index()
    changed = False
    now = time.time()

    for entry in entries:
        if (
            not _same_run(entry, ticker, trade_date)
            or entry.get("status") != "resolved"
            or not entry.get("used_in_reanalysis_at")
        ):
            continue
        entry["status"] = "consumed"
        entry["consumed_at"] = now
        cache_path = entry.get("resolved_output_path")
        if cache_path:
            try:
                Path(cache_path).unlink(missing_ok=True)
            except OSError:
                pass
        changed = True

    if changed:
        _save_index(entries)


def attach_missing_data_snapshot(
    final_state: dict[str, Any],
    ticker: str,
    trade_date: str,
    *,
    requires_reanalysis: bool = False,
) -> dict[str, Any]:
    """Attach the current active missing-data snapshot to a final state."""
    tasks = get_missing_tasks(ticker, trade_date, active_only=True)
    final_state["missing_data_tasks"] = tasks
    final_state["missing_data_complete"] = len(tasks) == 0
    final_state["missing_data_requires_reanalysis"] = bool(requires_reanalysis)
    final_state["missing_data_updated_at"] = time.time()
    return final_state


def analysis_log_path(ticker: str, trade_date: str) -> Path:
    safe_ticker = safe_ticker_component(ticker)
    return (
        Path(DEFAULT_CONFIG["results_dir"])
        / safe_ticker
        / "TradingAgentsStrategy_logs"
        / f"full_states_log_{trade_date}.json"
    )


def sync_missing_snapshot_to_analysis_log(
    ticker: str,
    trade_date: str,
    *,
    requires_reanalysis: bool | None = None,
) -> None:
    """Update an already-saved report JSON with the latest missing-data snapshot."""
    path = analysis_log_path(ticker, trade_date)
    if not path.exists():
        return

    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError):
        return

    if requires_reanalysis is None:
        requires_reanalysis = bool(state.get("missing_data_requires_reanalysis", False))
    attach_missing_data_snapshot(
        state,
        ticker,
        trade_date,
        requires_reanalysis=bool(requires_reanalysis),
    )
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=4, default=str)
    tmp.replace(path)


def _tool_registry() -> dict[str, Any]:
    from tradingagents.agents.utils.agent_utils import (
        get_balance_sheet,
        get_cashflow,
        get_concept_blocks,
        get_dragon_tiger_board,
        get_fund_flow,
        get_fundamentals,
        get_global_news,
        get_hot_stocks,
        get_income_statement,
        get_indicators,
        get_industry_comparison,
        get_insider_transactions,
        get_lockup_expiry,
        get_news,
        get_northbound_flow,
        get_profit_forecast,
        get_stock_data,
    )

    tools = [
        get_stock_data,
        get_indicators,
        get_fundamentals,
        get_balance_sheet,
        get_cashflow,
        get_income_statement,
        get_news,
        get_global_news,
        get_insider_transactions,
        get_profit_forecast,
        get_hot_stocks,
        get_northbound_flow,
        get_concept_blocks,
        get_fund_flow,
        get_dragon_tiger_board,
        get_lockup_expiry,
        get_industry_comparison,
    ]
    return {tool.name: tool for tool in tools}


def retry_missing_tasks(
    ticker: str,
    trade_date: str,
    *,
    task_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Retry active missing-data tool calls.

    Returns a summary with resolved/unresolved task records.  The analysis report
    itself is not mutated here; if all missing tasks resolve, the Web UI can kick
    off a fresh full analysis so downstream decisions are regenerated from the
    now-complete data.
    """
    selected = set(task_ids or [])
    tasks = [
        task
        for task in get_missing_tasks(ticker, trade_date, active_only=True)
        if not selected or task["id"] in selected
    ]

    registry = _tool_registry()
    resolved: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []

    for task in tasks:
        tool = registry.get(task.get("tool_name"))
        if tool is None:
            task["message"] = f"找不到工具: {task.get('tool_name')}"
            unresolved.append(task)
            continue

        try:
            output = tool.invoke(clamp_tool_args(tool, task.get("args") or {}, trade_date))
            new_task = record_tool_result(
                ticker=ticker,
                trade_date=trade_date,
                stage=str(task.get("stage", "")),
                tool_name=str(task.get("tool_name", "")),
                args=task.get("args") or {},
                content=output,
                status="success",
                retry_attempt=True,
            )
            if new_task is None:
                resolved.append({**task, "last_result_preview": _text_preview(str(output))})
            else:
                unresolved.append(new_task)
        except Exception as exc:
            new_task = record_tool_result(
                ticker=ticker,
                trade_date=trade_date,
                stage=str(task.get("stage", "")),
                tool_name=str(task.get("tool_name", "")),
                args=task.get("args") or {},
                content=f"{type(exc).__name__}: {exc}",
                status="error",
                retry_attempt=True,
            )
            unresolved.append(new_task or task)

    remaining = get_missing_tasks(ticker, trade_date, active_only=True)
    sync_missing_snapshot_to_analysis_log(
        ticker,
        trade_date,
        requires_reanalysis=True if resolved else None,
    )
    return {
        "attempted": len(tasks),
        "resolved": resolved,
        "unresolved": unresolved,
        "remaining": remaining,
        "remaining_count": len(remaining),
        "resolved_count": len(resolved),
    }
