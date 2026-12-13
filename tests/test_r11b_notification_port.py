"""R11b c1 — ``routers.client_ws`` 通知端口（services 不再反向 import routers）。

背景（R11a 门禁清单）：6 个 service 文件在函数体内惰性 ``from routers.client_ws
import manager``（共 10 条 ``services-no-routers`` 违规）。R11b 把「推送客户端」
收敛成一个**由传输层注入**的窄端口：

* ``app_runtime.get_client_notifier()`` 返回已注册的端口，未注册返回 ``None``；
* ``routers/client_ws.py`` 定义 ``WSRoomNotifier`` 适配器（动态解析模块级
  ``manager``，因此既有的 ``monkeypatch.setattr(client_ws, "manager", ...)``
  仍然生效），并在模块导入（= 应用组装把该 router import 进来）时注册；
* service 侧只依赖端口；未注册时**不推送、记 warning、绝不抛异常**。

本文件先红后绿：先在未实现端口时失败，再验证「未注册不崩不推」「注册后推一次」
以及「适配器仍走模块级 manager（monkeypatch 兼容）」。

不证明：真实 WebSocket 连接 / 房间语义 / 前端收到消息。这些仍属未验证层。
"""

import asyncio
import types

import pytest

import app_runtime
from routers import client_ws as client_ws_mod


# ══════════════════════════════════════════════════════════════════════════
# 测试替身（记录端口调用；不是被测对象本身）
# ══════════════════════════════════════════════════════════════════════════


class _RecordingNotifier:
    """最小端口实现：记录所有推送并按配置返回。"""

    def __init__(self, *, connected=True, sent_result=True):
        self.sent = []
        self.connected = connected
        self.sent_result = sent_result

    async def send(self, message):
        self.sent.append(("send", message))
        return self.sent_result

    async def send_to(self, user_id, session_id, message):
        self.sent.append(("send_to", message))
        return self.sent_result

    async def send_to_client(self, message, *, user_id=None, session_id=None,
                             agent_hash=None):
        self.sent.append((
            "send_to_client",
            {
                "message": message,
                "user_id": user_id,
                "session_id": session_id,
                "agent_hash": agent_hash,
            },
        ))
        return self.sent_result

    @property
    def is_connected(self):
        return self.connected


@pytest.fixture
def restore_default_notifier():
    """每个用例后把端口还原成传输层注册的默认适配器，避免全局状态串用例。"""
    try:
        yield
    finally:
        client_ws_mod.install_client_notifier()


def _moment_stub():
    """moments_service.push_moments_event 需要的字段（agent_hash 空 => 不查库）。"""
    return types.SimpleNamespace(
        id="moment-1",
        agent_hash="",
        kind="manual",
        title="t",
        content="c",
        attachments=[],
        created_at=types.SimpleNamespace(timestamp=lambda: 0),
    )


# ══════════════════════════════════════════════════════════════════════════
# ① 端口注册 / 未注册
# ══════════════════════════════════════════════════════════════════════════


def test_transport_module_installs_default_notifier(restore_default_notifier):
    """routers.client_ws 导入即把适配器注册进端口（应用组装路径）。"""
    client_ws_mod.install_client_notifier()

    notifier = app_runtime.get_client_notifier()

    assert notifier is client_ws_mod.default_client_notifier()
    assert isinstance(notifier, client_ws_mod.WSRoomNotifier)


def test_unregistered_port_returns_none(restore_default_notifier):
    app_runtime.reset_client_notifier()

    assert app_runtime.get_client_notifier() is None


# ══════════════════════════════════════════════════════════════════════════
# ② 未注册：不推送、不抛异常（老路径直接不推）
# ══════════════════════════════════════════════════════════════════════════


def test_unregistered_port_degrades_without_raising(restore_default_notifier):
    app_runtime.reset_client_notifier()
    assert app_runtime.get_client_notifier() is None

    from services import group_service, moments_service
    from services import desktop_relay
    from services.tools import reply_buffer_tools as rbt

    # 群消息推送：不抛异常（旧实现会 import routers.client_ws）
    asyncio.run(group_service.group_dispatch_service._push_to_clients(
        "g-noport", "m-noport", "agent-noport", "hello",
    ))

    # moments 推送：不抛异常
    asyncio.run(moments_service.moments_service.push_moments_event(
        "g-noport", _moment_stub(),
    ))

    # 非群渠道推送：返回 False（等价于「WS 未连接」的旧降级），不抛异常
    assert asyncio.run(rbt._push_direct_response(
        channel="web", agent_hash="agent-noport", content="hi",
    )) is False

    # Desktop 授权请求：未注册 => 不发送，按既有 fail-closed 语义 deny
    relay = desktop_relay.DesktopRelay()
    assert asyncio.run(relay.request_consent(
        command="ls", args=[], cwd="/tmp", risk_level=1,
        user_id=1, agent_hash="agent-noport", session_id="s-noport",
    ))["decision"] == "deny"
    assert relay.pending == {}
    assert relay.is_desktop_connected() is False


