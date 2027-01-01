#!/bin/bash
# FeClaw 部署脚本 —— 同步代码 + 用 systemd 重启服务
#
# ⚠️ 2026-10-01 重写。旧版有两个致命做法，当天在生产上出过事故：
#   1) `pkill -f "uvicorn main:app"` —— 按命令行 pattern 杀进程，会误杀无关进程（含自己）
#   2) `nohup python -m uvicorn ... &` —— 手起的进程 systemd 管不到，会变成「野生进程」：
#      systemctl restart 杀不掉它，线上实际由谁在扛流量和 systemd 记录完全脱节
#      （2026-08-22 起，线上整整 40 天是一个 nohup 野生进程在扛，systemd 那个是半死的壳）
#
# ⚠️ 2026-10-25（T02/T21）：健康闸门从「/health 通了就算成功」改成 **/ready 真实就绪**。
#   旧闸门只看 curl 退出码：/health 只是 liveness（进程还在），DB 挂了、schema 没迁移、
#   存储没配置它照样回 200，于是部署把坏版本切成「已上线」。
#   现在必须同时满足三条，缺一即失败（空输出、unhealthy 一律失败，不猜成功）：
#     ① curl 退出码 == 0
#     ② HTTP status == 200
#     ③ 响应体是非空 JSON，且 status == "ready"
#
# ⚠️ 2027-01-01（deploy v2）：部署分两种模式 + 硬门禁（完整说明见 claude-work/deploy-v2.md）：
#   - 提交性上线（默认）：本地干净 + HEAD == origin/main == 远端 GitHub main + 远端干净
#     （除非上次状态是 preview，允许用一次提交性上线覆盖预览态）；rsync 后 checksum
#     复验 0 差异，再在远端 git fetch + reset --hard 对齐 HEAD；成功后写 state 文件。
#   - 预览性上线（--preview）：允许本地脏（含 untracked）；远端不做 git fetch/reset
#     （HEAD 保持原 commit，工作树呈现 preview 态）；禁止 --migrate。
#   - --rollback：读 state 文件回滚（preview → reset --hard HEAD；commit → reset --hard
#     <prev>），回滚后同样重启 + /ready + PID 校验；不 rsync 本地、不碰本地。
#   - state 文件：远端 ~/.feclaw_deploy_state.json
#   - --dry-run 只读诊断：远端只跑 git status / git rev-parse / git ls-remote /
#     systemctl show 等只读命令 + rsync --dry-run，不 fetch / reset / rsync 实写 / 不写
#     state。dry-run 只打印门禁结果，即使门禁有 FAIL 也返回 0（诊断模式）；
#     真正上线时任何门禁 FAIL 都 exit 1 并拒绝。
#
# 纪律：服务只允许通过 systemctl 管理，不允许 nohup / 不允许按 pattern 杀进程。
#
# 用法：
#   ./deploy.sh                  # 提交性上线（默认）：门禁 + 同步 + checksum 校验 + 对齐远端 git + schema 门禁 + 重启 + 验收
#   ./deploy.sh --preview        # 预览性上线：允许本地脏工作树（远端保持原 git HEAD）
#   ./deploy.sh --migrate        # 提交性上线 + 先执行 schema 迁移（--apply；需运维批准）
#   ./deploy.sh --rollback       # 回滚到上一次提交性上线前的 commit（或 preview 的 base）+ 重启 + 验收
#   ./deploy.sh --dry-run        # 只检查 + 打印各门禁结果，不动远端（只读；可与任一模式组合）
#   ./deploy.sh --preview --migrate   # 非法：预览性上线禁止迁移（直接报错拒绝）
#
# 可用环境变量覆盖：FECLAW_SERVER FECLAW_SSH_KEY FECLAW_REMOTE_DIR
#                   FECLAW_LOCAL_DIR FECLAW_SERVICE FECLAW_PORT
#                   FECLAW_PYTHON（解析 /ready JSON、state JSON、dirty 指纹用，默认 python3/python）
#                   FECLAW_REMOTE_PYTHON（远端跑迁移脚本用，默认 python3）
#                   FECLAW_READY_TIMEOUT（单次 /ready 超时秒数，默认 5）

set -euo pipefail

SERVER="${FECLAW_SERVER:-ubuntu@139.199.89.129}"
# SSH 私钥：优先 FECLAW_SSH_KEY，其次 ~/.ssh/feclaw-server.pem，再次 ~/feclaw-server.pem
if [ -n "${FECLAW_SSH_KEY:-}" ]; then
  SSH_KEY="$FECLAW_SSH_KEY"
elif [ -f "$HOME/.ssh/feclaw-server.pem" ]; then
  SSH_KEY="$HOME/.ssh/feclaw-server.pem"
else
  SSH_KEY="$HOME/feclaw-server.pem"
fi
REMOTE_DIR="${FECLAW_REMOTE_DIR:-/home/ubuntu/FeClaw}"
LOCAL_DIR="${FECLAW_LOCAL_DIR:-$(cd "$(dirname "$0")" && pwd)}"
SERVICE="${FECLAW_SERVICE:-feclaw-backend}"
SSH=(ssh -i "$SSH_KEY" -o StrictHostKeyChecking=no)
RSYNC_SSH="ssh -i $SSH_KEY -o StrictHostKeyChecking=no"
READY_TIMEOUT="${FECLAW_READY_TIMEOUT:-5}"

