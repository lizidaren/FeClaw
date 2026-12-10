r"""R9 commit3 —— cron occurrence 去重（同一 occurrence 只投递一次）。

需求（方案 §5.7 第 6 条 / §R9 第 4 条、T09）
-------------------------------------------
1. 定时任务按 ``(task_id, occurrence_at)`` 去重：**同一 occurrence 只投递一次**
   （重启、重试、调度器重复触发都算）。
2. 错过窗口的 occurrence **不补发一堆积压**：只允许最近一个仍在宽限内的
   occurrence 触发，更早的一律丢弃（明确 misfire 规则）。
3. 不同 task 互不影响（同 occurrence_at 也不同键）。
4. 只在显式 flag（``FECLAW_CRON_OCCURRENCE_DEDUP``）下启用；**缺省不改变现有
   cron 行为**（``claim`` 返回 None，调用方走旧路径）。

明确未做 / 未验证（不得当成已完成）
----------------------------------
* ``services/scheduler_service.py`` 不在 R9 的写入范围内：本 commit 只交**去重
  账本 API**，没有把它接进 APScheduler 的回调。而且 APScheduler 当前**从未
  start**（``set_scheduler`` 0 调用点），cron 实际上根本不会触发 —— 所以这里
  不假装「cron 已经在跑」，也不改任何现有调度行为。接线属 R10（恢复 scheduler
  时一起做），届时在 job 提交入口调用 ``CronOccurrenceLedger.claim`` 即可。
* 用 ``reply_deliveries`` 的 ``idempotency_key`` 派生（不新建表），因此去重与
  投递状态在同一张表里：``delivered`` 才算真正投过，``pending`` 表示「已 claim、
  未确认送达」（崩溃窗口可由 ``list_pending()`` 发现）。
* 只有 SQLite 唯一键 + 单进程顺序证据；MySQL 唯一约束/真并发/真实 cron 触发
  未验证。
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from services.reply_delivery import (  # noqa: E402
    CRON_OCCURRENCE_FLAG_ENV,
    CronOccurrenceLedger,
    ReplyDeliveryStore,
    cron_occurrence_dedup_enabled,
    derive_cron_occurrence_key,
    select_fireable_occurrences,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 6, 12, 0, 0)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r9_cron.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    class _Env:
        def __init__(self):
            self.engine = engine
            self.SessionFactory = SessionFactory
            self.store = ReplyDeliveryStore(SessionFactory)

        def rows(self):
            with engine.connect() as conn:
                return [dict(r) for r in conn.execute(text(
                    "SELECT * FROM reply_deliveries ORDER BY created_at, idempotency_key"
                )).mappings()]

        def count(self):
            return len(self.rows())

    e = _Env()
    try:
        yield e
    finally:
        engine.dispose()


def _ledger(env, *, enabled):
    return CronOccurrenceLedger(store=env.store, enabled=enabled)


# ══════════════════════════════════════════════════════════════════════════
# ① 同一 (task_id, occurrence_at) 只投递一次
# ══════════════════════════════════════════════════════════════════════════


def test_same_occurrence_is_claimed_once(env):
    ledger = _ledger(env, enabled=True)
    first = ledger.claim(task_id=7, occurrence_at=NOW, target_ref="wechat:u1")
    assert first is not None and first.created is True
    assert first.should_send is True

    # 模拟「发送完成」
    env.store.mark_delivered(first.delivery_id)

    second = ledger.claim(task_id=7, occurrence_at=NOW, target_ref="wechat:u1")
    assert second is not None
    assert second.created is False
    assert second.delivery_id == first.delivery_id
    assert second.should_send is False, "同一 occurrence 不得再触发一次"
    assert env.count() == 1


def test_claim_after_crash_still_pending_is_retried(env):
    ledger = _ledger(env, enabled=True)
    first = ledger.claim(task_id=8, occurrence_at=NOW)
    assert first.created is True
    # 进程在「claim 之后、发送之前」崩溃：行留在 pending
    pending = env.store.list_pending(channel="cron")
    assert [r["delivery_id"] for r in pending] == [first.delivery_id]
    assert pending[0]["payload_meta"]["task_id"] == 8

    retried = _ledger(env, enabled=True).claim(task_id=8, occurrence_at=NOW)
    assert retried.created is False
    assert retried.should_send is True, "崩溃窗口的 pending occurrence 必须可重试"
    env.store.mark_delivered(retried.delivery_id)
    again = _ledger(env, enabled=True).claim(task_id=8, occurrence_at=NOW)
    assert again.should_send is False
    assert env.count() == 1


def test_occurrence_key_is_stable_and_second_precision(env):
    """同一 occurrence 在不同调用/不同进程里派生同一 key（微秒被归一化）。"""
    a = derive_cron_occurrence_key(7, NOW)
    b = derive_cron_occurrence_key(7, NOW.replace(microsecond=987654))
    assert a == b == "cron:7:2026-12-06T12:00:00"
    # 相邻分钟是不同 occurrence
    c = derive_cron_occurrence_key(7, NOW + timedelta(minutes=1))
    assert c != a
    # 不同 task 是不同 key
    d = derive_cron_occurrence_key(8, NOW)
    assert d != a

    ledger = _ledger(env, enabled=True)
    assert ledger.has_fired(task_id=7, occurrence_at=NOW) is False
    ledger.claim(task_id=7, occurrence_at=NOW)
    assert ledger.has_fired(task_id=7, occurrence_at=NOW) is True
    assert ledger.has_fired(task_id=7, occurrence_at=NOW + timedelta(minutes=1)) is False


# ══════════════════════════════════════════════════════════════════════════
# ② 迟到 occurrence 不批量补发（明确 misfire 规则）
# ══════════════════════════════════════════════════════════════════════════


def test_missed_occurrences_are_not_backfilled(env):
    """停机 2 小时后重启：只允许最近一个宽限内的 occurrence，其余丢弃。"""
    occurrences = [NOW - timedelta(minutes=m) for m in range(120, 2, -1)]
    # 全部都在宽限（60 秒）之外 ⇒ 一条都不补发
    assert select_fireable_occurrences(
        occurrences, now=NOW, grace_seconds=60) == []
    # 最后一条在宽限内 ⇒ 只允许这一条，不补发前面 118 条
    occurrences.append(NOW - timedelta(seconds=30))
    fireable = select_fireable_occurrences(
        occurrences, now=NOW, grace_seconds=60)
    assert fireable == [NOW - timedelta(seconds=30)]


def test_fireable_selection_keeps_only_latest_within_grace(env):
    occurrences = [NOW - timedelta(minutes=m) for m in (9, 6, 3, 1)]
    assert select_fireable_occurrences(
        occurrences, now=NOW, grace_seconds=300) == [NOW - timedelta(minutes=1)]
    # 多条都在宽限内：仍然只取最近一条（no backlog）
    occurrences = [NOW - timedelta(seconds=s) for s in (240, 60, 5)]
    assert select_fireable_occurrences(
        occurrences, now=NOW, grace_seconds=300) == [NOW - timedelta(seconds=5)]


def test_late_occurrence_claim_does_not_create_backlog(env):
    """即使调用方把整批迟到 occurrence 都塞进来，账本也只落一条。"""
    ledger = _ledger(env, enabled=True)
    occurrences = [NOW - timedelta(minutes=m) for m in range(60, 2, -1)]
    claimed = []
    for occurrence in select_fireable_occurrences(
            occurrences, now=NOW, grace_seconds=60):
        claimed.append(ledger.claim(task_id=9, occurrence_at=occurrence))
    # 全部过期：不补发，库为空
    assert claimed == []
    assert env.count() == 0

    occurrences.append(NOW - timedelta(seconds=30))
    for occurrence in select_fireable_occurrences(
            occurrences, now=NOW, grace_seconds=60):
        claimed.append(ledger.claim(task_id=9, occurrence_at=occurrence))
    assert len(claimed) == 1 and claimed[0].created is True
    assert env.count() == 1, "迟到窗口只允许一条，不积压"


# ══════════════════════════════════════════════════════════════════════════
# ③ 不同 task 互不影响
# ══════════════════════════════════════════════════════════════════════════


def test_different_tasks_are_independent(env):
    ledger = _ledger(env, enabled=True)
    a = ledger.claim(task_id=1, occurrence_at=NOW)
    b = ledger.claim(task_id=2, occurrence_at=NOW)
    assert a.created is True and b.created is True
    assert a.delivery_id != b.delivery_id
    assert env.count() == 2
    env.store.mark_delivered(a.delivery_id)
    # task 1 已投递不影响 task 2 的待投递状态
    assert [r["idempotency_key"] for r in env.store.list_pending()] == [
        "cron:2:2026-12-06T12:00:00"]


# ══════════════════════════════════════════════════════════════════════════
# ④ flag 缺省关闭：不写库、不改现有 cron 行为
# ══════════════════════════════════════════════════════════════════════════


def test_flag_off_keeps_legacy_cron_without_db_writes(env, monkeypatch):
    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "0")
    assert cron_occurrence_dedup_enabled() is False
    ledger = CronOccurrenceLedger(store=env.store)  # enabled=None -> 读 flag
    assert ledger.claim(task_id=3, occurrence_at=NOW) is None
    assert ledger.has_fired(3, NOW) is False
    assert env.count() == 0, "flag 关闭时不得写 reply_deliveries"


def test_flag_on_via_env(env, monkeypatch):
    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    assert cron_occurrence_dedup_enabled() is True
    ledger = CronOccurrenceLedger(store=env.store)
    assert ledger.claim(task_id=4, occurrence_at=NOW) is not None
    assert env.count() == 1


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 记录只存最小 metadata（不落正文 / 生成内容）
# ══════════════════════════════════════════════════════════════════════════


def test_cron_claim_never_stores_body(env):
    ledger = _ledger(env, enabled=True)
    body = "这是定时任务的正文/生成内容，绝不能落 delivery 表"
    ledger.claim(
        task_id=11, occurrence_at=NOW, target_ref="wechat:u1",
        payload_meta={"task_id": 11, "channel": "wechat", "content": body,
                      "generated": body},
    )
    row = env.rows()[0]
    import json as _json

    dumped = _json.dumps({k: str(v) for k, v in row.items()}, ensure_ascii=False)
    assert body not in dumped
    meta = _json.loads(row["payload_meta"])
    assert "content" not in meta and "generated" not in meta
    assert meta["task_id"] == 11 and meta["channel"] == "wechat"
    assert meta["occurrence_at"] == "2026-12-06T12:00:00"
