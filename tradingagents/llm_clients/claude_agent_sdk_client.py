"""Claude Agent SDK provider — route deep-thinking nodes through a personal
Claude Pro/Max subscription instead of the pay-per-token Anthropic API.

Personal use only. The Claude Agent SDK / ``claude -p`` consume the logged-in
user's subscription quota (obtained via ``claude setup-token`` →
``CLAUDE_CODE_OAUTH_TOKEN``). Publishing this as a product that routes *other*
users' subscription credentials requires Anthropic approval — out of scope.

Packaged as the optional ``[agentsdk]`` extra: it pulls a CLI-backed
dependency chain (claude-agent-sdk → mcp → httpx2) that most users do not
need. Verified 2026-07-31 that this does **not** clash with mootdx's
``httpx<0.26`` pin — mcp moved to ``httpx2`` — so unlike the ``[google]``
extra removed in #87, ``uv lock`` resolves cleanly with it declared.
The import below is guarded so the base install never breaks; the error
surfaces only when this provider is actually selected.

Scope: originally the ``deep_thinking_llm`` nodes (Research Manager / Portfolio
Manager) which call ``.invoke(str)`` / ``.with_structured_output`` directly.
``bind_tools`` is now also supported for the tool-using analysts: their
LangChain tools are bridged to Agent SDK in-process MCP tools and the SDK runs
the ReAct loop internally, returning a final report (no tool_calls) so
LangGraph treats the analyst as done. On failure/quota the fallback provider's
``bind_tools`` rejoins LangGraph's normal external ToolNode loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from contextvars import copy_context
from typing import Any, Optional

from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable

from tradingagents.dataflows.analysis_date import CUTOFF_ARGS, clamp_tool_args

from .base_client import BaseLLMClient

logger = logging.getLogger(__name__)

OAUTH_ENV = "CLAUDE_CODE_OAUTH_TOKEN"

# Tool-loop knobs. When the deep-thinking nodes call plain .invoke there are no
# tools and a single turn suffices; the tool-using analysts need the Agent SDK
# to run a multi-turn agentic loop internally (call tool → read result → …).
_MCP_SERVER_NAME = "astock_tools"
_TOOL_MAX_TURNS = 30           # generous: an analyst may pull ~8 indicators + data
_TOOL_RESULT_CAP = 60_000      # per-tool result char cap (safety, not normally hit)

# 取消生效之后还要给 SDK 多少秒收尾（关子进程 / 跑 finally）。
# 协程内部的 asyncio.wait_for 才是主机制，这个只兜底「SDK 连取消都不理」的情况
# （配了 llm_timeout 时两条调用路径都会用上，见 _run_async）。
_CANCEL_GRACE = 30

try:  # optional dependency — see module docstring
    import claude_agent_sdk as _sdk
    from claude_agent_sdk import (
        ClaudeAgentOptions,
        ClaudeSDKError,
        create_sdk_mcp_server,
        tool as _sdk_tool,
    )
    _IMPORT_ERROR: Optional[Exception] = None
except Exception as exc:  # ImportError or any transitive import failure
    _sdk = None
    ClaudeAgentOptions = None
    create_sdk_mcp_server = None
    _sdk_tool = None

    class _MissingSDKError(Exception):
        """SDK 未安装时 ClaudeSDKError 的占位类型。

        ⚠️ 这里**不能**用 `Exception` 本身占位。`ClaudeSDKError` 会进
        `_FALLBACK_ERRORS`，而那个元组决定"哪些错误可以降级到按 token 计费的
        provider"。一旦它退化成 `Exception`，`isinstance(任何异常, ...)` 恒为真，
        `_AuthError`（订阅凭据失效，刻意排除在外）也会被判成可降级——这条护栏
        存在的全部意义就是不让凭据过期变成悄悄开始计费。

        用独立类型占位后，`except ClaudeSDKError` 一样不会 NameError，而元组永远
        不会变成 catch-all。保护这条护栏的测试也就不再依赖可选依赖是否安装。
        """

    ClaudeSDKError = _MissingSDKError
    _IMPORT_ERROR = exc



_AUTH_MARKERS = (
    "authentication_failed",
    "oauth access token has expired",
    "re-authenticate",
    "invalid api key",
    "please run /login",
)


def _looks_like_auth_failure(message: Any) -> bool:
    """识别订阅凭据失效。覆盖两条路径：
    ① SystemMessage(subtype="api_retry") 带 error="authentication_failed" / status 401
    ② AssistantMessage 的文本里出现 401 / 需重新认证的措辞（model="<synthetic>"）
    """
    data = getattr(message, "data", None)
    if isinstance(data, dict):
        if data.get("error_status") == 401 or data.get("error") == "authentication_failed":
            return True
    # ⚠️ 只在**合成错误消息**上做文本匹配，绝不扫普通助手正文。
    # 工具分析师会把桥接工具的失败原样复述出来——某个行情源自己的 key 失效时，
    # Claude 的正文里就可能出现 "invalid api key"，按正文匹配会把它误判成
    # 订阅凭据失效，进而中止整轮分析且不降级。
    is_synthetic = getattr(message, "model", None) == "<synthetic>"
    err = getattr(message, "error", None)
    if not (is_synthetic or err):
        return False

    blob = ""
    content = getattr(message, "content", None)
    if isinstance(content, list):
        blob = " ".join(
            getattr(b, "text", "") for b in content if getattr(b, "text", "")
        )
    if err:
        blob += f" {err}"
    blob = blob.lower()
    return any(m in blob for m in _AUTH_MARKERS)


def _auth_failure_hint(message: Any) -> str:
    detail = ""
    content = getattr(message, "content", None)
    if isinstance(content, list):
        detail = " ".join(
            getattr(b, "text", "") for b in content if getattr(b, "text", "")
        ).strip()
    if not detail:
        data = getattr(message, "data", None)
        if isinstance(data, dict):
            detail = str(data.get("error") or data.get("error_status") or "")
    return (
        "Claude 订阅凭据失效，无法走订阅额度"
        + (f"（{detail}）" if detail else "")
        + "。已中止而**不是**降级到按 token 计费的 provider——"
        "你启用订阅模式就是为了避免 API 账单，静默降级等于悄悄开始计费。\n"
        "修复：在终端跑 `claude setup-token`（需已登录 Pro/Max 账号），"
        "把输出的 token 设为 CLAUDE_CODE_OAUTH_TOKEN；或直接 `claude` 重新登录。\n"
        "若确实想用按量计费的 Anthropic API，请把 provider 改回 anthropic。"
    )


class _RateLimitHit(Exception):
    """Raised when the subscription hit a rate/quota limit — triggers fallback."""


class _SDKResultError(Exception):
    """Raised when the Agent SDK returns an error ResultMessage — triggers fallback."""


class _SDKTimeout(Exception):
    """订阅调用超过 `llm_timeout` 换算出的预算仍未返回 — triggers fallback.

    订阅主路径**不走 LangChain 客户端**，所以 v0.5.19 给所有 provider 加的
    `timeout` 一点都罩不到它：Agent SDK 拉起 `claude` 子进程后卡住，`async for`
    就一直悬着——进程活着、零输出、永不返回（#100 那个洞在订阅路径上的翻版）。
    """


# Errors that mean "the subscription path could not serve this call" → fall back.
class _AuthError(Exception):
    """订阅凭据失效（OAuth token 过期 / 未登录）。

    ⚠️ **刻意不放进 _FALLBACK_ERRORS**：用户开订阅模式就是为了不产生 API 账单，
    token 一过期就静默降级到按 token 计费的 provider ＝ 悄悄开始烧钱，
    正是启动护栏 F-004 想防的事，只是从启动时挪到了运行中。
    这里直接中止并告诉用户怎么重新登录。
    """


# 认证失败**不在**此列表：只有限流/SDK 故障才降级到付费 provider。
# 超时**在**列表里：它和 _SDKResultError 一样是「订阅这条路没能把这次调用服务掉」，
# 而另一个选项是永远卡住——卡住比降级更糟，且 fallback_spec 为空时照样往外抛。
_FALLBACK_ERRORS = (ClaudeSDKError, _RateLimitHit, _SDKResultError, _SDKTimeout)


# --------------------------------------------------------------------------- #
# prompt/message helpers
# --------------------------------------------------------------------------- #

def _msg_role_content(message: Any):
    """Extract (role, content) from a LangChain BaseMessage / dict / (role, content) 元组。

    ⚠️ 元组这条分支是必须的：`Reflector.reflect_on_final_decision()` 传的就是
    `[("system", ...), ("human", ...)]`。缺了它 getattr 取不到 type/content，
    两条消息双双变成空串，SDK 收到空 prompt 却照常返回内容——**不报错的错答案**。
    quick 节点走订阅时这条路径是活的（记忆反思用 quick_thinking_llm）。
    """
    if isinstance(message, dict):
        return message.get("role"), str(message.get("content", ""))
    if isinstance(message, (tuple, list)) and len(message) == 2:
        role, content = message
        return role, content if isinstance(content, str) else str(content)
    role = getattr(message, "type", None)  # BaseMessage.type: 'system'/'human'/'ai'
    content = getattr(message, "content", "")
    return role, content if isinstance(content, str) else str(content)


def _split_prompt(prompt: Any):
    """Return (system_prompt_or_None, user_text) from whatever the agents pass.

    The deep-thinking agents pass a plain string, but accept PromptValue and
    message lists defensively so this never crashes on an unexpected shape.
    """
    if isinstance(prompt, str):
        return None, prompt

    to_messages = getattr(prompt, "to_messages", None)
    if callable(to_messages):
        messages = to_messages()
    elif isinstance(prompt, (list, tuple)):
        messages = list(prompt)
    else:
        return None, str(prompt)

    system_parts, other_parts = [], []
    for m in messages:
        role, content = _msg_role_content(m)
        if role == "system":
            system_parts.append(content)
        elif role in (None, "human", "user", "ai", "assistant"):
            other_parts.append(content)
        else:
            other_parts.append(f"[{role}] {content}")
    system = "\n".join(p for p in system_parts if p) or None
    return system, "\n".join(p for p in other_parts if p)


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json(text: str) -> str:
    """Best-effort: pull the first {...} block out of a text response."""
    match = _JSON_RE.search(text or "")
    if not match:
        raise ValueError("no JSON object found in Agent SDK text response")
    return match.group(0)


def _run_async(coro, join_timeout: Optional[float] = None):
    """Run an async coroutine to completion from a synchronous caller.

    ``trading_graph`` drives LangGraph synchronously, so normally there is no
    running loop; if a loop is already running we must not disturb it. Either
    way the coroutine gets its own loop on a dedicated thread whenever a
    ``join_timeout`` is configured.

    ``join_timeout`` **不是**主超时机制——主机制是协程内部的
    ``asyncio.wait_for``（见 ``_run_query``）。这里兜底「SDK 连 CancelledError
    都不理」的情况：SDK 若阻塞住自己的事件循环、或取消后的 ``aclose`` 永久挂起，
    ``wait_for`` 根本没机会跑，调用方就被永久挂住。所以**只要配了
    ``join_timeout`` 就一律走工作线程 + 有界 join**，不区分调用方有没有事件
    循环——直接 ``asyncio.run`` 那条路没有任何办法把控制权拿回来。
    ``None`` ⇒ 无限等（没配 ``llm_timeout`` 时的原行为）：此时没有运行中的循环
    就退回直接 ``asyncio.run``，少起一个线程。
    """
    if join_timeout is None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

    box: dict[str, Any] = {}

    def _worker():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # propagate to the calling thread, don't swallow
            box["error"] = exc

    # daemon=True：放弃等待之后这个线程还在跑，非 daemon 会连 Python 进程都退不掉
    # ——把「一次调用挂死」升级成「整个进程永远关不掉」。
    # 带上调用方的上下文：工具靠它知道分析日（见 dataflows/analysis_date.py）。
    thread = threading.Thread(target=copy_context().run, args=(_worker,), daemon=True)
    thread.start()
    thread.join(join_timeout)
    if thread.is_alive():
        raise _SDKTimeout(
            f"Claude Agent SDK 工作线程超过 {join_timeout:g} 秒仍未退出"
            "（取消信号未生效），已放弃等待该线程。"
        )
    if "error" in box:
        raise box["error"]
    return box["value"]


def _positive_timeout(value: Any) -> Optional[float]:
    """把配置里的 ``llm_timeout`` 归一成正的秒数。

    ``None`` / 0 / 负数 / 解析不了的值 ⇒ ``None``（不设超时，即本改动前的原行为）。
    0 和负数必须落到"不设超时"而不是"立刻超时"：``asyncio.wait_for(coro, -1)``
    会当场抛超时，等于把一个手滑的配置变成"这个 provider 一次都跑不通"。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        # bool 是 int 的子类，float(True) == 1.0：把一个开关误配悄悄变成"1 秒超时"，
        # 等于这个 provider 一次都跑不通。布尔值不是秒数，当作没配。
        logger.warning(
            "claude_agent_sdk: llm_timeout=%r 是布尔值而非秒数，本次调用不设超时", value
        )
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        logger.warning(
            "claude_agent_sdk: 无法解析的 llm_timeout=%r，本次调用不设超时", value
        )
        return None
    return seconds if seconds > 0 else None