# rsync 过滤规则（两处共用：实际同步 + checksum 复验；必须完全一致，否则校验会误报差异）。
# 为什么不加 --delete：远端有几个本地没有的文件（如 scripts/package*.json），
# 加 --delete 会把它们删掉。宁可留下旧文件，也不要误删远端资产。
# 排除规则直接复用仓库的 .gitignore（rsync 不读它，得显式引入），避免把 dev 产物传上去。
RSYNC_FILTERS=(--exclude '.git' --exclude 'venv/' --exclude '.venv/' --filter=':- .gitignore')

# /ready JSON 解析器：显式选，选不到就 fail-closed（不靠 grep 假过）
READY_PY="${FECLAW_PYTHON:-}"
if [ -z "$READY_PY" ]; then
  if command -v python3 >/dev/null 2>&1; then
    READY_PY="python3"
  elif command -v python >/dev/null 2>&1; then
    READY_PY="python"
  else
    echo "FAIL: 找不到 python3/python 用于解析 /ready JSON —— 拒绝部署（不猜成功）" >&2
    exit 1
  fi
fi

# ---------- 参数解析（先于任何 SSH 调用：非法参数立即报错，不碰网络）----------
DEPLOY_MODE="commit"
PREVIEW_FLAG=""
ROLLBACK_FLAG=""
DRY_RUN=""
MIGRATE=""
for _arg in "$@"; do
  case "$_arg" in
    --dry-run) DRY_RUN="1" ;;
    --migrate) MIGRATE="1" ;;
    --preview) PREVIEW_FLAG="1" ;;
    --rollback) ROLLBACK_FLAG="1" ;;
    *) echo "FAIL: 未知参数 $_arg（支持 --preview / --migrate / --rollback / --dry-run）" >&2; exit 1 ;;
  esac
done
if [ -n "$PREVIEW_FLAG" ] && [ -n "$ROLLBACK_FLAG" ]; then
  echo "FAIL: --preview 与 --rollback 不能同时使用" >&2
  exit 1
fi
if [ -n "$PREVIEW_FLAG" ] && [ -n "$MIGRATE" ]; then
  echo "FAIL: --preview 与 --migrate 不能同时使用（预览性上线禁止 schema 迁移）" >&2
  exit 1
fi
if [ -n "$ROLLBACK_FLAG" ] && [ -n "$MIGRATE" ]; then
  echo "FAIL: --rollback 与 --migrate 不能同时使用" >&2
  exit 1
fi
if [ -n "$ROLLBACK_FLAG" ]; then
  DEPLOY_MODE="rollback"
elif [ -n "$PREVIEW_FLAG" ]; then
  DEPLOY_MODE="preview"
fi

# FIX-E/P0-2：端口不再写死默认值（58080/8080 都不是单一真相源 —— 生产实测听 58080，
# 而仓库 unit 写 8080，两处默认值会让 watchdog 探测一个没人听的端口）。
# 单一真相源 = 远端 systemd unit 的 ExecStart；取不到退 FECLAW_PORT；仍取不到 ⇒ 报错退出（fail-closed，不猜）。
resolve_port() {
  local p
  p="$("${SSH[@]}" "$SERVER" "systemctl show '${SERVICE}' -p ExecStart --value 2>/dev/null | grep -oE -- '--port[= ]+[0-9]+' | grep -oE '[0-9]+' | head -n1" 2>/dev/null || true)"
  if [ -z "${p}" ]; then p="${FECLAW_PORT:-}"; fi
  if [ -z "${p}" ]; then
    echo "FAIL: 无法从 systemd ExecStart 或 FECLAW_PORT 解析端口 —— 拒绝继续（不猜默认值）" >&2
    exit 1
  fi
  echo "${p}"
}
PORT="$(resolve_port)"

# /ready 闸门：退出码 + HTTP status + JSON status=="ready" 三条全过才算就绪。
# 输出人类可读结果；返回 0=就绪，非 0=未就绪。
ready_gate() {
  local out code body
  if ! out="$("${SSH[@]}" "$SERVER" \
      "curl -sS --max-time ${READY_TIMEOUT} -w '\n%{http_code}' http://127.0.0.1:${PORT}/ready" 2>/dev/null)"; then
    echo "  ✗ /ready 请求失败：curl 退出码非 0（连不上或超时）"
    return 1
  fi
  code="${out##*$'\n'}"
  body="${out%$'\n'*}"

  # ① 空输出不得当成功（旧脚本 curl -sf 成功 + 空 body 也算通过）
  if [ -z "${body//[[:space:]]/}" ]; then
    echo "  ✗ /ready 空响应 —— 不得视为健康"
    return 1
  fi
  # ② HTTP status
  if [ "${code}" != "200" ]; then
    echo "  ✗ /ready HTTP status=${code}（必须 200）"
    echo "    body: $(printf '%s' "$body" | head -c 500)"
    return 1
  fi
  # ③ JSON status == "ready"（解析而不是 grep，坏 JSON 直接失败）
  #    注意：这段 python 在操作者本机跑（可能是 Windows/Git Bash，locale=GBK），
  #    所以先固定 UTF-8 输出并用 ASCII 标记，避免「门禁自己编码失败」被误读成服务坏了。
  if ! printf '%s' "$body" | "${READY_PY}" -c '
import json
import sys

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    payload = json.load(sys.stdin)
except Exception as exc:
    print("  FAIL /ready JSON parse error: %s" % type(exc).__name__)
    sys.exit(1)
if not isinstance(payload, dict):
    print("  FAIL /ready response is not a JSON object")
    sys.exit(1)
status = payload.get("status")
if status != "ready":
    print("  FAIL /ready status=%r (must be \"ready\"; unhealthy always fails)" % (status,))
    print("       checks: %s" % json.dumps(payload.get("checks"), ensure_ascii=False))
    sys.exit(1)
print("  OK /ready -> status=ready")
'; then
    return 1
  fi
  printf '    %s\n' "$(printf '%s' "$body" | head -c 800)"
  return 0
}

