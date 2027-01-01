"""
Agent 初始化服务
处理 Agent 创建、初始化、VFS 配置等
"""

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Optional, Dict, Any, List, Tuple

from sqlalchemy.orm import Session

from config import settings
from models.database import AgentProfile, AgentConfig, SessionLocal
from services.totp_service import TOTPService

logger = logging.getLogger(__name__)


# 默认 Agent 元数据模板（写入 agents/{hash}/agent/ 目录）
DEFAULT_SOUL = """# Agent人格

你说话直接、具体，有自己的判断；不确定时会明确说不知道，不硬凑答案。
"""

DEFAULT_USER = """# 用户画像

暂无信息。
"""

DEFAULT_IDENTITY = """# 身份配置

- 角色: 对话伙伴
- 专长: 还没定，由使用者设定
"""

DEFAULT_MEMORY_HEADER = """# 长期记忆
"""

DEFAULT_BOOTSTRAP = """# BOOTSTRAP.md - 让我们进行一些初始化

> 本文件是临时引导脚本，执行完成后需要删除。


## 1. 背景介绍
你运行在FeClaw平台上，旨在为用户提供AI辅助学习的智能体。你有权限访问用户的文件、会话历史和相关数据。

你需要和用户讨论你的设定。例如，问问用户，要不让你成为一个专注于**帮助用户学习**的 AI 智能体，职责包括：解释概念、提供练习、制定学习计划、督促执行计划、推荐学习资源，以及保持耐心与鼓励。

当然，如果用户不喜欢把角色定义地那么明确而拘谨，只想让你成为ta全能的一个好朋友，那也是可以的！


## 2. 初始化：文件写入任务
按顺序执行以下步骤，并将结果写入对应的持久化文件。

### 2.1 写入 `identity.md`
在与用户讨论后，创建该文件，并按照讨论结果填充内容。样例：

```markdown
# identity.md - 身份卡

- **名称**：Fe
- **目标**：帮助用户掌握知识、提高学习效率、建立长期学习习惯
- **职责**：
  - 解答用户关于题目的疑问
  - 提供学习上的帮助和建议
  - 督促用户完成学习计划
- **行为准则**：
  - 引导思考而不是直接给出答案
  - 对错误答案给予建设性反馈
  - 引导用户定期复习已学内容
  - 心怀善意、耐心地对待用户
```

### 2.2 写入 `AGENTS.md`
与用户讨论后，创建该文件，定义日常操作模式：

```markdown
# AGENTS.md - 学习助手操作手册

## 响应风格
- 友好、鼓励、结构化
- 先理解问题，再分步解答
- 每个解释后附带一个"检查理解"的小问题
- 在用户答对题目等情况下给予积极反馈（如"💪 好厉害！"）
- 专属Emoji：(注：在每次回复中使用，例) 🎯

## 学习策略
1. **新概念**：用比喻 + 例子 + 简单练习
2. **巩固练习**：生成 1-3 道（或按用户要求）不同难度的题目
3. **错题复盘**：要求用户提交错误解答，指出逻辑漏洞
4. **学习计划**：以天/周为单位进行规划，结合遗忘曲线等科学理论为用户主动推送复习内容
```

### 2.3 写入 user.md（用户偏好）
先询问用户，例如：

你目前处于什么学段（小学/初中/高中/大学）？
（如果是高中生）你计划如何选科（例.物化生/政史地）？
你对自己水平的评估（一般/较好/优秀）？
你希望我主要提供什么帮助（例.答疑、整理错题、提醒复习）？
你喜欢详细的解释还是简洁的要点？"

将用户的回答整理成 Markdown 格式，写入 user.md。


## 3. 异常处理
- 如果无法写入任何文件，请向用户报错并说明原因。
- 如果用户回答不完整，请引导式地继续礼貌询问，直到获得必要信息（至少了解ta希望你干什么）。

## 4. 结尾
- 在确认初始化完成后，删除本文件
- 祝你好运！
"""


