"""
工具函数
包含加密、认证、JWT等

认证相关的 FastAPI 依赖（`get_current_user` 等）已迁出到 `utils/auth_dependencies.py`。
本文件仅保留**底层原语**（密码哈希、JWT 编解码、admin 用户校验被依赖复用）。
为保持向后兼容，原依赖函数名在此 re-export。
"""

import hashlib
import hmac
import uuid
import json
import calendar
import logging
import asyncio
from datetime import datetime, timedelta
from typing import Optional, Dict, Any
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import JWTError, jwt

from config import settings
from models.database import get_db, User

logger = logging.getLogger(__name__)

# 保持向后兼容：所有 `from utils.auth import get_current_user*` 仍然可用
# 用 __getattr__ 懒加载避免 utils.auth <-> utils.auth_dependencies 循环导入
_LAZY_AUTH_DEPS = {
    "get_current_user",
    "get_current_user_id",
    "get_current_user_optional",
    "get_admin_user",
}


def __getattr__(name):
    if name in _LAZY_AUTH_DEPS:
        from utils import auth_dependencies
        return getattr(auth_dependencies, name)
    raise AttributeError(f"module 'utils.auth' has no attribute {name!r}")


security = HTTPBearer()


# ==========================================
# 密码处理
# ==========================================
#
# 哈希格式：
# - bcrypt（默认/新用户）：直接返回 bcrypt 字符串，形如 `$2b$12$<22字符salt>$<31字符hash>`
#   bcrypt 自带 salt，无需额外存储。
# - SHA-256 legacy（老用户）：自描述前缀 `$sha256v1$<salt>$<hash>`。
#   用于在 user.salt 字段变 NULL 后仍能 verify 历史 hash。
#
# 迁移策略：登录成功时若 `user.password_version == 1`，
# 自动用 bcrypt 重新 hash 并 `password_version = 2`。详见 P0.4 / ADR 0002。

import bcrypt as _bcrypt

_LEGACY_PREFIX = "$sha256v1$"
_BCRYPT_COST = 12  # ~250ms / hash（生产环境适当）


def generate_salt() -> str:
    """生成 SHA-256 legacy 用的盐值。新用户走 bcrypt，不需要调用此函数。"""
    return uuid.uuid4().hex


def hash_password(password: str, salt: str = "") -> str:
    """计算密码哈希。

    默认走 bcrypt（推荐）；若显式传入 `salt`，则返回 legacy SHA-256 自描述格式
    （仅用于迁移脚本主动重建历史 hash 的场景）。
    """
    if salt:
        # legacy 路径：自描述前缀，便于 verify 时反解 salt
        h = hashlib.sha256((password + salt).encode()).hexdigest()
        return f"{_LEGACY_PREFIX}{salt}${h}"
    # bcrypt 路径：salt 嵌入 hash，无需外部存储
    return _bcrypt.hashpw(password.encode(), _bcrypt.gensalt(rounds=_BCRYPT_COST)).decode()


def verify_password(password: str, password_hash: str, salt: str = "") -> bool:
    """验证密码。

    自动解析前缀走对应分支：
    - `$sha256v1$<salt>$<hash>` → 用 salt 重新算 SHA-256 比较
    - `$2b$...` / `$2a$...` → bcrypt.checkpw
    - 其他 → 视为非法格式返回 False
    """
    if not password_hash:
        return False

    if password_hash.startswith(_LEGACY_PREFIX):
        # legacy：从前缀里取 salt
        try:
            _, salt_legacy, stored = password_hash.split("$", 3)[1:]
        except ValueError:
            return False
        # Q21/L2：原 `==` 非常量时间比较，可被计时侧信道猜测口令哈希。改用
        # hmac.compare_digest 做恒定时间比较。
        computed = hashlib.sha256((password + salt_legacy).encode()).hexdigest()
        return hmac.compare_digest(computed, stored)

    if password_hash.startswith(("$2b$", "$2a$", "$2y$")):
        try:
            return _bcrypt.checkpw(password.encode(), password_hash.encode())
        except (ValueError, TypeError):
            return False

    # 未知格式 —— 拒绝
    return False


