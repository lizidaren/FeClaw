"""
学生认证数据模型（学生认证 Part 1）。

纯注册、零副作用：只定义 ORM 类并登记到主 ``Base``，不 import config、
不 create_engine、不读文件系统。三张表：

* ``invite_codes``                 —— 邀请码（次数/过期/禁用），注册门禁用。
* ``student_verifications``        —— 每次认证尝试一行，保留审计（pending/verified/
  rejected/manual）。
* ``student_verification_attempts``—— 限速计数（5 次/账号/天）。

``users`` 新增列（`student_verified` / `student_verified_at` / `student_no` /
`verification_source` / `agreement_version` / `agreement_accepted_at`）在
``models.orm.User`` 上定义，本模块不重复声明。`privacy_consent_at` 只存在于
本模块的 ``student_verifications``（逐次认证同意），不在 ``users`` 上。
"""

from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Index, Integer, String

from models.orm import Base


class InviteCode(Base):
    """邀请码表。一个码可多次使用（max_uses），原子扣减 used_count。"""

    __tablename__ = "invite_codes"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(32), unique=True, nullable=False, index=True)
    max_uses = Column(Integer, nullable=False, default=1)
    used_count = Column(Integer, nullable=False, default=0)
    expires_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    note = Column(String(255), nullable=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                        onupdate=datetime.utcnow)


class StudentVerification(Base):
    """每次认证尝试一行（保留审计；同一用户可能有多行历史）。"""

    __tablename__ = "student_verifications"
    __table_args__ = (
        Index("idx_student_verifications_user_id", "user_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    real_name = Column(String(64), nullable=False)   # 明文（按要求）
    student_no = Column(String(32), nullable=False)  # 明文（按要求）
    # pending / verified / rejected / manual
    status = Column(String(16), nullable=False)
    # api / manual
    source = Column(String(16), nullable=False, default="api")
    attempts = Column(Integer, nullable=False, default=1)
    next_retry_at = Column(DateTime, nullable=True)
    last_error = Column(String(255), nullable=True)
    privacy_consent_at = Column(DateTime, nullable=True)
    verified_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow,
                        onupdate=datetime.utcnow)


class StudentVerificationAttempt(Base):
    """限速计数表：每次认证尝试（无论成功/失败/超时）都落一条。"""

    __tablename__ = "student_verification_attempts"
    __table_args__ = (
        Index("idx_sv_attempts_user_id", "user_id"),
        Index("idx_sv_attempts_attempted_at", "attempted_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    attempted_at = Column(DateTime, nullable=False, index=True,
                          default=datetime.utcnow)
    # 结果码：pending / verified / rejected / upstream_error / ...
    result = Column(String(16), nullable=False)