REMOTE_PY="${FECLAW_REMOTE_PYTHON:-python3}"

# ---------- 通用小工具 ----------
count_lines() { printf '%s\n' "$1" | awk 'NF{n++} END{print n+0}'; }

GATE_FAILED=0
gate_ok()   { echo "  ✓ $*"; }
gate_fail() { GATE_FAILED=1; echo "  ✗ $*"; }

# 读取远端 state 文件（只读）。文件不存在 ⇒ STATE_JSON 为空（合法）；ssh 失败 ⇒ fail-closed 退出。
STATE_JSON=""
STATE_MODE=""
read_remote_state() {
  if ! STATE_JSON="$("${SSH[@]}" "$SERVER" 'if [ -f "$HOME/.feclaw_deploy_state.json" ]; then cat "$HOME/.feclaw_deploy_state.json"; fi')"; then
    echo "FAIL: 无法读取远端 state 文件（ssh 失败）" >&2
    exit 1
  fi
  STATE_MODE="$(state_field mode)"
}

# 从 STATE_JSON 取字段；无 state / 无该字段 / 坏 JSON 都返回空（调用方按 fail-closed 处理）
state_field() {
  local field="$1"
  [ -n "$STATE_JSON" ] || return 0
  printf '%s' "$STATE_JSON" | "${READY_PY}" -c '
import json
import sys

try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(0)
if not isinstance(payload, dict):
    sys.exit(0)
value = payload.get(sys.argv[1])
if value is not None:
    print(value)
' "$field" 2>/dev/null || true
}

# 写远端 state 文件（实写，仅非 dry-run 调用）；写前本地校验 JSON 合法性
write_remote_state() {
  local json="$1"
  printf '%s' "$json" | "${READY_PY}" -c 'import json, sys; json.load(sys.stdin)' \
    || { echo "FAIL: state JSON 非法，拒绝写入：$json" >&2; exit 1; }
  printf '%s\n' "$json" | "${SSH[@]}" "$SERVER" 'cat > "$HOME/.feclaw_deploy_state.json"' \
    || { echo "FAIL: 写入远端 state 文件失败" >&2; exit 1; }
  echo "  已写 state：~/.feclaw_deploy_state.json = $json"
}

# 读取远端 git HEAD + 工作树状态（只读；git rev-parse / git status）
REMOTE_HEAD=""
REMOTE_STATUS=""
fetch_remote_git_state() {
  REMOTE_HEAD="$("${SSH[@]}" "$SERVER" "cd '$REMOTE_DIR' && git rev-parse HEAD" 2>/dev/null || true)"
  if ! [[ "$REMOTE_HEAD" =~ ^[0-9a-f]{40}$ ]]; then
    echo "FAIL: 无法读取远端 git HEAD（ssh 失败或 $REMOTE_DIR 不是 git 仓库）：'${REMOTE_HEAD}'" >&2
    exit 1
  fi
  if ! REMOTE_STATUS="$("${SSH[@]}" "$SERVER" "cd '$REMOTE_DIR' && git status --porcelain")"; then
    echo "FAIL: 无法读取远端 git status" >&2
    exit 1
  fi
}

# 收集远端 GitHub 上的 main 指向（在远端服务器上 git ls-remote，只读；不 fetch）
LS_REMOTE=""
fetch_remote_main() {
  local out
  LS_REMOTE=""
  if out="$("${SSH[@]}" "$SERVER" "cd '$REMOTE_DIR' && timeout 20 git ls-remote origin refs/heads/main" 2>/dev/null)"; then
    LS_REMOTE="$(printf '%s\n' "$out" | awk 'NR==1 && NF {print $1}')"
  fi
}

