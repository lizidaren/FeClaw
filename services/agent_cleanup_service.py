"""
Agent 清理服务
处理 Agent 删除时的资源清理

L-2（P1）事件循环上的同步 DB 写
-------------------------------
``routers/console.delete_agent`` 是 ``async def``，旧代码直接同步调
``cleanup_agent``；其中 ``_cleanup_local_files`` 又在 loop 线程上**另开**
一条 ``SessionLocal()`` 连接去 ``DELETE FROM agent_config``，而调用方会话此时
已经删过一批行、持有 SQLite 写锁却还没 commit ⇒ 自锁，等满 busy timeout
（5s），日志刷 ``database is locked``，整个 asyncio 世界一起冻结（py-spy 抓到
MainThread 正停在 ``Query.delete``；``build_system_prompt`` 因此 7.4s/12.7s）。

修法：
1. ``_cleanup_local_files`` 在**调用方给了会话时复用该会话**（同事务内的
   ``SAVEPOINT``，失败只回滚这一步，不污染前面已删的行），不再开第二条连接；
2. 新增 ``cleanup_agent_async``：整段同步清理走 ``asyncio.to_thread``，async
   调用方 ``await`` 它 —— 事件循环线程不再执行任何同步 SQL。
"""

import asyncio
import logging
from typing import Dict, Any, Optional
from sqlalchemy.orm import Session

from config import settings
from models.database import (
    AgentProfile,
    AgentConfig as AgentConfigModel,
    AgentUsageLog,
    ChatHistory,
    ConversationSession,
    FilePermission,
    ScheduledTask,
    SessionLocal,
    ShareMapping,
    WeChatBinding,
    WeChatMessage,
)
from services.file_storage import create_file_storage

logger = logging.getLogger(__name__)


