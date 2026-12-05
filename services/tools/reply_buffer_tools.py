"""
Agent 工具服务 - ReplyBuffer 工具
Agent V2: 缓冲-刷新模式发送消息。

核心目的：
1. 提供注入点（每次工具调用 = 一次中断注入机会）
2. 防 TOCTOU：Flush 前检查自写入后是否有新消息
3. 多媒体附件：消息和附件一并提交
4. 渠道统一（IM Agent 设计）：群聊 / Web / WeChat / Desktop 共用
   reply_buffer_write + reply_buffer_flush 路径，不区分"私聊直接输出"模式。

6 个工具：
- reply_buffer_write(content, attachments)            写入缓冲区
- reply_buffer_flush(channel, group_id, to_user_id,
                    user_id, session_id, msg_id, to)  确认发送（执行 TOCTOU 检查 + 路由）
- reply_buffer_cancel()                                取消
- reply_buffer_stash()                                 暂存到 stash
- reply_buffer_pop()                                   从 stash 恢复
- reply_buffer_edit(old_string, new_string)            修改缓冲区内已有内容
"""
import json
import hashlib
import logging
import contextvars
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from services.tool_registry import tool
from services.tools.base import AgentToolsServiceBase
from models.agent_buffer import AgentBuffer
from models.database import SessionLocal
from app_runtime import get_client_notifier

logger = logging.getLogger(__name__)


# ============== 投递边界（R9 / T09） ==============

GROUP_SEND_SINGLE_TX_ENV = "FECLAW_GROUP_SEND_SINGLE_TX"
_FLAG_TRUE = {"1", "true", "yes", "on"}
_FLAG_FALSE = {"0", "false", "no", "off"}


def group_send_single_tx_enabled(environ: Optional[Dict[str, str]] = None) -> bool:
    """群聊单事务发送 flag（**缺省关闭** = 旧的三事务路径逐字不变）。

    优先级：环境变量 ``FECLAW_GROUP_SEND_SINGLE_TX`` 显式值 >
    ``settings.FECLAW_GROUP_SEND_SINGLE_TX``；config 不可用时保守关闭。
    """
    raw = ((os.environ if environ is None else environ)
           .get(GROUP_SEND_SINGLE_TX_ENV) or "").strip().lower()
    if raw in _FLAG_TRUE:
        return True
    if raw in _FLAG_FALSE:
        return False
    try:
        from config import settings

        return bool(getattr(settings, "FECLAW_GROUP_SEND_SINGLE_TX", False))
    except Exception:  # pragma: no cover - config 不可用时保守关闭
        return False


def _group_single_tx_enabled() -> bool:
    """单事务群发送是否生效：两个 flag 同时开启才生效。

    单事务模式是 ReplyDelivery 账本的**更强模式**（没有账本就谈不上
    「pending → delivered」），因此 ``FECLAW_REPLY_DELIVERY`` 也必须是开的；
    任一关闭都退回旧路径，不偷偷写 ``reply_deliveries``。
    """
    try:
        from services.reply_delivery import reply_delivery_enabled

        return bool(group_send_single_tx_enabled() and reply_delivery_enabled())
    except Exception:  # pragma: no cover - 投递模块不可用时保持旧路径
        return False


def _delivery_target_ref(channel: str, *, group_id: Optional[str] = None,
                         to_user_id: Optional[str] = None,
                         user_id: Optional[int] = None,
                         msg_id: Optional[str] = None) -> str:
    """把 flush 的目标解析成**稳定**的 target_ref（不含正文、不含时间）。

    idempotency key 里的 target 部分必须与「同一目标」一一对应，否则重试会被
    误判成一次新投递；这里只用渠道 + 平台侧标识。
    """
    if channel == "group":
        return f"group:{group_id or '-'}"
    if channel == "wechat":
        return f"wechat:{to_user_id or '-'}"
    if channel == "desktop":
        return f"desktop:{user_id if user_id is not None else (msg_id or '-')}"
    return f"{channel}:{user_id if user_id is not None else '-'}"


def _desktop_target_ref(*, user_id: Optional[int] = None,
                        session_id: Optional[str] = None,
                        msg_id: Optional[str] = None,
                        agent_hash: Optional[str] = None) -> str:
    """desktop 投递的**稳定** target_ref（R10c）：``desktop:{client_id}``。

    WS 房间按 ``(user_id, session_id)`` 隔离，但没有单列 client_id；这里按
    「平台 user_id → session_id → msg_id → agent_hash」取第一个稳定标识。
    **不含时间/随机数**：同一次逻辑投递在重试、重启后仍是同一个 target，
    第二次才会被唯一索引抑制。
    """
    if user_id is not None:
        return f"desktop:{user_id}"
    if session_id:
        return f"desktop:{session_id}"
    if msg_id:
        return f"desktop:{msg_id}"
    return f"desktop:agent:{agent_hash or '-'}"


def _stable_delivery_key(*, channel: str, target_ref: str, content: str,
                         attachments: Optional[List[Dict[str, Any]]] = None,
                         source_ref: Optional[str] = None,
                         run_id: Optional[str] = None):
    """派生**稳定**投递键（R10b）：返回 ``(key, digest)``。

    key 必须来自稳定来源（``task:{id}`` / ``session:{id}`` /
    ``buf:{agent}:v{n}``），**不得**用 uuid4 / 当前时间：同一条逻辑投递在重试、
    重启、重复触发后都要得到同一个 key，第二次才会被唯一索引抑制。

    投递模块不可用时返回 ``(None, None)``，调用方保持旧路径（不写库）。
    """
    try:
        from services.reply_delivery import (
            canonical_payload_digest,
            derive_delivery_key,
        )
    except Exception:  # pragma: no cover - 模块不可用时保持旧路径
        return None, None
    digest = canonical_payload_digest(content, attachments)
    key = derive_delivery_key(
        channel=channel,
        target_ref=target_ref,
        payload_digest=digest,
        run_id=run_id,
        source_ref=source_ref,
    )
    return key, digest


async def _dispatch_flush(
    *,
    channel: str,
    target_ref: str,
    content: str,
    attachments: Optional[List[Dict[str, Any]]],
    source_ref: str,
    sender,
    run_id: Optional[str] = None,
    payload_meta: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    payload_digest: Optional[str] = None,
) -> Dict[str, Any]:
    """在**发送边界**上套 ReplyDelivery：先落 pending → 发送 → 落终态。

    flag（``FECLAW_REPLY_DELIVERY``）关闭时 ``dispatch_once`` 直接调用 sender，
    不写库 —— 现有行为逐字不变。账本自身故障（缺表 / 库不可用）由
    ``dispatch_once`` 自己降级成直接发送（``enabled=False``），因此这里**不再**
    重试 sender：发送异常必须原样抛给 flush 的 except 分支，否则同一次 flush 会
    真的发两遍。

    ``idempotency_key`` / ``payload_digest`` 供 R10b 的微信边界使用：flush 与
    真实发送边界必须共享**同一个** key，否则一条消息会留下两条投递记录。
    """
    try:
        from services.reply_delivery import dispatch_once
    except Exception:  # pragma: no cover - 模块不可用时保持旧路径
        return {"enabled": False, "sent": bool(await sender())}

    return await dispatch_once(
        channel=channel,
        target_ref=target_ref,
        content=content,
        attachments=attachments,
        source_ref=source_ref,
        run_id=run_id,
        payload_meta=payload_meta,
        idempotency_key=idempotency_key,
        payload_digest=payload_digest,
        sender=sender,
    )


