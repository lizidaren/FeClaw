#!/usr/bin/env python3
"""
考向库 ORM 模型
独立数据库（默认 data/kaoxiang.db），支持后续多学科扩展。

R1b-B1：顶层不再计算 DB_PATH、不再 create_engine / sessionmaker —— 任何模块
import 本文件都不再产生独立库连接生命周期或路径副作用。改由
``KaoXiangDatabase(db_path)`` 持有 db_path / engine / session_factory，
``create_kaoxiang_database(db_path)`` 显式构造；生产默认仍是 data/kaoxiang.db，
可经显式参数配置。``get_kaoxiang_session()`` / ``init_kaoxiang_db()`` 保留为
默认适配包装（惰性构造默认实例），scripts/import_qiyixian_kaoxiang.py 不改即用。

B2 交接：services/vector_search_service.py:1110-1135 仍独立硬编码
data/kaoxiang.db 路径直接 sqlite3 读取，需改为共用 runtime 路径（本任务不改）。
"""

import os
from sqlalchemy import create_engine, Column, Integer, String, Text, DateTime, JSON
from sqlalchemy.orm import sessionmaker, declarative_base
from datetime import datetime

KaoXiangBase = declarative_base()


def _default_db_path() -> str:
    """默认生产路径 data/kaoxiang.db（惰性计算，不在 import 期触碰文件系统）。"""
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'data', 'kaoxiang.db',
    )


class KaoXiangDatabase:
    """持有独立考向 SQLite 的 db_path / engine / session_factory。

    路径可显式配置；engine 仅在构造（或首次默认适配）时创建，import 期零副作用。
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.engine = create_engine(
            f'sqlite:///{db_path}',
            connect_args={'check_same_thread': False},
            echo=False,
        )
        self.session_factory = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine,
        )

    def init_db(self) -> None:
        """在持有的 engine 上建表。"""
        KaoXiangBase.metadata.create_all(bind=self.engine)

    def get_session(self):
        """返回一个绑定到该 engine 的新 Session。"""
        return self.session_factory()


def create_kaoxiang_database(db_path: str) -> KaoXiangDatabase:
    """显式构造考向库（路径可配置），供测试/运行时注入使用。"""
    return KaoXiangDatabase(db_path)


# ── 默认生产适配（惰性单例）──────────────────────────────────────────────
_default_database = None


def _get_default_database() -> KaoXiangDatabase:
    global _default_database
    if _default_database is None:
        _default_database = create_kaoxiang_database(_default_db_path())
    return _default_database


def get_kaoxiang_session():
    """默认适配：返回默认 data/kaoxiang.db 的 Session（惰性构造）。"""
    return _get_default_database().get_session()


def init_kaoxiang_db():
    """默认适配：在默认 data/kaoxiang.db 上建表（惰性构造）。"""
    _get_default_database().init_db()


class KaoxiangKaodian(KaoXiangBase):
    """考向库 - 考点级考频数据（结构化）
    
    subject 字段支持多学科扩展："math", "physics", "chemistry" 等
    """
    __tablename__ = 'kaoxiang_kaodian'

    id = Column(Integer, primary_key=True, autoincrement=True)
    subject = Column(String(20), nullable=False, index=True, default='math')
    topic_full = Column(String(200), index=True)           # "专题一 集合与常用逻辑用语"
    section = Column(String(50))                            # "1.1"
    kaodian = Column(String(200), nullable=False, index=True)  # "集合的基本运算"
    exam_examples = Column(Text, default='[]')             # JSON: ["真题1", "真题2"]
    exam_trend = Column(String(500))                       # "集合的交集/并集/综合运算"
    exam_frequency = Column(String(20))                    # "8考"
    core_competency = Column(String(200))                  # "数学运算"
    source_name = Column(String(200))                      # 来源书籍全名
    source_file = Column(String(200))                      # 来源文件名
    created_at = Column(DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'subject': self.subject,
            'topic_full': self.topic_full,
            'section': self.section,
            'kaodian': self.kaodian,
            'exam_examples': self.exam_examples,
            'exam_trend': self.exam_trend,
            'exam_frequency': self.exam_frequency,
            'core_competency': self.core_competency,
            'source_name': self.source_name,
        }
