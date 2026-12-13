"""
FeClaw 数据库模型定义（R1b-B2：再导出 + 默认生产适配器 + 调用时委托接缝）
使用 SQLAlchemy ORM，仅支持 MySQL

本模块承担三件事：
1. 把纯注册层 ``models.orm`` 的 ``Base`` / 全部 ORM 类 / ``load_all_models``
   **再导出**，保证 40+ 个 ``from models.database import X`` 与 ``models/__init__.py``
   全部不改仍工作；
2. 提供可构造的 ``Database``（frozen dataclass）/ ``create_database(url)``，
   让每个 app / 测试能持有独立的 engine / session_factory；
3. **模块级别名与委托接缝**：保留 ``_default_db = create_database(DATABASE_URL)``
   和 ``engine`` 别名供 CLI/脚本兼容；``SessionLocal`` / ``get_db()`` /
   ``init_db()`` 改为在**调用时**通过 ``app_runtime.get_runtime()`` 解析当前
   app 的 DB。这是让「模块级绑定 + 函数内 import + 迟到模块 + models.SessionLocal
   再导出」全部在调用时解析当前 Runtime 的唯一最小机制；否则迟到模块会回连真实
   MySQL。

生产默认行为不变：无 ContextVar 时 ``get_runtime()`` 回落 ``_default_runtime``
（其 db 即 ``_default_db``），与旧顶层 ``engine`` / ``SessionLocal`` 等价。
"""

import logging
from dataclasses import dataclass
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

logger = logging.getLogger(__name__)

from config import settings, DATABASE_URL
from models.schema_version import SCHEMA_VERSION  # R11b c2：常量在 models 层


# ── 可构造 DB 工厂（B2）────────────────────────────────────────────────────
@dataclass(frozen=True)
class Database:
    """一组可构造的 engine + session_factory + 会话生命周期方法。

    frozen：``engine`` / ``session_factory`` 构造后不可替换，保证注入边界稳定；
    ``create_app(runtime=rt)`` 持有的是这个不可变对象，不会被后续代码偷换。
    """

    engine: object
    session_factory: object

    def get_db(self):
        """请求会话（yield + close）。"""
        db = self.session_factory()
        try:
            yield db
        finally:
            db.close()

    def init_db(self) -> None:
        """初始化数据库（只建缺失的表，**不**升级既有表）。

        等价旧模块级 ``init_db()``：``load_all_models(strict=True)`` + inspect +
        ``create_all`` + fresh baseline。T20a 语义逐字保留。
        """
        from sqlalchemy import inspect as _inspect

        load_all_models()

        fresh = False
        try:
            fresh = "users" not in _inspect(self.engine).get_table_names()
        except Exception:  # pragma: no cover - 连不上库时让 create_all 自己报错
            fresh = False

        Base.metadata.create_all(bind=self.engine)
        logger.info("Database tables created")

        # 全新库：表结构由当前模型直接建出，登记一版 baseline，/ready 才不会误报
        # “版本缺失”。既有库绝不在这里补版本 —— 那等于用启动过程冒充迁移。
        if fresh:
            try:
                with self.session_factory() as _db:
                    exists = _db.query(SchemaVersion).first()
                    if exists is None:
                        _db.add(SchemaVersion(
                            version=SCHEMA_VERSION, step_name="baseline",
                            note="fresh install created from models",
                        ))
                        _db.commit()
                        logger.info("Schema baseline version %s recorded", SCHEMA_VERSION)
            except Exception as _e:  # pragma: no cover - 版本登记失败不阻塞启动
                logger.warning("Schema baseline recording failed: %s", _e)


