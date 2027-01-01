"""file_read 读取图片 → 真正把图片放进模型上下文。

覆盖：
- file_read 图片路径：先做权限/群检查，通过后返回轻量哨兵（不含 base64）
- 非图片 file_read 行为不变
- 执行器处理哨兵：
  - vision 模型：tool 消息不含哨兵/base64，下一轮前追加 image_url user 消息
  - 非 vision 模型：tool 消息为图片文字描述，不注入 image block
  - 读不到 bytes：tool 消息为 Error
"""

import base64
import copy
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

SENTINEL_PREFIX = "__FECLAW_VFS_IMAGE__:"
IMG_PATH = "/workspace/images/a.png"

pytestmark = pytest.mark.asyncio


# ─────────────────────────────────────────────
# 1. file_read 工具侧
# ─────────────────────────────────────────────


def _make_file_ops_svc():
    from services.tools.file_ops import FileOpsMixin

    svc = object.__new__(FileOpsMixin)
    svc.agent_hash = "abcd"
    svc._perm_service = MagicMock()
    svc._perm_service.get_permission.return_value = "none"
    return svc


async def test_file_read_image_returns_sentinel():
    svc = _make_file_ops_svc()
    svc._check_read = lambda path: True
    svc._resolve_path = lambda path: ("feclaw/agents/abcd/workspace/images/a.png", None)

    res = await svc.file_read(IMG_PATH)
    assert res == f"{SENTINEL_PREFIX}{IMG_PATH}"
    assert "base64" not in res


async def test_file_read_image_permission_denied():
    svc = _make_file_ops_svc()
    svc._check_read = lambda path: False
    svc._resolve_path = lambda path: ("should/not/be/called", None)

    res = await svc.file_read(IMG_PATH)
    assert res.startswith("Error: 无读权限")
    assert SENTINEL_PREFIX not in res


async def test_file_read_image_group_access_checked():
    svc = _make_file_ops_svc()
    svc._check_read = lambda path: (_ for _ in ()).throw(AssertionError("群路径不应走 agent 权限"))
    svc._check_group_access = lambda gid: "Error: 你不是群 g1 的成员，无权访问群共享空间"

    res = await svc.file_read("/mnt/group/g1/images/a.png")
    assert res.startswith("Error: 你不是群")
    assert SENTINEL_PREFIX not in res


async def test_file_read_image_group_ok_returns_sentinel():
    svc = _make_file_ops_svc()
    svc._check_group_access = lambda gid: None
    svc._resolve_path = lambda path: ("feclaw/groups/g1/images/a.png", None)

    res = await svc.file_read("/mnt/group/g1/images/a.png")
    assert res == f"{SENTINEL_PREFIX}/mnt/group/g1/images/a.png"


async def test_file_read_image_resolve_error():
    svc = _make_file_ops_svc()
    svc._check_read = lambda path: True
    svc._resolve_path = lambda path: (None, "Error: 路径不允许 .. 穿越")

    res = await svc.file_read("/workspace/images/../a.png")
    assert res.startswith("Error:")
    assert SENTINEL_PREFIX not in res


async def test_file_read_non_image_unchanged():
    svc = _make_file_ops_svc()
    svc._check_read = lambda path: True
    svc._vfs = MagicMock()
    svc._vfs.async_cat = AsyncMock(return_value="hello text")

    res = await svc.file_read("/workspace/a.md")
    assert res == "hello text"
    svc._vfs.async_cat.assert_awaited_once_with("/workspace/a.md")


# ─────────────────────────────────────────────
# 2. 执行器侧
# ─────────────────────────────────────────────


