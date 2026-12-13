r"""R10b commit2 —— cron occurrence claim 接线点（恢复 scheduler 时才生效）。

需求（方案 §6 R10 / §5.7 第 6 条、R9 c3 交接 §10.3）
-------------------------------------------------
1. R9 c3 只交了 ``CronOccurrenceLedger`` 的口子，``scheduler_service`` 没接线；
   R10b 在**job 提交入口**（``_execute_scheduled_task``：真正把任务交给各
   ``_do_*`` / 协程的那一层）claim 本次 occurrence。
2. ``claim is None``（flag 关闭 / 账本不可用）⇒ 旧路径逐字不变。
   ``should_send is False`` ⇒ **直接 return**：不发送、不累积。
3. misfire：用 ``select_fireable_occurrences(grace_seconds=...)`` 只允许**最近
   一条仍在宽限内**的 occurrence；更早的整批丢弃，不补发积压。
4. 执行后落终态：成功 → ``delivered``；失败 → ``failed``（可重试），不得把
   「执行失败」写成 delivered，否则下一次同 occurrence 会被误抑制。
5. flag 缺省关闭（复用 ``FECLAW_CRON_OCCURRENCE_DEDUP``）。

明确未做（不得当成已验证）
------------------------
* **不启动 APScheduler**、不改 ``_scheduler`` 的 None 语义、不改 ``set_scheduler``
  （仍是孤儿）：本文件只接好 claim 接线点，**恢复 scheduler 时才生效**。
  现有 cron 实际不触发，「cron 已经在跑」不成立。
* ``_do_pregenerate`` 不 claim：它只生成内容、不产生外部投递，claim 会留下一条
  永远 pending 的 delivery；一次提醒的「预生成」和「发送」是两个不同 occurrence。
* cron 的每次 firing 在没有 APScheduler 的 scheduled_run_time 时取提交时刻
  （``_now()``，秒精度）；跨重启的精确 occurrence 需恢复调度器时把
  ``scheduled_run_time`` 传进 ``_execute_scheduled_task``（本次未接）。
* MySQL 唯一约束 / 真并发 / 双 worker / 真实 cron 未验证。
"""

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
    derive_cron_occurrence_key,
    select_fireable_occurrences,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 6, 12, 0, 0)
AGENT = "ag123456"


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite（§A.7 手法：patch 模块级 SessionLocal，不制造两库分裂）
# ══════════════════════════════════════════════════════════════════════════


