"""Tests for the mootdx probe fast-fail path.

Two costs are pinned here. Both were measured on a network where every TDX
server answers ``get_security_bars`` with a 2-byte count stub (#90 / #98), so
the probe always ends in "whole table is dead" — the worst case, and the one
users actually hit:

1. ``StdQuotes`` defaults to ``auto_retry=True``, whose backoff is
   ``0.1/0.5/1/2`` seconds. Per server that is ~4.2s instead of ~0.1s — 14
   reachable servers made the probe 59s of 63s. Probe clients must therefore be
   built with ``auto_retry=False`` — and the one that gets selected must have the
   retry switched back on, because it is cached and reused for real data calls.
2. The "whole table is dead" verdict is persisted, so the next process only
   spot-checks a few servers instead of re-running the probe.

The shortcuts must not hide a working server: a probe that merely hit a dropped
connection is tried once more, and a verdict left by an earlier process gives way
as soon as the spot check succeeds (the user may have switched networks).
"""

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from tdxpy.base_socket_client import BaseSocketClient, last_ack_time

from tradingagents.dataflows import a_stock


@pytest.fixture(autouse=True)
def _isolate_mootdx_state(tmp_path, monkeypatch):
    """Never touch the real cache dir, the real mootdx config, or the singleton."""
    state = tmp_path / "mootdx_unavailable.json"
    monkeypatch.setattr(a_stock, "_mootdx_state_path", lambda: str(state))
    monkeypatch.setattr(a_stock, "_mootdx_client", None)
    monkeypatch.setattr(a_stock, "_mootdx_unavailable_until", 0.0)

    @contextmanager
    def _noop_bestip_guard():
        # 真实的 _preserve_mootdx_bestip 会写用户的 mootdx 配置文件
        yield lambda: None

    monkeypatch.setattr(a_stock, "_preserve_mootdx_bestip", _noop_bestip_guard)
    return state