# 预览态 dirty 指纹：sha256(git diff HEAD 内容 + untracked 非忽略文件列表(路径+内容摘要))
compute_dirty_sha() {
  "${READY_PY}" - "$LOCAL_DIR" <<'PY'
import hashlib
import os
import subprocess
import sys

root = sys.argv[1]
h = hashlib.sha256()
diff = subprocess.run(
    ["git", "-C", root, "diff", "HEAD"],
    stdout=subprocess.PIPE, check=True,
).stdout
h.update(b"diff\0")
h.update(diff)
untracked = subprocess.run(
    ["git", "-C", root, "ls-files", "--others", "--exclude-standard", "-z"],
    stdout=subprocess.PIPE, check=True,
).stdout.split(b"\0")
untracked = sorted(f for f in untracked if f)
h.update(b"untracked\0")
for rel in untracked:
    h.update(rel + b"\0")
    path = os.path.join(root, os.fsdecode(rel))
    if os.path.isfile(path):
        with open(path, "rb") as fh:
            h.update(hashlib.sha256(fh.read()).hexdigest().encode("ascii"))
        h.update(b"\0")
print(h.hexdigest())
PY
}

# ---------- 提交性上线门禁（fail-closed：任一不满足 → 拒绝）----------
LOCAL_HEAD=""
LOCAL_STATUS=""
LOCAL_ORIGIN_MAIN=""
run_commit_gates() {
  GATE_FAILED=0
  echo "--- 0. 提交性上线硬门禁（任一不满足 → 拒绝上线）---"

  # 门禁 1：本地工作树必须干净（提交性上线只能部署已提交的 commit）
  if [ -z "$LOCAL_STATUS" ]; then
    gate_ok "本地工作树干净（git status --porcelain 为空）"
  else
    gate_fail "本地工作树有未提交改动（$(count_lines "$LOCAL_STATUS") 项）"
    printf '%s\n' "$LOCAL_STATUS" | head -n 10 | sed 's/^/       /'
    echo "       处理：先 commit + push；只想试验请用 ./deploy.sh --preview"
  fi

  # 门禁 2：本地 HEAD 必须已 push（== 本地记录的 origin/main）
  if [ -z "$LOCAL_ORIGIN_MAIN" ]; then
    gate_fail "本地没有 origin/main 引用（先 git fetch origin main）"
  elif [ "$LOCAL_HEAD" = "$LOCAL_ORIGIN_MAIN" ]; then
    gate_ok "本地 HEAD == origin/main（$LOCAL_HEAD）"
  else
    gate_fail "本地 HEAD（$LOCAL_HEAD）!= origin/main（$LOCAL_ORIGIN_MAIN）—— 还没 push？"
    echo "       处理：git push origin main 后重试"
  fi

  # 门禁 3：远端工作树必须干净；
  #   例外：上次部署状态是 preview —— 允许用一次提交性上线覆盖预览态。
  #   否则拒绝，防止本地代码覆盖线上热修。
  if [ -z "$REMOTE_STATUS" ]; then
    gate_ok "远端工作树干净（$REMOTE_DIR 无未提交改动）"
  elif [ "$STATE_MODE" = "preview" ]; then
    gate_ok "远端工作树有改动，但上次部署状态是 preview —— 允许本次提交性上线覆盖预览态"
  else
    gate_fail "远端工作树有未知未提交改动（$(count_lines "$REMOTE_STATUS") 项）—— 拒绝覆盖（防覆盖线上热修）"
    printf '%s\n' "$REMOTE_STATUS" | head -n 10 | sed 's/^/       /'
    echo "       处理：先登服务器人工处理；若是上次 preview 遗留，先 ./deploy.sh --rollback"
  fi

  # 门禁 4：远端 GitHub main == 本地 HEAD（远端服务器上 git ls-remote，只读）
  if [ "$LS_REMOTE" = "$LOCAL_HEAD" ]; then
    gate_ok "远端 GitHub main == 本地 HEAD（$LOCAL_HEAD）"
  else
    gate_fail "远端 GitHub main（${LS_REMOTE:-<取不到/网络失败>}）!= 本地 HEAD（$LOCAL_HEAD）"
    echo "       处理：先 git fetch origin && git push origin main（或确认远端没有新提交）"
  fi
}

# ---------- 预览性上线门禁（fail-closed）----------
DIRTY_SHA=""
run_preview_gates() {
  GATE_FAILED=0
  echo "--- 0. 预览性上线门禁（任一不满足 → 拒绝上线）---"

  if [[ "$LOCAL_HEAD" =~ ^[0-9a-f]{40}$ ]]; then
    gate_ok "base_sha=$LOCAL_HEAD"
  else
    gate_fail "无法解析本地 HEAD（base_sha）：'${LOCAL_HEAD}'"
  fi

  # 本地允许脏（含 untracked 非忽略文件）；记录 dirty 指纹
  if [ -z "$LOCAL_STATUS" ]; then
    gate_ok "本地工作树干净（dirty_sha=$DIRTY_SHA）"
  else
    gate_ok "本地允许脏工作树：$(count_lines "$LOCAL_STATUS") 项改动（含 untracked），dirty_sha=$DIRTY_SHA"
    printf '%s\n' "$LOCAL_STATUS" | head -n 10 | sed 's/^/       /'
  fi

  # 远端：只允许「远端干净」或「上次就是 preview」；未知脏改动 → 拒绝
  if [ -z "$REMOTE_STATUS" ]; then
    gate_ok "远端工作树干净（$REMOTE_DIR 无未提交改动）"
  elif [ "$STATE_MODE" = "preview" ]; then
    gate_ok "远端处于上次 preview 态 —— 允许再次预览覆盖"
  else
    gate_fail "远端工作树有未知未提交改动（$(count_lines "$REMOTE_STATUS") 项）—— 拒绝覆盖"
    printf '%s\n' "$REMOTE_STATUS" | head -n 10 | sed 's/^/       /'
    echo "       处理：先登服务器人工处理；若是上次 preview 遗留，先 ./deploy.sh --rollback"
  fi
}