def _sdk_tools_from_langchain(lc_tools):
    """Wrap LangChain tools as Agent SDK in-process MCP tools.

    The analysts drive tools via LangGraph's external ReAct loop (return
    tool_calls → ToolNode executes → repeat). The Agent SDK instead runs the
    whole loop *internally*, so we register each LangChain tool as an SDK tool
    whose async handler invokes the original tool on a worker thread (the data
    layer is synchronous and hits the network — never block the SDK's loop).
    """
    sdk_tools = []
    for lc in lc_tools:
        schema = (
            lc.args_schema.model_json_schema()
            if getattr(lc, "args_schema", None) is not None
            else {"type": "object", "properties": {}}
        )
        # SDK 先按这份 schema 校验，漏填日期会在进 handler 之前就被打回，补不上分析日
        if "required" in schema:
            schema["required"] = [name for name in schema["required"] if name not in CUTOFF_ARGS]

        @_sdk_tool(lc.name, (lc.description or lc.name)[:1000], schema)
        async def _handler(args, _lc=lc):  # _lc default-arg pins the loop var
            try:
                result = await asyncio.to_thread(_lc.invoke, clamp_tool_args(_lc, dict(args)))
            except Exception as exc:  # tool failure is data for the model, not a crash
                result = f"[tool error] {exc}"
            return {"content": [{"type": "text", "text": str(result)[:_TOOL_RESULT_CAP]}]}

        sdk_tools.append(_handler)
    return sdk_tools