def needs_rehash(password_hash: str) -> bool:
    """判断是否需要把 legacy hash 升级到 bcrypt。"""
    return password_hash.startswith(_LEGACY_PREFIX)


# === L-3：bcrypt 不得在事件循环线程里同步跑 =================================
#
# 真机实测（crash-recheck U-4 实测 A）：620 个**合法**注册耗时 126.5s
# （≈4.9 次/秒、每条 ≈204ms），注册被完全串行化 —— 因为 bcrypt(cost=12)
# 直接跑在事件循环线程里：一个请求哈希期间，其它请求（含 /health）全都排队。
# 直接后果是任何 60s 窗口内最多约 300 次注册，配置的
# `RATE_LIMIT_REGISTER_ATTEMPTS=500` 永远打不到，限流阈值形同虚设。
#
# 这里只新增 **async 入口**，同步函数逐字不变（脚本 / 同步调用点 / 既有测试
# 不受影响）。bcrypt 的 C 实现在哈希期间释放 GIL，因此线程池在多核上是真并行；
# 单核机器也不会更差（等价串行，但不阻塞事件循环）。

async def hash_password_async(password: str, salt: str = "") -> str:
    """`hash_password` 的线程池版本（不阻塞事件循环）。"""
    return await asyncio.to_thread(hash_password, password, salt)


async def verify_password_async(password: str, password_hash: str,
                                 salt: str = "") -> bool:
    """`verify_password` 的线程池版本（密码校验语义 / 错误返回完全一致）。"""
    if not password_hash:
        return False
    return await asyncio.to_thread(verify_password, password, password_hash, salt)


# ==========================================
# 令牌分级（Q22）
# ==========================================
#
# 背景（审计 §7.13）：会话 / TOTP / Agent / 分享令牌曾共用同一个 JWT_SECRET、同为
# HS256、且无 `typ`/`aud` 区分 —— `get_current_user*` 会接受**任何**带 `user_id`/`sub`
# 的 HS256 token，导致 TOTP 令牌、Agent 令牌都能冒充会话令牌（审计 C2 的载体）。
#
# 方案：`typ` 声明 + 每个验证入口显式白名单（改动小、可回退），
# 每种令牌只能通过它自己的验证入口：
#   - 会话入口（utils.auth_dependencies._decode_or_none / oauth_service.verify_local_jwt）
#       只放行 `session` 类型；
#   - Agent 入口（agent_jwt_service.verify_agent_jwt）只放行 `agent`；
#   - refresh 入口（oauth_helpers.decode_refresh_token）只放行 `refresh`；
#   - 分享令牌不是 JWT（HMAC + 独立密钥 `share:{JWT_SECRET}`），天然隔离。
#
# 说明：本批只落地 `typ`，**未加 `aud`**。原因是 python-jose / PyJWT 在 decode 时
# 一旦 payload 含 `aud` 就会自动校验 audience（未传 `audience=` 即报 "Invalid
# audience"），需要在每个 decode 点补齐 `audience=` 管线；而四类令牌本就用同一把
# JWT_SECRET 签名，`aud` 无法提供跨服务隔离收益，收益/风险不成比例，故省略。
#
# 兼容：旧令牌无 `typ`。`token_type()` 依据既有标记（`type` claim / `auth_method` /
# `agent_hash`）回推旧令牌类型，保证老会话令牌不掉线、老 TOTP 令牌仍走 TOTP 语义。

TOKEN_TYPE_SESSION = "session"
TOKEN_TYPE_TOTP = "totp"
TOKEN_TYPE_AGENT = "agent"
TOKEN_TYPE_REFRESH = "refresh"

TYP_CLAIM = "typ"


