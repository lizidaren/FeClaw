"""WebChat 多附件：上限与统一归一化。

一条消息的附件总数 ≤ 8（图片 + 文件合计）；图片 ≤ 4；文件 ≤ 6。
旧单槽字段（image_url / file_path / file_name）与新列表字段（images / files）
统一走这里的 ``normalize_attachments``，保证所有入口（路由 / durable run /
WebChannelService）的合并顺序、去重与校验口径一致。

顺序：legacy 的 image_url（如有）排最前，然后 images；file_path 同理。
去重：图片按字符串完全相同去重；文件按 path 去重（先出现者保留）。
超限：总数上限优先判定，抛出带中文可读文案的 ``AttachmentLimitError``。
"""

import re
from typing import Any, Dict, List, Optional, Tuple

MAX_ATTACHMENTS_TOTAL = 8
MAX_IMAGES = 4
MAX_FILES = 6

# 文件路径必须落在这些 VFS 根下（workspace/ 是现行规范；uploads/ 兼容旧客户端）。
_ALLOWED_PATH_PREFIXES = ("workspace/", "uploads/")
# 控制字符（含换行、\x00 等）不许出现在路径/文件名里
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

__all__ = [
    "MAX_ATTACHMENTS_TOTAL",
    "MAX_IMAGES",
    "MAX_FILES",
    "AttachmentLimitError",
    "normalize_attachments",
]


class AttachmentLimitError(ValueError):
    """附件数量超过上限 / 路径或名称非法（消息可直接展示给用户）。"""


def _basename(path: str) -> str:
    return (path or "").replace("\\", "/").rsplit("/", 1)[-1]


def _validate_file_path(path: str) -> str:
    """校验并返回规范化的 VFS 相对路径（拒绝穿越/反斜杠/控制字符/非法前缀）。"""
    if "\\" in path or _CONTROL_RE.search(path):
        raise AttachmentLimitError("附件路径非法：包含不允许的字符")
    segments = [seg for seg in path.split("/") if seg]
    if any(seg in ("..", ".") for seg in segments):
        raise AttachmentLimitError("附件路径非法：不允许路径穿越")
    rel = "/".join(segments)
    if not any(rel.startswith(prefix) for prefix in _ALLOWED_PATH_PREFIXES):
        raise AttachmentLimitError(
            "附件路径非法：必须位于 workspace/ 目录下"
        )
    return path


def _sanitize_name(name: str, path: str) -> str:
    """文件名只保留 basename 并去掉换行/控制字符（防止提示词注入）。"""
    cleaned = _basename(name)
    cleaned = _CONTROL_RE.sub("", cleaned).strip()
    if not cleaned:
        cleaned = _CONTROL_RE.sub("", _basename(path)).strip()
    return cleaned


def normalize_attachments(
    *,
    image_url: Optional[str] = None,
    images: Optional[List[str]] = None,
    file_path: Optional[str] = None,
    file_name: Optional[str] = None,
    files: Optional[List[Any]] = None,
) -> Tuple[List[str], List[Dict[str, str]]]:
    """把旧单槽字段与新列表字段合并为 ``(images: list[str], files: list[dict])``。

    ``files`` 每项可以是 ``{"path", "name"}`` dict 或带 ``path`` / ``name`` 属性的
    对象（如 Pydantic ``FileAttachment``）。返回的每项统一为
    ``{"path": str, "name": str}``（name 缺省取 path 的 basename）。
    """
    norm_images: List[str] = []
    seen_images = set()
    image_candidates: List[Any] = []
    if image_url:
        image_candidates.append(image_url)
    if images:
        image_candidates.extend(images)
    for raw in image_candidates:
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if not value or value in seen_images:
            continue
        seen_images.add(value)
        norm_images.append(value)

    raw_file_candidates: List[Tuple[Any, Any]] = []
    if file_path:
        raw_file_candidates.append((file_path, file_name))
    if files:
        for item in files:
            if isinstance(item, str):
                p, n = item, None
            elif isinstance(item, dict):
                p = item.get("path")
                n = item.get("name")
            else:
                p = getattr(item, "path", None)
                n = getattr(item, "name", None)
            raw_file_candidates.append((p, n))

    norm_files: List[Dict[str, str]] = []
    seen_paths = set()
    for p, n in raw_file_candidates:
        if not isinstance(p, str):
            continue
        path_value = p.strip()
        if not path_value or path_value in seen_paths:
            continue
        seen_paths.add(path_value)
        name_value = n if isinstance(n, str) and n.strip() else _basename(path_value)
        norm_files.append({"path": path_value, "name": name_value})

    total = len(norm_images) + len(norm_files)
    if total > MAX_ATTACHMENTS_TOTAL:
        raise AttachmentLimitError(
            f"一条消息最多附带 {MAX_ATTACHMENTS_TOTAL} 个附件（图片 + 文件）"
        )
    if len(norm_images) > MAX_IMAGES:
        raise AttachmentLimitError(f"图片最多附带 {MAX_IMAGES} 张")
    if len(norm_files) > MAX_FILES:
        raise AttachmentLimitError(f"文件最多附带 {MAX_FILES} 个")

    # 数量校验之后再做路径/名称校验（超限文案优先）。
    for item in norm_files:
        _validate_file_path(item["path"])
        item["name"] = _sanitize_name(item["name"], item["path"])
    return norm_images, norm_files