def _make_executor(cos_key="feclaw/agents/abcd/workspace/images/a.png", image_bytes=PNG_1PX):
    from services.agent_executor import AgentExecutor

    tools = MagicMock()
    tools._truncate_tool_result = AsyncMock(
        side_effect=lambda result, tool_name, tool_args, call_id=None: result
    )
    tools._resolve_path = MagicMock(return_value=(cos_key, None))
    tools.storage = MagicMock()
    tools.storage.get_file_content_async = AsyncMock(return_value=image_bytes)

    executor = AgentExecutor(agent_hash="abcd", tools=tools)
    profile = MagicMock()
    profile.status = "ready"
    profile.sr_enabled = False
    profile.name = "T"
    profile.description = ""
    executor._agent_profile = profile
    executor._refresh_agent_profile = MagicMock()
    return executor


async def _drive_executor(executor, *, model, tool_result, tool_calls=None):
    """驱动 chat_with_tools：第一轮触发 file_read 工具，第二轮返回最终回答。

    Args:
        tool_result: 字符串（所有工具同一结果）或列表（按调用顺序对应）
        tool_calls: 可选自定义 tool_calls 列表

    Returns:
        (tool_messages, second_round_messages)
    """
    captured = {"round": 0, "msgs": None}

    if tool_calls is None:
        tool_calls = [
            {
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "file_read",
                    "arguments": '{"path": "/workspace/images/a.png"}',
                },
            }
        ]

    async def _stream(*args, **kwargs):
        msgs = copy.deepcopy(kwargs.get("messages") or args[0])
        captured["round"] += 1
        if captured["round"] == 1:
            yield {"type": "done", "content": "", "tool_calls": tool_calls}
        else:
            captured["msgs"] = msgs
            yield {"type": "done", "content": "ok", "tool_calls": None}

    execute_mock = (
        AsyncMock(side_effect=list(tool_result))
        if isinstance(tool_result, list)
        else AsyncMock(return_value=tool_result)
    )

    with ExitStack() as stack:
        mock_llm = stack.enter_context(patch("services.agent_executor.llm_service"))
        mock_llm.estimate_tokens = MagicMock(return_value=100)
        mock_llm.chat_with_tools_stream = _stream
        stack.enter_context(patch.object(executor, "_get_tool_definitions", return_value=[]))
        MockSR = stack.enter_context(patch("services.agent_executor.SmartRouter"))
        MockSR.return_value.route = AsyncMock(
            return_value=MagicMock(
                direct_reply=None,
                buffer_msg=None,
                thinking=False,
                prefetch=[],
                inject_rules=[],
            )
        )
        MockVS = stack.enter_context(
            patch("services.vector_search_service.VectorSearchService")
        )
        MockVS.return_value.search_public_with_quality = AsyncMock(return_value=[])
        IC = stack.enter_context(patch("services.interrupt_controller.InterruptController"))
        IC.instance.return_value.consume_pending_messages = MagicMock(return_value=[])
        stack.enter_context(patch.object(executor, "_validate_path_with_hint", return_value=None))
        stack.enter_context(patch("models.database.SessionLocal", return_value=MagicMock()))
        stack.enter_context(patch.object(executor, "execute_tool", new=execute_mock))
        async for _step in executor.chat_with_tools(
            [{"role": "user", "content": "看看图片"}], model=model
        ):
            pass

    msgs = captured["msgs"]
    assert msgs is not None, "第二轮模型调用未发生"
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    assert tool_msgs, "应有 tool 消息"
    return tool_msgs, msgs


async def test_executor_vision_injects_image_message():
    executor = _make_executor()
    tool_msgs, msgs = await _drive_executor(
        executor,
        model="deepseek-flash",
        tool_result=f"{SENTINEL_PREFIX}{IMG_PATH}",
    )
    tool_msg = tool_msgs[-1]
    content = tool_msg["content"]
    assert isinstance(content, str)
    assert SENTINEL_PREFIX not in content
    assert "base64" not in content
    assert IMG_PATH in content

    # tool 消息之后追加一条 user image 消息
    idx = msgs.index(tool_msg)
    assert idx < len(msgs) - 1
    img_msg = msgs[idx + 1]
    assert img_msg["role"] == "user"
    assert isinstance(img_msg["content"], list)
    kinds = [c.get("type") for c in img_msg["content"]]
    assert "text" in kinds and "image_url" in kinds
    url = next(c["image_url"]["url"] for c in img_msg["content"] if c["type"] == "image_url")
    assert url.startswith("data:image/png;base64,")