def token_type(payload: Optional[Dict[str, Any]]) -> Optional[str]:
    """判定令牌类型（Q22 唯一分类入口）。

    新令牌直接读 `typ`；旧令牌（无 `typ`）按既有标记回推：
      - `type == "agent_jwt"` → agent（旧 Agent 令牌）
      - `type == "refresh"`   → refresh（旧 refresh 令牌）
      - `type == "access"`    → session（OAuth access 令牌即会话令牌）
      - `auth_method == "totp"` 或存在 `agent_hash` → totp（旧 TOTP 令牌）
      - 其余（无任何标记）→ session（旧本地登录 / OAuth 会话令牌）
    """
    if not payload:
        return None
    typ = payload.get(TYP_CLAIM)
    if typ in (TOKEN_TYPE_SESSION, TOKEN_TYPE_TOTP, TOKEN_TYPE_AGENT, TOKEN_TYPE_REFRESH):
        return typ
    legacy_type = payload.get("type")
    if legacy_type == "agent_jwt":
        return TOKEN_TYPE_AGENT
    if legacy_type == "refresh":
        return TOKEN_TYPE_REFRESH
    if legacy_type == "access":
        return TOKEN_TYPE_SESSION
    if payload.get("auth_method") == "totp" or payload.get("agent_hash"):
        return TOKEN_TYPE_TOTP
    return TOKEN_TYPE_SESSION


def assert_token_type(payload: Optional[Dict[str, Any]], allowed_types) -> bool:
    """令牌类型是否落在白名单内（验证入口据此拒绝错误类型）。"""
    return token_type(payload) in allowed_types


# ==========================================
# JWT处理
# ==========================================

def create_jwt_token(data: Dict[str, Any], expires_delta: Optional[timedelta] = None) -> str:
    """创建JWT Token

    自动写入 `jwt_version`（当前用户登出吊销版本号）—— 配套
    :func:`is_token_revoked` 校验，保证登出后旧 token 立即失效。

    Q22：会话令牌强制声明 `typ=session`，杜绝被误当作其它类型。
    """
    to_encode = data.copy()
    # Q22 令牌分级：会话令牌显式声明类型
    to_encode[TYP_CLAIM] = TOKEN_TYPE_SESSION

    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(hours=settings.JWT_EXPIRE_HOURS)

    attach_jwt_version(to_encode)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


def decode_jwt_token(token: str) -> Optional[Dict[str, Any]]:
    """解码JWT Token（纯密码学校验：签名 + 过期，**不**查吊销）

    吊销（jwt_version）检查请调用 :func:`is_token_revoked` —— 需要 DB，
    由调用方（鉴权依赖 / SSO 校验）负责。
    """
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
        return payload
    except JWTError:
        return None


# ==========================================
# JWT 吊销（登出立即失效）
# ==========================================
#
# 设计：`users.jwt_version` 整数版本号。
#   - 签发时把当前版本写进 payload（`jwt_version` claim）
#   - 校验时比对 payload 与库中版本，不一致 ⇒ 已吊销
#   - 登出时 +1 ⇒ 该用户此前签发的**全部** local JWT 立刻失效
#   - 默认 0 ⇒ 老 token（无 claim，按 0 处理）对老用户仍然有效，不会强制登出
#
# 只覆盖 FeClaw 自己签发的 HS256 local JWT（Platform 签发的 RS256 JWT 不经过这里）。

JWT_VERSION_CLAIM = "jwt_version"


def user_id_from_payload(payload: Optional[Dict[str, Any]]) -> Optional[int]:
    """从 JWT payload 取 user_id，兼容 `user_id` 与 `sub` 两种字段。"""
    if not payload:
        return None
    raw = payload.get("user_id")
    if raw is None:
        raw = payload.get("sub")
    if raw is None:
        return None
    try:
        return int(raw)
    except (ValueError, TypeError):
        return None


def get_user_jwt_version(user_id, db=None) -> Optional[int]:
    """查库取用户当前 `jwt_version`。

    返回 ``None`` 表示**无法判定**（用户不存在 / 查询失败 / 非 ORM 对象），
    调用方应据此放行而不是吊销 —— 否则会误伤所有 token。

    ``db`` 可传入调用方已有 session 以复用连接；不传则临时开一个。
    """
    if user_id is None:
        return None
    # 防御：调用方可能把 FastAPI 的 Depends(...) 占位对象直接传进来
    # （如 feclaw_domain.py 里未 await 的直接调用），它不是 Session → 退回自建会话
    if db is not None and not hasattr(db, "query"):
        db = None
    own_session = db is None
    if own_session:
        try:
            from models.database import SessionLocal
            db = SessionLocal()
        except Exception as e:  # pragma: no cover - 仅导入/连接异常
            logger.debug(f"[jwt_version] SessionLocal 不可用: {e}")
            return None
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if user is None:
            return None
        value = getattr(user, "jwt_version", None)
        # 只接受真实整数（bool 除外）；mock 对象等非整数 → 无法判定
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value
    except Exception as e:
        logger.debug(f"[jwt_version] 查询失败 user_id={user_id}: {e}")
        return None
    finally:
        if own_session:
            try:
                db.close()
            except Exception:
                pass