def _pool_kwargs(url) -> dict:
    """F3：QueuePool 参数（pool_size / max_overflow / pool_timeout）。

    真机实测（``notes/refactor/verify/stream-slots/REPORT.md`` soak-06）：
    SQLAlchemy 默认 ``5 + 10``、``pool_timeout=30s`` 在后台记忆/画像并发时被
    耗干，用户看到的是「30s 没 token」+ ``runner_crashed``。这里把容量与排队
    上限改成 ``settings`` 可覆盖（默认 10 + 20 / 10s），见 ``config.py`` 注释。

    只对 QueuePool（MySQL）生效：SQLite 走 ``StaticPool`` /
    ``SingletonThreadPool``（测试 ``sqlite:///:memory:`` 与 §A.7 的临时文件库），
    传 ``pool_size`` 会直接 ``TypeError``。
    """
    if "sqlite" in str(url or "").lower():
        return {}
    try:
        return {
            "pool_size": int(getattr(settings, "DB_POOL_SIZE", 10)),
            "max_overflow": int(getattr(settings, "DB_MAX_OVERFLOW", 20)),
            "pool_timeout": float(getattr(settings, "DB_POOL_TIMEOUT", 10.0)),
        }
    except (TypeError, ValueError):  # pragma: no cover - 配置坏时回落到默认
        return {}


def create_database(url=None, *, echo=None, **engine_kw) -> Database:
    """构造一个 ``Database``。``DATABASE_URL`` 只在无 url 调用时读取。

    显式 url（如测试用的 ``sqlite:///<tmp>/x.db``）绝不回退到生产 MySQL。
    ``echo`` 默认取 ``settings.DEBUG``；MySQL 的 pool 参数为默认，可由
    ``engine_kw`` 覆盖/追加（例如 SQLite 的 ``connect_args``）。
    """
    if url is None:
        url = DATABASE_URL
    if echo is None:
        echo = settings.DEBUG
    kw = dict(pool_pre_ping=True, pool_recycle=3600, echo=echo)
    # F3：pool_size / max_overflow / pool_timeout（SQLite 跳过）。
    kw.update(_pool_kwargs(url))
    kw.update(engine_kw)
    engine = create_engine(url, **kw)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return Database(engine=engine, session_factory=session_factory)


# 生产默认适配：模块级保留一个默认 engine（B1 原来是顶层 create_engine，B2 改为
# 由工厂构造，行为等价）。CLI / 脚本 / 未注入 runtime 的调用都走它。
_default_db = create_database(DATABASE_URL)
engine = _default_db.engine


# ── 从纯注册层再导出全部符号（40+ 调用方与 models/__init__.py 不改仍工作）──
from models.orm import (  # noqa: E402,F401
    Base,
    User,
    UserLink,
    UserWorkspace,
    WeChatBinding,
    WeChatMessage,
    UploadedFile,
    FilePermission,
    AgentConfig,
    AgentUsageLog,
    ConversationSession,
    ScheduledTask,
    UserPoints,
    LLMStat,
    ShareMapping,
    ShareReference,
    StaticSite,
    StaticSiteUsage,
    StaticSiteVisitLog,
    ChatHistory,
    VocabularyWord,
    SystemConfig,
    SandboxToken,
    AgentTemplate,
    SchemaVersion,
    cleanup_expired_share_mappings,
    load_all_models,
    load_all_modules,
    REQUIRED_MODEL_MODULES,
    SIDE_EFFECT_MODULES,
    PURE_DATACLASS_MODULES,
)

# 导入 AgentProfile（历史上在本模块底部再导出；它注册到同一个 Base）
from models.agent_profile import AgentProfile  # noqa: E402,F401


# ── 调用时委托接缝（B2 核心）──────────────────────────────────────────────
def _resolve_db():
    """解析当前 app 的 ``Database``：优先 ContextVar，冷启动 db=None 回落默认。"""
    from app_runtime import get_runtime

    rt = get_runtime()
    db = getattr(rt, "db", None)
    return db if db is not None else _default_db