class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
        self.SessionFactory = SessionFactory

    def rows(self):
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(text(
                "SELECT * FROM reply_deliveries ORDER BY created_at, idempotency_key"
            )).mappings()]

    def count(self):
        return len(self.rows())

    def make_task(self, *, task_type="reminder", content="喝水",
                  cron_expression=None, user_id="1"):
        from models.database import ScheduledTask

        db = self.SessionFactory()
        try:
            task = ScheduledTask(
                user_id=user_id,
                agent_hash=AGENT,
                task_type=task_type,
                content=content,
                scheduled_at=NOW,
                status="pending",
                pre_status="pending",
                cron_expression=cron_expression,
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            return task.id
        finally:
            db.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r10b_cron.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False,
                                  bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    from services import scheduler_service as sched

    monkeypatch.setattr(sched, "SessionLocal", SessionFactory)
    # 调度器时钟（create_reminder/get_due_tasks 也是本地 naive 时间）：测试注入
    monkeypatch.setattr(sched, "_now", lambda: NOW)

    e = _Env(engine, SessionFactory)
    try:
        yield e
    finally:
        engine.dispose()


def _record_job(monkeypatch, *, name="_do_send", result=True):
    """把 job 本身替换成记录器（不是 mock 被测对象：claim/账本仍走真实实现）。"""
    from services import scheduler_service as sched

    runs = []

    def _fake(task_id):
        runs.append(task_id)
        return result

    monkeypatch.setattr(sched, name, _fake)
    return runs


# ══════════════════════════════════════════════════════════════════════════
# ① 同一 occurrence 只 claim / 执行一次
# ══════════════════════════════════════════════════════════════════════════


def test_same_occurrence_claimed_once_and_job_runs_once(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    runs = _record_job(monkeypatch, name="_do_send", result=True)
    task_id = env.make_task()

    sched._execute_scheduled_task(task_id, "send", NOW)
    assert runs == [task_id], "第一次 occurrence 必须执行"
    rows = env.rows()
    assert len(rows) == 1
    assert rows[0]["state"] == "delivered"
    assert rows[0]["idempotency_key"] == derive_cron_occurrence_key(task_id, NOW)
    assert rows[0]["channel"] == "cron"
    assert rows[0]["target_ref"] == f"task:{task_id}"

    # 同一 occurrence 第二次（重复触发 / 重放）：should_send=False ⇒ 直接 return
    sched._execute_scheduled_task(task_id, "send", NOW)
    assert runs == [task_id], "同一 occurrence 不得再执行/再发送"
    assert env.count() == 1, "不得累积第二条 occurrence 记录"


def test_should_send_false_returns_without_running(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    task_id = env.make_task()
    # 先模拟「上一次已成功投递」
    store = ReplyDeliveryStore(env.SessionFactory)
    ledger = CronOccurrenceLedger(store=store, enabled=True)
    claimed = ledger.claim(task_id=task_id, occurrence_at=NOW)
    assert claimed is not None and claimed.created is True
    assert store.mark_delivered(claimed.delivery_id) is True

    runs = _record_job(monkeypatch, name="_do_send", result=True)
    sched._execute_scheduled_task(task_id, "send", NOW)
    assert runs == [], "should_send=False 必须直接 return（不发送）"
    assert env.count() == 1


# ══════════════════════════════════════════════════════════════════════════
# ② misfire：只补最近一条宽限内，迟到 occurred 不批量补发
# ══════════════════════════════════════════════════════════════════════════


def test_late_occurrence_beyond_grace_is_dropped(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    runs = _record_job(monkeypatch, name="_do_send", result=True)
    task_id = env.make_task()

    sched._execute_scheduled_task(task_id, "send", NOW - timedelta(hours=2))
    assert runs == [], "超过宽限的迟到 occurrence 不补发"
    assert env.count() == 0, "丢弃的 occurrence 不落 pending、不累积"


def test_misfire_batch_keeps_only_latest_within_grace(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    task_id = env.make_task()

    stale = [NOW - timedelta(minutes=m) for m in range(120, 5, -1)]
    dropped = sched._claim_occurrence(
        task_id, "send", occurrences=stale, now=NOW)
    assert dropped is sched._OCCURRENCE_DROPPED
    assert env.count() == 0

    batch = [NOW - timedelta(minutes=4), NOW - timedelta(seconds=30)]
    assert select_fireable_occurrences(batch, now=NOW, grace_seconds=300) == [
        NOW - timedelta(seconds=30)]
    claim = sched._claim_occurrence(
        task_id, "send", occurrences=batch, now=NOW)
    assert claim is not None and claim.created is True
    assert claim.idempotency_key == derive_cron_occurrence_key(
        task_id, NOW - timedelta(seconds=30))
    assert env.count() == 1, "一批迟到 occurrence 只允许补最近一条"


# ══════════════════════════════════════════════════════════════════════════
# ③ 终态：失败 → failed（可重试）；成功才 delivered
# ══════════════════════════════════════════════════════════════════════════


def test_job_failure_marks_occurrence_failed_and_allows_retry(
        env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    task_id = env.make_task()
    runs = _record_job(monkeypatch, name="_do_send", result=False)

    sched._execute_scheduled_task(task_id, "send", NOW)
    rows = env.rows()
    assert [r["state"] for r in rows] == ["failed"]
    assert rows[0]["delivered_at"] is None, "执行失败不得标记 delivered"
    assert rows[0]["error_code"] == "cron_job_failed"

    # failed 可重试：同一 occurrence 再次触发时 should_send=True
    sched._execute_scheduled_task(task_id, "send", NOW)
    assert runs == [task_id, task_id], "failed 的 occurrence 允许重试"
    assert env.count() == 1, "重试复用同一 occurrence 行"

    runs.clear()
    success = _record_job(monkeypatch, name="_do_send", result=True)
    sched._execute_scheduled_task(task_id, "send", NOW)
    assert success == [task_id]
    assert env.rows()[0]["state"] == "delivered"
    # 成功后的第三次：不再执行
    runs.clear()
    sched._execute_scheduled_task(task_id, "send", NOW)
    assert runs == []


# ══════════════════════════════════════════════════════════════════════════
# ④ flag 缺省关闭 / 账本不可用：旧路径逐字不变
# ══════════════════════════════════════════════════════════════════════════


def test_flag_off_keeps_legacy_cron_without_claim(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "0")
    runs = _record_job(monkeypatch, name="_do_send", result=True)
    task_id = env.make_task()

    sched._execute_scheduled_task(task_id, "send", NOW)
    assert runs == [task_id], "flag 关闭时照旧执行"
    assert env.count() == 0, "flag 关闭时不得写 reply_deliveries"


def test_ledger_unavailable_degrades_to_legacy_job(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE reply_deliveries"))
    runs = _record_job(monkeypatch, name="_do_send", result=True)
    task_id = env.make_task()

    sched._execute_scheduled_task(task_id, "send", NOW)
    assert runs == [task_id], "账本不可用时不得卡住 cron（退化旧路径）"


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 接线边界：pregenerate 不 claim；cron 用提交时钟兜底
# ══════════════════════════════════════════════════════════════════════════


def test_pregenerate_is_not_claimed(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    runs = _record_job(monkeypatch, name="_do_pregenerate", result=None)
    task_id = env.make_task()

    sched._execute_scheduled_task(task_id, "pregenerate", NOW)
    assert runs == [task_id]
    assert env.count() == 0, "预生成不是外部投递：不写 occurrence 账"


def test_cron_task_without_explicit_occurrence_uses_dispatch_clock(
        env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(CRON_OCCURRENCE_FLAG_ENV, "1")
    runs = _record_job(monkeypatch, name="_do_task", result=True)
    task_id = env.make_task(task_type="task", cron_expression="0 12 * * *")

    sched._execute_scheduled_task(task_id, "task")
    assert runs == [task_id]
    rows = env.rows()
    assert len(rows) == 1
    assert rows[0]["idempotency_key"] == derive_cron_occurrence_key(task_id, NOW)
    assert rows[0]["state"] == "delivered"

    # 同一提交时刻（同一秒）重复提交：抑制
    sched._execute_scheduled_task(task_id, "task")
    assert runs == [task_id]