# ---------- 同步 + 校验 ----------
# 同步后用 checksum 逐文件比对，必须 0 差异，否则 FAIL 不重启。
# （本地 = 目标 commit 内容时，这一步也顺带保证远端 tracked 文件确实与目标 commit 一致。）
verify_sync_checksum() {
  echo
  echo "--- 校验同步结果（rsync --checksum --dry-run：必须 0 差异，否则不重启）---"
  local out rc=0 real
  out="$(rsync -az --checksum --dry-run --itemize-changes \
      "${RSYNC_FILTERS[@]}" \
      -e "$RSYNC_SSH" \
      "$LOCAL_DIR/" "$SERVER:$REMOTE_DIR/" 2>/dev/null)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "FAIL: checksum 校验 rsync 退出码=$rc —— 拒绝重启" >&2
    exit 1
  fi
  # 忽略「仅目录 mtime 变化」的行（.d..t......）：内容/权限/属主/大小都没变，不算差异
  real="$(printf '%s\n' "$out" | awk 'NF && $0 !~ /^\.d\.\.t\./' || true)"
  if [ -n "$real" ]; then
    echo "FAIL: 同步后仍有差异（checksum 校验未过）—— 拒绝重启：" >&2
    printf '%s\n' "$real" | head -n 30 >&2
    exit 1
  fi
  echo "  ✓ checksum 校验 0 差异"
}

# 提交性上线：远端 git HEAD 对齐到本地 HEAD（这样远端 git status 干净、git 日志可回滚）。
# reset 前内容一致性已由 rsync checksum 0 差异保证（本地工作树 = 目标 commit）。
align_remote_git() {
  echo
  echo "--- 对齐远端 git HEAD 到 $LOCAL_HEAD ---"
  local rc=0
  "${SSH[@]}" "$SERVER" "REMOTE_DIR='$REMOTE_DIR' TARGET='$LOCAL_HEAD' bash -s" <<'REMOTE' || rc=$?
set -euo pipefail
cd "$REMOTE_DIR"
timeout 60 git fetch origin main
fetched="$(git rev-parse FETCH_HEAD)"
if [ "$fetched" != "$TARGET" ]; then
  echo "FAIL: 远端 fetch 到的 origin/main ($fetched) != 目标 commit ($TARGET)"
  exit 1
fi
before="$(git rev-parse HEAD)"
git reset --hard "$TARGET"
st="$(git status --porcelain)"
if [ -n "$st" ]; then
  echo "FAIL: reset 后远端工作树仍不干净（tracked 文件与目标 commit 不一致）："
  printf '%s\n' "$st" | head -n 20
  exit 1
fi
echo "  ✓ 远端 git HEAD: $before -> $(git rev-parse HEAD)，git status 干净"
REMOTE
  if [ "$rc" -ne 0 ]; then
    echo "FAIL: 远端 git 对齐失败（rc=$rc），拒绝重启（不猜成功）" >&2
    exit 1
  fi
}

# ---------- schema 门禁（T20a：迁移必须显式；默认只检查不执行）----------
run_schema_gate() {
  echo
  echo "--- schema 迁移门禁（T20a：迁移必须显式；默认只检查不执行）---"
  if [ -n "$MIGRATE" ]; then
    echo "  模式：--migrate（先 apply 再重启；已获运维批准）"
    "${SSH[@]}" "$SERVER" "cd '$REMOTE_DIR' && '$REMOTE_PY' scripts/migrate_learning_runtime.py --apply" \
      || { echo "FAIL: schema 迁移失败，拒绝重启（旧版本仍在运行）" >&2; exit 1; }
  else
    echo "  模式：只检查（未通过则拒绝重启；如需迁移请显式加 --migrate）"
  fi
  # 无论哪种模式，重启前都要求“没有 pending/blocked”，否则新代码会在旧 schema 上带病启动。
  "${SSH[@]}" "$SERVER" "\
    cd '$REMOTE_DIR' || exit 1; \
    rm -f /tmp/feclaw_schema_plan.json; \
    '$REMOTE_PY' scripts/migrate_learning_runtime.py --plan --json > /tmp/feclaw_schema_plan.json || { echo 'FAIL: schema --plan 执行失败'; exit 1; }; \
    '$REMOTE_PY' - <<'PY'
import json
import sys

try:
    rows = json.load(open('/tmp/feclaw_schema_plan.json', encoding='utf-8'))
except Exception as exc:
    print('FAIL: 无法读取迁移预览（%s）' % type(exc).__name__)
    sys.exit(1)
bad = [r for r in rows if r.get('state') in ('pending', 'blocked', 'missing_table')]
if bad:
    print('FAIL: schema 仍未就绪：%d 项待处理' % len(bad))
    for row in bad[:20]:
        print('  - %-38s %-14s %s' % (row.get('name'), row.get('state'), row.get('ddl') or ''))
    print('请先在服务器上执行（或重跑 ./deploy.sh --migrate）：')
    print('  cd %s && python3 scripts/migrate_learning_runtime.py --plan')
    print('  cd %s && python3 scripts/migrate_learning_runtime.py --apply')
    sys.exit(2)
print('OK: schema 无待处理项')
PY
" || { echo "FAIL: schema 门禁未通过，拒绝重启（旧版本仍在运行）" >&2; exit 1; }
}