async def test_executor_nonvision_returns_description():
    executor = _make_executor()
    with patch(
        "services.image_describer.describe_image_3d",
        new=AsyncMock(return_value="一只红色的小方块"),
    ):
        tool_msgs, msgs = await _drive_executor(
            executor,
            model="glm-4.7",
            tool_result=f"{SENTINEL_PREFIX}{IMG_PATH}",
        )
    tool_msg = tool_msgs[-1]
    content = tool_msg["content"]
    assert "图片文字描述" in content
    assert "一只红色的小方块" in content
    assert SENTINEL_PREFIX not in content
    assert not any(
        isinstance(m.get("content"), list)
        and any(c.get("type") == "image_url" for c in m["content"])
        for m in msgs
    ), "非 vision 模型不应注入 image block"


async def test_executor_nonvision_falls_back_to_4d():
    executor = _make_executor()
    with patch(
        "services.image_describer.describe_image_3d",
        new=AsyncMock(side_effect=RuntimeError("3d down")),
    ), patch(
        "services.image_describer.describe_image_4d",
        new=AsyncMock(return_value="4D 描述结果"),
    ):
        tool_msgs, _msgs = await _drive_executor(
            executor,
            model="glm-4.7",
            tool_result=f"{SENTINEL_PREFIX}{IMG_PATH}",
        )
    assert "4D 描述结果" in tool_msgs[-1]["content"]


async def test_executor_image_read_failure_is_error():
    executor = _make_executor(image_bytes=None)
    tool_msgs, msgs = await _drive_executor(
        executor,
        model="deepseek-flash",
        tool_result=f"{SENTINEL_PREFIX}{IMG_PATH}",
    )
    tool_msg = tool_msgs[-1]
    content = tool_msg["content"]
    assert content.startswith(f"Error: 无法读取图片 {IMG_PATH}")
    assert not any(isinstance(m.get("content"), list) for m in msgs)


async def test_executor_image_resolve_failure_is_error():
    executor = _make_executor()
    executor.tools._resolve_path = MagicMock(return_value=(None, "Error: 路径非法"))
    tool_msgs, _msgs = await _drive_executor(
        executor,
        model="deepseek-flash",
        tool_result=f"{SENTINEL_PREFIX}{IMG_PATH}",
    )
    assert tool_msgs[-1]["content"].startswith(f"Error: 无法读取图片 {IMG_PATH}")


async def test_executor_multiple_images_injected_in_order():
    executor = _make_executor()
    paths = ["/workspace/images/a.png", "/workspace/images/b.png"]
    tool_calls = [
        {
            "id": f"c{i}",
            "type": "function",
            "function": {
                "name": "file_read",
                "arguments": '{"path": "%s"}' % p,
            },
        }
        for i, p in enumerate(paths)
    ]
    tool_msgs, msgs = await _drive_executor(
        executor,
        model="deepseek-flash",
        tool_result=[f"{SENTINEL_PREFIX}{p}" for p in paths],
        tool_calls=tool_calls,
    )
    assert len(tool_msgs) == 2
    for tm in tool_msgs:
        assert SENTINEL_PREFIX not in tm["content"]
        assert "base64" not in tm["content"]
    # 所有 tool 消息之后，按顺序追加两条 user image 消息
    last_tool_idx = max(i for i, m in enumerate(msgs) if m.get("role") == "tool")
    user_imgs = [
        m for m in msgs[last_tool_idx + 1:] if m.get("role") == "user"
    ]
    assert len(user_imgs) == 2
    texts = [
        next(c["text"] for c in m["content"] if c.get("type") == "text")
        for m in user_imgs
    ]
    assert paths[0] in texts[0] and paths[1] in texts[1]
