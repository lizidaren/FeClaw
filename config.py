"""
FeClaw 智能体网关平台配置文件
包含 MySQL 数据库配置、OAuth、COS 存储、域名等配置
"""

from pydantic_settings import BaseSettings
from typing import List, Optional
import os


class Settings(BaseSettings):
    """FeClaw 应用配置"""

    # 服务器配置
    HOST: str = "0.0.0.0"
    PORT: int = 8080
    DEBUG: bool = False
    # T18a/F8：/docs、/redoc、/openapi.json 默认不挂载（生产会暴露全部路由/schema）。
    # 仅调试或显式打开时暴露；DEBUG=true 也会间接开启。
    FECLAW_EXPOSE_DOCS: bool = False

    # JWT 配置
    JWT_SECRET: str = ""  # ⚠️ 必须设置！用于 JWT 签名的密钥。首次启动会提示设置。  # 必须通过 .env 设置，否则启动时报错
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_HOURS: int = 24 * 7  # 7天过期

    # 配置向导完成标记（由 services.setup_service 自动写入 .env）
    SETUP_COMPLETE: bool = False

    # 冷启动临时鉴权 token（首次启动时由 main.py 自动生成并写入 .env）
    # 冷启动期间 /setup 的**写接口**必须带 ?token=<SETUP_TOKEN> 才能通过验证；
    # GET /setup 向导页本身不含敏感数据、可匿名打开。
    # 正常启动后此 token 被清空，setup 写接口降级为 JWT 管理员鉴权。
    SETUP_TOKEN: str = ""

    # MySQL 数据库配置
    MYSQL_HOST: str = "localhost"
    MYSQL_PORT: int = 3306
    MYSQL_USER: str = "root"
    MYSQL_PASSWORD: str = ""
    MYSQL_DATABASE: str = "FeClaw"

    # 数据库 URL
    DATABASE_URL: str = "mysql+pymysql://root:@localhost:3306/FeClaw"

    # ─── DB 连接池（F3：先止血，再谈长调用）───────────────────────────────
    # 真机实测（notes/refactor/verify/stream-slots/REPORT.md §2.3(c) / soak-06）：
    # 40 连发里 7 条精确 30.0s、14 次
    # ``QueuePool limit of size 5 overflow 10 reached, connection timed out,
    # timeout 30.00``、7 个 run 以 ``runner_crashed`` 结束。用户体感是「发出去
    # 30s 没 token」，但根因是 **DB 连接池排队**，不是 LLM 超时。
    #
    # SQLAlchemy 默认 pool_size=5 / max_overflow=10 / pool_timeout=30s。实测后台
    # 并发峰值 8 条（记忆/画像/反思/统计）+ 前台 chat 与 runner 的短会话就把
    # 15 条连接耗干，于是后来者排满 30s 才失败。
    #   * pool_size 5 → 10：把「后台 8 条并发 + 前台」的稳态装得下（5+10=15
    #     已实测不够；10+20=30 留出 2 倍余量，且远低于 MySQL 默认
    #     max_connections=151）；
    #   * pool_timeout 30 → 10：池满时 10s 就有界失败（run 记 failed、前端可重试），
    #     不再让用户空等 30s，也不再拖到大模型侧超时之后。
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: float = 10.0

    # LLM 配置
    ZHIPU_API_KEY: str = ""
    DEEPSEEK_API_KEY: str = ""
    MINIMAX_PLAN_API_KEY: str = ""
    CPA_API_KEY: str = ""  # CLIProxyAPI (本机 8317 → frp → 127.0.0.1:6002)
    OPENROUTER_API_KEY: str = ""  # OpenRouter (139 直连 https://openrouter.ai/api/v1)
    DOUBAO_API_KEY: str = ""
    QWEN_API_KEY: str = ""
    # 阿里云 DashScope（语音识别 ASR 等）
    ALIYUN_DASHSCOPE_API_KEY: str = ""
    MIMO_API_KEY: str = ""
    MINIMAX_API_KEY: str = ""
    DEFAULT_LLM_PROVIDER: str = "zhipuai"
    DEFAULT_LLM_MODEL: str = "glm-4.7"
    DEFAULT_VISION_MODEL: str = ""        # 默认视觉模型；为空由 SmartRouter 自动选
    DEFAULT_EMBEDDING_MODEL: str = ""     # 默认嵌入模型；为空由 SmartRouter 自动选
    DEFAULT_FORMATTING_PROVIDER: str = "deepseek"

    # ─── 主模型配置（新） ───
    MAIN_TEXT_MODEL: str = "deepseek-flash"           # 主文本模型（多模态：支持图片直通）
    MAIN_VISION_MODEL: str = "qwen3.6-35b-a3b"       # 主视觉模型
    MAIN_EMBEDDING_MODEL: str = "text-embedding-v4"   # 主嵌入模型

    # ─── Vision 分级配置（T 阶段新增） ───
    # Zentrim pipeline 把视觉任务拆成两档：Speed（形态判断）+ Heavy（HTML/描述）
    # 留空 = 用 model_registry 的硬编码兜底
    VISION_SPEED_MODEL: str = ""   # 轻量快速多模态；空 → fallback "qwen3.6-flash"
    VISION_HEAVY_MODEL: str = ""   # 重量级多模态；空 → fallback "doubao-seed-2.0-lite"

    # TTS 模型（model_registry.TTS_MODEL_REGISTRY 中的 key）
    TTS_MODEL: str = "cosyvoice-v1"

    # Agent 模型配置（向后兼容，已弃用，请使用 MAIN_TEXT_MODEL）
    AGENT_LLM_MODEL: str = "deepseek-flash"
    # AGENT_LLM_PROVIDER 已移除 — provider 现在从 model_registry 根据模型名自动解析
    AGENT_LLM_REASONING_EFFORT: str = "off"  # "off" | "high" | "max"（仅 deepseek 有效）
    FALLBACK_LLM_PROVIDER: str = "zhipuai"  # 主 LLM 失败时 fallback 的提供商，空 = 不启用 fallback
    FALLBACK_LLM_MODEL: str = "glm-4.7"
    DEFAULT_RECOGNITION_MODEL: str = "glm-4.6v"

    # ─── LLM 请求超时 / 应用层并发闸（S-1：上游无超时挂起的兜底）────────
    # 为什么需要：httpcore 的 HTTP/2 ``_max_streams_semaphore.acquire()`` **不在任何
    # httpx timeout 内**（连接池 pool=10s 只包 wait_for_connection）。服务端
    # MAX_CONCURRENT_STREAMS=100 一旦被「开了不结束」的流占满，第 101 个请求就会
    # 永久卡住：没有 socket 活动、没有 read timeout、事件循环完全空闲。
    # 以下四个配置把「永久」降级为「有界失败」，并让应用层并发永远够不到 100。
    # 整体墙钟上限（秒，含连接建立 + 流式消费全程）。<=0 = 不设上限（不推荐）。
    LLM_REQUEST_TIMEOUT: float = 300.0
    # 流式请求相邻两块数据之间的最大静默（秒）。<=0 = 不设空闲上限。
    # 独立的读数上限：整体 300s 内也可能中途卡死 200s，只在「无数据」时兜底。
    LLM_STREAM_IDLE_TIMEOUT: float = 120.0
    # 应用层并发 LLM 请求上限（自建信号量）。必须显著小于 httpcore 的
    # MAX_CONCURRENT_STREAMS(100)；<=0 = 关闭闸门。
    LLM_MAX_CONCURRENT_REQUESTS: int = 20
    # 等待并发槽位的上限（秒）；超时后快速失败 ``llm_concurrency_limited``，
    # 绝不无限排队。<0 = 不设上限。
    LLM_CONCURRENCY_WAIT_TIMEOUT: float = 30.0
    # ─── 半死连接发现 / 共享 client 重建（L-3：卡死后连接没被丢弃）──────────
    # 真机实测：每 4–5 条顺序对话必现 120s `llm_stream_timeout`，卡住时上游
    # socket Recv-Q 恒定不读、Send-Q=0，超时后**下一条也 120s 失败**，再下一条
    # 才恢复（每次事故 ≈ 2×120s）。根因是共享 httpx client（http2=True、连接
    # 复用）里的一条半死连接被后续请求继续复用。
    #
    # 只包 ``client.send()``（等响应头 / 等 HTTP/2 流槽位）的短超时（秒），
    # 必须显著小于 ``LLM_STREAM_IDLE_TIMEOUT``（120s）：
    # 空闲上限是给「长回答块间静默」留的，不能用来发现半死连接。
    # <=0 = 关闭短超时（回落到 min(整体剩余, 空闲上限)）。
    LLM_STREAM_CONNECT_TIMEOUT: float = 30.0
    # 连续多少次「连接层」失败后强制丢弃并重建共享 client。
    # 1（默认）= 每次超时/传输异常立即重建（一条半死连接不该等到下一次事故）；
    # N>1 = 连续 N 次才重建；<=0 = 只做有界失败、不重建（不推荐）。
    LLM_CLIENT_REBUILD_AFTER_TIMEOUTS: int = 1
    # ─── F1：响应头超时后的「同一请求内换连接重试一次」───────────────────
    # 根因结论（notes/refactor/verify/stream-slots/REPORT.md §4.1/§5 F1）：
    # 120s 超时的形态是「请求已发出、上游没回响应头」，几乎必然是一次性的
    # 僵尸连接/网络抖动。此时丢弃半死 client 后用**新 client**在同一请求内
    # 重试一次，远好于让用户直接吃一次 30s 失败。
    #   * 只对 send 阶段生效（由 LLM_STREAM_CONNECT_TIMEOUT 判定）；
    #   * 已经产出 token 后的空闲超时**永不重试**（会造成重复输出）；
    #   * 只重试一次，避免把等待/费用放大成 N 倍。
    # 1（默认）= 开启；<=0 = 关闭（回到「直接失败 + 重建」）。
    LLM_STREAM_HEADER_RETRY: int = 1
    # 重试前至少要剩下的整体预算（秒）：不够就不重试，避免「两次超时」比
    # 一次失败更糟。仅当 LLM_REQUEST_TIMEOUT > 0 时有意义。
    LLM_STREAM_HEADER_RETRY_MIN_REMAINING: float = 1.0

    # OAuth / OIDC Client 配置
    # 默认使用 FirstEntrancePlatform 兼容路径，可覆盖以接入任意 OIDC Provider
    OAUTH_PROVIDER_URL: str = ""  # OIDC Provider URL（如 https://sso.example.com）
    OAUTH_PROVIDER_NAME: str = "OAuth/OIDC 认证服务"  # OAuth 提供商显示名称（登录页面展示用）
    OAUTH_CLIENT_ID: str = "feclaw"
    OAUTH_CLIENT_SECRET: str = ""  # OAuth Client Secret
    OAUTH_REDIRECT_URI: str = ""  # OAuth 回调 URL（如 https://feclaw.example.com/api/oauth/callback）

    # 可覆盖的 OAuth 端点 URL（为空时从 OAUTH_PROVIDER_URL 推导 OIDC 标准路径）
    OAUTH_AUTHORIZE_URL: str = ""   # 默认: {OAUTH_PROVIDER_URL}/authorize
    OAUTH_TOKEN_URL: str = ""       # 默认: {OAUTH_PROVIDER_URL}/token
    OAUTH_USERINFO_URL: str = ""    # 默认: {OAUTH_PROVIDER_URL}/userinfo
    OAUTH_JWKS_URL: str = ""        # 默认: {OAUTH_PROVIDER_URL}/.well-known/jwks.json
    OAUTH_END_SESSION_URL: str = ""  # 默认: {OAUTH_PROVIDER_URL}/oauth/end-session
    ADMIN_API_KEY: str = ""

    # OAuth / SSO：设为 true 启用 OAuth 登录
    # 也可自动检测（有 OAUTH_PROVIDER_URL 且不为空时自动启用）
    OAUTH_ENABLED: bool = False

    # 腾讯云 COS 存储配置
    TENCENT_COS_SECRET_ID: str = ""
    TENCENT_COS_SECRET_KEY: str = ""
    TENCENT_COS_REGION: str = "ap-guangzhou"
    TENCENT_COS_BUCKET: str = ""
    TENCENT_COS_APPID: str = ""
    STORAGE_PREFIX: str = "feclaw/"  # 存储前缀，隔离多实例（本地/COS 均生效）
    STORAGE_PREFIX: str = "feclaw/"  # 向下兼容，已由 STORAGE_PREFIX 取代

    # COS 向量存储桶自动扩容配置
    VECTOR_BUCKET_PREFIX: str = "feclaw-vec"    # 新建向量桶的前缀（不含-APPID）
    MAX_INDEXES_PER_BUCKET: int = 85            # 每个桶最大索引数（留余量给 100 上限）

    # 文件存储后端: "auto" | "cos" | "local"
    STORAGE_MODE: str = "auto"
    LOCAL_STORAGE_ROOT: str = "./feclaw-storage"
    PUBLIC_STORAGE_ROOT: str = "./feclaw-public"

    # 向量存储后端: "cos"（腾讯云）或 "numpy"（本地回退）
    VECTOR_STORAGE_BACKEND: str = "numpy"

    # ── 语义检索相关度下限 / 索引线程（refactor fix-index-thread）──
    # rerank 之后的**最终**相关度下限。实测（knowledge 模块 e2e）：完全不相关
    # 的查询 top rerank ≈ 0.417，相关查询 ≈ 0.746。旧实现 rerank 后没有下限，
    # 于是「不相关」也会返回 3 条弱相关结果。<=0 表示关闭该下限。
    SEARCH_MIN_SCORE: float = 0.45
    # 索引线程内语义分块的硬超时（秒）。跨事件循环复用 http client 时 httpcore
    # 会**永久挂起**（不抛异常），`except` 兜不住，必须由 asyncio.wait_for 兜底；
    # 到点回退非语义（Markdown/段落）分块，避免索引线程永久停在 running。
    SEMANTIC_CHUNK_TIMEOUT: float = 60.0
    # 上传/PUT 响应同步等待索引终态的上限（秒）。在预算内完成则直接返回
    # indexed/skipped/error + reason；超时返回 running + 可查询路径（GET /api/file）。
    INDEX_SYNC_WAIT_SECONDS: float = 1.5

    # ── 独立路径（R1b-B2：Runtime 显式注入；默认值保持现状，生产行为不变）──
    # 文件锁 SQLite：历史 services/file_locker.py 硬编码 /tmp/feclaw_file_locks.db
    # （Windows 实测写入 C:\tmp\feclaw_file_locks.db）。它用裸 sqlite3，不走
    # SQLAlchemy；real_db 的 sys.modules 扫描也扫不到，必须由 Runtime 路径注入。
    FECLAW_FILE_LOCK_DB: str = "/tmp/feclaw_file_locks.db"
    # Numpy 向量存储根目录：历史 vector_search_service.py 用 __file__ 派生
    # <repo>/data/vectors。REPO 根即本文件所在目录。
    VECTOR_ROOT: str = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", "vectors"
    )
    # 考向独立 SQLite：历史 kaoxiang_models.py / vector_search_service.py 用
    # __file__ 派生 <repo>/data/kaoxiang.db；Runtime.kaoxiang 与直接 sqlite3
    # 读取共用同一条路径，别留两套路径。
    FECLAW_KAOXIANG_DB: str = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", "kaoxiang.db"
    )

    # TOTP 安全策略
    # Q21/M17：此开关原意是「False=可通过 TOTP 访问任何 Agent」，但自 Q19/C2 起
    # TOTP 归属已**无条件强制**（generate 只对 owner 签发、JWT 绑定 agent_hash 子域），
    # 该字段不再有弱化能力，仅保留给前端模板兼容 —— 不要据此关闭任何归属校验。
    TOTP_STRICT_OWNERSHIP: bool = True

    # FeClaw 域名配置
    FECLAW_PUBLIC_URL: str = ""  # 服务器访问地址（如 feclaw.example.com 或 139.199.68.185:8080）
    FECLAW_SUBDOMAIN_ENABLED: bool = False  # 是否启用 Agent 子域名（启用后 {agent}.public_url）
    FECLAW_CDN_DOMAIN: str = ""  # CDN 域名，默认同 FECLAW_PUBLIC_URL
    FECLAW_API_DOMAIN: str = ""  # API 域名，默认同 FECLAW_PUBLIC_URL
    FECLAW_STATIC_DOMAIN: str = ""  # 静态资源域名，默认同 FECLAW_PUBLIC_URL

    # 微信配置（iLink 协议）
    WECHAT_ILINK_BASE_URL: str = ""
    WECHAT_ILINK_API_KEY: str = ""

    # 联网搜索配置（三级搜索架构）
    # L1 极简搜索：腾讯搜索（~1s，原始结果）
    TENCENT_SEARCH_API_KEY: str = ""
    TENCENT_SEARCH_URL: str = "https://api.wsa.cloud.tencent.com/SearchPro"
    # L2 高级搜索：Kimi（~15s，LLM 总结）
    KIMI_API_KEY: str = ""
    KIMI_BASE_URL: str = "https://api.moonshot.cn/v1"
    KIMI_MODEL: str = "moonshot-v1-8k"
    # L3 研究级搜索：百度千帆（~40s，深度分析）
    BAIDU_SEARCH_API_KEY: str = ""
    BAIDU_SEARCH_URL: str = "https://qianfan.baidubce.com/v2/chat/completions"

    # 联网搜索后端选择（balanced 级别生效）：
    # qwen（默认） | glm | kimi | auto
    # auto 模式下按可用 API Key 自动选择首选后端
    DEFAULT_SEARCH_ENGINE: str = "qwen"

    # 豆包 / 火山引擎配置
    DOUBAO_BASE_URL: str = "https://ark.cn-beijing.volces.com/api/v3"
    DOUBAO_SEEDREAM_MODEL: str = "doubao-seedream-5-0-260128"
    COOKIE_SECURE: Optional[bool] = None  # JWT cookie secure 标志；None=自动检测 HTTPS（推荐）；True=强制；False=仅非 HTTPS 时不设（HTTPS 仍 secure，G7）

    # Session Memory 配置
    SESSION_MEMORY_ENABLED: bool = True

    # Redis 配置
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_USERNAME: str = ""
    REDIS_PASSWORD: str = ""
    REDIS_DB: int = 0

    # T18a：Redis 显式开关。
    #   - `REDIS_ENABLED=true`  → 启用（**即使没有用户名/密码**，本地无鉴权 Redis 也能用）
    #   - `REDIS_ENABLED=false` → 禁用（即使配了密码也不用）
    #   - 不设置（None）        → 保持历史行为：有 REDIS_USERNAME / REDIS_PASSWORD 即启用
    #
    # ⚠️ 旧实现是 `@property` 由「有密码/用户名」推导 ⇒ 无法在无密码的本地 Redis 上启用，
    # 也无法显式关闭。现改为「字段 + 构造时解析」：`Settings()` 之后
    # `settings.REDIS_ENABLED` 仍是一个普通 bool，所有既有调用点
    # （services/redis_client.py、services/active_tracker.py、services/sandbox/concurrency.py）
    # 语义不变，不需要改动。
    REDIS_ENABLED: Optional[bool] = None

    # ─── 限流（T18a）────────────────────────────────────────────────
    # 后端可切换：
    #   "memory" —— 进程内（默认；单 worker / 测试 / 无 Redis 部署）
    #   "redis"  —— 跨 worker 集中计数（多 worker 部署必须用这个，否则阈值被放大 N 倍）
    RATE_LIMIT_BACKEND: str = "memory"
    # Redis 后端不可用时的行为：
    #   "open"   —— 放行（记录 WARNING；等同降级为无限流，只在明确接受风险时使用）
    #   "closed" —— 拒绝并返回 503（默认；spec T18「Redis 不可用不能静默放无限」）
    RATE_LIMIT_FAIL_MODE: str = "closed"
    # Redis 计数键前缀（拼在 services/redis_client.KEY_PREFIX 之后）
    RATE_LIMIT_REDIS_PREFIX: str = "ratelimit:"
    # 单次 Redis 操作超时（秒）—— 避免限流把请求拖死
    RATE_LIMIT_REDIS_TIMEOUT: float = 0.5

    # 登录：IP+username 双维度（与历史 10/300s 一致）
    RATE_LIMIT_LOGIN_ATTEMPTS: int = 10
    RATE_LIMIT_LOGIN_WINDOW: int = 300
    # 登录：IP 单桶（防用户名喷洒；历史 100/300s）
    RATE_LIMIT_LOGIN_IP_ATTEMPTS: int = 100
    # 注册：IP 单桶（防批量注册；默认 5/小时）
    RATE_LIMIT_REGISTER_ATTEMPTS: int = 5
    RATE_LIMIT_REGISTER_WINDOW: int = 3600
    # 改密：IP+user 双维度
    RATE_LIMIT_PASSWORD_ATTEMPTS: int = 10
    RATE_LIMIT_PASSWORD_WINDOW: int = 300
    # TOTP verify：IP+agent_hash（与历史 10/300s 一致）
    RATE_LIMIT_TOTP_ATTEMPTS: int = 10
    RATE_LIMIT_TOTP_WINDOW: int = 300

    # ─── 注册门禁（T18a）────────────────────────────────────────────
    #   "open"   —— 任何人可注册
    #   "invite" —— 必须带正确邀请码（默认；spec T18「local registration 默认 invite」）
    #   "closed" —— 一律 403（本地账号由管理员开通）
    # invite 模式下若 REGISTRATION_INVITE_CODE 为空，按 closed 处理（fail-closed，
    # 不出现「配了 invite 但谁都能注册」的假门禁）。
    REGISTRATION_MODE: str = "invite"
    REGISTRATION_INVITE_CODE: str = ""
    # ⚠️ 「注册后等待管理员审批」需要 `users.is_active` 列，当前模型没有该列；
    # 在 T20a 增加列 + 迁移之前不提供该模式（见 T18a 报告的跨界请求）。
    # 新注册用户的默认档位。None → 使用 models.database.User.tier 的列默认值。
    # 设为 "free" 表示新用户不再默认无限 pro（spec T18「新学生不自动 pro 无限额度」）。
    REGISTRATION_DEFAULT_TIER: Optional[str] = "free"

    # ─── 部署功能开关（开源默认关闭）─────────────────────────────────
    # 默认 False：开源运行不出现「我们的协议/出境页/学生认证」，只有配置显式
    # 打开（.env 设 true）才启用。我们的部署在 .env 打开。
    LEGAL_ONBOARDING_ENABLED: bool = False   # 协议勾选/条款页/出境同意页
    STUDENT_VERIFICATION_ENABLED: bool = False  # 学生认证/配额分档/重试
    AGENT_ONBOARDING_ENABLED: bool = False   # 注册收尾引导：创建第一个智能体（学习向导/自定义）

    # ─── 用户协议 / 隐私政策版本（账号级同意）────────────────────────
    # 注册时勾选同意后写入 users.agreement_version；修改协议文本时同步改这里。
    AGREEMENT_VERSION: str = "2026-12-13"
    # 运营者信息（协议/隐私政策页面渲染用；不要硬编码在模板或文档里）
    OPERATOR_NAME: str = "FeClaw 内测项目组"
    OPERATOR_CONTACT_EMAIL: str = ""

    # ─── 数据出境单独同意（Part 1.6）────────────────────────────────
    # 调用海外模型前的单独同意版本；写入 users.cross_border_consent_version。
    CROSS_BORDER_CONSENT_VERSION: str = "2026-12-13"

    # ─── CSRF / Origin（T18a）──────────────────────────────────────
    # 总开关。关闭只应用于「已确认所有客户端都是非浏览器」的场景。
    CSRF_ENABLED: bool = True
    # 双提交 token：可读 cookie 名 + 请求头名（服务端校验两者相等）
    CSRF_COOKIE_NAME: str = "feclaw_csrf"
    CSRF_HEADER_NAME: str = "X-CSRF-Token"
    # 额外允许的 Origin（除 FECLAW_PUBLIC_URL / 请求自身 Host 之外的来源，
    # 例如独立的前端域名）。逗号分隔或 JSON 列表。
    CSRF_EXTRA_ORIGINS: List[str] = []
    # True：既无 Origin 也无 Referer 的不安全请求一律拒绝（完全禁止非浏览器
    # cookie 客户端）。默认 False —— 非浏览器客户端（curl / 桌面 / 移动）
    # 本来就不会被 CSRF 利用，靠双提交 token 已能覆盖浏览器场景。
    CSRF_REQUIRE_ORIGIN: bool = False

    # ─── WebSocket 来源允许列表（T18a）─────────────────────────────
    # 额外允许的 Origin。默认自动允许 FECLAW_PUBLIC_URL 与请求自身 Host（同源）。
    WS_EXTRA_ORIGINS: List[str] = []
    # True：WS 握手缺少 Origin 头一律拒绝（会挡住非浏览器 WS 客户端，默认关闭）
    WS_REQUIRE_ORIGIN: bool = False

    # ─── 文件分享（T17a 由 S3 接线；此处只提供字段，S3 全部用 getattr 读取）──
    SHARE_ACTIVE_ORIGIN: str = ""        # 独立 cookie-free 分享域；空 = 主动内容只下载
    SHARE_ALLOW_PERMANENT: bool = False  # 是否允许永久分享链接（默认否）
    SHARE_DEFAULT_EXPIRES_HOURS: int = 24
    SHARE_MAX_EXPIRES_HOURS: int = 0     # 0 = 不限制最长有效期
    SHARE_UNLOCK_TTL_SECONDS: int = 600  # share 密码解锁 proof 的有效期

    def model_post_init(self, __context) -> None:
        """解析派生配置（pydantic v2 在字段校验后调用一次）。

        `REDIS_ENABLED` 的 None → 历史自动推导（保留无密码场景不启用、
        有密码/用户名即启用的旧行为），显式 true/false 则原样生效。
        """
        if self.REDIS_ENABLED is None:
            self.REDIS_ENABLED = bool(self.REDIS_PASSWORD) or bool(self.REDIS_USERNAME)

        # 枚举值归一化（不合法值在各自 resolve 处再 fail-closed，不在这里抛）
        self.RATE_LIMIT_BACKEND = (self.RATE_LIMIT_BACKEND or "memory").strip().lower()
        self.RATE_LIMIT_FAIL_MODE = (self.RATE_LIMIT_FAIL_MODE or "closed").strip().lower()
        self.REGISTRATION_MODE = (self.REGISTRATION_MODE or "invite").strip().lower()

    # 缓存配置
    CACHE_TTL: int = 300  # 搜索结果缓存 TTL（秒）
    TOOL_TIMEOUT: int = 300  # 工具调用超时（秒）
    # 工具循环整体时限（秒）：一次 run 内所有工具轮次的总时限。与 RunBudget 的
    # 时间预算（RUN_BUDGET_MAX_SECONDS）同层，**不是**单条工具调用超时（见
    # TOOL_TIMEOUT）。基线是 120s 硬顶，比 900s 的 run 预算先到，导致预算内可
    # 跑完的多步工具任务被误判超时；缺省与 run 预算对齐为 900，可用同名环境变量
    # TOOL_LOOP_TIMEOUT 覆盖。真实生效值还会与 run 时间预算/剩余时间取更小者，
    # 因此配置得更宽也不会超过一次 run 的时间预算。
    TOOL_LOOP_TIMEOUT: float = 900.0
    SESSION_CLEANUP_DAYS: int = 7  # 会话历史保留天数

    # ─── 上下文 / 压缩限制（P1.1: 魔法数字收口） ───
    CONTEXT_LIMIT_TOKENS: int = 110000          # 触发上下文压缩的 token 阈值
    CONTEXT_COMPACTION_THRESHOLD: float = 0.15   # 压缩后保留比例（group_service 用）
    COMPACTION_MAX_TOKENS: int = 80000           # MessageCompactor 压缩目标 token 数

    # ─── 运行预算 / 截止时间（T07 / R6）──────────────────────────────
    # 这是「一次 AgentRun」的 RunBudget（模型/tool/token/时间/成本），与群发言轮次
    # （GroupDispatchPolicy）、检索重试次数（RetryPolicy）是三类不同预算，不得混用。
    # 缺省给有限值：不允许出现“没有上限的免费任务”。None 表示该维度不限额。
    RUN_BUDGET_ENABLED: bool = True
    RUN_BUDGET_MAX_TOOL_CALLS: Optional[int] = 200
    # 不限额：input_tokens 是「每次调用重发整份上下文」的累计，
    # 200k 只够 ~11 轮（系统提示词 ~18k）→ 会杀掉正常多步任务。
    # 防跑飞交给 MAX_TOOL_CALLS / MAX_SECONDS / MAX_OUTPUT_TOKENS。
    RUN_BUDGET_MAX_INPUT_TOKENS: Optional[int] = None
    RUN_BUDGET_MAX_OUTPUT_TOKENS: Optional[int] = 65536
    RUN_BUDGET_MAX_CHILD_RUNS: Optional[int] = 4
    RUN_BUDGET_MAX_SECONDS: Optional[float] = 900.0
    # 人民币成本上限：只有配置了可确定单价时才计量；否则不得把成本当 0。
    RUN_BUDGET_MAX_COST_CNY: Optional[float] = None
    LLM_PRICE_CNY_PER_1K_INPUT: Optional[float] = None
    LLM_PRICE_CNY_PER_1K_OUTPUT: Optional[float] = None
    # 每次模型调用前为 output 预留的保守 token 数（真实 usage 返回后结算释放）。
    RUN_BUDGET_OUTPUT_RESERVE_TOKENS: int = 2048
    # 供应商重试失败一次时，无法确认 usage，按输入保守估计记账的 token（不当 0）。
    RUN_BUDGET_UNKNOWN_RETRY_TOKENS: int = 1024
    # 子助手（child）的独立收紧上限；父预算更紧时取更小者。
    RUN_BUDGET_SUBAGENT_MAX_TOOL_CALLS: int = 8
    RUN_BUDGET_SUBAGENT_MAX_OUTPUT_TOKENS: int = 4096

    # ─── 单进程 Runner（R5c）────────────────────────────────────────────
    # 开启后：classic Web 的 accept 成功请求由 RunSupervisor claim，并在**独立
    # asyncio task** 里执行；SSE/WS 只订阅事件（客户端断开只退订，不取消 run）。
    # **缺省关闭 = 生产行为逐字不变**；与 client_request_id 同时开放才是幂等前提
    # （方案 §A.10 硬约束）。
    FECLAW_RUNNER: bool = False
    # claim 的 lease 秒数（单 claim + 终态 fencing 的租约窗口）。
    FECLAW_RUNNER_LEASE_SECONDS: float = 60.0
    # R5d：runner 心跳续租间隔（秒）。None/0 = 按 ``lease / 3`` 自动。
    RUN_HEARTBEAT_INTERVAL_SEC: Optional[float] = None
    # R5d：判定「running 但心跳已过期」的阈值（秒）。None/0 = ``lease * 1.5``
    # （默认略大于 lease）。小于 lease 属危险配置：会把还活着的 run 收成 unknown。
    RUN_HEARTBEAT_STALE_SEC: Optional[float] = None
    # R5d：周期回收任务的间隔（秒，默认 60s）。低频只扫 ``running`` 的过期行；
    # 回收终态固定 ``unknown``（崩溃的 run 无法确认结果，不伪装成功）。
    RUN_REAPER_INTERVAL_SEC: float = 60.0
    # S-2：无进展回收阈值（秒）。``running`` 但超过该时长没有任何执行进展
    # （SSE 事件 / 工具 keepalive）⇒ 收成 ``unknown`` + ``stalled_no_progress``。
    # 心跳只证明进程活着，不能证明执行有进展 —— 进程内卡死（例如等上游 HTTP/2
    # 流槽位）时 lease 会一直新鲜，必须用这条独立判据。<=0 = 关闭。
    RUN_STALL_STALE_SEC: float = 300.0

    # ─── Durable IRQ（R8b）───────────────────────────────────────────────
    # 开启后：审批/中断通知先落 ``interrupt_records``（pending）再入队/唤醒；
    # 同一 ``(run_id, approval_id, outcome)`` 的重复通知按唯一键抑制。
    # **缺省关闭 = 现有进程内通知路径逐字不变**（环境变量同名优先）。
    FECLAW_DURABLE_IRQ: bool = False
    # IM 渠道 durable 接受（R8b）：开启且调用方给出 client_request_id 时，
    # IM 分支先用 ExecutionStore.accept_run 落 run，再投递 IRQ；同 ID 幂等。
    # **缺省关闭**；启用前必须由 R9 提供 run 的 claim/finish（否则留下 queued 孤儿）。
    FECLAW_IM_DURABLE_ACCEPT: bool = False

    # ─── ReplyDelivery 外部投递账本（R9 / T09）────────────────────────────
    # 开启后：外部 push（群/微信/Web/Desktop/cron）在**发送前**先落
    # ``reply_deliveries``（pending），发送后落 delivered/failed/unknown；同一
    # ``idempotency_key`` 的第二次入队被抑制、不重复发送。
    # **缺省关闭 = 现有发送路径逐字不变**（不写库、不多一次 DB 往返）。
    FECLAW_REPLY_DELIVERY: bool = False

    # ─── cron occurrence 去重（R9 / T09）─────────────────────────────────
    # 开启后：定时任务按 (task_id, occurrence_at) 幂等 claim（复用
    # reply_deliveries.idempotency_key），同一 occurrence 只投递一次；错过窗口的
    # occurrence 不批量补发（只补最近一条宽限内的）。
    # **缺省关闭 = 现有 cron 行为逐字不变**。注意：APScheduler 当前从未 start，
    # cron 本来就不会触发；本 flag 只是去重能力的开关，不负责「让 cron 跑起来」。
    FECLAW_CRON_OCCURRENCE_DEDUP: bool = False

    # ─── 群聊单事务发送（R10a）────────────────────────────────────────────
    # 开启（且 FECLAW_REPLY_DELIVERY 同时开启）后，群聊 flush 把
    # 「reply_deliveries pending → GroupMessage → 条件消费 buffer → delivered」
    # 合并进同一事务；任一步失败整笔回滚。成员分发/回链在 commit 之后。
    # **缺省关闭 = 旧的三事务路径逐字不变**。
    FECLAW_GROUP_SEND_SINGLE_TX: bool = False

    # 日志配置
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

    # 积分配置
    DAILY_FREE_POINTS: int = 1000
    MAX_POINTS_PER_USE: int = 10

    # ─── 配额分档（学生认证 Part 1）────────────────────────────────────
    # 每日对话次数上限由 ``users.student_verified`` 决定：已认证学生 → STUDENT，
    # 普通用户 → GENERAL。DAILY_FREE_POINTS 不再覆盖每个人的 daily_points。
    STUDENT_DAILY_POINTS: int = 1000
    GENERAL_DAILY_POINTS: int = 100

    # ─── 学生认证核验客户端（Part 1：不接真实食堂/希悦接口）────────────────
    # STUDENT_VERIFY_FAKE: accept|reject|timeout（测试/开发用假结果；空 = 走真实接口）
    STUDENT_VERIFY_FAKE: str = ""
    # 真实核验服务地址；为空 = not_configured（ok=None）
    STUDENT_VERIFY_URL: str = ""
    # HMAC-SHA256 签名密钥（X-Sign = HMAC(secret, body+ts+nonce)）
    STUDENT_VERIFY_HMAC_SECRET: str = ""

    # MinerU 文档解析服务 Token
    MINERU_TOKEN: str = ""

    # 文件上传配置
    MAX_UPLOAD_SIZE: int = 50 * 1024 * 1024  # 50MB
    ALLOWED_EXTENSIONS: List[str] = [
        ".txt", ".pdf", ".doc", ".docx", ".xls", ".xlsx",
        ".ppt", ".pptx", ".jpg", ".jpeg", ".png", ".gif",
        ".mp4", ".mp3", ".wav", ".zip", ".rar"
    ]

    # 静态网站托管配置
    STATIC_SITE_MAX_SIZE: int = 100 * 1024 * 1024  # 100MB
    STATIC_SITE_SUBDOMAIN_LENGTH: int = 8

    # Desktop 集成配置
    DESKTOP_ENABLED: bool = False      # 是否启用 Desktop WS 通道
    DESKTOP_WS_URL: str = "ws://127.0.0.1:19999"  # Desktop 监听的 WS 地址

    # 沙箱执行环境配置
    SANDBOX_MAX_CONCURRENT: int = 5
    SANDBOX_MAX_RUNTIME_HOURS: int = 12
    SANDBOX_READ_RATE_LIMIT: int = 1 * 1024 * 1024      # 1 MB/s
    SANDBOX_WRITE_RATE_LIMIT: int = 1 * 1024 * 1024     # 1 MB/s
    SANDBOX_MAX_FILE_SIZE: int = 100 * 1024 * 1024      # 100 MB
    # Python venv 路径（沙箱内绑定到 /venv），默认服务器路径
    FECLAW_VENV_PATH: str = "./venv"
    # Q25: 沙箱内存上限（MB）。deploy/helper/helper.c 读这同一个变量，
    # 默认 128MB 对 numpy/matplotlib 不够；helper 硬上限 512MB。
    FECLAW_RLIMIT_MEM_MB: int = 512
    # VFS 内部 API 的 Unix Domain Socket 路径（沙箱内 seccomp 只放行 AF_UNIX）。
    # 留空 = 禁用 UDS（仅保留 legacy TCP 回退）。目录不可写时运行时回退到
    # /tmp/feclaw-vfs.sock。
    VFS_UDS_PATH: str = "/run/feclaw/vfs.sock"
    # UDS 防 DoS：每 token 限速（req/s）、进程级总闸、请求体上限、连接上限。
    VFS_UDS_RATE_LIMIT: int = 200            # 每 token 每秒请求数
    VFS_UDS_GLOBAL_RATE_LIMIT: int = 1000    # 全进程每秒请求数（兜住无效 token 洪泛）
    # 0 = 自动：SANDBOX_MAX_FILE_SIZE * 1.4。bootstrap 的 _VFSFileIO.close()
    # 会把整个文件 base64 后一次性 PUT，100MB 文件的 body ≈ 134MB，不能按 1MB 砍。
    VFS_UDS_MAX_BODY_BYTES: int = 0
    VFS_UDS_MAX_CONNECTIONS: int = 64        # uvicorn limit_concurrency
    # 同时进行的大 body 上传数（>8MB 视为大 body）。每个 100MB 上传在服务端
    # 解析 JSON 时可能占用数百 MB，必须单独限并发，否则 64 连接可打爆内存。
    VFS_UDS_MAX_LARGE_UPLOADS: int = 2

    # ── AGSX 远程沙箱（主路径；bwrap 仍为回退）──
    SANDBOX_BACKEND: str = "bwrap"            # "bwrap" | "agsx"
    AGSX_E2B_DOMAIN: str = ""                 # 例 ap-guangzhou.tencentags.com
    E2B_DOMAIN: str = ""                      # 兼容 e2b SDK 的全局环境变量（生产 .env 可能单独设置）
    AGSX_API_KEY: str = ""                    # 从 .env 注入，不写死
    AGSX_TEMPLATE: str = ""                   # AGSX 沙箱工具名（生产填 feclaw-agent-v2；挂载由存储模板 + metadata.agent_hash 复用键决定）
    AGSX_IDLE_PAUSE_SECONDS: int = 600        # 无后台进程空闲多久 → pause
    AGSX_PAUSED_RETENTION_SECONDS: int = 21600  # 暂停后保留多久 → 彻底删（6h）
    AGSX_TIMEOUT_SECONDS: int = 86400         # 每次使用续期的 timeout（max 24h）
    AGSX_MAX_INSTANCES: int = 45              # 即将超限阈值（配额 50，留余量）→ 超了转 bwrap
    AGSX_MAX_PAUSED: int = 16                 # 暂停额度阈值（配额 20）
    AGSX_SWEEP_INTERVAL_SECONDS: int = 60

    # FUSE 文件系统配置
    FUSE_ENABLED: bool = True
    FUSE_MOUNT_DIR: str = "/tmp/feclaw-fuse"  # FUSE 挂载点目录（应放在 /tmp 下，避免 git 扫描）
    FUSE_CACHE_TTL: int = 60  # FUSE 属性缓存 TTL（秒）
    FUSE_AUTO_FALLBACK: bool = True  # FUSE 不可用时自动回退到仿真模式

    class Config:
        env_file = '.env'
        env_file_encoding = 'utf-8'
        case_sensitive = True


# 创建全局配置实例
settings = Settings()

# 获取当前目录
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 最终数据库 URL 直接来自配置
DATABASE_URL = settings.DATABASE_URL
