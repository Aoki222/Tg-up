"""入库决议。只读当前 UploadSettings，不写库、不发消息。

preview 是单一枚举（off / first_frame / grid），所以不会同时开两种封面。
watch_extensions 为空表示任意后缀都入库。封面只对常见视频后缀尝试 ffmpeg。

路由用父目录哈希：从文件所在目录往根找，第一次命中就是最长前缀。
没有命中时返回 None，不回退 upload.toml 的全局 chat_id。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ...domain.caption import find_nearest_route, find_route, resolve_preview
from ...domain.route_topic import resolve_topic
from ...domain.upload_settings import PreviewMode, UploadSettings
from .filters import check_transient_file

_PREVIEWABLE_SUFFIXES = frozenset({".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".webm", ".flv", ".ts", ".mpeg", ".mpg"})


def watch_roots(settings: UploadSettings) -> tuple[Path, ...]:
    """手动投递和目录浏览允许到达的根。暂停的根也算，避免只能靠自动监听。"""
    if settings.observer_roots:
        return tuple(root.path for root in settings.observer_roots)
    return settings.observer_paths


def path_is_inside_roots(path: Path, roots: tuple[Path, ...] | list[Path]) -> bool:
    """resolve 之后仍在某个根里面。指向根外的符号链接不算。"""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


def _hidden_roots(settings: UploadSettings) -> tuple[Path, ...]:
    """隐藏目录检查的基准：监听根加各路由目录。设置对象缺字段时按空处理。"""
    try:
        roots = watch_roots(settings)
    except AttributeError:
        roots = ()
    routes = getattr(settings, "routes", None) or ()
    return (*roots, *(route.path for route in routes))


def _is_internal_output_dir(file_path: Path, settings: UploadSettings) -> bool:
    """归档或封面目录落在监听根下时，拦截它们里面的文件，避免归档后又被当成新文件重传。"""
    try:
        resolved = file_path.resolve()
        roots = {root.resolve() for root in watch_roots(settings)}
        for candidate in (getattr(settings, "archive_dir", None), getattr(settings, "page_dir", None)):
            if not candidate:
                continue
            target = Path(candidate).resolve()
            if target in roots:
                continue
            if resolved == target or resolved.is_relative_to(target):
                return True
    except (OSError, ValueError, AttributeError):
        return False
    return False


@dataclass(frozen=True)
class IngestDecision:
    need_single: bool
    need_content: bool
    chat_id: int
    topic_enabled: bool
    allowed: bool
    topic_mode: str = "off"
    fixed_topic_id: int | None = None
    matched: bool = False
    platform: str = ""
    dest_id: str = ""
    is_transient: bool = False
    transient_reason: str = ""
    is_disabled: bool = False
    settle_delay_seconds: int = 0


def match_folder_route(file_path: Path, settings: UploadSettings) -> tuple[str, str, int, bool, bool] | None:
    """父目录哈希回溯。返回 (platform, dest_id, chat_id, topic_on, is_disabled)。
    没有命中任何规则返回 None。若最近规则被禁用，is_disabled 为 True。
    """
    route = find_nearest_route(file_path, settings)
    if route is None:
        return None
    if not route.enabled:
        return route.platform, _route_dest(route), route.chat_id or _chat_id_of(route), False, True
    topic_on = settings.topic_creation_enabled if route.topic_enabled is None else route.topic_enabled
    return route.platform, _route_dest(route), route.chat_id or _chat_id_of(route), topic_on, False


def _route_dest(route) -> str:
    if route.dest_id:
        return route.dest_id
    if route.platform == "telegram" and route.chat_id:
        return str(route.chat_id)
    return ""


def _chat_id_of(route) -> int:
    if route.chat_id:
        return route.chat_id
    if route.platform == "telegram" and route.dest_id.lstrip("-").isdigit():
        return int(route.dest_id)
    return 0


def inspect_path_route(target_path: Path, settings: UploadSettings) -> dict:
    """检查一个目录或文件当前的路由归属、目标标识以及是专属还是继承。"""
    all_configured = [route for route in settings.routes if _route_dest(route)]
    if not all_configured:
        return {"matched": False, "is_explicit": False, "is_inherited": False}
    route_map = {route.path.resolve(): route for route in all_configured}
    resolved = target_path.resolve()

    # 1. 自身就是一条路由规则（针对目录）
    route = route_map.get(resolved)
    if route is not None:
        topic_on = (
            settings.topic_creation_enabled if route.topic_enabled is None else route.topic_enabled
        )
        return {
            "matched": True,
            "is_explicit": True,
            "is_inherited": False,
            "inherited_from": "",
            "platform": route.platform,
            "dest_id": _route_dest(route),
            "chat_id": route.chat_id or _chat_id_of(route),
            "topic_enabled": topic_on,
            "name": route.name,
            "enabled": route.enabled,
            "preview": None if route.preview is None else route.preview.value,
            "grid_layout": route.grid_layout,
        }

    # 2. 自底向上回溯父级目录（继承规则）
    for parent in resolved.parents:
        parent_route = route_map.get(parent)
        if parent_route is None:
            continue
        topic_on = (
            settings.topic_creation_enabled if parent_route.topic_enabled is None else parent_route.topic_enabled
        )
        return {
            "matched": True,
            "is_explicit": False,
            "is_inherited": True,
            "inherited_from": str(parent_route.path),
            "platform": parent_route.platform,
            "dest_id": _route_dest(parent_route),
            "chat_id": parent_route.chat_id or _chat_id_of(parent_route),
            "topic_enabled": topic_on,
            "name": parent_route.name,
            "enabled": parent_route.enabled,
            "preview": None if parent_route.preview is None else parent_route.preview.value,
            "grid_layout": parent_route.grid_layout,
        }

    return {"matched": False, "is_explicit": False, "is_inherited": False}


class IngestPolicy:
    """只根据当前 UploadSettings 做一次决议，不写库、不发消息。"""

    def decide(self, file_path: Path, settings: UploadSettings) -> IngestDecision:
        """用调用当下的 settings。同一文件稍后热更新了预览模式，已入库的不受影响。"""
        if _is_internal_output_dir(file_path, settings):
            return IngestDecision(
                need_single=False,
                need_content=False,
                chat_id=0,
                topic_enabled=False,
                allowed=False,
                matched=False,
                is_transient=True,
                transient_reason="系统归档或封面目录",
            )
        transient_res = check_transient_file(file_path, relative_to=_hidden_roots(settings))
        if transient_res.is_transient:
            return IngestDecision(
                need_single=False,
                need_content=False,
                chat_id=0,
                topic_enabled=False,
                allowed=False,
                matched=False,
                is_transient=True,
                transient_reason=transient_res.reason,
            )

        matched = match_folder_route(file_path, settings)
        suffix = file_path.suffix.lower()
        if matched is None:
            return IngestDecision(
                need_single=False,
                need_content=False,
                chat_id=0,
                topic_enabled=False,
                allowed=False,
                matched=False,
            )
        platform, dest_id, chat_id, _legacy_topic, is_disabled = matched
        if is_disabled:
            return IngestDecision(
                need_single=False,
                need_content=False,
                chat_id=chat_id,
                topic_enabled=False,
                allowed=False,
                matched=False,
                is_disabled=True,
                platform=platform,
                dest_id=dest_id,
                transient_reason="目录监控已单独禁用",
            )
        topic_mode, fixed_topic_id = resolve_topic(file_path, settings)
        if platform != "telegram":
            topic_mode, fixed_topic_id = "off", None
        topic_enabled = topic_mode == "auto"
        if settings.watch_extensions and suffix not in settings.watch_extensions:
            return IngestDecision(
                need_single=False,
                need_content=False,
                chat_id=chat_id,
                topic_enabled=topic_enabled,
                allowed=False,
                matched=True,
                platform=platform,
                dest_id=dest_id,
                topic_mode=topic_mode,
                fixed_topic_id=fixed_topic_id,
            )

        preview = resolve_preview(file_path, settings)
        previewable = suffix in _PREVIEWABLE_SUFFIXES and platform == "telegram"
        need_single = previewable and preview is PreviewMode.FIRST_FRAME
        need_content = previewable and preview is PreviewMode.GRID
        return IngestDecision(
            need_single=need_single,
            need_content=need_content,
            chat_id=chat_id,
            topic_enabled=topic_enabled,
            allowed=True,
            matched=True,
            platform=platform,
            dest_id=dest_id,
            topic_mode=topic_mode,
            fixed_topic_id=fixed_topic_id,
            settle_delay_seconds=_settle_delay_seconds(file_path, settings),
        )


def _settle_delay_seconds(file_path: Path, settings: UploadSettings) -> int:
    """最近一条启用路由上的落稳等待。0 表示不额外等。禁用路由不往父级借。"""
    route = find_nearest_route(file_path, settings)
    if route is None or not route.enabled:
        return 0
    try:
        value = int(route.settle_delay_seconds or 0)
    except (TypeError, ValueError):
        return 0
    if value < 0:
        return 0
    return min(value, 86400)