def _write_state(state_path, unavailable_until):
    state_path.write_text(
        json.dumps({"unavailable_until": unavailable_until, "checked_at": time.time()}),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------
# state file helpers
# --------------------------------------------------------------------------


@pytest.mark.unit
def test_load_returns_zero_without_file(_isolate_mootdx_state):
    assert a_stock._load_mootdx_unavailable_until() == 0.0


@pytest.mark.unit
def test_load_returns_future_timestamp(_isolate_mootdx_state):
    until = time.time() + 120
    _write_state(_isolate_mootdx_state, until)

    assert a_stock._load_mootdx_unavailable_until() == pytest.approx(until)


@pytest.mark.unit
def test_load_ignores_expired_timestamp(_isolate_mootdx_state):
    _write_state(_isolate_mootdx_state, time.time() - 1)

    assert a_stock._load_mootdx_unavailable_until() == 0.0


@pytest.mark.unit
def test_load_ignores_corrupt_file(_isolate_mootdx_state):
    _isolate_mootdx_state.write_text("not json at all", encoding="utf-8")

    assert a_stock._load_mootdx_unavailable_until() == 0.0


@pytest.mark.unit
def test_clear_removes_state_file(_isolate_mootdx_state):
    _write_state(_isolate_mootdx_state, time.time() + 120)

    a_stock._clear_mootdx_unavailable_state()

    assert not _isolate_mootdx_state.exists()


@pytest.mark.unit
def test_clear_is_silent_when_no_state_file(_isolate_mootdx_state):
    a_stock._clear_mootdx_unavailable_state()  # must not raise


# --------------------------------------------------------------------------
# fail-fast behaviour
# --------------------------------------------------------------------------


@pytest.mark.unit
def test_load_caps_old_verdict_by_the_current_setting(_isolate_mootdx_state, monkeypatch):
    """按旧设置写下的长结论，要跟着调小后的设置一起失效。"""
    now = time.time()
    _isolate_mootdx_state.write_text(
        json.dumps({"unavailable_until": now + 86400, "checked_at": now - 100}),
        encoding="utf-8",
    )

    monkeypatch.setattr(a_stock, "_MOOTDX_RETRY_AFTER_S", 300.0)
    assert a_stock._load_mootdx_unavailable_until() == pytest.approx(now + 200)

    monkeypatch.setattr(a_stock, "_MOOTDX_RETRY_AFTER_S", 0.0)
    assert a_stock._load_mootdx_unavailable_until() == 0.0


@pytest.mark.unit
def test_load_ignores_verdict_from_the_future(_isolate_mootdx_state):
    """系统时间往回调过的话，这条记录什么时候到期已经算不准了。"""
    now = time.time()
    _isolate_mootdx_state.write_text(
        json.dumps({"unavailable_until": now + 7500, "checked_at": now + 7200}),
        encoding="utf-8",
    )

    assert a_stock._load_mootdx_unavailable_until() == 0.0


@pytest.mark.unit
def test_persisted_verdict_skips_the_whole_probe(_isolate_mootdx_state, monkeypatch):
    """有未过期的落盘结论、抽查也不通时，不再走整张候选表。"""
    _write_state(_isolate_mootdx_state, time.time() + 120)

    def _boom(*args, **kwargs):  # pragma: no cover - 被调用就说明没走快速失败
        raise AssertionError("整表探测不该被触发")

    checked = []

    def _unreachable(servers, **kw):
        checked.append(list(servers))
        return []

    monkeypatch.setattr(a_stock, "_candidate_tdx_servers", _boom)
    monkeypatch.setattr(a_stock, "_reachable_tdx_servers", _unreachable)

    with pytest.raises(RuntimeError, match="上一个进程.*TRADINGAGENTS_MOOTDX_RETRY_AFTER_S=0"):
        a_stock._get_mootdx_client()
    # 同一进程里的第二次连抽查都不做
    with pytest.raises(RuntimeError, match="不再重试"):
        a_stock._get_mootdx_client()

    assert checked == [a_stock._TDX_SERVERS[:3]]


@pytest.mark.unit
def test_persisted_verdict_gives_way_when_the_network_works_again(
    _isolate_mootdx_state, monkeypatch
):
    """换到能用的网络再启动，旧结论不能继续挡着。"""
    _write_state(_isolate_mootdx_state, time.time() + 120)
    monkeypatch.setattr(
        a_stock, "_reachable_tdx_servers", lambda servers, **kw: list(servers)
    )
    monkeypatch.setattr(a_stock, "_tdx_client_works", lambda client: True)

    with patch("mootdx.quotes.Quotes.factory") as factory:
        factory.return_value = MagicMock()
        assert a_stock._get_mootdx_client() is factory.return_value

    assert factory.call_args.kwargs["server"] == a_stock._TDX_SERVERS[0]
    assert not _isolate_mootdx_state.exists()


@pytest.mark.unit
@pytest.mark.parametrize("reachable", [[("1.2.3.4", 7709)], []], ids=["逐台", "裸factory"])
@pytest.mark.parametrize("fails_at", ["握手", "取数"])
def test_one_dropped_connection_does_not_condemn_the_only_server(
    _isolate_mootdx_state, monkeypatch, reachable, fails_at
):
    """唯一可用的服务器在探测那一下断线，要再试一次，不能直接落盘"整表不可用"。"""
    monkeypatch.setattr(a_stock, "_candidate_tdx_servers", lambda: [])
    monkeypatch.setattr(a_stock, "_reachable_tdx_servers", lambda servers, **kw: reachable)
    attempts = []

    def _factory(**kw):
        attempts.append(kw)
        if len(attempts) == 1 and fails_at == "握手":
            raise ConnectionResetError("reset")
        return MagicMock()

    monkeypatch.setattr(
        a_stock, "_tdx_client_works",
        lambda client: not (len(attempts) == 1 and fails_at == "取数"),
    )

    with patch("mootdx.quotes.Quotes.factory", side_effect=_factory):
        assert a_stock._get_mootdx_client() is not None

    assert len(attempts) == 2
    assert not _isolate_mootdx_state.exists()


@pytest.mark.unit
def test_unresponsive_server_is_not_tried_twice(_isolate_mootdx_state, monkeypatch):
    """等到超时才失败的服务器不补试，否则一台就要多等一遍超时。"""
    monkeypatch.setattr(a_stock, "_candidate_tdx_servers", lambda: [])
    monkeypatch.setattr(
        a_stock, "_reachable_tdx_servers", lambda servers, **kw: [("1.2.3.4", 7709)]
    )
    monkeypatch.setattr(a_stock, "_TDX_FAST_FAIL_S", 0.01)
    tried = []

    def _slow_failure(**kw):
        tried.append(kw.get("server"))
        time.sleep(0.02)
        raise TimeoutError("timed out")

    with patch("mootdx.quotes.Quotes.factory", side_effect=_slow_failure):
        with pytest.raises(RuntimeError):
            a_stock._get_mootdx_client()

    assert tried == [("1.2.3.4", 7709), None]


@pytest.mark.unit
def test_probe_clients_disable_mootdx_auto_retry(_isolate_mootdx_state, monkeypatch):
    """探测用的每个 client 都必须带 auto_retry=False，否则每台白等 3.6s。"""
    monkeypatch.setattr(a_stock, "_candidate_tdx_servers", lambda: [("1.2.3.4", 7709)])
    monkeypatch.setattr(
        a_stock, "_reachable_tdx_servers", lambda servers, **kw: list(servers)
    )

    with patch("mootdx.quotes.Quotes.factory") as factory:
        factory.return_value = MagicMock()
        with pytest.raises(RuntimeError):
            a_stock._get_mootdx_client()

    assert factory.call_count >= 2  # 逐台探测 + 裸 factory 兜底
    for call in factory.call_args_list:
        assert call.kwargs.get("auto_retry") is False, call


@pytest.mark.unit
def test_all_servers_dead_persists_the_verdict(_isolate_mootdx_state, monkeypatch):
    monkeypatch.setattr(a_stock, "_candidate_tdx_servers", lambda: [("1.2.3.4", 7709)])
    monkeypatch.setattr(
        a_stock, "_reachable_tdx_servers", lambda servers, **kw: list(servers)
    )

    with patch("mootdx.quotes.Quotes.factory", side_effect=OSError("reset")):
        with pytest.raises(RuntimeError, match="mootdx 通达信服务器不可用"):
            a_stock._get_mootdx_client()

    assert _isolate_mootdx_state.exists()
    saved = json.loads(_isolate_mootdx_state.read_text(encoding="utf-8"))
    assert saved["unavailable_until"] > time.time()
    assert saved["unavailable_until"] <= time.time() + a_stock._MOOTDX_RETRY_AFTER_S


@pytest.mark.unit
def test_selecting_a_server_clears_the_persisted_verdict(
    _isolate_mootdx_state, monkeypatch
):
    """选到可用服务器后要清掉落盘结论，别让旧结论压住已经恢复的网络。"""
    _write_state(_isolate_mootdx_state, time.time() - 1)  # 已过期
    monkeypatch.setattr(a_stock, "_candidate_tdx_servers", lambda: [("1.2.3.4", 7709)])
    monkeypatch.setattr(
        a_stock, "_reachable_tdx_servers", lambda servers, **kw: list(servers)
    )
    monkeypatch.setattr(a_stock, "_tdx_client_works", lambda client: True)

    with patch("mootdx.quotes.Quotes.factory") as factory:
        factory.return_value = MagicMock()
        client = a_stock._get_mootdx_client()

    assert client is not None
    assert not _isolate_mootdx_state.exists()


class _FlakyTdxApi(BaseSocketClient):
    """真的 tdxpy client（重试逻辑走它自己的装饰器），只把网络换成可控的假连接。"""

    def __init__(self, auto_retry):
        super().__init__(auto_retry=auto_retry)
        self.retry_strategy = MagicMock()
        self.retry_strategy.generate.side_effect = lambda: iter([0, 0])
        self.alive = False
        self.connects = 0
        self.connect("1.2.3.4", 7709)

    def connect(self, ip=None, port=7709, **kwargs):
        self.ip, self.port = ip, port
        self.client = MagicMock()
        self.alive = True
        self.connects += 1
        return self

    @last_ack_time
    def get_security_bars(self):
        if not self.alive:
            raise ConnectionResetError("server closed the idle connection")
        return ["bar"]


class _FakeQuotes:
    def __init__(self, auto_retry):
        self.client = _FlakyTdxApi(auto_retry)

    def bars(self, **kwargs):
        return self.client.get_security_bars()


@pytest.mark.unit
@pytest.mark.parametrize("reachable", [[("1.2.3.4", 7709)], []], ids=["逐台", "裸factory"])
def test_selected_client_reconnects_after_a_dropped_connection(
    _isolate_mootdx_state, monkeypatch, reachable
):
    """探测时不重试，选中后缓存的 client 断线要能自己重连，两条选取路径都一样。"""
    monkeypatch.setattr(a_stock, "_candidate_tdx_servers", lambda: [])
    monkeypatch.setattr(a_stock, "_reachable_tdx_servers", lambda servers, **kw: reachable)
    retry_while_probing = []

    def _works(client):
        retry_while_probing.append(client.client.auto_retry)
        return True

    monkeypatch.setattr(a_stock, "_tdx_client_works", _works)

    with patch(
        "mootdx.quotes.Quotes.factory",
        side_effect=lambda **kw: _FakeQuotes(auto_retry=kw["auto_retry"]),
    ):
        client = a_stock._get_mootdx_client()

    assert retry_while_probing == [False]

    client.client.alive = False  # 闲置的长连接被服务器掐断
    assert a_stock._mootdx_call("bars") == ["bar"]
    assert client.client.connects == 2


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("3600", 3600.0),
        ("0", 0.0),
        ("", 300.0),
        ("  ", 300.0),
        ("5m", 300.0),
        ("inf", 300.0),
        ("nan", 300.0),
        ("-1", 300.0),
    ],
)
def test_retry_after_reads_env_and_falls_back_on_bad_values(monkeypatch, raw, expected):
    """可由环境变量调大；写错时用默认值，`inf` 这类会写出永不到期的记录，也不认。"""
    monkeypatch.setenv("TRADINGAGENTS_MOOTDX_RETRY_AFTER_S", raw)

    assert a_stock._read_mootdx_retry_after_s() == expected


@pytest.mark.unit
def test_retry_after_is_configurable_by_env():
    """TTL 可由环境变量调大，让封了 7709 的网络把整表探测挪到很久一次。

    用子进程验证：模块级常量在 import 时求值，reload 会污染同进程里其它测试
    持有的模块对象与 monkeypatch，得不偿失。
    """
    env = dict(os.environ, TRADINGAGENTS_MOOTDX_RETRY_AFTER_S="3600")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import tradingagents.dataflows.a_stock as m; print(m._MOOTDX_RETRY_AFTER_S)",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "3600.0"