# --------------------------------------------------------------------------- #
# adapters returned to the agents
# --------------------------------------------------------------------------- #

class _StructuredAgentSDK:
    """What ``with_structured_output(schema)`` returns — exposes ``.invoke``."""

    def __init__(self, adapter: "AgentSDKChatModel", schema):
        self._adapter = adapter
        self._schema = schema

    def invoke(self, prompt: Any, *args, **kwargs):
        try:
            return self._adapter._client._invoke_structured(self._schema, prompt)
        except _FALLBACK_ERRORS as exc:
            fallback = self._adapter._get_fallback()
            if fallback is None:
                raise
            logger.warning(
                "claude_agent_sdk: structured call failed (%s); "
                "falling back to provider '%s'",
                exc, self._adapter._fallback_desc(),
            )
            return fallback.with_structured_output(self._schema).invoke(prompt, *args, **kwargs)


class _BoundAgentSDK(Runnable):
    """What ``bind_tools(tools)`` returns — a Runnable so ``prompt | bound`` works.

    ``.invoke`` runs the Agent SDK's internal tool loop on the subscription and
    returns the final report as an ``AIMessage`` with no ``tool_calls``. On a
    subscription failure/quota it defers to the fallback provider, whose
    ``bind_tools`` returns real ``tool_calls`` and so rejoins LangGraph's normal
    external ToolNode loop — no graph change needed either way.
    """

    def __init__(self, adapter: "AgentSDKChatModel", tools):
        self._adapter = adapter
        self._tools = tools

    def invoke(self, input, config=None, **kwargs):
        try:
            return self._adapter._client._invoke_with_tools(self._tools, input)
        except _FALLBACK_ERRORS as exc:
            fallback = self._adapter._get_fallback()
            if fallback is None:
                raise
            logger.warning(
                "claude_agent_sdk: tool invoke failed (%s); "
                "falling back to provider '%s'",
                exc, self._adapter._fallback_desc(),
            )
            return fallback.bind_tools(self._tools).invoke(input, config, **kwargs)


