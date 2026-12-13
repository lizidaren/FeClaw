# 写方法端点 × CSRF 判定表（P1 / E2E-5）

本文件由 `main.create_app(mode="normal")` 的真实路由表生成（路由数 128 条写方法），
逐条给出「需要 CSRF / 豁免」与实际依赖链。契约：`utils/csrf.py::csrf_protect`
（Origin + 双提交 token，无 token/错 token → 403 `csrf_failed`，跨源 → 403）。

合计：**128** 条；EXEMPT=16；ORIGIN_ONLY=2；PROTECTED=110


## `routers.apps_gateway`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/apps/register` | get_authorized_agent_hash > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/apps/{app_id}` | get_authorized_agent_hash > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/apps/{app_id}/api/{path:path}` | get_authorized_agent_hash > get_db | **EXEMPT** | 已发布 App 的前端 JS 调用（第三方页面无法注入双提交头） |

## `routers.fehub`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/fehub/apps/{app_id}/data` | get_db > get_current_user_id > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/fehub/apps/{app_id}/data` | get_db > get_current_user_id > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/apps/{agent_hash}/{app_id}/data` | get_db > get_current_user_id > get_db | **EXEMPT** | Miniapp JS SDK 兼容别名（同上） |
| DELETE | `/apps/{agent_hash}/{app_id}/data` | get_db > get_current_user_id > get_db | **EXEMPT** | Miniapp JS SDK 兼容别名（同上） |

