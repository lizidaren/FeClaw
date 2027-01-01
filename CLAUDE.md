# CLAUDE.md — FeClaw

> Claude Code 在本仓库（FeClaw）的工作指引。
> 若与父目录或其它说明文件冲突，以本文件为准。

## 0. 硬规则（先读）

1. **上生产只走 `./deploy.sh`**。禁止 `scp` 单文件、禁止手打 `rsync`、禁止登服务器手改代码。
   （历史上「生产代码与仓库不一致」的事故就是手传文件造成的。）
2. **生产进程只归 systemd 管**（`feclaw-backend`）。禁止 `nohup ... &`、禁止 `pkill -f` / `kill -9`。
   （历史上出现过 `nohup` 野生进程与 systemd 脱节、线上实际进程无人管的事故。）
3. **上线的是 commit，不是工作树**。改动先 `commit` → `push` → `./deploy.sh`。
   想让未提交的改动上生产，只能用 `./deploy.sh --preview`（预览态，用完要收尾）。
4. **三处一致**：本地 `main` == `origin/main` == 生产机 `git HEAD`，由 `deploy.sh` 门禁强制。
5. **不改 `.env`、不直连生产库、不 `git push --force`**，除非用户明确批准。

## 1. 事实速览

| 项 | 值 |
|---|---|
| 技术栈 | Python FastAPI（`main:app`，uvicorn）+ 原生 HTML/JS 模板（零前端框架、零构建） |
| 本地 venv | 仓库内 `venv/`（Python 3.12），一律用 `venv/bin/python` |
| 生产机 | 由环境变量 `FECLAW_SERVER` / `FECLAW_SSH_KEY` 指定（默认值见 `deploy.sh` 头部） |
| 服务 | systemd `feclaw-backend`，监听 **:58080**（`deploy.sh` 从 unit 的 ExecStart 解析，不要写死端口） |
| 健康检查 | `/ready`（真就绪：DB + schema + 存储）｜`/health` 只是 liveness |
| 日志 | 在生产机上 `sudo journalctl -u feclaw-backend -n 100` |
| 数据库 | MySQL（`DATABASE_URL` 在 `.env`）；本机 MySQL 经常没起 |
| 部署脚本 | `./deploy.sh`（v2，见 §3） |
| 部署状态 | 生产机 `~/.feclaw_deploy_state.json`（脚本维护，别手改） |
| schema 迁移 | `scripts/migrate_learning_runtime.py`（`--plan` / `--apply`，只由 `deploy.sh --migrate` 调） |

## 2. 本地开发

```bash
# 本地调试
venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8080 --reload

# 测试（只跑相关文件，别一上来全量）
venv/bin/python -m pytest tests/test_<name>.py -q

# 前端 JS 语法
node --check static/js/chat-durable-run.js
```

- **已知测试基线**：`tests/test_chat_service.py` 依赖本机 MySQL，MySQL 未起时会失败——不算回归。
- 改了聊天/前端后，至少跑相关契约套件，例如：
  `tests/test_ui_durable_run_contract.py`、`tests/test_webchat_model_slider.py`、
  `tests/test_regenerate_backend.py`、`tests/test_q16_image_passthrough.py`、`tests/test_genui.py`、
  `tests/test_cos_direct.py`、`tests/test_multi_attachment.py`。

## 3. 上线：`./deploy.sh`

两种模式 + 回滚 + 只读体检。**默认 = 提交性上线**。

```bash
./deploy.sh --dry-run    # 只读体检：打印各门禁结果，不动远端（可与各模式组合；门禁 FAIL 也返回 0）
./deploy.sh              # 提交性上线（把 main 上的 commit 推上线）
./deploy.sh --preview    # 预览性上线（允许本地脏；禁止 --migrate）
./deploy.sh --rollback   # 按远端 state 回滚
./deploy.sh --migrate    # 提交性上线 + schema --apply（需运维批准）
```

### 3.1 提交性上线（正式）

```bash
venv/bin/python -m pytest tests/test_<相关>.py -q     # 1. 测试
git add -A && git commit -m "<type(scope): 说明>"      # 2. 提交
git push origin main                                   # 3. 推送（门禁要求已 push）
./deploy.sh --dry-run                                  # 4. 可选：体检（本地脏会 FAIL，属正常）
./deploy.sh                                            # 5. 上线
```

门禁（任一不满足 → 真实上线 exit 1，不动远端）：

| # | 门禁 | 说明 |
|---|---|---|
| 1 | 本地 `git status --porcelain` 为空 | 脏树拒绝；想试脏树用 `--preview` |
| 2 | 本地 `HEAD` == 本地 `origin/main` | 还没 push 就拒绝 |
| 3 | 生产机 `git status --porcelain` 为空 | 防覆盖线上热修；唯一例外：上次部署是 preview（允许本次提交覆盖预览态） |
| 4 | 生产机 `git ls-remote origin refs/heads/main` == 本地 `HEAD` | 确认远端仓库上确有此 commit |

通过后的动作（按序）：
1. 远端写 state `mode=in_progress`（记 `prev` = 部署前的 HEAD，用于回滚）
2. `rsync -az`（按 `.gitignore` 过滤；排除 `.git`/`venv/`；**不加 `--delete`**，远端可能有仓库里没有的专用文件）
3. `rsync --checksum --dry-run` 复验 **0 差异**，否则 FAIL 不重启
4. 生产机 `git fetch origin main && git reset --hard FETCH_HEAD`（HEAD 对齐；`git status` 必须变干净）
5. schema 门禁（`--plan --json` 有 pending/blocked/missing_table → 拒绝重启；`--migrate` 才 `--apply`）
6. `sudo systemctl restart feclaw-backend`
7. `/ready` 严格门禁（最多 60s：curl 退出码 0 + HTTP 200 + JSON `status=="ready"`）
8. 验收：`MainPID` == 监听 `:58080` 的进程（防野生进程）；复验 `/ready`
9. 写 state `mode=commit`（`commit` / `prev`）