# ---------- 重启 + /ready + PID 校验（上线与回滚共用）----------
restart_and_verify() {
  echo
  echo "--- 重启服务（systemd）---"
  "${SSH[@]}" "$SERVER" "sudo systemctl restart $SERVICE"

  echo "--- 等待 /ready 真的就绪（最多 60 秒；退出码 + HTTP status + status==ready）---"
  local ok="" last_report=""
  for _ in $(seq 1 30); do
    if last_report="$(ready_gate 2>&1)"; then
      ok=1
      break
    fi
    sleep 2
  done
  if [ -z "$ok" ]; then
    echo "FAIL: 启动后 /ready 一直未通过（最后一次：）"
    echo "$last_report"
    echo "  最后 50 行日志："
    "${SSH[@]}" "$SERVER" "sudo journalctl -u $SERVICE -n 50 --no-pager"
    exit 1
  fi
  echo "$last_report"

  echo "--- 验收（关键：监听端口的必须就是 systemd 那个主进程 + /ready 复验）---"
  "${SSH[@]}" "$SERVER" "SERVICE='$SERVICE' PORT='$PORT' bash -s" <<'REMOTE'
set -e
systemctl is-active "$SERVICE"
mp=$(systemctl show "$SERVICE" -p MainPID --value)
owner=$(sudo ss -ltnp 2>/dev/null | awk -v p=":$PORT" '$1=="LISTEN" && $4 ~ p {print $NF; exit}')
echo "MainPID=$mp   port-owner=$owner"
case "$owner" in
  *"pid=$mp,"*) echo "OK: 监听进程 = systemd 管的进程" ;;
  *) echo "FAIL: :$PORT 的监听者不是 systemd 管的那个 —— 疑似有「野生进程」！"
     echo "      用 sudo ss -ltnp | grep :$PORT 看它是谁，用 sudo kill <pid> 清掉后再 systemctl restart"
     exit 1 ;;
esac
# 仅供人工查看；门禁已在上一步严格校验（退出码 + status + JSON status==ready）
echo -n "/health: "; curl -s --max-time 5 "http://127.0.0.1:$PORT/health"; echo
echo -n "/ready : "; curl -s --max-time 5 "http://127.0.0.1:$PORT/ready"; echo
REMOTE
}