class AgentSDKChatModel:
    """Duck-typed LangChain-compatible chat model backed by the Claude Agent SDK.

    Only the surface the deep-thinking agents use is implemented: ``invoke``,
    ``with_structured_output`` and ``bind_tools`` (the last raises on purpose).
    Cross-provider fallback (F-005) is self-contained here so callers never see
    a subscription quota error.
    """

    def __init__(self, client: "ClaudeAgentSDKClient", fallback_spec: Optional[dict]):
        self._client = client
        self._fallback_spec = fallback_spec or None
        self._fallback_llm = None  # built lazily on first failure

    def _fallback_desc(self) -> str:
        return (self._fallback_spec or {}).get("provider", "none")

    def _get_fallback(self):
        if self._fallback_spec is None:
            return None
        if self._fallback_llm is None:
            from .factory import create_llm_client
            self._fallback_llm = create_llm_client(**self._fallback_spec).get_llm()
        return self._fallback_llm

    def invoke(self, prompt: Any, *args, **kwargs):
        try:
            return self._client._invoke_raw(prompt)
        except _FALLBACK_ERRORS as exc:
            fallback = self._get_fallback()
            if fallback is None:
                raise
            logger.warning(
                "claude_agent_sdk: invoke failed (%s); falling back to provider '%s'",
                exc, self._fallback_desc(),
            )
            return fallback.invoke(prompt, *args, **kwargs)

    def with_structured_output(self, schema, **kwargs):
        return _StructuredAgentSDK(self, schema)

    def bind_tools(self, tools, **kwargs):
        # The tool-using analysts compose `prompt | llm.bind_tools(tools)`, so
        # this must return a Runnable. The Agent SDK runs the tool loop
        # internally and returns a final report (no tool_calls) — LangGraph
        # then treats the analyst as done. On failure/quota, the fallback
        # provider's bind_tools rejoins the normal external ToolNode loop.
        return _BoundAgentSDK(self, list(tools))


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #

class ClaudeAgentSDKClient(BaseLLMClient):
    """LLM client that calls Claude via the Agent SDK on a personal subscription.

    ``fallback_spec`` (``{"provider", "model", "base_url"}``) is injected at
    construction so the adapter can rebuild a fallback LLM internally without
    reaching back into ``trading_graph``.
    """

    def __init__(self, model: str, base_url: Optional[str] = None,
                 fallback_spec: Optional[dict] = None,
                 timeout: Optional[float] = None, **kwargs):
        super().__init__(model, base_url, **kwargs)
        self.fallback_spec = fallback_spec
        # `llm_timeout` 由 trading_graph._resilience_kwargs() 注入，和其它 provider
        # 同一个配置项——订阅主路径不走 LangChain，所以必须在这里自己实现。
        self.timeout = _positive_timeout(timeout)

    def get_llm(self) -> AgentSDKChatModel:
        if _sdk is None:
            raise ImportError(
                "claude-agent-sdk is not installed. Install the optional extra:\n"
                '    pip install -e ".[agentsdk]"\n'
                f"(original import error: {_IMPORT_ERROR})"
            )
        if not os.getenv(OAUTH_ENV):
            # No explicit subscription token — the Agent SDK spawns the `claude`
            # CLI, which inherits the ambient logged-in session (macOS Keychain /
            # ~/.claude credentials). That is the SAME personal subscription path;
            # `claude setup-token` merely pins an explicit, portable token needed
            # on headless/CI boxes with no logged-in CLI. Proceed and let the SDK
            # surface an auth error at call time (F-005 fallback catches it)
            # rather than block a machine that is already logged in.
            logger.info(
                "%s not set — using the ambient logged-in `claude` session "
                "(personal subscription). Run `claude setup-token` to pin an "
                "explicit token for headless use.",
                OAUTH_ENV,
            )
        return AgentSDKChatModel(self, self.fallback_spec)

    def validate_model(self) -> bool:
        # Any Claude model id is accepted; validity is enforced by the SDK/CLI.
        return True

    # -- internal call path -------------------------------------------------- #

    def _build_options(self, system_prompt: Optional[str],
                       output_format: Optional[dict] = None,
                       sdk_tools: Optional[list] = None,
                       tool_names: Optional[list] = None):
        opts: dict[str, Any] = {
            "model": self.model,
            "max_turns": 1,           # approximate a single completion
            # 新闻、公告是外面来的文字，里面可能夹带指令，所以只留桥接的取数工具：
            # `tools=[]` 才是「不给内置工具」（Bash/Read/Write…）；`allowed_tools` 只是免确认名单。
            "tools": [],
            "allowed_tools": [],
            "permission_mode": "dontAsk",   # 不在免确认名单里的一律拒绝
            "extra_args": {"strict-mcp-config": None},   # 不加载本机或账号里配的其他 MCP
            "setting_sources": [],    # don't load filesystem settings/skills/CLAUDE.md
        }
        # ANTHROPIC_API_KEY 优先级高于订阅凭据，子进程看到它就会走按 token 计费的
        # API——恰恰是启用订阅要避免的。这里在**子进程环境**里显式置空，
        # 父进程仍保留该变量，这样 anthropic 才能继续作为撞额度后的降级 provider。
        env: dict[str, str] = {}
        if os.environ.get("ANTHROPIC_API_KEY"):
            env["ANTHROPIC_API_KEY"] = ""
        token = os.environ.get(OAUTH_ENV)
        if token:
            # Pin the explicit subscription token when provided; otherwise let the
            # SDK fall back to the ambient logged-in CLI session (Keychain) —
            # passing an empty token here is unnecessary and only muddies intent.
            env[OAUTH_ENV] = token
        if env:
            opts["env"] = env
        if sdk_tools:
            # Register the bridged analyst tools and let the SDK run the loop
            # internally over multiple turns (only these tools are allowed).
            server = create_sdk_mcp_server(_MCP_SERVER_NAME, "1.0.0", tools=sdk_tools)
            opts["mcp_servers"] = {_MCP_SERVER_NAME: server}
            opts["allowed_tools"] = [
                f"mcp__{_MCP_SERVER_NAME}__{n}" for n in (tool_names or [])
            ]
            opts["max_turns"] = _TOOL_MAX_TURNS
        if system_prompt:
            opts["system_prompt"] = system_prompt
        if output_format is not None:
            opts["output_format"] = output_format
        return ClaudeAgentOptions(**opts)

    def _timeout_for(self, max_turns: int) -> Optional[float]:
        """把 `llm_timeout` 换算成**这一次调用**的整段预算（秒）。

        `llm_timeout` 在别的 provider 那里是**一次模型请求**的超时：分析师的
        ReAct 循环由 LangGraph 在外面驱动，每轮都是一次新的 HTTP 请求、各拿一份
        完整预算。Agent SDK 反过来，把整个工具循环跑在**同一次** `.invoke()` 里，
        最多 `max_turns` 次模型调用，所以整段预算按轮数放大，单位含义才对得上。
        单轮调用（deep / structured 节点，`max_turns=1`）拿到的就是 llm_timeout 本身。

        ⚠️ 别改成"整段固定 llm_timeout"：150 秒套到 30 轮的分析师工具循环上，
        几乎每次都会超时并降级到按 token 计费的 provider——正是启用订阅要避免的事，
        也正是 _AuthError 那条护栏在防的"悄悄开始计费"。
        """
        if self.timeout is None:
            return None
        return self.timeout * max(1, int(max_turns))

    def _run_query(self, prompt: str, options, budget: Optional[float], **query_kwargs):
        """在 `budget` 秒的墙钟预算内跑完一次 SDK 调用（含内部工具循环）。

        两层，缺一不可：
        ① `asyncio.wait_for` 取消查询协程 —— `async for` 就地抬出 CancelledError，
           `_query` 的 finally 关掉 SDK 异步生成器（连同它拉起的 `claude` 子进程）。
        ② `_run_async(join_timeout=...)` 把查询放进 daemon 工作线程并有界 join，
           防 SDK 忽略取消（含阻塞事件循环、aclose 挂死）。配了预算时这层在
           "调用方有没有事件循环"两种情形下都生效（见该函数注释）。
        `budget is None`（没配 llm_timeout）时两层都不启用，行为与本改动前一致。
        """
        async def _guarded():
            coro = self._query(prompt, options, **query_kwargs)
            if budget is None:
                return await coro
            try:
                return await asyncio.wait_for(coro, budget)
            except asyncio.TimeoutError as exc:
                raise _SDKTimeout(
                    f"Claude Agent SDK 调用超过 {budget:g} 秒未返回，已中止。"
                    f"该预算 = llm_timeout({self.timeout:g}s) × 本次允许的模型轮数。"
                    "深度推理或工具循环经常触发就调大 llm_timeout。"
                ) from exc

        return _run_async(
            _guarded(),
            join_timeout=None if budget is None else budget + _CANCEL_GRACE,
        )

    async def _query(self, prompt: str, options, prefer_result: bool = False):
        text_parts: list[str] = []
        result_msg = None
        auth_hint: Optional[str] = None
        stream = _sdk.query(prompt=prompt, options=options)
        try:
            async for message in stream:
                if isinstance(message, _sdk.RateLimitEvent):
                    # RateLimitEvent fires on ANY status change, including
                    # "allowed_warning" (near the limit but STILL SERVING) and
                    # "allowed" (recovered). Only status=="rejected" means THIS call
                    # was actually blocked. Raising on anything else discards a
                    # successful subscription response and silently falls back to
                    # the paid provider — the opposite of this feature's purpose.
                    #
                    # In particular, DO NOT key off overage_status: it is a separate
                    # axis describing whether *overage* (paid usage beyond the plan)
                    # is available. When an org disables overage it reports
                    # overage_status="rejected"/"org_level_disabled" on EVERY event,
                    # including status=="allowed" ones the plan served within
                    # allowance — so keying fallback off it downgraded 100% of
                    # subscription calls to the paid fallback. (regression:
                    # test_query_allowed_with_overage_rejected_does_not_fall_back)
                    info = getattr(message, "rate_limit_info", None)
                    if getattr(info, "status", None) == "rejected":
                        raise _RateLimitHit(str(info))
                    logger.warning(
                        "claude_agent_sdk: rate-limit status=%s (still serving); continuing",
                        getattr(info, "status", None),
                    )
                    continue
                # 认证失败在 SDK 里会被翻译成 "error result: success" 这种毫无信息量的
                # 报错（实测 2026-07-31：OAuth token 过期时 ResultMessage.subtype 仍是
                # "success"、is_error=True，真正的原因只出现在 api_retry 事件和助手文本里）。
                # 在这里正向识别，给出可执行的修复指引。
                if _looks_like_auth_failure(message):
                    # 先跳出再抛：在 async for 内部抛异常会让 SDK 的异步生成器
                    # 处于运行中被关闭的状态，附带一条 "aclose(): asynchronous
                    # generator is already running" 噪音，掩盖真正的原因。
                    auth_hint = _auth_failure_hint(message)
                    break

                if isinstance(message, _sdk.AssistantMessage):
                    for block in message.content:
                        if isinstance(block, _sdk.TextBlock):
                            text_parts.append(block.text)
                elif isinstance(message, _sdk.ResultMessage):
                    result_msg = message
        finally:
            # 显式收尾 SDK 的异步生成器（以及它拉起的 `claude` 子进程）：
            # ① 超时取消时 `async for` 在 __anext__ 上抬出 CancelledError；
            # ② 认证失败是 break 出来的，生成器停在 yield 上还活着。
            # 两种都只会等到事件循环 shutdown_asyncgens 才释放，而线程分支上
            # 那个循环可能已经被我们放弃了——那就真成了泄漏。
            # 此处生成器一定不在运行中，不会触发 "already running" 那条噪音。
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except (Exception, asyncio.CancelledError):  # 收尾失败不掩盖真实原因
                    logger.debug("claude_agent_sdk: 关闭查询生成器失败", exc_info=True)

        if auth_hint:
            raise _AuthError(auth_hint)

        structured = None
        text = "".join(text_parts)
        if result_msg is not None:
            if getattr(result_msg, "is_error", False):
                # 401 也可能只出现在 ResultMessage 上（没有 api_retry 事件、
                # 也没有合成助手文本）。这条必须先于下面的通用分支判：
                # _SDKResultError 在 _FALLBACK_ERRORS 里，漏判就会静默降级到
                # 按 token 计费的 provider——正好违背「不产生 API 账单」的承诺。
                status = getattr(result_msg, "api_error_status", None)
                if status == 401 or str(status) == "401":
                    raise _AuthError(_auth_failure_hint(result_msg))
                raise _SDKResultError(
                    f"stop_reason={getattr(result_msg, 'stop_reason', None)} "
                    f"api_error_status={status}"
                )
            structured = getattr(result_msg, "structured_output", None)
            final = getattr(result_msg, "result", None)
            # In a tool loop the intermediate turns emit reasoning text before
            # each tool call; ResultMessage.result holds the authoritative final
            # answer, so prefer it there. For single-turn calls fall back to it
            # only when no assistant text was streamed.
            if final and (prefer_result or not text):
                text = final
        return text, structured

    def _invoke_raw(self, prompt: Any) -> AIMessage:
        system_prompt, user_text = _split_prompt(prompt)
        options = self._build_options(system_prompt)
        text, _ = self._run_query(user_text, options, self._timeout_for(1))
        return AIMessage(content=text)

    def _invoke_with_tools(self, lc_tools, prompt: Any) -> AIMessage:
        """Run the SDK's internal tool loop over the bridged analyst tools and
        return the final report as an AIMessage (no tool_calls)."""
        system_prompt, user_text = _split_prompt(prompt)
        sdk_tools = _sdk_tools_from_langchain(lc_tools)
        tool_names = [t.name for t in lc_tools]
        options = self._build_options(
            system_prompt, sdk_tools=sdk_tools, tool_names=tool_names
        )
        # 工具循环的预算按 `max_turns` 放大 —— 与 `_build_options` 里设的轮数上限
        # 是**同一个** `_TOOL_MAX_TURNS`，改一处两处一起动。
        text, _ = self._run_query(
            user_text, options, self._timeout_for(_TOOL_MAX_TURNS), prefer_result=True
        )
        return AIMessage(content=text)

    def _invoke_structured(self, schema, prompt: Any):
        system_prompt, user_text = _split_prompt(prompt)
        output_format = {"type": "json_schema", "schema": schema.model_json_schema()}
        options = self._build_options(system_prompt, output_format=output_format)
        text, structured = self._run_query(user_text, options, self._timeout_for(1))
        data = structured if structured is not None else json.loads(_extract_json(text))
        return schema.model_validate(data)