def is_token_revoked(payload: Optional[Dict[str, Any]], db=None) -> bool:
    """payload 是否已被登出吊销。

    - payload 为空 → True（不可用）
    - 取不到 user_id / 用户不存在 / 查不到版本 → False（无法判定，交上层鉴权）
    - 用户存在且版本不一致 → True
    """
    if not payload:
        return True
    uid = user_id_from_payload(payload)
    if uid is None:
        return False
    current = get_user_jwt_version(uid, db=db)
    if current is None:
        return False
    try:
        token_version = int(payload.get(JWT_VERSION_CLAIM, 0) or 0)
    except (TypeError, ValueError):
        token_version = 0
    return token_version != current


def attach_jwt_version(payload: Dict[str, Any], version: Optional[int] = None) -> Dict[str, Any]:
    """把当前 `jwt_version` 写进 payload（原地修改并返回）。

    所有 FeClaw local JWT 签发点都必须调用 —— 否则登出后新签发的 token
    会被误判为版本 0 而已失效。
    """
    if JWT_VERSION_CLAIM in payload:
        return payload
    if version is None:
        version = get_user_jwt_version(user_id_from_payload(payload))
    payload[JWT_VERSION_CLAIM] = version if version is not None else 0
    return payload


def bump_user_jwt_version(user_id, db=None) -> bool:
    """登出吊销：把用户 `jwt_version` +1。成功返回 True。"""
    if user_id is None:
        return False
    own_session = db is None
    if own_session:
        try:
            from models.database import SessionLocal
            db = SessionLocal()
        except Exception as e:
            logger.error(f"[jwt_version] 登出吊销失败（无法建连）: {e}")
            return False
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if user is None:
            return False
        user.jwt_version = int(user.jwt_version or 0) + 1
        db.commit()
        logger.info(f"[jwt_version] 已吊销 user_id={user_id} 的旧 token（version→{user.jwt_version}）")
        return True
    except Exception as e:
        logger.error(f"[jwt_version] 登出吊销失败 user_id={user_id}: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return False
    finally:
        if own_session:
            try:
                db.close()
            except Exception:
                pass


# ==========================================
# 其他工具函数
# ==========================================

def generate_qid(subject: str, question_id: int) -> str:
    """生成问题唯一ID"""
    # 科目缩写映射
    subject_map = {
        "语文": "YW", "数学": "SX", "英语": "YY", "物理": "WL",
        "化学": "HX", "生物": "SW", "历史": "LS", "政治": "ZZ",
        "地理": "DL", "其他": "QT"
    }
    prefix = subject_map.get(subject, "QT")
    return f"Q-{prefix}-{question_id}"


def extract_subject_from_filename(filename: str) -> str:
    """从文件名提取科目"""
    for keyword in getattr(settings, 'SUBJECT_KEYWORDS', []):
        if keyword in filename:
            return keyword
    return "其他"


def format_timestamp(dt: datetime) -> int:
    """将datetime转换为Unix时间戳（正确处理UTC时间）"""
    if dt is None:
        return 0
    # 如果datetime是UTC时间（使用utcnow创建），使用calendar.timegm
    # 如果datetime是本地时间，使用timestamp()
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        # naive datetime，假设是UTC时间（因为我们使用utcnow创建的）
        return calendar.timegm(dt.timetuple())
    else:
        # aware datetime，直接使用timestamp
        return int(dt.timestamp())


def json_dumps(obj: Any) -> str:
    """安全的JSON序列化"""
    return json.dumps(obj, ensure_ascii=False, default=str)


def json_loads(json_str: str) -> Any:
    """安全的JSON反序列化"""
    return json.loads(json_str)