# ---------- 回滚 ----------
run_rollback() {
  echo "--- 0. 回滚检查（只读：读 state + 远端 git 状态，不动本地）---"
  read_remote_state

  # 回滚里的失败：dry-run 只打印（诊断模式返回 0）；真实回滚 fail-closed exit 1
  rollback_abort() {
    echo "FAIL: $*" >&2
    if [ -n "$DRY_RUN" ]; then
      echo "=== dry-run 结束（回滚未执行）==="
      exit 0
    fi
    exit 1
  }

  if [ -z "$STATE_JSON" ]; then
    echo "  state: <不存在（远端 ~/.feclaw_deploy_state.json 缺失）>"
    if [ -n "$DRY_RUN" ]; then
      echo "  提示：dry-run 不执行回滚；确认服务器上是否有 state 文件"
    fi
    rollback_abort "远端没有 state 文件，无法判断回滚目标 —— 拒绝回滚"
  fi
  fetch_remote_git_state

  local rmode rprev rbase rcommit
  rmode="$STATE_MODE"
  rprev="$(state_field prev)"
  rbase="$(state_field base)"
  rcommit="$(state_field commit)"
  echo "  state  : $STATE_JSON"
  echo "  远端HEAD: $REMOTE_HEAD"
  if [ -z "$REMOTE_STATUS" ]; then
    echo "  远端工作树: 干净"
  else
    echo "  远端工作树: $(count_lines "$REMOTE_STATUS") 项改动"
  fi

  if [ "$rmode" = "preview" ]; then
    # mode=preview → 远端 git reset --hard HEAD。
    # 预览态没有改远端 HEAD（HEAD 仍是预览前的原 commit），reset --hard HEAD 即还原 tracked 文件；
    # state.base 是预览时的本地 HEAD（仅作记录，远端 HEAD 不要求等于它）。
    # ⚠️ 不要 git clean -fd：远端有本地没有的专用文件（如 scripts/package*.json），会被误删。
    if ! [[ "$rbase" =~ ^[0-9a-f]{40}$ ]]; then
      rollback_abort "state mode=preview 缺少合法 base（'${rbase}'）"
    fi
    echo "  回滚动作：远端 git reset --hard HEAD（远端 HEAD 仍为 $REMOTE_HEAD，原 commit 不变；state.base=$rbase 仅供参考），保留 untracked 预览文件（不执行 git clean -fd）"
    if [ -n "$DRY_RUN" ]; then
      echo "  预计重新出现的预览残留（当前 git status 预览，回滚后 tracked 改动会被还原）："
      if [ -z "$REMOTE_STATUS" ]; then echo "    <无>"; else printf '%s\n' "$REMOTE_STATUS" | head -n 20 | sed 's/^/    /'; fi
      echo "=== dry-run 结束（回滚未执行）==="
      exit 0
    fi
    local rc=0
    "${SSH[@]}" "$SERVER" "REMOTE_DIR='$REMOTE_DIR' bash -s" <<'REMOTE' || rc=$?
set -euo pipefail
cd "$REMOTE_DIR"
git reset --hard HEAD
st="$(git status --porcelain)"
if [ -n "$st" ]; then
  echo "  提示：以下未提交/untracked 文件仍留在远端工作树（未删除，需人工确认）："
  printf '%s\n' "$st" | head -n 40 | sed 's/^/    /'
else
  echo "  远端工作树已恢复干净"
fi
REMOTE
    if [ "$rc" -ne 0 ]; then
      echo "FAIL: 远端 reset 失败（rc=$rc），拒绝重启" >&2
      exit 1
    fi
    local now
    now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    write_remote_state "{\"mode\":\"rolled_back\",\"from\":\"preview\",\"base\":\"$rbase\",\"time\":\"$now\"}"

  elif [ "$rmode" = "commit" ] || [ "$rmode" = "in_progress" ]; then
    # mode=commit（或上次部署中断留下的 in_progress）→ 远端 git reset --hard <prev>
    if [ -z "$rprev" ]; then
      rollback_abort "state mode=$rmode 没有 prev —— 无可回滚目标（拒绝回滚）"
    fi
    if ! [[ "$rprev" =~ ^[0-9a-f]{40}$ ]]; then
      rollback_abort "state.prev 非法（'${rprev}'）"
    fi
    echo "  回滚动作：远端 git reset --hard $rprev（上一次提交性上线前的 commit）"
    if [ -n "$DRY_RUN" ]; then
      echo "=== dry-run 结束（回滚未执行）==="
      exit 0
    fi
    local rc=0
    "${SSH[@]}" "$SERVER" "REMOTE_DIR='$REMOTE_DIR' PREV='$rprev' bash -s" <<'REMOTE' || rc=$?
set -euo pipefail
cd "$REMOTE_DIR"
git reset --hard "$PREV"
st="$(git status --porcelain)"
if [ -n "$st" ]; then
  echo "FAIL: reset 到 $PREV 后远端工作树仍不干净："
  printf '%s\n' "$st" | head -n 20
  exit 1
fi
echo "  ✓ 远端 git HEAD 已回到 $(git rev-parse HEAD)，工作树干净"
REMOTE
    if [ "$rc" -ne 0 ]; then
      echo "FAIL: 回滚 reset 失败（rc=$rc），拒绝重启" >&2
      exit 1
    fi
    local now
    now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    write_remote_state "{\"mode\":\"rolled_back\",\"from\":\"$rmode\",\"commit\":\"$rprev\",\"time\":\"$now\"}"

  else
    rollback_abort "state mode='${rmode:-?}' 不可回滚（可能已经 rolled_back）"
  fi

  echo
  echo "--- 回滚后重启 + /ready + PID 校验 ---"
  restart_and_verify
  echo
  echo "=== 回滚完成 ==="
}

# ---------- 主流程 ----------
case "$DEPLOY_MODE" in
  commit)   MODE_LABEL="提交性上线（commit，默认）" ;;
  preview)  MODE_LABEL="预览性上线（preview：允许本地脏）" ;;
  rollback) MODE_LABEL="回滚（rollback）" ;;
esac

echo "=== 部署 FeClaw ==="
echo "  本地   : $LOCAL_DIR"
echo "  远端   : $SERVER:$REMOTE_DIR"
echo "  服务   : $SERVICE  (127.0.0.1:$PORT)"
echo "  模式   : $MODE_LABEL"
[ -n "$DRY_RUN" ] && echo "  干跑   : --dry-run（只读诊断：只跑只读命令 + rsync --dry-run，不动远端）"
echo

if [ "$DEPLOY_MODE" = "rollback" ]; then
  run_rollback
  exit 0
fi

# 本地 git 状态（读取本地仓库）
if ! git -C "$LOCAL_DIR" rev-parse --git-dir >/dev/null 2>&1; then
  echo "FAIL: $LOCAL_DIR 不是 git 仓库 —— 拒绝继续" >&2
  exit 1
fi
LOCAL_HEAD="$(git -C "$LOCAL_DIR" rev-parse HEAD)"
if ! LOCAL_STATUS="$(git -C "$LOCAL_DIR" status --porcelain)"; then
  echo "FAIL: 无法读取本地 git status" >&2
  exit 1
fi
DIRTY_SHA="$(compute_dirty_sha)"