失败时：打印 `journalctl -n 50`。重启前失败 ⇒ 旧进程仍在跑；重启后失败 ⇒ `/ready` 未就绪，按提示看日志。

### 3.2 预览性上线（`--preview`）

给「没 commit 的改动想先看效果」用的，**不是正式上线**。

```bash
./deploy.sh --preview      # 本地可脏（含未跟踪文件）；禁止 --migrate（参数层直接拒绝）
```

- 放宽：不查本地是否干净/是否 push；**仍要求生产机干净**（或上次已是 preview）。
- 行为：rsync 同步本地工作树 → checksum 复验 → schema 只检查 → 重启 → `/ready` → PID 校验。
- **生产机 git 不做 fetch/reset**：HEAD 留在原 commit，工作树呈 preview 脏态；state 记 `mode=preview`（`base` + `dirty_sha`）。
- 控制台会打警告：线上是预览态，收尾方式二选一：
  - 回滚：`./deploy.sh --rollback`
  - 或把改动 commit + push 后跑一次 `./deploy.sh`（提交性上线允许覆盖 preview 态）
- 预览态期间线上跑的就是未提交代码，**别忘收尾**。

### 3.3 回滚（`--rollback`）

```bash
./deploy.sh --rollback     # 回滚后自动重启 + /ready + PID 校验
```

- 上次是 `preview` → 生产机 `git reset --hard HEAD`（回到预览前内容）；残留未跟踪文件**不会删**（避免误删服务器专属文件），脚本会列出它们。
- 上次是 `commit` / `in_progress` → 生产机 `git reset --hard <prev>`（`prev` 为空则拒绝）。
- 回滚不碰本地、不 rsync。回滚后可重新 `./deploy.sh` 上线目标 commit。

### 3.4 绝对不要做的部署操作

- ❌ `scp` / 手 rsync 单个文件到生产机
- ❌ `nohup` 起 uvicorn / `pkill -f` / `kill -9` 生产进程
- ❌ 在生产机上 `git pull`、改代码、改 git 状态（`deploy.sh` 会 `reset --hard`）
- ❌ 跳过门禁直接 `systemctl restart`
- ❌ 把预览态（`--preview`）当正式上线一直挂着
- ❌ 动生产 `.env` / 数据库（除非用户明确批准）

## 4. 代码地图

```
main.py                     FastAPI 入口（uvicorn main:app）
routers/                    HTTP / WS 路由
  feclaw_chat.py              ChatRequest（extra="forbid"）、chat_stream、chat_websocket、_build_runner_factory
  agent_config.py             Agent 配置读写
services/
  chat_service.py             渠道无关的聊天核心（构建 prompt / 历史 / 工具循环调度）
  web_channel_service.py      Web 渠道：上传（zip/文档/OCR/图片）、多附件、durable run
  agent_executor.py           Agent 执行器（工具循环、file_read 看图入上下文）
  attachment_limits.py        多附件归一化与上限（总 8 / 图 4 / 文件 6；路径校验）
  message_compactor.py        历史压缩
  vfs_indexer.py              上传后的 VFS 向量索引
  vfs/                        VFS 实现（paths.py 里的 workspace 段防重）
  tools/                      工具实现（file_ops 等）
models/database.py            SQLAlchemy 模型
templates/                    HTML 模板（agent_chat.html 等）
static/js/                    原生 JS（chat-durable-run.js 等）
scripts/migrate_learning_runtime.py   schema 迁移（--plan/--apply）
docs/                         设计/部署文档
```

## 5. 关键口径（容易踩）

- **VFS 根**：Agent 的工作目录是 `/workspace`；提示词/上传路径一律用绝对路径 **`/workspace/...`**
  （如 `/workspace/uploads/<name>`）。写 `uploads/...` 相对路径，沙箱里会找不到——**沙箱只挂载 `/workspace`**。
- **COS key 拼接**：`<prefix>/agents/{hash}/` + VFS 路径；**别把 `workspace` 段拼两遍**（`services/vfs/paths.py` 的 Golden Rule）。
- **多附件**：`images[]` / `files[]`；上限 总 8 / 图 4 / 文件 6；`files[].path` 只允许 `workspace/` 前缀、拒绝 `..`、反斜杠、控制字符；`name` 会清洗。
- **ChatRequest**：`extra="forbid"` —— 加字段必须同步改 Pydantic 模型，否则客户端多传字段会被 400。
- **上传路径不要回退成相对路径**：`/workspace/uploads/...` 是现行规范。
- **知识检索依赖 embedding**：embedding 不可用时表现为「未找到匹配结果」而不是报错——查知识库先看 embedding 是否可用。
- **前端零框架/零构建**：模板直接改 HTML/CSS/JS，不需要 npm build；改动保持「JS 挂了页面还能用核心路径」。

## 6. 相关文件

- 部署脚本 `deploy.sh` 的头注释（记录了每条门禁的来由）
- 状态/回滚：生产机 `~/.feclaw_deploy_state.json`
- 设计文档：`docs/`