# ============== 草稿边界（R9 / T09） ==============
#
# AgentBuffer 是**可变草稿**：write/edit/stash/pop 都改 content + version。
# 投递的权威记录是 reply_deliveries（ReplyDelivery）。草稿这边只做两件事：
#   1. 记录来源（draft_origin = [{"run_id", "task_id"}, ...]）；
#   2. 不同 run 的草稿默认不得互相覆盖（除非显式 merge=True），并用
#      expected_version 条件更新，避免并发合并丢掉一方来源。

class DraftOwnershipError(Exception):
    """buffer 里已有另一个 run 的草稿，且调用方没有给出显式合并指令。"""

    def __init__(self, agent_hash: str, owners, incoming_run_id: Optional[str]):
        self.agent_hash = agent_hash
        self.owners = list(owners)
        self.incoming_run_id = incoming_run_id
        super().__init__(
            f"draft owned by another run: agent={agent_hash} "
            f"owners={self.owners} incoming={incoming_run_id}"
        )


class DraftVersionConflict(Exception):
    """条件更新失败：草稿版本已被并发写者推进（expected != actual）。"""

    def __init__(self, agent_hash: str, expected: int, actual: int):
        self.agent_hash = agent_hash
        self.expected = int(expected)
        self.actual = int(actual)
        super().__init__(
            f"draft version conflict: agent={agent_hash} "
            f"expected={self.expected} actual={self.actual}"
        )


class BufferVersionChanged(Exception):
    """单事务 flush 期间草稿版本已变化：不得清掉别人的内容，整笔回滚。"""

    def __init__(self, agent_hash: str, expected: int):
        self.agent_hash = agent_hash
        self.expected = int(expected)
        super().__init__(
            f"buffer version changed during flush: agent={agent_hash} "
            f"expected={self.expected} (transaction rolled back)"
        )


@dataclass
class DraftMergeResult:
    """一次草稿写入的结果（version / 来源 / 内容，全是草稿侧，不是投递）。"""

    agent_hash: str
    version: int
    content: str
    origins: List[Dict[str, Any]]
    created: bool


def _current_run_id() -> Optional[str]:
    """当前上下文的 run_id（R6 已建立的 run 级 ContextVar；没有则 None）。

    不新建第二套 run 上下文：直接读 ``execution_policy.current_budget_ledger()``
    的 ``run_id``。无 run 上下文（旧路径 / 直接调用）时返回 None，草稿退化为
    覆盖式写入，行为与 R9 之前一致。
    """
    try:
        from services.execution_policy import current_budget_ledger

        ledger = current_budget_ledger()
        if ledger is None:
            return None
        run_id = getattr(ledger, "run_id", None)
        return str(run_id) if run_id else None
    except Exception:  # pragma: no cover - 预算模块不可用时不阻塞草稿
        return None


def _normalize_origins(raw: Any) -> List[Dict[str, Any]]:
    """把 draft_origin（JSON）规范成 ``[{"run_id", "task_id"}]``，坏数据丢弃。"""
    origins: List[Dict[str, Any]] = []
    if not isinstance(raw, list):
        return origins
    for item in raw:
        if not isinstance(item, dict):
            continue
        run_id = item.get("run_id")
        task_id = item.get("task_id")
        entry = {
            "run_id": str(run_id) if run_id else None,
            "task_id": str(task_id) if task_id else None,
        }
        if entry["run_id"] is None and entry["task_id"] is None:
            continue
        if entry not in origins:
            origins.append(entry)
    return origins


def merge_draft(
    agent_hash: str,
    *,
    content: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
    run_id: Optional[str] = None,
    task_id: Optional[str] = None,
    expected_version: Optional[int] = None,
    merge: bool = False,
    mode: str = "replace",
) -> DraftMergeResult:
    """写一份**可变草稿**（条件更新），保留来源、拒绝跨 run 覆盖。

    参数
    ----
    mode: ``"replace"``（默认，覆盖 content/attachments）或 ``"append"``
        （追加，用于显式合并多来源草稿）。
    merge: 显式合并指令。buffer 里已有别的 run 的草稿时，``False`` 直接抛
        :class:`DraftOwnershipError`（不覆盖）；``True`` 才允许写入并把两方来源
        都保留。
    expected_version: 乐观并发。``None`` 时用本方法读到的版本作为守卫，
        因此并发写者仍只有一个能成功（另一个抛 :class:`DraftVersionConflict`）。

    实现：先读行拿 origins/版本 → 条件 ``UPDATE ... WHERE version = guard`` →
    rowcount==1 才算成功；rowcount==0 说明有并发写者，回读实际版本后抛冲突。
    """
    if mode not in ("replace", "append"):
        raise ValueError("mode 必须是 replace 或 append")
    db = SessionLocal()
    try:
        buf = (
            db.query(AgentBuffer)
            .filter(AgentBuffer.agent_hash == agent_hash)
            .with_for_update()
            .first()
        )
        origins = _normalize_origins(buf.draft_origin) if buf else []
        created = buf is None

        if created:
            current_version = 0
            current_content = ""
            current_attachments: List[Dict[str, Any]] = []
        else:
            current_version = int(buf.version or 0)
            current_content = buf.content or ""
            current_attachments = list(buf.attachments or [])

        if expected_version is not None and int(expected_version) != current_version:
            raise DraftVersionConflict(agent_hash, expected_version, current_version)

        owners = [o["run_id"] for o in origins if o.get("run_id")]
        if run_id and owners and run_id not in owners and not merge:
            raise DraftOwnershipError(agent_hash, owners, run_id)

        if mode == "append":
            new_content = current_content + (content or "")
            new_attachments = current_attachments + list(attachments or [])
        else:
            new_content = content or ""
            new_attachments = list(attachments or [])

        new_origins = list(origins)
        entry = {
            "run_id": str(run_id) if run_id else None,
            "task_id": str(task_id) if task_id else None,
        }
        if (entry["run_id"] or entry["task_id"]) and entry not in new_origins:
            new_origins.append(entry)

        guard = current_version
        now = datetime.utcnow()
        if created:
            buf = AgentBuffer(
                agent_hash=agent_hash,
                content=new_content,
                attachments=new_attachments,
                version=1,
                draft_origin=new_origins or None,
                created_at=now,
                updated_at=now,
            )
            db.add(buf)
            db.commit()
            return DraftMergeResult(agent_hash=agent_hash, version=1,
                                    content=new_content,
                                    origins=new_origins, created=True)

        from sqlalchemy import update as _sa_update

        res = db.execute(
            _sa_update(AgentBuffer)
            .where(
                AgentBuffer.agent_hash == agent_hash,
                AgentBuffer.version == guard,
            )
            .values(
                content=new_content,
                attachments=new_attachments,
                version=guard + 1,
                draft_origin=new_origins or None,
                updated_at=now,
            )
        )
        if res.rowcount != 1:
            db.rollback()
            actual = (
                db.query(AgentBuffer.version)
                .filter(AgentBuffer.agent_hash == agent_hash)
                .scalar()
            )
            raise DraftVersionConflict(agent_hash, guard, int(actual or 0))
        db.commit()
        return DraftMergeResult(agent_hash=agent_hash, version=guard + 1,
                                content=new_content, origins=new_origins,
                                created=False)
    finally:
        db.close()


