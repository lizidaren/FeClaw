"""
AgentProfile 数据模型
"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime, Boolean
from models.orm import Base


# ── S3：Agent 状态展示值（服务端唯一来源）────────────────────────────
# 模型枚举是 `pending | initialized | suspended`（见下方 status 列）。
# 展示文案/色调只在这里映射一次：前端只渲染，不再用 configured_at 等旁证反推
# 「运行中」（历史 bug：suspended 且 configured_at 非空的 Agent 显示成「运行中」）。
#
# status_tone 取值：ok | warn | err | muted（与契约 §3.3/§5.2 一致；
# 前端只据此选既有样式，不新增 CSS/布局）。
AGENT_STATUS_LABELS = {
    "pending": "待初始化",
    "initialized": "运行中",
    "suspended": "已暂停",
}

AGENT_STATUS_TONES = {
    "pending": "muted",
    "initialized": "ok",
    "suspended": "warn",
}

AGENT_STATUS_UNKNOWN_LABEL = "未知状态"
AGENT_STATUS_UNKNOWN_TONE = "muted"


def _normalize_status(status) -> str:
    """只接受字符串状态；测试替身（SimpleNamespace/MagicMock）或脏数据一律按未知。"""
    return status.strip().lower() if isinstance(status, str) else ""


def status_label_for(status) -> str:
    """把模型枚举映射成唯一展示文案（未知值不回落到「运行中」）。"""
    return AGENT_STATUS_LABELS.get(_normalize_status(status), AGENT_STATUS_UNKNOWN_LABEL)


def status_tone_for(status) -> str:
    """把模型枚举映射成唯一展示色调（未知值不回落到 ok）。"""
    return AGENT_STATUS_TONES.get(_normalize_status(status), AGENT_STATUS_UNKNOWN_TONE)


class AgentProfile(Base):
    """
    Agent 配置表

    每个 Agent 对应一个唯一的 hash。默认 4 位十六进制（如 5656、8d85），
    新 agent 可扩展到 8 位；老数据严禁修改（涉及子域名 URL 兼容性）。
    """
    __tablename__ = "agent_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False, index=True)  # 所属用户
    hash = Column(String(8), unique=True, nullable=False, index=True)  # 默认 4 位十六进制；新 agent 可 8 位；老值不动
    totp_secret = Column(String(32), nullable=False)  # Base32 encoded secret
    name = Column(String(100), default="")  # Agent 名称
    description = Column(String(255), nullable=True)  # Agent 描述
    status = Column(String(20), default="pending")  # pending | initialized | suspended
    is_default = Column(Boolean, default=False)  # 是否为用户的默认 Agent
    permissions = Column(String(255), default="chat,upload,session")  # 权限列表（逗号分隔）
    agent_type = Column(String(20), default="classic")  # "classic" | "im"（旧字段，保留兼容）
    agent_mode = Column(String(20), default="classic")  # V2: "classic" | "im" — Agent 自驱自主模式
    avatar_url = Column(String(512), nullable=True)  # Agent 头像 URL
    system_prompt = Column(Text, nullable=True)  # 自定义系统提示词模板
    parallel_sandbox = Column(Boolean, default=False)  # 是否允许多个并行 sandbox
    lock_behavior = Column(String(16), default="wait_3s")  # 文件锁行为: "eagain" | "wait_3s"
    sr_enabled = Column(Boolean, default=False)  # 是否启用 Smart Router
    template_id      = Column(String(32), nullable=True)
    template_version = Column(String(20), nullable=True)
    is_pinned = Column(Boolean, default=False)  # Desktop 同步：是否置顶
    is_dnd = Column(Boolean, default=False)  # Desktop 同步：是否免打扰
    permission_mode = Column(String(32), nullable=True)  # Desktop 同步：权限模式
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=True, onupdate=datetime.utcnow)
    initialized_at = Column(DateTime, nullable=True)
    configured_at = Column(DateTime, nullable=True)  # 配置页完成保存时间

    # ── S3 只读派生属性（不加列、不改列语义）────────────────────────
    # 供 API 序列化直接取用：`agent.status_label` / `agent.status_tone`。
    # 只依赖 status；configured_at / initialized_at 不参与「是否运行中」的判断。
    @property
    def status_label(self) -> str:
        return status_label_for(self.status)

    @property
    def status_tone(self) -> str:
        return status_tone_for(self.status)

    def __repr__(self):
        return f"<AgentProfile(hash={self.hash}, user_id={self.user_id}, status={self.status})>"
