"""P0-1 回归：同会话并发串答（后到者回答永久丢失）。

根因：`WebChannelService.chat_stream` 先快照 `session.messages`、后
`add_message` 本轮 user，且没有 per-session 串行化。同会话并发时后到者快照到
对方刚写入的 user，模型收到两条连续 user 后按前一条作答，随后两个 assistant
互相覆盖 ⇒ 后到者的回答永久丢失，而 HTTP 200 / done `succeeded` /
`history_persisted=true`。

测试用真 `asyncio.gather` + 两个独立 DB session 驱动**真实** `chat_stream`，只把
协作方 ChatService 换成按「两条连续 user ⇒ 按前一条作答」作答的假模型（复现实测
行为）。修复前必须红（后到者回答成先到的关键词），修复后两条 assistant 各自正确
且权威消息一条不丢。

真实浏览器 / 真实 LLM 未验（见交接「未验证项」）。
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from models.chat import ChatEvent, ChatEventType
from models.orm import Base, ConversationSession, load_all_models
from services import web_channel_service as wcs
from services.web_channel_service import WebChannelService

pytestmark = pytest.mark.unit

_SID = "sess-p0-concurrency"
_UID = 7
_AGENT = "abcd"


# ─────────────────────────────────────────────────────────────────────────────
# 夹具：独立临时 SQLite（自建，不复用 tests/conftest.py::real_db）
# ─────────────────────────────────────────────────────────────────────────────

class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
        self.SessionFactory = SessionFactory

    def authority_messages(self):
        with self.SessionFactory() as s:
            raw = s.execute(
                text("SELECT messages FROM conversation_sessions WHERE session_id=:sid"),
                {"sid": _SID},
            ).scalar()
        return json.loads(raw or "[]")


@pytest.fixture()
def env(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'p0-concurrency.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionFactory() as s:
        s.add(ConversationSession(
            session_id=_SID, user_id=_UID, agent_hash=_AGENT,
            messages="[]", topic="[web]", message_count=0,
        ))
        s.commit()
    e = _Env(engine, SessionFactory)
    try:
        yield e
    finally:
        e.engine.dispose()


def _make_service(db):
    """真实 ``WebChannelService``（``__new__`` 跳过 ownership / flag 解析）。"""
    svc = WebChannelService.__new__(WebChannelService)
    svc.db = db
    svc.user_id = _UID
    svc.channel = "web"
    svc._agent_hash = _AGENT
    svc._agent = SimpleNamespace(hash=_AGENT, user_id=_UID, agent_mode="classic")
    svc._message_store_enabled = False
    svc._message_store_active = False
    svc._message_store = None
    svc._is_im_agent = lambda: False
    return svc


# ─────────────────────────────────────────────────────────────────────────────
# SSE 解析
# ─────────────────────────────────────────────────────────────────────────────

def _parse_sse(chunks):
    out = []
    for chunk in chunks:
        etype, data = None, None
        for line in chunk.strip().split("\n"):
            if line.startswith("event: "):
                etype = line[7:]
            elif line.startswith("data: ") and data is None:
                data = json.loads(line[6:])
        if etype is not None and data is not None:
            out.append((etype, data))
    return out


def _tokens(parsed):
    return "".join(d.get("content", "") for (t, d) in parsed if t == "token")


def _events(parsed, name):
    return [d for (t, d) in parsed if t == name]


class _SerializedProbeModel:
    """假模型：复现「两条连续 user ⇒ 按前一条作答」的实测行为。

    真实 ChatService 会把历史注入 ``context.history``；本轮输入是 ``input.text``。
    这里把「历史 + 本轮 user」拼成模型实际收到的消息序列，并持久化到
    ``seen_messages`` 供断言；sleep 让并发的另一请求有机会穿插（修复前必然穿插）。
    """

    instances = []

    def __init__(self, **_kwargs):
        self.context = SimpleNamespace(history=[])
        self._history_loaded_from_session = False
        self.run_id = None
        self.seen_messages = []
        type(self).instances.append(self)

    async def chat(self, input=None, **_kwargs):
        messages = [dict(m) for m in (self.context.history or [])]
        text = getattr(input, "text", "") or ""
        messages.append({"role": "user", "content": text})
        self.seen_messages.append(messages)
        await asyncio.sleep(0.05)
        answer = self._answer_for(messages)
        yield ChatEvent(type=ChatEventType.TEXT, content=answer)
        yield ChatEvent(
            type=ChatEventType.DONE, content=answer,
            metadata={
                "channel": "web", "outcome": "succeeded",
                "history_persisted": True,
                "input_tokens": 1, "output_tokens": 1,
            },
        )

    @staticmethod
    def _answer_for(messages):
        last = messages[-1]
        prev = messages[-2] if len(messages) >= 2 else None
        if last.get("role") == "user" and prev is not None and prev.get("role") == "user":
            return prev["content"]   # 实测：模型按前一条 user 作答（后到者丢答案）
        return last["content"]


def test_same_session_concurrent_turns_do_not_cross_answers(env):
    """A 问 ALPHA、B 问 BETA ⇒ 两条 assistant 各含自己的关键词，一条都不能丢。"""
    _SerializedProbeModel.instances = []
    db_a = env.SessionFactory()
    db_b = env.SessionFactory()
    try:
        svc_a = _make_service(db_a)
        svc_b = _make_service(db_b)

        async def _consume(service, user_input):
            chunks = []
            async for chunk in service.chat_stream(
                user_input, session_id=_SID, channel="web",
            ):
                chunks.append(chunk)
            return _parse_sse(chunks)

        async def _both():
            return await asyncio.gather(
                _consume(svc_a, "ALPHA"),
                _consume(svc_b, "BETA"),
            )

        with patch.object(wcs, "ChatService", _SerializedProbeModel):
            parsed_a, parsed_b = asyncio.run(_both())
    finally:
        db_a.close()
        db_b.close()

    text_a = _tokens(parsed_a)
    text_b = _tokens(parsed_b)

    assert text_a == "ALPHA", f"先到请求应回答自己的输入，实际={text_a!r}"
    assert text_b == "BETA", (
        "后到请求必须拿到自己的 user 上下文；实际回答="
        f"{text_b!r}（修复前会串成先到的 ALPHA）"
    )
    assert text_a != text_b, "同会话并发的两条 assistant 不得相同"

    # 两条请求各自的终止 DONE 都必须是 succeeded（同一会话的两条独立成功轮次）
    for parsed in (parsed_a, parsed_b):
        dones = _events(parsed, "done")
        assert len(dones) == 1
        assert dones[0]["outcome"] == "succeeded"
        assert dones[0]["history_persisted"] is True

    # 后到者的模型上下文 = 先到者的完整一轮（user + assistant）+ 自己的 user
    assert len(_SerializedProbeModel.instances) == 2, "每轮各构造一个 ChatService"
    second_seen = _SerializedProbeModel.instances[1].seen_messages[0]
    assert [m["role"] for m in second_seen] == ["user", "assistant", "user"]
    assert second_seen[0]["content"] == "ALPHA"
    assert second_seen[2]["content"] == "BETA"

    # 权威消息一条不丢：两条 user + 两条 assistant，且 assistant 内容各自正确
    messages = env.authority_messages()
    users = [m["content"] for m in messages if m["role"] == "user"]
    assistants = [m["content"] for m in messages if m["role"] == "assistant"]
    assert users == ["ALPHA", "BETA"], f"user 消息被覆盖/丢失: {users!r}"
    assert assistants == ["ALPHA", "BETA"], f"assistant 回答被覆盖/丢失: {assistants!r}"