def SessionLocal(*_args, **_kwargs):
    """**稳定的薄委托 callable**：调用时解析当前 app 的 ``session_factory()``。

    模块级绑定的 ``SessionLocal``、函数内 import、迟到模块、``models.SessionLocal``
    惰性再导出，拿到的都是这个函数对象；只有真正调用时才读 ContextVar，因此不会
    回连真实 MySQL。返回的是新 Session（与旧 ``sessionmaker()`` 行为一致）。

    形状兼容（B2 第二类回归修复）：这里刻意保留为**普通函数**，以满足 B2 契约
    ``tests/test_runtime_injection.py`` 的 ``isinstance(SessionLocal, FunctionType)``
    断言；同时用 ``*_args, **_kwargs`` 容忍「作为类属性、经实例访问」时 descriptor
    绑定注入的那个多余 ``self`` 位置参数。pre-B2 的 ``SessionLocal`` 是
    ``sessionmaker`` **实例**（不是 function descriptor），既有的 unittest 经典写法
    ``cls.SessionLocal = SessionLocal; self.SessionLocal()`` 不会绑定；B2 把它换成
    0 参数 def 函数后，``self.SessionLocal()`` 变成 bound method 传入 self，抛
    ``TypeError: SessionLocal() takes 0 positional arguments but 1 was given``
    （完整默认层里 ``test_static_site.py`` 6 例失败，与 get_db 两库分裂无关）。

    **fail-loud 闸**：只容忍 0 个位置参数（生产 ``SessionLocal()`` / ``get_db()`` /
    ``real_db`` patch 后调用）或 1 个位置参数（即 unittest 把 SessionLocal 存成类
    属性后 descriptor 注入的那一个 self）。``**_kwargs`` 非空或位置参数 >1 一律抛
    ``TypeError``，绝不静默吞参数 —— 否则 ``SessionLocal(bind=...)`` /
    ``SessionLocal(a, b)`` 会连错库还不吭声。静态全仓 AST 扫描已确认：223 个
    ``SessionLocal(...)`` 调用点全部 0 显式参数，此闸不会打到任何真实调用。

    委托语义不变：合法形状下忽略入参，调用时解析 runtime 返回新 Session。
    """
    # 只容忍 unittest descriptor 注入的那一个 self；其余形状响亮报错。
    if _kwargs or len(_args) > 1:
        raise TypeError(
            "SessionLocal() tolerates only the single positional 'self' injected "
            "when stored as a unittest.TestCase class attribute (or no args); "
            f"got {len(_args)} positional / {len(_kwargs)} keyword arguments. "
            "No caller may pass bind= or extra args (would silently hit the wrong DB)."
        )
    return _resolve_db().session_factory()


# 记录规范委托对象：供 init_db() 判断模块级 SessionLocal 是否被外部 patch。
_SESSIONLOCAL_DELEGATE = SessionLocal


def get_db():
    """请求会话依赖：走**模块级 ``SessionLocal`` 名字的当前绑定**（yield + close）。

    B2 回归修复：B2 初版这里写的是 ``yield from _resolve_db().get_db()``，它直接取
    ``Runtime.db.session_factory``，**绕过** ``tests/conftest.py::real_db`` 对模块级
    ``SessionLocal`` 的 ``patch.object`` 扫描 —— fixture 把用户写进 in-memory SQLite，
    而 ``Depends(get_db)`` 的请求落到 app runtime 的（文件）库，两库分裂，登录查不到
    用户（全量 54 个 AssertionError）。改为按名字解析模块级当前绑定后：

    * ``real_db`` patch 了 ``models.database.SessionLocal`` → 测试工厂 → in-memory，
      与 fixture 同库；
    * 未 patch、有显式 runtime → ``SessionLocal()`` 薄委托仍解析 ``runtime.db``
      （B2 的隔离测试 / 路由指纹不退化）；
    * 未 patch、无 runtime → 薄委托回落 ``_default_db``（生产/CLI 等价）。

    语义与 ``Database.get_db()`` 一致（yield + finally close），仅会话来源改为模块级
    当前绑定；``init_db()`` 的兼容分支（``_SESSIONLOCAL_DELEGATE`` 检测）保持不变。
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """默认生产适配 + 当前 Runtime 委托；CLI/脚本不改即用。

    正常使用：委托 ``get_runtime().db``（app 隔离，等价旧全局 ``engine`` /
    ``SessionLocal``）。历史 CLI/脚本/测试常用
    ``monkeypatch.setattr(dbmod, 'engine'/'SessionLocal', ...)`` 注入临时库 ——
    本兼容入口检测到模块级全局被显式替换时，以替换后的值为准构造一次性
    ``Database`` 再 init，保持旧 ``init_db()`` 行为不回归。新 app 路径一律用
    ``Runtime.db.init_db()``（方法），不受此兼容分支影响。
    """
    db = _resolve_db()
    if engine is not db.engine or SessionLocal is not _SESSIONLOCAL_DELEGATE:
        db = Database(engine=engine, session_factory=SessionLocal)
    return db.init_db()