# ══════════════════════════════════════════════════════════════════════════
# ③ 已注册：推一次，消息形状不变
# ══════════════════════════════════════════════════════════════════════════


def test_registered_port_receives_group_push_once(restore_default_notifier):
    from services import group_service

    recorder = _RecordingNotifier()
    app_runtime.register_client_notifier(recorder)

    asyncio.run(group_service.group_dispatch_service._push_to_clients(
        "g-port", "m-port", "agent-port", "群消息正文",
    ))

    assert len(recorder.sent) == 1
    kind, payload = recorder.sent[0]
    assert kind == "send"
    assert payload["type"] == "group_message"
    assert payload["group_id"] == "g-port"
    assert payload["msg_id"] == "m-port"
    assert payload["sender_type"] == "agent"
    assert payload["sender_hash"] == "agent-port"
    assert payload["content"] == "群消息正文"


def test_registered_port_receives_moments_push_once(restore_default_notifier):
    from services import moments_service

    recorder = _RecordingNotifier()
    app_runtime.register_client_notifier(recorder)

    asyncio.run(moments_service.moments_service.push_moments_event(
        "g-port", _moment_stub(),
    ))

    assert len(recorder.sent) == 1
    kind, payload = recorder.sent[0]
    assert kind == "send"
    assert payload["type"] == "moments_event"
    assert payload["group_id"] == "g-port"
    assert payload["moment"]["id"] == "moment-1"


def test_registered_port_receives_desktop_routing_kwargs(restore_default_notifier):
    """Desktop 请求必须仍然带 user/session/agent 精确路由（Q20/H9 语义）。"""
    from services import desktop_relay

    recorder = _RecordingNotifier(sent_result=False)
    app_runtime.register_client_notifier(recorder)

    relay = desktop_relay.DesktopRelay()
    result = asyncio.run(relay.request_consent(
        command="ls", args=["-la"], cwd="/tmp", risk_level=2,
        user_id=7, agent_hash="agent-7", session_id="s-7",
    ))

    assert result == {"decision": "deny", "reason": "Desktop not connected"}
    assert len(recorder.sent) == 1
    kind, call = recorder.sent[0]
    assert kind == "send_to_client"
    assert call["user_id"] == 7
    assert call["session_id"] == "s-7"
    assert call["agent_hash"] == "agent-7"
    assert call["message"]["type"] == "command_exec_request"
    assert relay.pending == {}


# ══════════════════════════════════════════════════════════════════════════
# ④ 默认适配器：动态解析模块级 manager（既有 monkeypatch 仍生效）
# ══════════════════════════════════════════════════════════════════════════


def test_ws_room_notifier_uses_current_module_manager(monkeypatch):
    class _ProbeManager:
        def __init__(self):
            self.sent = []
            self.routed = []

        async def send(self, message):
            self.sent.append(message)
            return True

        async def send_to(self, user_id, session_id, message):
            self.routed.append((user_id, session_id, message))
            return True

        @property
        def is_connected(self):
            return True

    probe = _ProbeManager()
    monkeypatch.setattr(client_ws_mod, "manager", probe)

    notifier = client_ws_mod.default_client_notifier()
    assert notifier.is_connected is True

    asyncio.run(notifier.send({"type": "probe"}))
    assert probe.sent == [{"type": "probe"}]

    asyncio.run(notifier.send_to(5, "s-5", {"type": "probe-to"}))
    assert probe.routed == [(5, "s-5", {"type": "probe-to"})]

    # send_to_client 走 router 层既有函数：user+session 时精确路由
    asyncio.run(notifier.send_to_client(
        {"type": "probe-exact"}, user_id=9, session_id="s-9",
    ))
    assert probe.routed[-1] == (9, "s-9", {"type": "probe-exact"})


def test_ws_room_notifier_send_to_client_falls_back_to_manager_send(monkeypatch):
    """无 session 时与旧 send_to_client 一致：补路由字段后走 manager.send。"""
    class _ProbeManager:
        def __init__(self):
            self.sent = []

        async def send(self, message):
            self.sent.append(message)
            return True

        @property
        def is_connected(self):
            return True

    probe = _ProbeManager()
    monkeypatch.setattr(client_ws_mod, "manager", probe)

    asyncio.run(client_ws_mod.default_client_notifier().send_to_client(
        {"type": "file_read_request"}, user_id=3, agent_hash="a-3",
    ))

    assert probe.sent[0]["type"] == "file_read_request"
    assert probe.sent[0]["user_id"] == 3
    assert probe.sent[0]["agent_hash"] == "a-3"