## `routers.feclaw_domain`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/auth/logout` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/totp/verify` | （无认证依赖） | **EXEMPT** | TOTP 校验类（凭据建立；6 位码不可被跨站预知，已限流） |
| POST | `/api/totp/generate` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/file` | get_authorized_agent_hash > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/file` | get_authorized_agent_hash > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/file/signed-url` | get_authorized_agent_hash > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/agent/initialize` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/settings` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/file/upload` | get_authorized_agent_hash > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.desktop_api`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/desktop/auth_exchange` | get_db | **EXEMPT** | 桌面端一次性配对码显式凭据 |
| POST | `/api/desktop/agents` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/desktop/agents/{hash}/avatar` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.feclaw_chat`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/chat/stream` | get_agent_scoped_user_id > get_db > csrf_protect > get_db | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/chat/sessions` | get_agent_scoped_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/chat/sessions/{session_id}` | get_agent_scoped_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.workspace`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/workspace/me/init` | get_current_user > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/workspace/me/memory/sync` | get_current_user > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/workspace/{user_id}/agent/ensure` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/workspace/me/file/{path:path}` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/workspace/me/file/{path:path}` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/workspace/totp/generate` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/workspace/totp/verify` | （无认证依赖） | **EXEMPT** | TOTP 校验类（凭据建立；同上） |
| PUT | `/api/workspace/file` | get_user_from_jwt > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/workspace/upload` | get_user_from_jwt > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/workspace/file` | get_user_from_jwt > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.wechat`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/wechat/bind` | get_current_user > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/wechat/send` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/wechat/unbind` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/wechat/debug/test-message` | get_admin_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.console`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/console/agents` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/console/agents/by-hash/{agent_hash}/initialize` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PATCH | `/api/console/agents/by-hash/{agent_hash}/settings` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/console/agents/{agent_id}` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/console/agents/{agent_id}` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/console/agents/{agent_id}/token` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/console/agents/{agent_id}/initialize` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/console/agents/{agent_id}/config` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.user`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/user/agents/{hash}/vfs/url-upload` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/user/agents/{hash}/vfs/mkdir` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/user/agents/{hash}/vfs/rm` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/user/agents/{hash}/vfs/mv` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PATCH | `/api/user/agents/{hash}/vfs/permissions` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/user/agents/{hash}/vfs/events` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PATCH | `/api/user/agents/{hash}/settings` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PATCH | `/api/user/agents/{hash}/avatar` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/user/agents/{hash}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/user/agents/{hash}/config` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/user/register` | get_db | **ORIGIN_ONLY** | 凭据建立端点：无会话；`csrf_protect_origin_only` 挡跨站注册 |
| POST | `/api/user/login` | get_db | **ORIGIN_ONLY** | 凭据建立端点：无会话；`csrf_protect_origin_only` 挡跨站登录 |
| POST | `/api/user/session` | csrf_protect > get_db | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/user/change-password` | get_current_user > get_db > csrf_protect > get_db | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/user/agents` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/user/moments` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.group`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/groups` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PATCH | `/api/groups/{group_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/groups/{group_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/groups/{group_id}/members` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/groups/{group_id}/members/{agent_hash}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/groups/{group_id}/messages` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/groups/{group_id}/moments/{moment_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.approval`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/approvals/{request_id}/grant` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/approvals/{request_id}/deny` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.organization`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/organizations` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/organizations/{organization_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/groups/{group_id}/bind-org` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/groups/{group_id}/unbind-org` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.admin_panel`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/admin/config` | get_admin_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/admin/config/test/{provider_id}` | get_admin_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.setup`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/setup/database` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/setup/admin` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/setup/api-keys` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/setup/storage` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/setup/verify` | get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/setup/verify/{provider_id}` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/setup/complete` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/setup/admin-update` | get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.agent_config`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/agent/{agent_hash}/generate-persona` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/agent/{agent_hash}/generate-persona/stream` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/agent/{agent_hash}/configure` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.agent_config_chat`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/agent/{agent_hash}/chat` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.static_site`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/static-sites` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/static-sites/{site_id}` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/static-sites/{site_id}` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/static-sites/{site_id}/files` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/static-sites/{site_id}/files/{file_path:path}` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/static-sites/{site_id}/cname/verify` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.vfs_image_dedup`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/vfs-images/cleanup` | get_image_dedup_service > get_current_user > get_db > get_storage_service > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/vfs-images/record` | get_image_dedup_service > get_current_user > get_db > get_storage_service > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.sandbox`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/sandbox/execute` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/sandbox/{sandbox_id}/stop` | get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/sandbox/vfs/file` | （无认证依赖） | **EXEMPT** | 沙箱内部 UDS/token 调用（无 cookie 认证依赖） |
| DELETE | `/api/sandbox/vfs/file` | （无认证依赖） | **EXEMPT** | 沙箱内部 UDS/token 调用（无 cookie 认证依赖） |
| POST | `/api/sandbox/vfs/mkdir` | （无认证依赖） | **EXEMPT** | 沙箱内部 UDS/token 调用（无 cookie 认证依赖） |
| POST | `/api/sandbox/vfs/rename` | （无认证依赖） | **EXEMPT** | 沙箱内部 UDS/token 调用（无 cookie 认证依赖） |
| DELETE | `/api/sandbox/vfs/dir` | （无认证依赖） | **EXEMPT** | 沙箱内部 UDS/token 调用（无 cookie 认证依赖） |

## `routers.share`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/s/{slug}/unlock` | get_db | **EXEMPT** | 分享密码/能力 token 解锁（无会话认证，公开入口） |
| POST | `/share/{token}/unlock` | get_db | **EXEMPT** | 分享密码/能力 token 解锁（无会话认证，公开入口） |

## `routers.share_reference`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/share/reference` | get_db | **EXEMPT** | 分享密码 cookie 证明（无会话认证） |

## `routers.oauth`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/oauth/exchange` | get_db | **EXEMPT** | 授权码 + PKCE 显式凭据（无会话 cookie 凭据语义） |
| POST | `/api/oauth/refresh` | （无认证依赖） | **EXEMPT** | refresh token 显式凭据（无会话 cookie 凭据语义） |
| POST | `/api/oauth/logout` | csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.zentrim`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/zentrim/entries` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PATCH | `/api/zentrim/entries/{entry_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/entries/{entry_id}/archive` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/entries/{entry_id}/unarchive` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/zentrim/entries/{entry_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/entries/{entry_id}/appendix` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| PUT | `/api/zentrim/entries/{entry_id}/blocks` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/attachments` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/timelines` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/zentrim/timelines/{timeline_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/timelines/{timeline_id}/entries` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/zentrim/timelines/{timeline_id}/entries/{entry_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/references` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| DELETE | `/api/zentrim/references/{ref_id}` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/entries/{entry_id}/process` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/zentrim/upload/presign` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.upload_general`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/upload` | get_current_user_id > get_db > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.upload`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| POST | `/api/desktop/upload_session` | get_current_user_id > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |
| POST | `/api/desktop/upload_done` | get_current_user_id > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## `routers.ui_settings`

| 方法 | 路径 | 认证/CSRF 依赖链 | 判定 | 依据 |
| --- | --- | --- | --- | --- |
| PUT | `/api/ui/settings/agent` | get_db > get_current_user > get_db > csrf_protect | **PROTECTED** | 已挂 `Depends(csrf_protect)`（Origin + 双提交 token） |

## 豁免依据汇总

1. **凭据建立（login/register）**：请求的目的就是建立新会话，不能用「旧会话的 CSRF token」
   做前提；已挂 `csrf_protect_origin_only`，浏览器跨站 POST 必带攻击者 `Origin` ⇒ 403。
2. **TOTP 校验类**：`/api/totp/verify`、`/api/workspace/totp/verify` 的凭据是 6 位动态码 +
   账号/agent 归属，跨站请求无法预知；且已按 IP+hash 限流，故按「凭据建立」处理。
3. **沙箱 VFS（5 条）**：`/api/sandbox/vfs/*` 由沙箱内 helper 经同进程 UDS 调用，
   没有 cookie 认证依赖（manager 来自内部注册表），浏览器跨站请求拿不到该通道。
4. **显式凭据（oauth exchange/refresh、desktop auth_exchange）**：授权码 + PKCE / refresh
   token / 一次性配对码都是非浏览器自动携带的显式凭据，天然免疫 CSRF。
5. **公开能力 token（share unlock / share reference）**：凭据是 URL 中的分享 token 或分享
   密码，不依赖登录会话；本就不属于「用受害者会话改状态」的 CSRF 模型。
6. **已发布 App / Miniapp 前端 JS（3 条）**：`/apps/{app_id}/api/*` 与
   `/apps/{agent_hash}/{app_id}/data` 由**用户发布的第三方页面 JS** 直接调用，这些页面
   不在本仓库模板内、无法被 `token-sync.js` 包装，强制双提交 token 会让所有已发布 App
   的写操作失效。本轮保留该契约，剩余风险已登记（见下）。

## 未验证 / 残余风险

- 已发布 App / Miniapp 的写接口仍是 cookie 认证但**无 CSRF token**：跨源页面可发起写请求。
  需单独设计「给已发布页面注入 CSRF bootstrap」或改用同源 iframe/postMessage 后再收紧，
  且需要真实浏览器跨源实测（SameSite 行为）——本轮 UNVERIFIED。
- 真实浏览器跨源（`SameSite=Lax` 实际行为）、真实子域部署（`*.feclaw.chat` 与
  `FECLAW_PUBLIC_URL`）未验证；本轮只用 TestClient + 临时 SQLite。
- Bearer 豁免依赖 `Authorization: Bearer ` 前缀；非标准自定义头（如 sandbox token）
  在没有会话 cookie 时自然不需要 token，带会话 cookie 时仍会被要求 —— 已按端点区分。