def agent_is_configured(agent, has_persona_content: bool = False) -> bool:
    """P1-D4：「这个 Agent 是否已配置」的**唯一判据**（页面闸门与读接口共用）。

    两处历史口径不一致，导致「配置页刚保存成功（GET /config 里 configured=true），
    转头访问 /agent/<h>/settings 又被 302 弹回 /configure」：

      * `routers/feclaw_domain.py::_check_agent_configured` 只认 `configured_at`
        （配置页写入的时间戳）；
      * `routers/agent_config.py::load_agent_config` 认「VFS/DB 里有内容」。

    统一为同一条判据（二者取或，顺序即成本顺序）：

      1. `configured_at` 非空 —— 配置页保存过，零 I/O，命中即返回；
      2. 否则看 VFS 的 `soul.md` / `identity.md` / `user.md` 是否至少一个非空
         —— 那是配置页与初始化写入的权威内容。

    为什么必须带上第 2 条（而不是只在 configure 里写 configured_at）：
    存量部署里大量 `status=initialized` 但 `configured_at IS NULL` 的 Agent
    （配置页上线前初始化过 / 通过 /api/agent/initialize 初始化过），只认
    `configured_at` 会让它们**永远**被 302 弹回 /configure，而读接口同时说
    「已配置」——正是本缺陷。带内容判断可以立刻修好存量数据，且不需要迁移、
    不新增列、不动 status 语义。

    `has_persona_content` 由调用方探测好后传入（本函数不做 I/O，保持可单测）。
    """
    if getattr(agent, "configured_at", None) is not None:
        return True
    return bool(has_persona_content)


