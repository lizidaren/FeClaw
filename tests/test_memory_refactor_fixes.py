"""记忆四缺陷回归（M-1 ~ M-4）。

证据来源：
- ``notes/refactor/verify/e2e/SUMMARY-LONGTASK-MEMORY-CONCURRENT.md``（M-3/M-5/M-6/M-9）
- ``notes/refactor/verify/agent-features/REPORT.md``（§1.3/§1.4）

四个用例组分别锁定：
- M-1：写入 memory.md/user.md 后立即失效 system prompt 读缓存（不再等 60s TTL）；
- M-2：memory.md 与 user.md 冲突时服务端按「长期记忆优先」去重并显式声明；
- M-3：记忆管理 API 读 Agent 运行时命名空间，与磁盘一致；工作区文件 API 不再 500；
- M-4：初始化不再创建永不读取的 agents/<hash>/memory/memory.md。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

_AGENT_HASH = "memo0001"
_USER_ID = "21"
_WORKSPACE_PREFIX = f"feclaw/agents/{_AGENT_HASH}/workspace/"


def _write_via_vfs(vfs, content: str, path: str) -> str:
    """经 VFS echo 写入（与 file_write / 画像提取同一路径）。

    VFS echo 会懒加载 app_runtime 的文件锁；单测里用内存锁替换，避免依赖运行期。
    """
    with patch("services.file_locker.DistributedFileLock") as locker_cls:
        locker_cls.return_value.acquire_write.return_value = True
        return vfs.echo(content, path)


@pytest.fixture(autouse=True)
def _clear_vfs_cache():
    # 用 getattr 兼容基线（基线只有 _VFS_FILE_CACHE、没有锁/失效函数），
    # 让「先红」体现为行为断言失败，而不是测试基建 ImportError。
    import services.chat_service as chat_service

    cache = getattr(chat_service, "_VFS_FILE_CACHE", {})
    lock = getattr(chat_service, "_VFS_CACHE_LOCK", None)
    if lock is not None:
        with lock:
            cache.clear()
    else:
        cache.clear()
    yield
    if lock is not None:
        with lock:
            cache.clear()
    else:
        cache.clear()


@pytest.fixture
def local_storage(tmp_path):
    from services.local_storage import LocalStorage

    return LocalStorage(
        root_dir=str(tmp_path / "storage"),
        public_root=str(tmp_path / "public"),
    )


@pytest.fixture
def agent_vfs(local_storage):
    from services.virtual_filesystem import VirtualFileSystem

    vfs = VirtualFileSystem(
        user_id=_USER_ID, agent_hash=_AGENT_HASH, storage=local_storage
    )
    # 版本快照依赖的 VFSVersioningService 不在本仓库；写入路径会 try/except，
    # 单测直接给空实现，避免日志噪声。
    vfs._versioning = MagicMock()
    return vfs


def _bare_chat_service(vfs):
    """构造不触发 DB/工具初始化的 ChatService，仅用于读/构建 prompt。"""
    from services.chat_service import ChatService

    svc = object.__new__(ChatService)
    svc.agent_hash = _AGENT_HASH
    svc.channel = "api"
    svc.group_id = None
    svc._session_memory_initialized = False
    svc.vfs = vfs
    return svc


# ======================================================================
# M-1：写后新会话立即可见（60s 读缓存必须失效）
# ======================================================================

class TestM1WriteInvalidatesVfsCache:
    @pytest.mark.parametrize(
        "vfs_path",
        ["/workspace/agent/memory.md", "/workspace/agent/user.md"],
    )
    def test_write_is_visible_on_next_read(self, local_storage, agent_vfs, vfs_path):
        # 第一次写入 + 读取 => 缓存里是旧值（模拟上一次 system prompt 构建）
        assert "Error" not in _write_via_vfs(
            agent_vfs, "# 长期记忆\n- 暗号：OLD-VALUE", vfs_path
        )
        svc = _bare_chat_service(agent_vfs)
        with patch(
            "services.file_storage.create_file_storage", return_value=local_storage
        ):
            before = asyncio.run(svc._read_vfs_files_async(vfs_path))
        assert "OLD-VALUE" in before[vfs_path]

        # 写入新值：写路径必须立即清掉对应缓存
        assert "Error" not in _write_via_vfs(
            agent_vfs, "# 长期记忆\n- 暗号：LOCKER-9137", vfs_path
        )

        # 同一进程的下一次读取立即看到新值（无需 sleep / 等 60s）
        with patch(
            "services.file_storage.create_file_storage", return_value=local_storage
        ):
            after = asyncio.run(svc._read_vfs_files_async(vfs_path))
        assert "LOCKER-9137" in after[vfs_path], (
            "写入后仍读到旧缓存：新会话在 60s 内看不到刚写入的内容（M-1）"
        )
        assert "OLD-VALUE" not in after[vfs_path]

        # 磁盘与读取结果一致
        key = agent_vfs.cos_key_for(vfs_path)
        on_disk = local_storage.get_file_content(key).decode("utf-8")
        assert "LOCKER-9137" in on_disk
        assert after[vfs_path] == on_disk.strip()


# ======================================================================
# M-2：注入优先级确定（memory.md > user.md，显式排序 + 去重）
# ======================================================================

class TestM2MemoryInjectionPrecedence:
    def _build_prompt(self, files):
        svc = _bare_chat_service(vfs=None)

        with patch("services.chat_service.get_session") as get_session:
            db = MagicMock()
            get_session.return_value.__enter__.return_value = db
            agent = MagicMock()
            agent.user_id = int(_USER_ID)
            agent.status = "initialized"
            agent.system_prompt = None  # 强制走 VFS 回退路径
            db.query.return_value.filter.return_value.first.return_value = agent

            with patch.object(
                svc, "_read_vfs_files_async", new=AsyncMock(return_value=files)
            ):
                return asyncio.run(svc.build_system_prompt())

    def test_memory_wins_on_conflict_and_sources_are_ordered(self):
        prompt = self._build_prompt(
            {
                "/workspace/agent/memory.md": "# 长期记忆\n- 暗号：MEM-A111\n- 车牌：MEM-C333",
                "/workspace/agent/user.md": "# 用户画像\n- 暗号：MEM-B222\n- 昵称：小明",
            }
        )

        # 冲突事实只保留 memory.md 的版本，不再把 A/B 同时丢给模型挑
        assert "MEM-A111" in prompt
        assert "MEM-B222" not in prompt, "冲突的 user.md 事实仍被注入（M-2）"
        # 不冲突的画像事实仍然保留
        assert "MEM-C333" in prompt
        assert "小明" in prompt
        # 显式排序：长期记忆在用户信息之前
        assert prompt.index("【长期记忆】") < prompt.index("【用户信息】")
        # 服务端显式声明优先级，而不是让模型碰运气
        assert "【记忆优先级】" in prompt
        assert "以【长期记忆】为准" in prompt

        # 同一事实在最终 prompt 中只出现一次
        assert prompt.count("MEM-A111") == 1

    def test_duplicate_fact_is_emitted_once(self):
        prompt = self._build_prompt(
            {
                "/workspace/agent/memory.md": "# 长期记忆\n- 暗号：MEM-A111",
                "/workspace/agent/user.md": "# 用户画像\n- 暗号：MEM-A111",
            }
        )
        assert prompt.count("MEM-A111") == 1

    def test_non_conflicting_sources_both_injected_in_order(self):
        prompt = self._build_prompt(
            {
                "/workspace/agent/memory.md": "# 长期记忆\n- 车牌：MEM-C333",
                "/workspace/agent/user.md": "# 用户画像\n- 昵称：小明",
            }
        )
        assert "MEM-C333" in prompt and "小明" in prompt
        assert prompt.index("【长期记忆】") < prompt.index("【用户信息】")
        assert "【记忆优先级】" in prompt

    def test_without_memory_profile_still_injected(self):
        prompt = self._build_prompt(
            {
                "/workspace/agent/memory.md": "# 长期记忆",
                "/workspace/agent/user.md": "# 用户画像\n- 昵称：小明",
            }
        )
        assert "小明" in prompt
        assert "【用户信息】" in prompt


# ======================================================================
# M-3：管理 API 读正确命名空间（与磁盘一致）
# ======================================================================

_M3_DISK_CONTENT = "# 长期记忆\n- 暗号：MEM-A111\n- 车牌：MEM-C333\n"


class TestM3MemoryApiNamespace:
    @pytest.fixture
    def patched_workspace(self, local_storage):
        import services.workspace_service as ws

        disk_key = f"{_WORKSPACE_PREFIX}agent/memory.md"
        local_storage.put_object(disk_key, _M3_DISK_CONTENT.encode("utf-8"))

        with patch.object(
            ws, "_get_agent_hash_for_user", return_value=_AGENT_HASH
        ), patch.object(
            ws, "get_user_workspace_cos_prefix", return_value=_WORKSPACE_PREFIX
        ), patch.object(
            ws, "create_file_storage", return_value=local_storage, create=True
        ):
            yield local_storage

    def test_router_reads_agent_namespace_matching_disk(self, patched_workspace):
        # Python 3.9：routers/__init__.py 在 import 时构造 asyncio.Lock，
        # 前面的 asyncio.run 已清空当前 loop；先补一个再导入。
        try:
            asyncio.get_event_loop()
        except RuntimeError:
            asyncio.set_event_loop(asyncio.new_event_loop())
        import routers.workspace as workspace_router
        from services.workspace_service import get_memory_content

        # service 层
        assert get_memory_content(_USER_ID) == _M3_DISK_CONTENT
        # 显式 filename=memory.md 也必须映射到 Agent 根目录文件
        assert get_memory_content(_USER_ID, "memory.md") == _M3_DISK_CONTENT

        # 路由处理函数（GET /api/workspace/{uid}/memory/content）
        current_user = MagicMock()
        current_user.id = int(_USER_ID)
        response = asyncio.run(
            workspace_router.get_memory(
                user_id=_USER_ID,
                filename=None,
                agent_hash=None,
                db=MagicMock(),
                current_user=current_user,
            )
        )
        assert response.content == _M3_DISK_CONTENT
        assert response.content != "", "管理 API 仍返回空串（M-3）"

    def test_memory_list_and_workspace_file_endpoints_use_real_storage(
        self, patched_workspace
    ):
        from services.workspace_service import (
            get_workspace_file,
            list_memory_files,
            list_workspace_files,
        )

        # GET /api/workspace/me/memory —— 之前恒 []
        listed = {item["name"]: item for item in list_memory_files(_USER_ID)}
        assert "memory.md" in listed
        assert listed["memory.md"]["size"] == len(_M3_DISK_CONTENT.encode("utf-8"))

        # GET /api/workspace/me/files —— 之前本地部署 500（get_storage_service 抛错）
        files = {item["path"]: item for item in list_workspace_files(_USER_ID)}
        assert "agent/memory.md" in files
        assert files["agent/memory.md"]["size"] == len(
            _M3_DISK_CONTENT.encode("utf-8")
        )

        # GET /api/workspace/me/file/agent/memory.md —— 之前连接被断开
        info = get_workspace_file(_USER_ID, "agent/memory.md")
        assert info is not None
        assert info["content"] == _M3_DISK_CONTENT


# ======================================================================
# M-4：初始化不再创建死文件 agents/<hash>/memory/memory.md
# ======================================================================

class TestM4DeadMemoryFile:
    def test_initialize_agent_does_not_create_unread_dead_file(self):
        from services.agent_init_service import AgentInitService

        svc = AgentInitService()
        mock_db = MagicMock()
        agent = MagicMock()
        agent.hash = "abcd"
        agent.user_id = 42
        agent.status = "pending"
        storage = MagicMock()
        svc._storage = storage

        with patch.object(svc, "_write_config_db"), patch.object(
            svc, "_read_config_db", return_value=None
        ), patch("services.agent_init_service.settings") as mock_settings:
            mock_settings.MAIN_TEXT_MODEL = "deepseek-flash"
            mock_settings.STORAGE_PREFIX = "feclaw/"
            mock_settings.CONTEXT_LIMIT_TOKENS = 8000
            with patch(
                "services.vector_search_service.VectorSearchService"
            ) as mock_vs:
                mock_vs.return_value.ensure_index.return_value = None
                result = svc.initialize_agent(db=mock_db, agent=agent)

        assert result["status"] == "success"
        written_keys = [
            (call.args[0] if call.args else "")
            for call in storage.put_object.call_args_list
        ]
        assert not any(key.endswith("memory/memory.md") for key in written_keys), (
            "仍在创建无读取方的 agents/<hash>/memory/memory.md（M-4）"
        )
        assert any(key.endswith("workspace/agent/memory.md") for key in written_keys)
        assert "memory" not in result.get("directories_created", [])