# 远端只读信息（state / git HEAD / 工作树状态）
read_remote_state
fetch_remote_git_state

if [ "$DEPLOY_MODE" = "commit" ]; then
  LOCAL_ORIGIN_MAIN="$(git -C "$LOCAL_DIR" rev-parse --verify -q refs/remotes/origin/main 2>/dev/null || true)"
  fetch_remote_main
  run_commit_gates
else
  run_preview_gates
fi

echo
if [ -n "$DRY_RUN" ]; then
  echo "--- 1. [dry-run] 同步预览：rsync --dry-run --itemize-changes（不写远端）---"
  rc=0
  rsync -az --dry-run --itemize-changes "${RSYNC_FILTERS[@]}" \
    -e "$RSYNC_SSH" \
    "$LOCAL_DIR/" "$SERVER:$REMOTE_DIR/" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "  (rsync 预览失败，rc=$rc)"
  fi
  echo
  if [ "$DEPLOY_MODE" = "commit" ]; then
    echo "[dry-run] 提交性上线后续动作：checksum 0 差异校验 → 远端 git fetch origin main + reset --hard $LOCAL_HEAD"
    echo "[dry-run] 成功后 state：{\"mode\":\"commit\",\"commit\":\"$LOCAL_HEAD\",\"prev\":\"$REMOTE_HEAD\",\"time\":\"<now>\"}"
    echo "[dry-run] 注：此时远端 HEAD 为 $REMOTE_HEAD"
  else
    echo "[dry-run] 预览性上线后续动作：checksum 0 差异校验 → schema 只检查 → 重启 → /ready → PID 校验（远端不做 git fetch/reset）"
    echo "[dry-run] 成功后 state：{\"mode\":\"preview\",\"base\":\"$LOCAL_HEAD\",\"dirty_sha\":\"$DIRTY_SHA\",\"time\":\"<now>\"}"
  fi
  if [ "$GATE_FAILED" -ne 0 ]; then
    echo "[dry-run] 注意：以上门禁有 FAIL —— 真正上线会被拒绝；dry-run 为诊断模式仍返回 0"
  fi
  echo "=== dry-run 结束（未动远端）==="
  exit 0
fi

if [ "$GATE_FAILED" -ne 0 ]; then
  echo "FAIL: 门禁未通过，拒绝上线（未动远端）" >&2
  exit 1
fi

NOW="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

if [ "$DEPLOY_MODE" = "preview" ]; then
  echo "⚠️  ⚠️  预览性上线：允许本地脏工作树；远端不做 git fetch/reset（HEAD 保持 $REMOTE_HEAD）"
  echo "         同步后生产 git 工作树会呈现 dirty 预览态；回滚请用 ./deploy.sh --rollback"
  # 先记录 state（预览态不改 HEAD，即使中途失败 --rollback 也可按 base 复位）
  write_remote_state "{\"mode\":\"preview\",\"base\":\"$LOCAL_HEAD\",\"dirty_sha\":\"$DIRTY_SHA\",\"time\":\"$NOW\"}"
else
  # 备份/记录：部署前把远端当前 HEAD 记入 state（mode=in_progress）——
  # 即使中途失败/中断，--rollback 也能按 prev 回到部署前的 commit。
  write_remote_state "{\"mode\":\"in_progress\",\"prev\":\"$REMOTE_HEAD\",\"target\":\"$LOCAL_HEAD\",\"time\":\"$NOW\"}"
fi

echo
echo "--- 1. 同步代码（rsync）---"
rc=0
rsync -az --itemize-changes \
  "${RSYNC_FILTERS[@]}" \
  -e "$RSYNC_SSH" \
  "$LOCAL_DIR/" "$SERVER:$REMOTE_DIR/" || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "FAIL: rsync 同步失败（rc=$rc），拒绝继续（不重启）" >&2
  exit 1
fi

verify_sync_checksum

if [ "$DEPLOY_MODE" = "commit" ]; then
  align_remote_git
else
  echo
  echo "--- 预览态：远端不做 git fetch/reset（HEAD 保持 $REMOTE_HEAD）---"
fi

run_schema_gate
restart_and_verify

NOW_OK="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if [ "$DEPLOY_MODE" = "commit" ]; then
  write_remote_state "{\"mode\":\"commit\",\"commit\":\"$LOCAL_HEAD\",\"prev\":\"$REMOTE_HEAD\",\"time\":\"$NOW_OK\"}"
  echo
  echo "=== 部署完成（提交性上线）：commit=$LOCAL_HEAD（prev=$REMOTE_HEAD）==="
else
  write_remote_state "{\"mode\":\"preview\",\"base\":\"$LOCAL_HEAD\",\"dirty_sha\":\"$DIRTY_SHA\",\"time\":\"$NOW_OK\"}"
  echo
  echo "⚠️  预览性上线完成：生产处于预览态（不对应任何已提交 commit）"
  echo "   base=$LOCAL_HEAD  dirty_sha=$DIRTY_SHA  远端 git HEAD 仍为 $REMOTE_HEAD"
  echo "   生产 git 工作树会显示 dirty（预览改动）；回滚：./deploy.sh --rollback"
fi