class AgentCleanupService:
    """Agent 清理服务"""

    def __init__(self):
        self._storage = None

    @property
    def storage(self):
        """懒加载 FileStorage（自动选择 COS / LocalStorage）"""
        if self._storage is None:
            try:
                self._storage = create_file_storage()
            except Exception as e:
                logger.warning(f"FileStorage initialization skipped: {e}")
                self._storage = None
        return self._storage

    def cleanup_agent(
        self,
        db: Session,
        agent: AgentProfile,
        delete_chat: bool = False,
    ) -> Dict[str, Any]:
        """
        清理 Agent 的所有资源

        Args:
            db: 数据库会话
            agent: AgentProfile 实例
            delete_chat: 是否同时清理 ChatHistory（私聊记录）。
                          False（默认）= 保留聊天记录；True = 一并删除。

        Returns:
            清理结果摘要
        """
        agent_hash = agent.hash
        user_id = agent.user_id

        results = {
            "agent_hash": agent_hash,
            "delete_chat": delete_chat,
            "database_records": {},
            "vfs_files": {},
            "local_files": {},
            "errors": []
        }

        # 1. 清理数据库记录
        try:
            db_results = self._cleanup_database_records(db, agent_hash, delete_chat=delete_chat)
            results["database_records"] = db_results
        except Exception as e:
            error_msg = f"Database cleanup failed: {str(e)}"
            logger.error(error_msg)
            results["errors"].append(error_msg)

        # 2. 清理 VFS 存储数据（COS）
        try:
            vfs_results = self._cleanup_vfs_storage(agent_hash)
            results["vfs_files"] = vfs_results
        except Exception as e:
            error_msg = f"VFS cleanup failed: {str(e)}"
            logger.error(error_msg)
            results["errors"].append(error_msg)

        # 3. 清理本地配置文件
        try:
            local_results = self._cleanup_local_files(agent_hash, db=db)
            results["local_files"] = local_results
        except Exception as e:
            error_msg = f"Local files cleanup failed: {str(e)}"
            logger.error(error_msg)
            results["errors"].append(error_msg)

        logger.info(f"Agent {agent_hash} cleanup completed: {results}")
        return results

    async def cleanup_agent_async(
        self,
        db: Session,
        agent: AgentProfile,
        delete_chat: bool = False,
    ) -> Dict[str, Any]:
        """``cleanup_agent`` 的 async 入口：同步清理整体放进线程池。

        L-2：async 路由必须 ``await`` 这个，而不是直接调同步版 —— 后者会把
        整段同步 SQL（含 COS 列举/删除）压在事件循环线程上。会话/实体只在
        这一个工作线程里使用（同一时刻只有一个使用者），与 FastAPI 对同步
        端点依赖注入会话的用法一致；``cleanup_agent`` 内部不再自建第二条连接。
        """
        return await asyncio.to_thread(
            self.cleanup_agent, db, agent, delete_chat,
        )

    def _cleanup_database_records(
        self,
        db: Session,
        agent_hash: str,
        delete_chat: bool = False,
    ) -> Dict[str, int]:
        """
        清理数据库中的 Agent 相关记录

        Args:
            db: 数据库会话
            agent_hash: Agent hash
            delete_chat: 是否一并删除 ChatHistory（私聊记录）。
                          False（默认）= 保留聊天记录供历史查询。

        Returns:
            各表删除的记录数量

        注意：
            - GroupMessage / GroupMoments 始终保留（留痕，显示"已注销用户"）。
            - ChatHistory 仅在 delete_chat=True 时清理。
        """
        results = {}

        # 1. WeChat 消息（需要先删除消息，再删除绑定）
        wechat_bindings = db.query(WeChatBinding).filter(
            WeChatBinding.agent_hash == agent_hash
        ).all()
        binding_ids = [b.id for b in wechat_bindings]
        
        if binding_ids:
            deleted_messages = db.query(WeChatMessage).filter(
                WeChatMessage.binding_id.in_(binding_ids)
            ).delete(synchronize_session=False)
            results["wechat_messages"] = deleted_messages
            logger.info(f"Deleted {deleted_messages} WeChat messages for agent {agent_hash}")

        # 2. WeChat 绑定
        deleted_bindings = db.query(WeChatBinding).filter(
            WeChatBinding.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["wechat_bindings"] = deleted_bindings
        if deleted_bindings > 0:
            logger.info(f"Deleted {deleted_bindings} WeChat bindings for agent {agent_hash}")

        # 3. 文件权限
        deleted_permissions = db.query(FilePermission).filter(
            FilePermission.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["file_permissions"] = deleted_permissions
        if deleted_permissions > 0:
            logger.info(f"Deleted {deleted_permissions} file permissions for agent {agent_hash}")

        # 4. Agent 配置
        deleted_configs = db.query(AgentConfigModel).filter(
            AgentConfigModel.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["agent_configs"] = deleted_configs
        if deleted_configs > 0:
            logger.info(f"Deleted {deleted_configs} agent configs for agent {agent_hash}")

        # 5. Agent 使用日志
        deleted_logs = db.query(AgentUsageLog).filter(
            AgentUsageLog.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["agent_usage_logs"] = deleted_logs
        if deleted_logs > 0:
            logger.info(f"Deleted {deleted_logs} usage logs for agent {agent_hash}")

        # 6. 对话会话
        deleted_sessions = db.query(ConversationSession).filter(
            ConversationSession.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["conversation_sessions"] = deleted_sessions
        if deleted_sessions > 0:
            logger.info(f"Deleted {deleted_sessions} conversation sessions for agent {agent_hash}")

        # 7. 定时任务
        deleted_tasks = db.query(ScheduledTask).filter(
            ScheduledTask.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["scheduled_tasks"] = deleted_tasks
        if deleted_tasks > 0:
            logger.info(f"Deleted {deleted_tasks} scheduled tasks for agent {agent_hash}")

        # 8. 分享映射
        deleted_shares = db.query(ShareMapping).filter(
            ShareMapping.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["share_mappings"] = deleted_shares
        if deleted_shares > 0:
            logger.info(f"Deleted {deleted_shares} share mappings for agent {agent_hash}")

        # 9. 聊天历史（仅在 delete_chat=True 时清理；默认保留供历史查询）
        if delete_chat:
            deleted_history = db.query(ChatHistory).filter(
                ChatHistory.agent_hash == agent_hash
            ).delete(synchronize_session=False)
            results["chat_history"] = deleted_history
            if deleted_history > 0:
                logger.info(f"Deleted {deleted_history} chat history records for agent {agent_hash}")
        else:
            logger.info(
                f"Preserving ChatHistory for agent {agent_hash} (delete_chat=False)"
            )

        # 10. AgentBuffer (reply buffer)
        from models.agent_buffer import AgentBuffer
        buffer_count = db.query(AgentBuffer).filter(
            AgentBuffer.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["agent_buffers"] = buffer_count
        if buffer_count > 0:
            logger.info(f"Deleted {buffer_count} agent buffers for agent {agent_hash}")

        # 11. FePublish
        from models.fehub import FePublish
        pub_count = db.query(FePublish).filter(
            FePublish.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["fe_publishes"] = pub_count
        if pub_count > 0:
            logger.info(f"Deleted {pub_count} FePublish records for agent {agent_hash}")

        # 12. ShareReference
        from models.database import ShareReference
        ref_count = db.query(ShareReference).filter(
            ShareReference.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["share_references"] = ref_count
        if ref_count > 0:
            logger.info(f"Deleted {ref_count} share references for agent {agent_hash}")

        # 13. GroupMember
        from models.group import GroupMember
        gm_count = db.query(GroupMember).filter(
            GroupMember.agent_hash == agent_hash
        ).delete(synchronize_session=False)
        results["group_members"] = gm_count
        if gm_count > 0:
            logger.info(f"Deleted {gm_count} group members for agent {agent_hash}")

        # 14. GroupMoments —— 保留（Agent 关键产出，留痕；UI 显示"已注销用户"）
        # 15. GroupMessage —— 保留（群聊历史；UI 显示"已注销用户"）

        return results

    def _cleanup_vfs_storage(
        self,
        agent_hash: str,
    ) -> Dict[str, Any]:
        """
        清理 VFS 存储数据（COS）

        Args:
            agent_hash: Agent hash

        Returns:
            清理结果
        """
        results = {
            "deleted_files": 0,
            "errors": []
        }

        if not self.storage:
            results["message"] = "StorageService not available, skipping VFS cleanup"
            return results

        # VFS 基础路径: feclaw/agents/{agent_hash}/
        vfs_prefix = f"{settings.STORAGE_PREFIX}agents/{agent_hash}/"

        try:
            # 列出所有对象
            objects = self.storage.list_objects(vfs_prefix)
            
            if not objects:
                results["message"] = f"No VFS files found under {vfs_prefix}"
                return results

            # 删除所有对象
            deleted_count = 0
            for obj in objects:
                key = obj.get("Key")
                if key:
                    try:
                        self.storage.delete_file_by_key(key)
                        deleted_count += 1
                        logger.debug(f"Deleted VFS file: {key}")
                    except Exception as e:
                        error_msg = f"Failed to delete {key}: {str(e)}"
                        logger.warning(error_msg)
                        results["errors"].append(error_msg)

            results["deleted_files"] = deleted_count
            results["prefix"] = vfs_prefix
            logger.info(f"Deleted {deleted_count} VFS files for agent {agent_hash}")

        except Exception as e:
            error_msg = f"Failed to list/delete VFS objects: {str(e)}"
            logger.error(error_msg)
            results["errors"].append(error_msg)

        return results

    def _cleanup_local_files(self, agent_hash: str,
                             db: Optional[Session] = None) -> Dict[str, Any]:
        """
        清理 Agent 配置文件（从 AgentConfig 数据库表删除）

        Args:
            agent_hash: Agent hash
            db: 调用方会话。**给了就复用**（同一个 SQLite 写事务里做
                ``SAVEPOINT``，不再开第二条连接与调用方自己抢锁 —— 那正是
                旧实现 ``database is locked`` + 5s 冻结的来源）；不给则自建
                短会话并自行 commit/close（脚本/后台调用路径）。

        Returns:
            清理结果
        """
        results = {
            "deleted_files": [],
            "removed_dir": False,
            "errors": []
        }

        own_session = db is None
        session = SessionLocal() if own_session else db
        try:
            if own_session:
                deleted_count = session.query(AgentConfigModel).filter(
                    AgentConfigModel.agent_hash == agent_hash
                ).delete()
                session.commit()
            else:
                # 只回滚这一步；调用方此前删掉的行保持在它自己的事务里。
                savepoint = session.begin_nested()
                try:
                    deleted_count = session.query(AgentConfigModel).filter(
                        AgentConfigModel.agent_hash == agent_hash
                    ).delete()
                    savepoint.commit()
                except BaseException:
                    savepoint.rollback()
                    raise

            results["deleted_files"] = [f"agent_config:{agent_hash}"]
            results["removed_dir"] = True
            logger.info(f"Cleaned up {deleted_count} AgentConfig entries for agent {agent_hash}")
        except Exception as e:
            error_msg = f"Failed to clean AgentConfig for {agent_hash}: {str(e)}"
            logger.error(error_msg)
            results["errors"].append(error_msg)
            if own_session:
                session.rollback()
        finally:
            if own_session:
                session.close()

        return results


# 全局实例
agent_cleanup_service = AgentCleanupService()