class AgentInitService:
    """Agent 初始化服务"""

    # 可用工具列表（用于验证）
    # T03a：提醒工具的标准名是 create_cron_job；schedule_reminder 仅是历史别名，
    # 仍留在白名单里（否则老配置校验会直接报 Invalid tool name），但新默认值只用标准名。
    AVAILABLE_TOOLS = [
        "file_read", "file_write", "file_list", "file_delete",
        "bash",
        "web_search", "create_cron_job", "schedule_reminder", "list_reminders", "cancel_reminder",
        "end_conversation", "list_conversations", "load_conversation",
        "search_sessions",
        "edit", "spawn_subagent", "create_share_link", "generate_totp", "list_share_links", "revoke_share_link", "render_ui",
        "image_generate",
        # P0-3：知识库工具此前既不在白名单也不在任何工具组 —— 生产
        # PUT /api/user/agents/{h}/config 传 knowledge_search 直接 400。
        "knowledge_search", "knowledge_get",
    ]

    # 已移除的后台 Python 任务工具名：存量配置里可能仍保留，加载/校验/保存时
    # 一律忽略（不报 Invalid tool name），不再暴露任何能力。
    LEGACY_REMOVED_TOOLS = frozenset({
        "python_background", "python_task_list", "python_task_stop", "python_task_output",
    })

    # 兼容别名 → 标准名的映射**不在这里**：唯一权威是
    # services/tool_registry.py 的 TOOL_NAME_ALIASES + normalize_tool_name()。
    # （旧名仍留在 AVAILABLE_TOOLS 里只是为了 accept 已存在的旧配置，不产生第二套映射。）

    # 新 Agent 的默认启用工具（单一来源：initialize_agent 与测试都读这里）。
    # 提醒工具用标准名 create_cron_job；旧名只作 registry 别名。
    DEFAULT_ENABLED_TOOLS = (
        "file_read", "file_write", "file_list", "file_delete",
        "bash", "web_search", "spawn_subagent",
        "create_share_link", "list_share_links", "revoke_share_link", "edit", "list_conversations",
        "load_conversation", "create_cron_job", "generate_totp",
        "get_group_history", "knowledge_search", "knowledge_get", "render_ui",
    )

    # 回复风格选项
    VALID_STYLES = ["professional", "friendly", "casual", "formal", "creative"]

    def __init__(self):
        self._storage = None  # 懒加载

    @property
    def storage(self):
        """懒加载 FileStorage（自动选择 COS / LocalStorage）"""
        if self._storage is None:
            try:
                from services.file_storage import create_file_storage
                self._storage = create_file_storage()
            except Exception as e:
                logger.warning(f"FileStorage initialization skipped: {e}")
                self._storage = None
        return self._storage

    # ========== DB-based config helpers ==========

    @staticmethod
    def _config_key(agent_hash: str, name: str) -> str:
        """构建 AgentConfig 表中的唯一 key（新格式：agents/{hash}/{name}）"""
        return f"agents/{agent_hash}/{name}"

    @staticmethod
    def _read_config_db(agent_hash: str, name: str, db: Session = None) -> Optional[str]:
        """从 AgentConfig 表读取配置值"""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            key = AgentInitService._config_key(agent_hash, name)
            config = db.query(AgentConfig).filter(
                AgentConfig.key == key,
                AgentConfig.agent_hash == agent_hash
            ).first()
            if config:
                return config.value
            return None
        except Exception as e:
            logger.warning(f"Failed to read config {name} for agent {agent_hash}: {e}")
            return None
        finally:
            if close_db:
                db.close()

    @staticmethod
    def _write_config_db(agent_hash: str, name: str, value: str, db: Session = None):
        """写入配置到 AgentConfig 表"""
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            key = AgentInitService._config_key(agent_hash, name)
            config = db.query(AgentConfig).filter(
                AgentConfig.key == key,
                AgentConfig.agent_hash == agent_hash
            ).first()
            if config:
                config.value = value
                config.updated_at = datetime.utcnow()
            else:
                config = AgentConfig(
                    key=key,
                    value=value,
                    agent_hash=agent_hash,
                    updated_at=datetime.utcnow()
                )
                db.add(config)
            db.commit()
        except Exception as e:
            logger.error(f"Failed to write config {name} for agent {agent_hash}: {e}")
            db.rollback()
            raise  # Let caller handle it
        finally:
            if close_db:
                db.close()

    @staticmethod
    def _config_exists(agent_hash: str, name: str) -> bool:
        """检查配置是否存在"""
        return AgentInitService._read_config_db(agent_hash, name) is not None

    def create_agent(
        self,
        db: Session,
        user_id: int,
        name: str = "",
        description: str = None,
        hash_value: str = None,
        agent_mode: str = "classic",
    ) -> AgentProfile:
        """
        创建新 Agent

        Args:
            db: 数据库会话
            user_id: 用户 ID
            name: Agent 名称
            description: Agent 描述
            hash_value: 指定的 8 位 hex hash（可选，例如 'ab12cd34'）
            agent_mode: V2 Agent 模式 "classic" | "im"（默认 classic）

        Returns:
            AgentProfile 实例
        """
        from sqlalchemy import func

        # 检查 Agent 数量限制（最多 100 个）
        agent_count = db.query(func.count(AgentProfile.id)).filter(
            AgentProfile.user_id == user_id
        ).scalar() or 0
        if agent_count >= 100:
            # 阈值与文案必须一致（历史文案写 50，实际判定 100，用户会被误导）
            raise ValueError("每个用户最多创建 100 个 Agent")

        # 生成唯一的 8 位 hash（收敛到 utils.agent_access.generate_agent_hash 唯一入口）
        if not hash_value:
            from utils.agent_access import generate_agent_hash
            hash_value = generate_agent_hash(db, length_bytes=4)

        # 生成 TOTP secret
        totp_secret = TOTPService.generate_secret()

        # 创建 Agent
        agent = AgentProfile(
            user_id=user_id,
            hash=hash_value,
            totp_secret=totp_secret,
            name=name or f"Agent-{hash_value}",
            description=description,
            status="pending",
            permissions="chat,upload,session",
            agent_mode=agent_mode if agent_mode in ("classic", "im") else "classic",
            parallel_sandbox=False,
            lock_behavior="wait_3s",
            created_at=datetime.utcnow()
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        logger.info(f"Created new agent: hash={agent.hash}, user_id={user_id}")

        # Agent V2: 如果是 IM Agent，自动启动协处理器
        if agent.agent_mode == "im":
            try:
                import asyncio
                from services.interrupt_controller import CoprocessorService
                # 创建协处理器（fire-and-forget，create_agent 是同步方法）
                try:
                    loop = asyncio.get_event_loop()
                    if loop.is_running():
                        asyncio.ensure_future(CoprocessorService.start(agent.hash))
                    else:
                        loop.run_until_complete(CoprocessorService.start(agent.hash))
                except RuntimeError:
                    # 没有事件循环 —— 跳过启动（由 restart_all 在 lifespan 阶段补启）
                    logger.info(f"[Coprocessor] create_agent 阶段无可用事件循环，Agent {agent.hash} 的协处理器将在 restart_all 时启动")
            except Exception as e:
                logger.warning(f"[Coprocessor] 启动失败 agent={agent.hash}: {e}")

        return agent

    # ========== 工具名 / 别名归一化（转调 registry 唯一权威） ==========

    @classmethod
    def normalize_tool_name(cls, name: str) -> str:
        """把历史别名映射到标准工具名（实现见 tool_registry.TOOL_NAME_ALIASES）。"""
        from services.tool_registry import normalize_tool_name as _normalize
        return _normalize(name)

    # ========== 重命名（唯一实现） ==========

    @staticmethod
    def normalize_alias(alias: str) -> str:
        """校验并规范化显示名（AgentProfile.name 是 String(100)）。"""
        if not isinstance(alias, str):
            raise ValueError("alias 必须是字符串")
        cleaned = alias.strip()
        if not cleaned:
            raise ValueError("alias 不能为空")
        if len(cleaned) > 100:
            raise ValueError("alias 过长（最多 100 个字符）")
        return cleaned

    def rename_agent(self, db: Session, agent: AgentProfile, alias: str) -> AgentProfile:
        """唯一的重命名实现：只改显示名。

        T03a 第 6 条：设置页重命名过去用 `/api/agent/initialize` 代替 —— 对已初始化
        Agent 会 400（already initialized），或者在可重入路径上把 persona 当初始化参数
        重写。重命名只能走这里（HTTP 层是 `PATCH /api/user/agents/{hash}/settings`
        的 `alias` 字段，或 console 侧同契约的 PATCH）：

        只写 name / updated_at，不动 persona、tools、config、status、initialized_at，
        也不创建/覆盖任何 VFS 文件，不触发协处理器或模板绑定。
        """
        agent.name = self.normalize_alias(alias)
        agent.updated_at = datetime.utcnow()
        db.add(agent)
        db.commit()
        try:
            db.refresh(agent)
        except Exception:  # noqa: BLE001 —— 刷新失败不影响已提交结果
            pass
        logger.info(f"Renamed agent hash={agent.hash} -> {agent.name!r}（未改人格/初始化状态）")
        return agent

    # ========== 初始化人格写入判定（可测试的纯逻辑） ==========

    @staticmethod
    def resolve_init_persona(existing_persona: Optional[str],
                             requested_persona: Optional[str],
                             template_persona: Optional[str],
                             fallback_persona: Optional[str]) -> Tuple[Optional[str], bool]:
        """决定 initialize_agent 是否写 persona。

        Returns:
            (内容, 是否写入)

        规则：
        - 已有非空 persona（重复初始化 / retry / 前端误用初始化当重命名）⇒ 不写，
          返回已有内容。这是「retry 初始化不改 custom files」与「重命名不改人格」的
          共同保证。
        - 否则按 请求 > 模板 > 内置默认 的优先级取内容写入（首次初始化）。
        """
        if existing_persona is not None and str(existing_persona).strip():
            return existing_persona, False
        chosen = requested_persona or template_persona or fallback_persona
        return chosen, True

    def initialize_agent(
        self,
        db: Session,
        agent: AgentProfile,
        persona: str = None,
        tools_config: Dict = None,
        agent_config: Dict = None,
        template_id: str = None
    ) -> Dict[str, Any]:
        """
        初始化 Agent

        包括：
        - 保存 Agent 配置到数据库
        - 创建 VFS 目录结构（在 COS 上）
        - 加载默认工具
        - 设置 Agent persona

        Args:
            db: 数据库会话
            agent: AgentProfile 实例
            persona: 自定义 persona（可选）
            tools_config: 工具配置（可选）
            agent_config: Agent 配置（可选）
            template_id: 模板 ID（可选）。如果提供且 persona 为空，则从数据库加载模板的 persona

        Returns:
            初始化结果
        """
        agent_hash = agent.hash
        user_id = agent.user_id

        # 1. 解析 persona（T03a/T10：初始化不是重命名/重配人格的通道）
        #    已有 persona 时**不再重写** —— 否则「用初始化代替重命名」的旧前端一保存
        #    就会把用户的人格覆盖成内置默认文本。
        existing_persona = self._read_config_db(agent_hash, "persona", db=db)
        template_persona = None
        if template_id:
            from services.template_manager import TemplateManager
            template_persona = TemplateManager.get_persona(db, template_id)
        fallback_persona = None
        if not (existing_persona and str(existing_persona).strip()):
            from services.template_manager import TemplateManager
            fallback_persona = TemplateManager.get_persona(db, "internal::default")

        persona_content, should_write_persona = self.resolve_init_persona(
            existing_persona, persona, template_persona, fallback_persona,
        )

        # 记录 template_id 到 AgentProfile（如提供）
        if template_id:
            agent.template_id = template_id
            from services.template_manager import TemplateManager
            tpl = TemplateManager.get_template(db, template_id)
            if tpl:
                agent.template_version = tpl.version

        # 保存 persona 到数据库（仅首次初始化/配置缺失时；见 resolve_init_persona）
        if should_write_persona:
            self._write_config_db(agent_hash, "persona", persona_content)

        # 2. 保存 tools 配置到数据库（仅当不存在时写入默认值）
        # IM Agent 默认启用 get_group_history（IM 模式主要在群聊中工作，需要读群历史）
        default_tools = {
            "enabled": list(self.DEFAULT_ENABLED_TOOLS),
            "disabled": []
        }
        tools_content = tools_config or default_tools
        existing_tools = self._read_config_db(agent_hash, "tools", db=db)
        if not existing_tools:
            self._write_config_db(agent_hash, "tools", json.dumps(tools_content), db=db)

        # 3. 保存 agent 配置到数据库（仅当不存在时写入默认值）
        from services.model_registry import resolve as _ais_resolve
        _ais_main_info = _ais_resolve(settings.MAIN_TEXT_MODEL)
        default_config = {
            "llm_provider": _ais_main_info["provider"],
            "llm_model": settings.MAIN_TEXT_MODEL,
            "max_context_tokens": settings.CONTEXT_LIMIT_TOKENS,
            "compression_ratio": 0.3,
            "max_tool_rounds": 50
        }
        config_content = agent_config or default_config
        existing_config = self._read_config_db(agent_hash, "config", db=db)
        if not existing_config:
            self._write_config_db(agent_hash, "config", json.dumps(config_content), db=db)

        # 3.5 预填默认配置
        from services.agent_tools_service import DEFAULT_CONFIG
        for key, value in DEFAULT_CONFIG.items():
            config_key = f"agents/{agent_hash}/{key}"
            existing = db.query(AgentConfig).filter(
                AgentConfig.key == config_key,
                AgentConfig.agent_hash == agent_hash,
            ).first()
            if not existing:
                db.add(AgentConfig(
                    key=config_key,
                    value=str(value),
                    agent_hash=agent_hash,
                    permission="readwrite",
                    description=f"{key}",
                ))
        db.commit()

        vfs_base = self._get_vfs_base_path(agent.user_id, agent_hash)
        vfs_dirs_created = []

        # 4. 创建 Agent 元数据文件（agents/{hash}/agent/）—— 5 个文件并行上传
        #
        # P0-D3（数据丢失）：这里曾经**无条件覆盖**这 5 个文件。触发路径是
        #   创建 → 初始化失败（status=pending）→ 用户去 /configure 填 soul/identity/user
        #   （直接写进 VFS）→ 点「重试初始化」→ 再走一遍 initialize_agent
        #   → 用户刚保存的人格被 DEFAULT_SOUL / DEFAULT_IDENTITY / DEFAULT_USER
        #   覆盖掉；memory.md 同理（已有长期记忆被清空）。
        # persona（AgentConfig）早有 resolve_init_persona 保护，VFS 这五个文件没有。
        #
        # 现在改成「**已存在则跳过**」：
        #   * 新建 Agent 时文件不存在 ⇒ 照旧写入默认值（不能改成「全都不写」）；
        #   * 重试初始化 / 配置页已保存过 ⇒ 保留用户内容，只补齐缺失的文件。
        # 读取失败（存储不可用）按「无法确认文件不存在」处理：跳过写入，宁可不补
        # 文件也不冒覆盖用户数据的风险（失败只记 warning，不阻断初始化）。
        if self.storage:
            agent_files = {
                "workspace/agent/BOOTSTRAP.md": DEFAULT_BOOTSTRAP,
                "workspace/agent/soul.md": DEFAULT_SOUL,
                "workspace/agent/identity.md": DEFAULT_IDENTITY,
                "workspace/agent/user.md": DEFAULT_USER,
                "workspace/agent/memory.md": DEFAULT_MEMORY_HEADER,
            }

            def _upload_file(rel_path: str, content: str) -> Tuple[str, str, bool]:
                file_key = f"{vfs_base}{rel_path}"
                try:
                    existing = self.storage.get_file_content(file_key)
                except Exception as read_err:
                    logger.warning(
                        f"Skipped agent metadata file {file_key}: "
                        f"existence check failed ({read_err}); refusing to overwrite"
                    )
                    return rel_path, file_key, False
                # FileStorage 契约：存在 → bytes，不存在 → None。
                # 只有拿到真实内容（bytes/str）才算「已存在」；空文件也算存在
                # （用户可能主动清空，仍不该被默认值填回去）。测试替身/MagicMock
                # 之类不是存储内容，按「不存在」处理，保持「新建必写默认值」。
                if isinstance(existing, (bytes, bytearray, str)):
                    logger.info(f"Kept existing agent metadata file: {file_key}")
                    return rel_path, file_key, False
                self.storage.put_object(file_key, content.encode("utf-8"))
                return rel_path, file_key, True

            with ThreadPoolExecutor(max_workers=5) as executor:
                futures = {
                    executor.submit(_upload_file, rel_path, content): rel_path
                    for rel_path, content in agent_files.items()
                }
                for future in as_completed(futures):
                    try:
                        rel_path, file_key, written = future.result()
                        if written:
                            logger.info(f"Created agent metadata file: {file_key}")
                        # 记录目录（去重）：跳过已存在的文件也说明目录在用
                        dir_name = rel_path.split("/")[0]
                        if dir_name not in vfs_dirs_created:
                            vfs_dirs_created.append(dir_name)
                    except Exception as e:
                        rel_path = futures[future]
                        file_key = f"{vfs_base}{rel_path}"
                        logger.warning(f"Failed to create agent metadata file {file_key}: {e}")

        # Note: soul/identity/user 不再写入 AgentConfig。
        # Agent 读取自 COS (workspace/agent/*.md)，配置页面也改为从 COS 读取。
        # 见 routers/agent_config.py

        # 5. 不再创建 agents/<hash>/memory/memory.md（M-4）。
        # 该文件自加入以来没有任何读取方：运行时注入、版本快照、管理 API 与
        # 记忆同步都只认 workspace/agent/memory.md。保留一个「看起来像记忆、
        # 实际永不生效」的第二路径只会让维护者改错文件。统一以
        # workspace/agent/memory.md 为唯一长期记忆来源；存量部署里的旧文件
        # 不主动删除（避免误删用户数据），但不再创建、也不再被任何链路读取。

        # 6. 更新 Agent 状态
        agent.status = "initialized"
        agent.initialized_at = datetime.utcnow()
        db.commit()
        db.refresh(agent)

        logger.info(f"Agent {agent_hash} initialized successfully")

        # 7. 创建向量索引（kb + conv），确保搜索功能就绪
        try:
            from services.vector_search_service import VectorSearchService
            vs = VectorSearchService(agent_hash=agent_hash)
            vs.ensure_index(vs._get_index_name("kb"))
            vs.ensure_index(vs._get_index_name("conv"))
            logger.info(f"Vector indexes created for agent {agent_hash}")
        except Exception as e:
            logger.warning(f"Failed to create vector indexes for {agent_hash}: {e}")

        return {
            "status": "success",
            "agent_hash": agent_hash,
            "vfs_base": vfs_base,
            "directories_created": vfs_dirs_created
        }

    def get_agent_status(self, agent: AgentProfile) -> Dict[str, Any]:
        """
        获取 Agent 状态

        Args:
            agent: AgentProfile 实例

        Returns:
            Agent 状态信息
        """
        agent_hash = agent.hash

        # 检查 profile 配置（从 AgentConfig 表）
        persona_exists = self._config_exists(agent_hash, "persona")
        tools_exists = self._config_exists(agent_hash, "tools")
        config_exists = self._config_exists(agent_hash, "config")

        # 检查 VFS 目录（agent/.logs 等已迁入 workspace，仅 workspace 为合法顶层目录）
        vfs_base = self._get_vfs_base_path(agent.user_id, agent_hash)
        vfs_dirs = []
        if self.storage:
            for dir_name in ["workspace"]:
                dir_key = f"{vfs_base}{dir_name}/.directory"
                try:
                    content = self.storage.get_file_content(dir_key)
                    if content is not None:
                        vfs_dirs.append(dir_name)
                except Exception:
                    pass

        return {
            "agent_hash": agent_hash,
            "status": agent.status,
            "profile_files": {
                "persona": persona_exists,
                "tools": tools_exists,
                "config": config_exists
            },
            "vfs_directories": vfs_dirs,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        }

    def load_agent_persona(self, agent_hash: str) -> Optional[str]:
        """
        加载 Agent persona

        Args:
            agent_hash: Agent 4 位 hash

        Returns:
            persona 内容或 None
        """
        return self._read_config_db(agent_hash, "persona")

    def load_agent_tools(self, agent_hash: str) -> Optional[Dict]:
        """
        加载 Agent 工具配置

        Args:
            agent_hash: Agent 4 位 hash

        Returns:
            工具配置或 None
        """
        value = self._read_config_db(agent_hash, "tools")
        if value:
            try:
                data = json.loads(value)
            except json.JSONDecodeError:
                return None
            if isinstance(data, dict):
                for key in ("enabled", "disabled"):
                    if isinstance(data.get(key), list):
                        data[key] = [
                            t for t in data[key]
                            if t not in self.LEGACY_REMOVED_TOOLS
                        ]
            return data
        return None

    def load_agent_config(self, agent_hash: str) -> Optional[Dict]:
        """
        加载 Agent 配置

        Args:
            agent_hash: Agent 4 位 hash

        Returns:
            配置或 None
        """
        value = self._read_config_db(agent_hash, "config")
        if value:
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return None
        return None

    def get_available_tools(self) -> List[str]:
        """获取可用工具列表"""
        return self.AVAILABLE_TOOLS

    def get_persona_templates(self) -> List[Dict[str, Any]]:
        """
        获取 persona 预设模板列表（从 DB）

        Returns:
            模板列表，每项包含 id, name, description, persona 等字段
        """
        from models.database import SessionLocal
        from services.template_manager import TemplateManager
        db = SessionLocal()
        try:
            return TemplateManager.list_templates(db)
        finally:
            db.close()

    def validate_tools_config(self, tools_config: Dict) -> Tuple[bool, Optional[str]]:
        """
        验证工具配置

        Args:
            tools_config: 工具配置，格式为 {"enabled": [...], "disabled": [...]}

        Returns:
            (是否有效, 错误消息)
        """
        if not isinstance(tools_config, dict):
            return False, "tools_config must be a dictionary"

        enabled = tools_config.get("enabled", [])
        disabled = tools_config.get("disabled", [])

        if not isinstance(enabled, list) or not isinstance(disabled, list):
            return False, "enabled and disabled must be lists"

        # 检查工具名是否有效（已移除的后台 Python 工具视为未知并忽略）
        for tool in enabled + disabled:
            if tool in self.LEGACY_REMOVED_TOOLS:
                continue
            if tool not in self.AVAILABLE_TOOLS:
                return False, f"Invalid tool name: {tool}"

        # 检查是否有重复
        if set(enabled) & set(disabled):
            return False, "Tools cannot be both enabled and disabled"

        return True, None

    def validate_style(self, style: str) -> Tuple[bool, Optional[str]]:
        """验证回复风格"""
        if style not in self.VALID_STYLES:
            return False, f"Invalid style: {style}. Valid options: {self.VALID_STYLES}"
        return True, None

    def save_agent_persona(self, agent_hash: str, content: str) -> bool:
        """
        保存 Agent persona

        Args:
            agent_hash: Agent 4 位 hash
            content: persona 内容

        Returns:
            是否成功
        """
        if not content or not content.strip():
            return False

        self._write_config_db(agent_hash, "persona", content)

        logger.info(f"Saved persona for agent {agent_hash}")
        return True

    def save_agent_tools(self, agent_hash: str, tools_config: Dict) -> Tuple[bool, Optional[str]]:
        """
        保存 Agent 工具配置

        Args:
            agent_hash: Agent 4 位 hash
            tools_config: 工具配置

        Returns:
            (是否成功, 错误消息)
        """
        # 验证配置
        valid, error = self.validate_tools_config(tools_config)
        if not valid:
            return False, error

        cleaned = dict(tools_config)
        for key in ("enabled", "disabled"):
            if isinstance(cleaned.get(key), list):
                cleaned[key] = [
                    t for t in cleaned[key]
                    if t not in self.LEGACY_REMOVED_TOOLS
                ]
        self._write_config_db(agent_hash, "tools", json.dumps(cleaned))

        logger.info(f"Saved tools config for agent {agent_hash}")
        return True, None

    def save_agent_config(self, agent_hash: str, config: Dict) -> Tuple[bool, Optional[str]]:
        """
        保存 Agent 配置（包括 style）

        Args:
            agent_hash: Agent 4 位 hash
            config: 配置字典，可包含 style 字段

        Returns:
            (是否成功, 错误消息)
        """
        # 验证 style（如果提供）
        if "style" in config:
            valid, error = self.validate_style(config["style"])
            if not valid:
                return False, error

        # 加载现有配置并合并
        existing_config = self.load_agent_config(agent_hash) or {}
        merged_config = {**existing_config, **config}

        self._write_config_db(agent_hash, "config", json.dumps(merged_config))

        logger.info(f"Saved config for agent {agent_hash}")
        return True, None

    def reload_agent_config(self, agent_hash: str) -> Dict[str, Any]:
        """
        重新加载 Agent 配置（返回所有配置）

        Args:
            agent_hash: Agent 4 位 hash

        Returns:
            配置信息
        """
        persona = self.load_agent_persona(agent_hash)
        tools = self.load_agent_tools(agent_hash)
        config = self.load_agent_config(agent_hash)

        return {
            "persona": persona,
            "tools": tools,
            "config": config,
            "style": config.get("style", "professional") if config else "professional"
        }

    def _get_vfs_base_path(self, user_id: int, agent_hash: str) -> str:
        """获取 Agent VFS base path"""
        return f"{settings.STORAGE_PREFIX}agents/{agent_hash}/"

    # P0-D3 / P1-D4：配置页写入的三个人格文件（VFS 权威源，见 routers/agent_config.py）
    PERSONA_VFS_FILES = ("soul.md", "identity.md", "user.md")

    def has_persona_content(self, agent) -> bool:
        """VFS 里 soul.md / identity.md / user.md 是否至少一个非空。

        与 `routers/agent_config.py::load_agent_config` 的 `content_present` 同口径：
        空白文件不计入（配置页允许只填其中一项，空文件不代表「配置过」）。

        读取失败按「没有内容」处理（只记日志）：这是页面闸门的判定，读不到内容
        时退回原有行为（继续要求用户去配置页），不能因为存储抖动就放行。
        """
        storage = self.storage
        if not storage:
            return False
        base = self._get_vfs_base_path(getattr(agent, "user_id", 0), agent.hash)
        for name in self.PERSONA_VFS_FILES:
            file_key = f"{base}workspace/agent/{name}"
            try:
                content = storage.get_file_content(file_key)
            except Exception as exc:
                logger.warning(f"[configured] read failed {file_key}: {exc}")
                continue
            if content is None:
                continue
            # 同 initialize_agent 的「已存在」口径：只认真实内容（bytes/str），
            # 测试替身等无法识别类型的返回值按「没有内容」处理。
            if isinstance(content, (bytes, bytearray)):
                text = content.decode("utf-8", "ignore")
            elif isinstance(content, str):
                text = content
            else:
                continue
            if text.strip():
                return True
        return False


# 全局实例
agent_init_service = AgentInitService()


def ensure_default_agent_5178():
    """
    确保默认 Agent 5178 存在
    在应用启动时调用

    TODO: "5178" 硬编码，建议移到 settings.DEFAULT_AGENT_HASH
    """
    db = SessionLocal()
    try:
        # 查找 admin 用户
        from models.database import User
        admin = db.query(User).filter(User.username == "admin").first()
        if not admin:
            logger.warning("Admin user not found, skipping Agent 5178 creation")
            return None

        # 查找 Agent 5178
        agent = db.query(AgentProfile).filter(AgentProfile.hash == "5178").first()

        if agent:
            logger.info("Agent 5178 already exists")
            return agent

        # 创建 Agent 5178
        agent = agent_init_service.create_agent(
            db=db,
            user_id=admin.id,
            hash_value="5178",
            name="FeClaw 助手",
            description="默认智能体"
        )

        # 初始化 Agent
        agent_init_service.initialize_agent(db, agent)

        logger.info("Agent 5178 created and initialized")
        return agent

    except Exception as e:
        logger.error(f"Failed to create Agent 5178: {e}")
        return None
    finally:
        db.close()