# ============== 内部辅助函数 ==============

def _get_buffer(agent_hash: str) -> Optional[AgentBuffer]:
    """读取当前 Agent 的 buffer 行（不存在返回 None）"""
    db = SessionLocal()
    try:
        return (
            db.query(AgentBuffer)
            .filter(AgentBuffer.agent_hash == agent_hash)
            .first()
        )
    finally:
        db.close()


def _create_buffer_row(agent_hash: str) -> AgentBuffer:
    """创建初始空 buffer 行"""
    db = SessionLocal()
    try:
        buf = AgentBuffer(
            agent_hash=agent_hash,
            content="",
            attachments=[],
            version=0,
        )
        db.add(buf)
        db.commit()
        db.refresh(buf)
        return buf
    finally:
        db.close()


def _save_buffer(
    agent_hash: str,
    content: str,
    attachments: List[Dict[str, Any]],
    bump_version: bool = True,
) -> AgentBuffer:
    """写入或更新 buffer 行。bump_version=True 时 version 自增。"""
    db = SessionLocal()
    try:
        buf = (
            db.query(AgentBuffer)
            .filter(AgentBuffer.agent_hash == agent_hash)
            .with_for_update()
            .first()
        )
        if not buf:
            buf = AgentBuffer(
                agent_hash=agent_hash,
                content="",
                attachments=[],
                version=0,
            )
            db.add(buf)
            db.flush()
        buf.content = content
        buf.attachments = attachments or []
        if bump_version:
            buf.version = (buf.version or 0) + 1
        buf.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(buf)
        return buf
    finally:
        db.close()


def _clear_buffer(agent_hash: str) -> None:
    """清空 buffer 内容（保留行）"""
    db = SessionLocal()
    try:
        buf = (
            db.query(AgentBuffer)
            .filter(AgentBuffer.agent_hash == agent_hash)
            .first()
        )
        if buf:
            buf.content = ""
            buf.attachments = []
            buf.updated_at = datetime.utcnow()
            db.commit()
    finally:
        db.close()


def _consume_buffer_in_session(db, agent_hash: str, expected_version: int) -> bool:
    """在**调用方事务**内条件清空草稿（不 commit）。

    条件 ``version == expected_version``：flush 读到的草稿版本若已被并发写者
    推进，就命中 0 行 —— 调用方必须回滚，不能把别人新写的内容清掉。
    返回是否命中一行（与旧 ``_clear_buffer`` 语义一致：清 content/attachments、
    不动 version）。
    """
    from sqlalchemy import func as _sa_func
    from sqlalchemy import update as _sa_update

    res = db.execute(
        _sa_update(AgentBuffer)
        .where(
            AgentBuffer.agent_hash == agent_hash,
            # 旧行可能 version IS NULL（历史覆盖式写入）：按 0 处理，
            # 否则单事务模式下这类草稿永远消费不掉。
            _sa_func.coalesce(AgentBuffer.version, 0) == int(expected_version),
        )
        .values(content="", attachments=[], updated_at=datetime.utcnow())
    )
    return res.rowcount == 1


def _update_buffer_content(agent_hash: str, new_content: str, new_version: int) -> None:
    """更新 buffer 内容（不重置 attachments）。供 reply_buffer_edit 使用。"""
    db = SessionLocal()
    try:
        buf = (
            db.query(AgentBuffer)
            .filter(AgentBuffer.agent_hash == agent_hash)
            .first()
        )
        if buf:
            buf.content = new_content
            buf.version = new_version
            buf.updated_at = datetime.utcnow()
            db.commit()
    finally:
        db.close()


def _check_new_messages(
    agent_hash: str,
    channel: str,
    group_id: Optional[str],
    since: datetime,
) -> List[Dict[str, Any]]:
    """
    TOCTOU 检查：自 since 之后目标渠道是否有新消息。

    Returns:
        新消息列表（含 sender / content / created_at），可能为空列表
    """
    if channel == "group" and group_id:
        from models.group import GroupMessage
        db = SessionLocal()
        try:
            rows = (
                db.query(GroupMessage)
                .filter(
                    GroupMessage.group_id == group_id,
                    GroupMessage.created_at > since,
                )
                .order_by(GroupMessage.created_at.asc())
                .limit(20)
                .all()
            )
            return [
                {
                    "sender_type": r.sender_type,
                    "sender_hash": r.sender_hash,
                    "content": (r.content or "")[:500],
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]
        finally:
            db.close()
    # direct 渠道暂不查 DB；返回空，由 Agent 自行处理
    return []


async def _send_to_group(
    group_id: str,
    sender_hash: str,
    content: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
    *,
    session=None,
    run_id: Optional[str] = None,
    dispatch: bool = True,
) -> str:
    """走 group_service.on_message 把消息入库（async 版本，可在 async 上下文被 await）。

    R10a：``session`` 给定时消息写入**调用方事务**（不 commit、不自行分发），
    ``run_id`` 随本次发送传递（来源是 R6 的 ``current_budget_ledger().run_id``，
    不新建第二套上下文；delivery 账本由 flush 边界用同一 run_id 写入）。
    """
    # B4：群聊双路径状态收口 —— 解析 Runtime 登记的同一模块级单例，不再每请求
    # 新建 GroupDispatchService()（新实例持空 _running_tasks/_round_active，会让
    # 去重/级联守卫与 finally 在 router(user→群, routers/group.py:420) 与
    # flush(agent→群) 两条 on_message 路径间失效；符号核查 §2 / 方案 A.3）。
    import app_runtime
    svc = app_runtime.resolve_group_dispatch_service()
    msg_id = await svc.on_message(
        group_id=group_id,
        sender_type="agent",
        sender_hash=sender_hash,
        content=content,
        attachments=attachments,
        session=session,
        run_id=run_id,
        dispatch=dispatch,
    )
    return msg_id


async def _flush_group_single_transaction(
    *,
    agent_hash: str,
    group_id: str,
    content: str,
    attachments: Optional[List[Dict[str, Any]]],
    buffer_version: int,
    run_id: Optional[str],
    source_ref: str,
    payload_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """R10a：群聊发送的**单事务**投递边界（flag 缺省关闭）。

    同一 session 内的顺序（方案 §5.7 第 2 条）：

      1. ``reply_deliveries`` 入队 ``pending``（幂等键 = derive_delivery_key，
         origin 优先用 R6 的 run_id，无 run 才回落到 source_ref）；
      2. 写本地可见消息 ``GroupMessage``；
      3. 条件消费草稿（``version == buffer_version``）；
      4. 投递落 ``delivered``；
      5. commit。

    任一步失败 ⇒ rollback：GroupMessage / delivery / 草稿消费**全部不留**，
    不再有「pending 或本地消息只写了一半」的崩溃窗口。成员分发与回链在 commit
    之后（LLM/IRQ 不能占着写事务，也不能因分发失败而回滚已提交的投递）。

    返回与 ``dispatch_once`` 同形的 dict，另加 ``msg_id``。
    """
    from services.reply_delivery import (
        DeliveryStateError,
        ReplyDeliveryStore,
        canonical_payload_digest,
        derive_delivery_key,
    )

    digest = canonical_payload_digest(content, attachments)
    target_ref = _delivery_target_ref("group", group_id=group_id)
    key = derive_delivery_key(
        channel="group", target_ref=target_ref, payload_digest=digest,
        run_id=run_id, source_ref=source_ref,
    )
    store = ReplyDeliveryStore()
    db = SessionLocal()
    msg_id: Optional[str] = None
    try:
        result = store.enqueue_in_session(
            db,
            channel="group",
            target_ref=target_ref,
            payload_digest=digest,
            idempotency_key=key,
            run_id=run_id,
            payload_meta=payload_meta,
        )
        if not result.should_send:
            # 已投递/unknown：不重复发。仅当草稿版本仍匹配时清空（重放不误删
            # 并发写入的新草稿）；清不掉也不算失败。
            _consume_buffer_in_session(db, agent_hash, buffer_version)
            db.commit()
            return {
                "enabled": True,
                "delivery_id": result.delivery_id,
                "created": result.created,
                "deduplicated": True,
                "sent": False,
                "state": result.state,
                "idempotency_key": result.idempotency_key,
                "error_code": result.error_code,
                "msg_id": None,
            }

        msg_id = await _send_to_group(
            group_id=group_id,
            sender_hash=agent_hash,
            content=content,
            attachments=attachments,
            session=db,
            run_id=run_id,
            dispatch=False,
        )
        if not _consume_buffer_in_session(db, agent_hash, buffer_version):
            raise BufferVersionChanged(agent_hash, buffer_version)
        if not store.mark_delivered_in_session(db, result.delivery_id):
            raise DeliveryStateError(
                "群消息已写入但投递状态未能落 delivered（整笔回滚）")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    # commit 之后：成员分发（LLM/IRQ）与回链失败都不影响已提交的投递。
    try:
        import app_runtime

        svc = app_runtime.resolve_group_dispatch_service()
        await svc.dispatch_after_commit(group_id, agent_hash)
    except Exception as exc:  # noqa: BLE001 - 已提交，分发失败只记 warning
        logger.warning(
            f"[ReplyBuffer] 群消息已提交但成员分发失败 group={group_id}: {exc}")

    return {
        "enabled": True,
        "delivery_id": result.delivery_id,
        "created": result.created,
        "deduplicated": False,
        "sent": True,
        "state": "delivered",
        "idempotency_key": result.idempotency_key,
        "error_code": None,
        "msg_id": msg_id,
    }


def _save_group_message_direct(
    group_id: str,
    sender_hash: str,
    content: str,
    attachments: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """直接 INSERT 一条 GroupMessage（用于同步上下文，如 coprocessor cron）。"""
    import uuid as _uuid
    from models.group import GroupMessage
    db = SessionLocal()
    try:
        msg_id = str(_uuid.uuid4())
        msg = GroupMessage(
            id=msg_id,
            group_id=group_id,
            sender_type="agent",
            sender_hash=sender_hash,
            content=content,
            message_type="text",
            attachments=attachments,
            mentions=[],
            round=0,
            created_at=datetime.utcnow(),
        )
        db.add(msg)
        db.commit()
        # ⚠️ 不在这里调 dispatch_to_members（它会通过 ChatService 双写 GroupMessage 泄漏）
        # IM Agent 的回链由 _trigger_re_dispatch 通过 InterruptController IRQ 路径处理
        return msg_id
    finally:
        db.close()


# ============== 非群渠道推送（Web / WeChat / Desktop 私聊） ==============

async def _push_direct_response(
    channel: str,
    agent_hash: str,
    content: str,
    user_id: Optional[int] = None,
    to_user_id: Optional[str] = None,
    msg_id: Optional[str] = None,
    session_id: Optional[str] = None,
    delivery_key: Optional[str] = None,
    attachments: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """将 Agent 私聊响应推回原渠道（IM Agent 统一 buffer 路径的终端）。

    - wechat: 通过 wechat_service.send_message 推送给微信用户
    - web/desktop: 通过 ClientConnectionManager (WebSocket) 推送给前端
                   推完后 ChatHistory 仍由 ChatService 在 chat() 末尾写入。

    R10b：微信发送是**外部副作用**，DB 事务覆盖不了发送本身。``delivery_key``
    是 flush 边界派生好的稳定幂等键（无则用 session_id / msg_id / agent_hash
    这些稳定标识现场派生），传给 ``send_message`` 后由它在真实发送边界完成
    「``pending`` → 发送 → ``delivered``/``failed``」。同一次逻辑投递重试得到
    同一个 key，因此不会重复发一条。

    R10c：desktop 的 WS 推送同样是外部副作用，形态与微信一致（**不是** DB
    事务）：在推送边界走 ``dispatch_once``「先落 ``pending`` → WS 推送 →
    ``delivered``/``failed``」。target 用 ``desktop:{client_id}``（user_id /
    session_id / msg_id / agent_hash 中稳定者），origin 用 ``session:{id}`` /
    ``msg:{id}`` / ``agent:{hash}``；key 稳定 ⇒ 同一次投递重试不会重复推送。
    ``attachments`` 只参与 digest（WS 事件本身仍只承载正文），使 flush 边界与
    本函数派生同一个 key。web 分支保持旧行为（投递账本由 flush 外层负责）。

    静默降级契约（graceful degradation contract）：
        本函数**绝不抛异常**给 LLM。任何推送失败（WS 未连接 / 发送过程中断 /
        wechat API 报错 / manager 加载异常）都会被捕获并返回 False。
        调用方据此向 LLM 返回"已写入 ChatHistory"的成功消息（不是 Error），
        用户下次打开对话时仍可看到完整历史。

    Returns:
        True 表示已发送；False 表示通道空闲或推送失败（用户离线/离开）。
        调用方应将 False 视为"消息已持久化但未实时推送"，无需重试。
    """
    try:
        if channel == "wechat":
            if not to_user_id:
                logger.warning(f"[PushResponse] wechat 渠道缺少 to_user_id, agent={agent_hash}")
                return False
            key = delivery_key
            if not key:
                origin = (
                    f"session:{session_id}" if session_id
                    else f"msg:{msg_id}" if msg_id
                    else f"agent:{agent_hash}"
                )
                key, _digest = _stable_delivery_key(
                    channel="wechat",
                    target_ref=f"wechat:{to_user_id}",
                    content=content,
                    source_ref=origin,
                )
            try:
                from services.wechat_service import wechat_service as _wxs
                ok = await _wxs.send_message(
                    to_user_id=to_user_id,
                    text=content,
                    agent_hash=agent_hash,
                    delivery_key=key,
                    delivery_meta={
                        "channel": "wechat",
                        "session_id": session_id,
                        "msg_id": msg_id,
                    },
                )
                logger.info(
                    f"[PushResponse] wechat ok={ok} agent={agent_hash} to={to_user_id[:20]} "
                    f"content_len={len(content)}"
                )
                return ok
            except Exception as e:
                logger.warning(f"[PushResponse] wechat 发送失败: {e}")
                return False

        # web / desktop：通过 WS 推送
        # R11b：经 app_runtime 通知端口推送，不再 import routers.client_ws；
        # 端口未注册 = 没有可用传输层，按既有「WS 未连接」语义返回 False。
        notifier = get_client_notifier()
        if notifier is None:
            logger.warning(
                f"[PushResponse] WS 通知端口未注册 agent={agent_hash} "
                f"channel={channel}, 响应仅保存到 ChatHistory"
            )
            return False

        if not notifier.is_connected:
            logger.warning(
                f"[PushResponse] WS 未连接 agent={agent_hash} channel={channel}, "
                f"响应仅保存到 ChatHistory（用户可下次进入会话时查看）"
            )
            return False

        from datetime import datetime as _dt
        ts = _dt.utcnow().isoformat() + "Z"

        if channel == "desktop":
            # R10c：desktop 推送是**外部副作用**，不能塞进 DB 事务。正确形态是
            # 在发送边界「先落 pending → WS 推送 → 终态」，key 来自稳定来源
            # （session / msg / agent），同一次投递重试不会重复推送。
            target_ref = _desktop_target_ref(
                user_id=user_id, session_id=session_id, msg_id=msg_id,
                agent_hash=agent_hash,
            )
            key = delivery_key
            if not key:
                origin = (
                    f"session:{session_id}" if session_id
                    else f"msg:{msg_id}" if msg_id
                    else f"agent:{agent_hash}"
                )
                key, _digest = _stable_delivery_key(
                    channel="desktop",
                    target_ref=target_ref,
                    content=content,
                    attachments=attachments,
                    source_ref=origin,
                )

            async def _send_desktop_events() -> bool:
                """真实 WS 推送：协议逐字不变（chat_reply + chat_event done）。"""
                await notifier.send({
                    "type": "chat_reply",
                    "id": msg_id or "",
                    "text": content,
                    "agent": agent_hash,
                    "timestamp": ts,
                })
                await notifier.send({
                    "type": "chat_event",
                    "id": msg_id or "",
                    "kind": "done",
                    "data": {"session_id": session_id or ""},
                    "timestamp": ts,
                })
                return True

            try:
                from services.reply_delivery import dispatch_once
            except Exception:  # pragma: no cover - 投递模块不可用时保持旧路径
                return bool(await _send_desktop_events())

            delivery = await dispatch_once(
                channel="desktop",
                target_ref=target_ref,
                content=content,
                attachments=attachments,
                idempotency_key=key,
                sender=_send_desktop_events,
                payload_meta={
                    "channel": "desktop",
                    "agent_hash": agent_hash,
                    "user_id": user_id,
                    "session_id": session_id,
                    "msg_id": msg_id,
                    "content_len": len(content or ""),
                    "attachment_count": len(attachments or []),
                },
            )
            if delivery.get("deduplicated"):
                logger.info(
                    f"[PushResponse] desktop 幂等命中 agent={agent_hash} "
                    f"key={str(delivery.get('idempotency_key'))[:48]}"
                )
                # 此前已投递：不再推送，但对调用方仍算「已送达」。
                return True
            logger.info(
                f"[PushResponse] desktop sent={delivery.get('sent')} "
                f"agent={agent_hash} session={session_id or '-'}"
            )
            return bool(delivery.get("sent"))
        else:
            # web: direct_message_reply 事件
            await notifier.send({
                "type": "direct_message_reply",
                "agent_hash": agent_hash,
                "user_id": user_id,
                "msg_id": msg_id or "",
                "session_id": session_id or "",
                "channel": channel,
                "content": content,
                "timestamp": ts,
            })
            # Gen 2 IM Agent 灰度字流：flush 成功后推 confirm，让前端把同 session 的灰字变成黑字。
            # 不影响 Classic Agent / desktop 路径。
            if channel in ("web", "mobile") and session_id:
                try:
                    from services.interrupt_controller import WorkSessionManager
                    _ws = WorkSessionManager.instance().get(agent_hash)
                except Exception:
                    _ws = None
                await notifier.send({
                    "type": "confirm",
                    "event": "confirm",
                    "channel": channel,
                    "agent_hash": agent_hash,
                    "user_id": user_id,
                    "session_id": session_id or "",
                    "msg_id": msg_id or "",
                    "content": content,
                    "timestamp": ts,
                })
                if _ws is not None:
                    _ws.draft_buffers.pop(session_id, None)
        logger.info(
            f"[PushResponse] {channel} ok agent={agent_hash} "
            f"response_len={len(content)}"
        )
        return True
    except Exception as e:
        logger.warning(f"[PushResponse] {channel} push failed: {e}")
        return False


# ============== 回链触发（flush 到群后异步分发到其他 IM Agent） ==============

def _prepare_durable_notification(interrupt, *, dedup_key: str) -> bool:
    """**先写持久化通知，再唤醒本进程**（R8b）。

    返回 True 表示调用方可以 ``dispatch``（已记录 / flag 关闭 / 记录失败时退化）；
    返回 False 表示同一去重键的通知已存在 —— 重复通知，调用方**不得**再次投递。

    去重键由来源派生（群 id + 内容摘要 + 目标 agent），因此同一条群消息的重复回链
    （flush 重试、进程重启后重放）只会唤醒一次。记录只存最小 metadata，不落正文。
    """
    try:
        from services.interrupt_controller import (
            DurableInterruptLog,
            durable_irq_enabled,
        )
    except Exception:  # pragma: no cover - 模块不可用时保持旧路径
        return True
    if not durable_irq_enabled():
        return True
    payload = getattr(interrupt, "payload", None) or {}
    try:
        log = DurableInterruptLog()
        result = log.record_pending(
            irq_type=interrupt.irq_type,
            agent_hash=interrupt.agent_hash,
            run_id=payload.get("run_id"),
            dedup_key=dedup_key,
            payload=payload,
            source="reply_buffer",
        )
    except Exception as exc:  # noqa: BLE001 - 记录失败不丢回链（退化进程内）
        logger.warning(f"[BufferFlush] durable 通知写入失败，退化进程内投递: {exc}")
        return True
    if not result.created:
        logger.info(
            f"[BufferFlush] 重复通知已抑制 key={dedup_key} status={result.status}")
        return False
    interrupt.record_id = result.record_id
    return True


def _trigger_re_dispatch(agent_hash: str, group_id: str, content: str) -> None:
    """flush 成功后异步触发群内其他 IM Agent 的回链（不阻塞 flush 返回）。"""
    import asyncio
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_do_re_dispatch(agent_hash, group_id, content))
    except RuntimeError:
        # 无运行中的事件循环（极少数同步上下文）——降级为新线程跑
        import threading
        # B3: 子线程 asyncio.run 不继承 contextvars；把调用方 context 带进
        # 线程体，_do_re_dispatch 内的 SessionLocal()/IRQ 派发才命中正确 runtime。
        threading.Thread(
            target=contextvars.copy_context().run,
            args=(lambda: asyncio.run(_do_re_dispatch(agent_hash, group_id, content)),),
            daemon=True,
        ).start()


async def _do_re_dispatch(agent_hash: str, group_id: str, content: str) -> None:
    """异步回链分发：找群内其他 IM Agent，触发一个（轮流）。"""
    # 局部导入避免循环依赖（interrupt_controller 可能被 router 反向 import）
    from models.agent_profile import AgentProfile
    from models.database import SessionLocal
    from models.group import GroupMember
    from services.interrupt_controller import (
        Interrupt,
        InterruptController,
        InterruptType,
        Priority,
    )

    try:
        db = SessionLocal()
        try:
            members = db.query(GroupMember).filter(
                GroupMember.group_id == group_id,
                GroupMember.agent_hash != "",
                GroupMember.agent_hash != agent_hash,
            ).all()
            im_hashes = [
                m.agent_hash for m in members
                if db.query(AgentProfile)
                .filter(
                    AgentProfile.hash == m.agent_hash,
                    AgentProfile.agent_mode == "im",
                ).first()
            ]
            if not im_hashes:
                return

            # 用「哈希（昵称）」称呼发送者
            _sender_profile = db.query(AgentProfile).filter(
                AgentProfile.hash == agent_hash
            ).first()
            _sender_name = (
                f"{agent_hash}（{_sender_profile.name}）"
                if _sender_profile and _sender_profile.name else agent_hash
            )

            # 按 hash 排序轮流触发第一个（避免同时回复导致双倍消息）
            im_hashes_sorted = sorted(im_hashes)
            # 广播给所有其他 IM Agent（TOCTOU 注入 + 原子 flush 保证时序）
            ic = InterruptController.instance()
            # R8b：同一 (群, 内容, 目标 Agent) 的回链通知先落 durable 记录；重复通知
            # （flush 重试 / 重启重放）不再唤醒进程。
            content_digest = hashlib.sha256(
                (content or "").encode("utf-8")).hexdigest()[:16]
            for target in im_hashes_sorted:
                interrupt = Interrupt(
                    irq_type=InterruptType.MESSAGE,
                    agent_hash=target,
                    priority=Priority.HIGH,
                    payload={
                        "group_id": group_id,
                        "channel": "group",
                        "irq_round": 1,
                        "trigger_content": content[:500],
                        "trigger_sender": _sender_name,
                    },
                )
                if not _prepare_durable_notification(
                    interrupt,
                    dedup_key=f"redispatch:{group_id}:{content_digest}:{target}",
                ):
                    continue
                ic.dispatch(interrupt)
            logger.info(
                f"[BufferFlush] 回链广播 agent={agent_hash} → {im_hashes_sorted}"
            )
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"[BufferFlush] 回链触发失败: {e}")


# ============== Mixin ==============

class ReplyBufferToolsMixin(AgentToolsServiceBase):
    """ReplyBuffer 工具 Mixin"""

    @tool(
        name="reply_buffer_write",
        description="在群聊的输入框中输入你想要发送的消息。写入后必须调用 reply_buffer_flush 才会正式发出。这是群聊发言的第一步。",
        category="agent",
    )
    async def reply_buffer_write(
        self,
        content: str,
        attachments: Optional[List[Dict[str, Any]]] = None,
        merge_from_other_run: bool = False,
    ) -> str:
        """
        Args:
            content: 消息内容
            attachments: 附件列表，每项包含 type(file/image), path(VFS路径), caption(可选说明)
            merge_from_other_run: 仅当 buffer 里已有**另一个运行**的草稿、而你确实要
                把两段并成一条时才设为 true（追加合并，两方来源都保留）。缺省 false：
                遇到别人的草稿会拒绝写入，不覆盖。
        """
        if not isinstance(content, str):
            return "Error: content 必须是字符串"

        # 验证 attachments 结构（宽松校验）
        atts = attachments or []
        for i, a in enumerate(atts):
            if not isinstance(a, dict):
                return f"Error: attachments[{i}] 不是 dict"
            if a.get("type") not in ("file", "image", None):
                return f"Error: attachments[{i}].type 必须是 file/image"

        # 检查是否覆盖（只用于提示文案；真正的写入走条件更新）
        existing = _get_buffer(self.agent_hash)
        overwritten = bool(existing and (existing.content or existing.attachments))

        # R9：草稿是可变草稿，不是投递记录；不同 run 的草稿默认不互相覆盖。
        try:
            result = merge_draft(
                self.agent_hash,
                content=content,
                attachments=atts,
                run_id=_current_run_id(),
                merge=bool(merge_from_other_run),
                mode="append" if merge_from_other_run else "replace",
            )
        except DraftOwnershipError as exc:
            owners = "、".join(str(o) for o in exc.owners[:3]) or "未知"
            return (
                "⚠️ 这个 buffer 里已有**另一个运行**的草稿（run: "
                f"{owners}），本次未写入（避免覆盖别人的草稿）。\n"
                "如果你确实要把两段并成一条，请再调用一次并带 "
                "merge_from_other_run=True。"
            )
        except DraftVersionConflict as exc:
            return (
                f"⚠️ 草稿版本已被并发修改（期望 v{exc.expected}，实际 v{exc.actual}），"
                "本次未写入。请重新 reply_buffer_write 写入（会基于最新内容）。"
            )

        suffix = ""
        if overwritten:
            suffix = "\n⚠️ 已覆盖上一条 buffer 内容"
        if merge_from_other_run:
            suffix = "\n🔗 已与其他运行的草稿合并（来源已保留）"
        att_str = f"\n📎 附件数: {len(atts)}" if atts else ""
        return f"✅ Buffer 已写入{att_str}（待 flush，version={result.version}）{suffix}"

    @tool(
        name="reply_buffer_flush",
        description=(
            "敲下回车，将输入框中的内容正式发送出去（群聊/私聊/web/wechat/desktop 通用）。"
            "调用前必须先调用 reply_buffer_write。"
            "不调这个，没人能看到你说的话——无论是群里还是私聊。"
        ),
        category="agent",
    )
    async def reply_buffer_flush(
        self,
        channel: str,
        group_id: Optional[str] = None,
        to_user_id: Optional[str] = None,
        user_id: Optional[int] = None,
        session_id: Optional[str] = None,
        msg_id: Optional[str] = None,
        to: Optional[str] = None,
    ) -> str:
        """
        Args:
            channel: 发送渠道
                - "group"   : 群聊，写 GroupMessage + 触发群内其他 IM Agent 回链
                - "web"     : Web 私聊，通过 WebSocket 推回前端
                - "wechat"  : 微信私聊，通过微信 API 发送给用户
                - "desktop" : Desktop 客户端私聊，通过 WebSocket 推送 chat_reply 事件
            group_id:   channel="group" 时必填，群 ID（UUID）
            to_user_id: channel="wechat" 时必填，微信用户 ID（open_id 等）
            user_id:    channel="web" / "desktop" 时使用，平台用户 ID
            session_id: channel="web" 时可选，SSE 会话标识
            msg_id:     channel="desktop" 时使用，跟踪原始消息 ID
            to:         人类可读目标描述（仅供日志/调试，不会真正用于寻址）
        """
        valid_channels = ("group", "web", "wechat", "desktop")
        if channel not in valid_channels:
            return f"Error: channel 必须是 {valid_channels}"

        buf = _get_buffer(self.agent_hash)
        if not buf or not buf.content:
            return "⚠️ 缓冲区为空，没什么可发的"

        # TOCTOU 检查：仅 group 渠道有意义（消息在 GroupMessage 中可查）
        new_msgs: List[Dict[str, Any]] = []
        if channel == "group" and group_id:
            try:
                new_msgs = _check_new_messages(
                    self.agent_hash, channel, group_id, buf.updated_at
                )
            except Exception as e:
                logger.warning(f"[ReplyBuffer] TOCTOU 检查失败 {e}")

        if new_msgs:
            # 把新消息注入给 LLM —— 提示先修改再 flush
            lines = [f"⚠️ 自写入 buffer 后群内新增 {len(new_msgs)} 条消息，未发送。请先评估是否需要修改 buffer 内容。", ""]
            for m in new_msgs[:10]:
                sender = f"{m['sender_type']}:{m['sender_hash'] or '?'}"
                content_preview = (m.get("content") or "").replace("\n", " ")[:120]
                lines.append(f"  - [{sender}] {content_preview}")
            lines.append("")
            lines.append("👉 你可以：")
            lines.append("  1. reply_buffer_write(...) 修改内容")
            lines.append("  2. reply_buffer_cancel() 取消发送")
            lines.append("  3. 直接再次 reply_buffer_flush() 忽略新消息强行发送（第二次不再检查）")
            return "\n".join(lines)

        # 执行发送：按渠道路由（R9：发送边界套 ReplyDelivery —— 先落 pending、再发送、
        # 发送后落终态）。幂等键里的 draft 版本 = buffer.version：同一次草稿的重试得到
        # 同一个 key（失败可重试、不会重复投递）；新的 write 必然 bump version，
        # 因此两条内容相同的独立消息不会被误判成重复。
        source_ref = f"buf:{self.agent_hash}:v{buf.version or 0}"
        meta = {
            "channel": channel,
            "agent_hash": self.agent_hash,
            "content_len": len(buf.content or ""),
            "attachment_count": len(buf.attachments or []),
        }
        try:
            if channel == "group":
                if not group_id:
                    return "Error: channel=group 时必须提供 group_id"
                # R10a：run_id 取自 R6 的 run 级 ContextVar（current_budget_ledger），
                # 不新建第二套上下文；无 run 上下文时 None = 旧行为。
                run_id = _current_run_id()

                if _group_single_tx_enabled():
                    # 单事务：delivery pending → GroupMessage → 条件消费草稿 →
                    # delivered 同一 session；失败整笔回滚（见 helper 文档）。
                    delivery = await _flush_group_single_transaction(
                        agent_hash=self.agent_hash,
                        group_id=group_id,
                        content=buf.content,
                        attachments=buf.attachments,
                        buffer_version=buf.version or 0,
                        run_id=run_id,
                        source_ref=source_ref,
                        payload_meta={**meta, "group_id": group_id},
                    )
                    if delivery.get("deduplicated"):
                        return (
                            f"✅ 这条消息此前已投递过（幂等键命中，本次未重复发送）| "
                            f"群 #{group_id} | delivery={str(delivery.get('delivery_id'))[:8]}"
                        )
                    _trigger_re_dispatch(self.agent_hash, group_id, buf.content)
                    return (
                        f"✅ 消息已发送到 群 #{group_id}"
                        f"（msg_id={delivery.get('msg_id')}）"
                    )

                sent_holder = {"msg_id": ""}

                async def _group_sender() -> bool:
                    sent_holder["msg_id"] = await _send_to_group(
                        group_id=group_id,
                        sender_hash=self.agent_hash,
                        content=buf.content,
                        attachments=buf.attachments,
                    )
                    return bool(sent_holder["msg_id"])

                delivery = await _dispatch_flush(
                    channel="group",
                    target_ref=_delivery_target_ref("group", group_id=group_id),
                    content=buf.content,
                    attachments=buf.attachments,
                    source_ref=source_ref,
                    sender=_group_sender,
                    run_id=run_id,
                    payload_meta={**meta, "group_id": group_id},
                )
                if delivery.get("deduplicated"):
                    _clear_buffer(self.agent_hash)
                    return (
                        f"✅ 这条消息此前已投递过（幂等键命中，本次未重复发送）| "
                        f"群 #{group_id} | delivery={str(delivery.get('delivery_id'))[:8]}"
                    )
                if not delivery.get("sent"):
                    return (
                        "⚠️ 群消息发送未确认（已记录为可重试的投递失败，buffer 保留）\n"
                        "可以稍后再次 reply_buffer_flush() 重试"
                    )
                _clear_buffer(self.agent_hash)
                # ✅ flush 成功后触发回链（异步，不阻塞 flush 返回）
                _trigger_re_dispatch(self.agent_hash, group_id, buf.content)
                target = f"群 #{group_id}"
                return f"✅ 消息已发送到 {target}（msg_id={sent_holder['msg_id']}）"

            # channel ∈ {web, wechat, desktop}：推回原渠道
            # ChatHistory 由 ChatService 在 chat() 末尾写入，无需在此重复保存

            # R10b：微信发送是外部副作用，key 在 flush 边界派生后一路传进
            # ``send_message`` 的真实发送边界；两边共用同一 key ⇒ 一条 delivery
            # 行、pending → 发送 → 终态，不会因为「flush 一条 + 发送一条」双记。
            # R10c：desktop 同理（WS 推送是外部副作用），flush 边界派生的 key
            # 同时传给外层 ``_dispatch_flush`` 与 ``_push_direct_response`` 内的
            # 真实推送边界，一条消息只留一条 delivery 行。web 仍由外层负责。
            if channel == "desktop":
                target_ref = _desktop_target_ref(
                    user_id=user_id,
                    session_id=session_id,
                    msg_id=msg_id,
                    agent_hash=self.agent_hash,
                )
            else:
                target_ref = _delivery_target_ref(
                    channel, to_user_id=to_user_id, user_id=user_id,
                    msg_id=msg_id)
            direct_key = None
            direct_digest = None
            if channel in ("wechat", "desktop"):
                direct_key, direct_digest = _stable_delivery_key(
                    channel=channel,
                    target_ref=target_ref,
                    content=buf.content,
                    # 微信只发正文；desktop 的 WS 事件同样只承载正文（附件不参与
                    # 实际推送）。digest 必须与真实发送边界一致，否则同 key 异
                    # digest 会冲突。
                    attachments=None if channel == "wechat" else buf.attachments,
                    source_ref=source_ref,
                )

            async def _direct_sender() -> bool:
                return await _push_direct_response(
                    channel=channel,
                    agent_hash=self.agent_hash,
                    content=buf.content,
                    user_id=user_id,
                    to_user_id=to_user_id,
                    msg_id=msg_id,
                    session_id=session_id,
                    delivery_key=direct_key,
                    attachments=buf.attachments,
                )

            delivery = await _dispatch_flush(
                channel=channel,
                target_ref=target_ref,
                content=buf.content,
                attachments=buf.attachments,
                source_ref=source_ref,
                sender=_direct_sender,
                idempotency_key=direct_key,
                payload_digest=direct_digest,
                payload_meta={
                    **meta,
                    "user_id": user_id,
                    "session_id": session_id,
                    "msg_id": msg_id,
                },
            )
            _clear_buffer(self.agent_hash)
            preview = buf.content[:80] + ("..." if len(buf.content) > 80 else "")
            if delivery.get("deduplicated"):
                return (
                    f"✅ 这条消息此前已投递过（幂等键命中，本次未重复发送）| {channel} | "
                    f"delivery={str(delivery.get('delivery_id'))[:8]}\n内容预览：{preview}"
                )
            if delivery.get("sent"):
                target_desc = to or (
                    f"微信用户 {to_user_id[:12]}..." if to_user_id
                    else f"用户 #{user_id}" if user_id
                    else "用户"
                )
                return f"✅ 消息已通过 {channel} 推送 | 目标：{target_desc} | 内容：{preview}"
            # WS 离线 / wechat 失败等：消息已写 ChatHistory，用户下次可见
            return (
                f"⚠️ {channel} 推送失败（用户可能离线），消息已写入个人 ChatHistory\n"
                f"内容预览：{preview}"
            )
        except Exception as e:
            logger.exception(f"[ReplyBuffer] flush 失败: {e}")
            return f"Error: 发送失败: {e}"

    @tool(
        name="reply_buffer_cancel",
        description="取消缓冲区的消息。清空当前 buffer 内容（不影响 stash）。",
        category="agent",
    )
    async def reply_buffer_cancel(self) -> str:
        buf = _get_buffer(self.agent_hash)
        if not buf or not buf.content:
            return "📭 缓冲区为空，无需取消"
        _clear_buffer(self.agent_hash)
        return "🗑️ Buffer 已清空，消息取消发送"

    @tool(
        name="reply_buffer_stash",
        description=(
            "暂存当前 buffer 到 stash（覆盖旧 stash），并清空当前 buffer。"
            "用于临时切换话题（先存好手头的回复，回头再 pop 回来再发）。"
        ),
        category="agent",
    )
    async def reply_buffer_stash(self) -> str:
        buf = _get_buffer(self.agent_hash)
        if not buf or not buf.content:
            return "📭 缓冲区为空，没东西可暂存"
        db = SessionLocal()
        try:
            buf = (
                db.query(AgentBuffer)
                .filter(AgentBuffer.agent_hash == self.agent_hash)
                .first()
            )
            buf.stash_content = buf.content
            buf.stash_attachments = buf.attachments
            buf.stash_version = buf.version
            buf.stashed_at = datetime.utcnow()
            buf.content = ""
            buf.attachments = []
            buf.updated_at = datetime.utcnow()
            db.commit()
            return "📦 Buffer 已暂存到 stash，当前 buffer 已清空"
        finally:
            db.close()

    @tool(
        name="reply_buffer_pop",
        description=(
            "从 stash 恢复最近一次暂存的 buffer，覆盖当前 buffer。"
            "如果当前 buffer 有内容，会被 stash 恢复的内容覆盖（结果会提示）。"
        ),
        category="agent",
    )
    async def reply_buffer_pop(self) -> str:
        buf = _get_buffer(self.agent_hash)
        if not buf or not buf.stash_content:
            return "📭 Stash 为空，没有可恢复的 buffer"
        db = SessionLocal()
        try:
            buf = (
                db.query(AgentBuffer)
                .filter(AgentBuffer.agent_hash == self.agent_hash)
                .first()
            )
            overwritten = bool(buf.content or buf.attachments)
            buf.content = buf.stash_content
            buf.attachments = buf.stash_attachments or []
            buf.version = (buf.version or 0) + 1
            buf.updated_at = datetime.utcnow()
            # stash 仍保留，允许再次 pop（设计选择：保留 stash 副本）
            db.commit()
            suffix = "\n⚠️ 已覆盖当前 buffer" if overwritten else ""
            return f"📤 Stash 已恢复到 buffer（version={buf.version}）{suffix}"
        finally:
            db.close()

    @tool(
        name="reply_buffer_edit",
        description=(
            "修改缓冲区中的已有内容。用 old_string 唯一匹配后替换为 new_string。"
            "适用于写完后发现有个别字词需要修改的场景（不重写全文）。"
            "如果匹配不到或匹配到多处则拒绝修改。"
        ),
        category="agent",
    )
    async def reply_buffer_edit(self, old_string: str, new_string: str) -> str:
        """
        Args:
            old_string: 要被替换的旧文本（必须唯一匹配）
            new_string: 替换后的新文本
        """
        buf = _get_buffer(self.agent_hash)
        if not buf:
            return "⚠️ 缓冲区为空，无法编辑"

        if not buf.content:
            return "⚠️ 缓冲区为空，无法编辑"

        count = buf.content.count(old_string)
        if count == 0:
            return "⚠️ 未找到匹配的文本"
        elif count > 1:
            return f"⚠️ 匹配到 {count} 处，文本不唯一，无法精确替换"

        new_content = buf.content.replace(old_string, new_string, 1)
        _update_buffer_content(self.agent_hash, new_content, buf.version + 1)
        return f"✅ 已编辑缓冲区：替换了 1 处"


__all__ = ["ReplyBufferToolsMixin", "AgentBuffer"]
