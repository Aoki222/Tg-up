"""upload.toml 的加载与热更新。

Telegram 凭据在 data/telegram.json，由设置页热注入，不写进这份 toml。
upload.toml 是上传策略，保存后约 2 秒生效。

热更新是整份替换冻结对象。解析失败则保持上一份，避免坏文件把服务弄死。
已入库任务的 after_success 写在 upload_tasks 行上；内存快照只是加速。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import tomllib
from pathlib import Path

from ..logger import get_logger
from .engine_tuning import engine_schema_list, normalize_engine_tuning
from .schedule_key import canonical_schedule_order
from .task import AfterSuccess, TaskPolicy
from .upload_settings import ChatAlias, DriveFolder, FolderRoute, ObserverRoot, PreviewMode, UploadSettings
from .upload_toml import (
    _as_bool,
    _as_settle_delay,
    _bounded_int,
    _resolve_observer_path,
    render_upload_toml,
)

logger = get_logger(__name__)


class SettingsConflict(RuntimeError):
    """客户端拿着旧 revision 保存，服务端已经有更新的配置。"""

_DEFAULT_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v")


def _topic_enabled_for_ui(route) -> bool | None:
    """界面仍读 topic_enabled。文件里只留 topic_mode 时，由模式推导。"""
    if route.topic_mode == "off":
        return False
    if route.topic_mode in {"auto", "fixed"}:
        return True
    return route.topic_enabled


def _rel_path(project_dir: Path, path: Path) -> str:
    """将路径转成相对项目目录的 POSIX 文本，目录外路径保持绝对形式。"""
    try:
        return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def inspect_observer_path(path: Path) -> dict:
    """检查监听路径是否存在且为目录，返回前端可直接展示的状态字典。"""
    text = str(path)
    if not path.exists():
        return {
            "path": text,
            "ok": False,
            "error": "目录不存在（Docker 里请填容器路径，如 /app/download，不是宿主机的 /home/...）",
        }
    if not path.is_dir():
        return {"path": text, "ok": False, "error": "不是目录"}
    return {"path": text, "ok": True, "error": ""}


def _as_observer_paths(_project_dir: Path, data: dict) -> tuple[Path, ...]:
    """从新旧配置字段读取监听目录，解析绝对路径并按路径去重。"""
    raw = data.get("observer_paths")
    if raw is None:
        single = data.get("observer_path")
        raw = [single] if single else []
    if isinstance(raw, str):
        raw = [raw]
    paths: list[Path] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item).strip() if item is not None else ""
        if not text:
            continue
        path = _resolve_observer_path(text)
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)
    return tuple(paths)


def _as_observer_roots(project_dir: Path, data: dict) -> tuple[ObserverRoot, ...]:
    """从配置中提取带启停状态的 ObserverRoot 列表，兼容旧 observer_paths。"""
    raw_roots = data.get("observer_roots")
    if isinstance(raw_roots, list) and raw_roots:
        roots: list[ObserverRoot] = []
        seen: set[str] = set()
        for item in raw_roots:
            if not isinstance(item, dict):
                continue
            text = str(item.get("path") or "").strip()
            if not text:
                continue
            p = _resolve_observer_path(text)
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            enabled = _as_bool(item.get("enabled"), True)
            roots.append(ObserverRoot(path=p, enabled=enabled))
        if roots:
            return tuple(roots)
    legacy_paths = _as_observer_paths(project_dir, data)
    return tuple(ObserverRoot(path=p, enabled=True) for p in legacy_paths)


def _as_path(project_dir: Path, value: str | None, default: str) -> Path:
    """将配置路径解析到项目目录下；绝对路径不追加项目目录。"""
    path = Path(value if value else default)
    if not path.is_absolute():
        path = project_dir / path
    return path


def _as_watch_extensions(data: dict) -> frozenset[str]:
    """空列表 = 任意格式。未配置时兼容旧字段 video_extensions。"""
    if "watch_extensions" in data:
        raw = data.get("watch_extensions")
    elif "video_extensions" in data:
        raw = data.get("video_extensions")
    else:
        raw = [ext.lstrip(".") for ext in _DEFAULT_EXTENSIONS]
    if not raw:
        return frozenset()
    items = raw if isinstance(raw, list) else [raw]
    normalized = []
    for item in items:
        text = str(item).strip().lower()
        if not text:
            continue
        if not text.startswith("."):
            text = f".{text}"
        normalized.append(text)
    return frozenset(normalized)


def _as_routes(data: dict) -> tuple[FolderRoute, ...]:
    """把原始 routes 转成不可变领域对象，校验目标、布尔值并保留最后一条路径配置。"""
    raw = data.get("routes") or []
    if not isinstance(raw, list):
        return ()
    routes: list[FolderRoute] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path_text = str(item.get("path") or "").strip()
        if not path_text:
            continue
        platform = str(item.get("platform") or "telegram")
        dest_id = str(item.get("dest_id") or "").strip()
        try:
            chat_id = int(item.get("chat_id") or 0)
        except (TypeError, ValueError):
            logger.warning("跳过无效路由: %s", item)
            continue
        if platform == "telegram" and not dest_id and chat_id:
            dest_id = str(chat_id)
        if platform == "telegram" and chat_id == 0 and dest_id.lstrip("-").isdigit():
            chat_id = int(dest_id)
        auto_blocked_raw = item.get("auto_blocked", False)
        auto_blocked = _as_bool(auto_blocked_raw, False) if auto_blocked_raw is not None else False
        if not dest_id and not auto_blocked:
            logger.warning("跳过没有目标的路由: %s", path_text)
            continue
        if not dest_id and auto_blocked:
            dest_id = "blocked"
        path = _resolve_observer_path(path_text)
        key = str(path)
        if key in seen:
            logger.warning("重复路由路径，后者覆盖: %s", path)
        seen.add(key)
        topic_raw = item.get("topic_enabled", None)
        topic_enabled = None if topic_raw is None else _as_bool(topic_raw, True)
        enabled_raw = item.get("enabled", True)
        enabled = True if enabled_raw is None else _as_bool(enabled_raw, True)
        if "caption_template" in item and item.get("caption_template") is not None:
            caption_template = str(item.get("caption_template") or "")[:2000]
        else:
            caption_template = None
        topic_mode = item.get("topic_mode", None)
        if topic_mode not in {"off", "auto", "fixed"}:
            topic_mode = None
        topic_id_raw = item.get("topic_id", None)
        try:
            topic_id = int(topic_id_raw) if topic_id_raw not in (None, "") else None
        except (TypeError, ValueError):
            topic_id = None
        if topic_mode is None and topic_enabled is True:
            topic_mode = "auto"
        elif topic_mode is None and topic_enabled is False:
            topic_mode = "off"
        if topic_mode == "off":
            topic_enabled = False
        elif topic_mode in {"auto", "fixed"}:
            topic_enabled = True
        if topic_mode != "fixed":
            topic_id = None
        preview_raw = item.get("preview", None)
        route_preview = None
        if preview_raw not in (None, ""):
            try:
                route_preview = PreviewMode(str(preview_raw))
            except ValueError:
                logger.warning("路由封面模式无效，改为跟随上级: %s", path)
        grid_layout_raw = str(item.get("grid_layout") or "").strip() or None
        routes.append(
            FolderRoute(
                path=path,
                chat_id=chat_id,
                name=str(item.get("name") or ""),
                topic_enabled=topic_enabled,
                enabled=enabled,
                platform=platform,
                dest_id=dest_id,
                caption_template=caption_template,
                preview=route_preview,
                grid_layout=grid_layout_raw,
                topic_mode=topic_mode,
                topic_id=topic_id,
                auto_blocked=auto_blocked,
                settle_delay_seconds=_as_settle_delay(item.get("settle_delay_seconds", 0)),
            )
        )
    return tuple(routes)


def _as_chats(data: dict) -> tuple[ChatAlias, ...]:
    """把原始 chats 转成去重后的群组别名领域对象。"""
    raw = data.get("chats") or []
    if not isinstance(raw, list):
        return ()
    chats: list[ChatAlias] = []
    seen: set[int] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            chat_id = int(item.get("chat_id") or item.get("id"))
        except (TypeError, ValueError):
            continue
        if chat_id == 0 or chat_id in seen:
            continue
        seen.add(chat_id)
        chats.append(
            ChatAlias(
                chat_id=chat_id,
                alias=str(item.get("alias") or "").strip(),
                title=str(item.get("title") or "").strip(),
            )
        )
    return tuple(chats)


def _as_drive_folders(data: dict) -> tuple[DriveFolder, ...]:
    raw = data.get("drive_folders") or []
    if not isinstance(raw, list):
        return ()
    folders: list[DriveFolder] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        folder_id = str(item.get("folder_id") or "").strip()
        if not folder_id or folder_id in seen:
            continue
        seen.add(folder_id)
        folders.append(DriveFolder(folder_id=folder_id, name=str(item.get("name") or "").strip()))
    return tuple(folders)


def load_upload_settings(config_path: Path, project_dir: Path) -> UploadSettings:
    """读一份 toml。chat_id 为 0 或省略时回退环境变量 TARGET_CHAT_ID。"""
    with config_path.open("rb") as handle:
        data = tomllib.load(handle)

    chat_id_raw = data.get("chat_id")
    if chat_id_raw in (None, 0, ""):
        env_chat_id = os.getenv("TARGET_CHAT_ID")
        if not env_chat_id:
            raise RuntimeError("upload.toml 未配置 chat_id，且环境变量 TARGET_CHAT_ID 也未设置")
        chat_id = int(env_chat_id)
    else:
        chat_id = int(chat_id_raw)

    preview = PreviewMode(str(data.get("preview", "off")))
    caption_template = str(data.get("caption_template") or "")[:2000]
    after_success = AfterSuccess(str(data.get("after_success", "keep")))
    roots = _as_observer_roots(project_dir, data)
    watch_enabled = _as_bool(data.get("watch_enabled"), True)

    return UploadSettings(
        chat_id=chat_id,
        observer_paths=tuple(r.path for r in roots),
        observer_roots=roots,
        watch_enabled=watch_enabled,
        page_dir=_as_path(project_dir, data.get("page_dir"), "page"),
        archive_dir=_as_path(project_dir, data.get("archive_dir"), "uploaded"),
        preview=preview,
        topic_creation_enabled=_as_bool(data.get("topic_creation_enabled"), True),
        after_success=after_success,
        concurrency=_bounded_int(data.get("concurrency"), 1, 1, 32),
        max_retries=max(1, int(data.get("max_retries", 3))),
        upload_timeout_seconds=max(1, int(data.get("upload_timeout_seconds", 1200))),
        assigned_timeout_seconds=max(1, int(data.get("assigned_timeout_seconds", 600))),
        stable_timeout_seconds=max(1.0, float(data.get("stable_timeout_seconds", 1800))),
        watch_extensions=_as_watch_extensions(data),
        routes=_as_routes(data),
        caption_template=caption_template,
        chats=_as_chats(data),
        drive_folders=_as_drive_folders(data),
        auto_slice=_as_bool(data.get("auto_slice"), False),
        schedule_order=canonical_schedule_order(data.get("schedule_order")),
        grid_layout=str(data.get("grid_layout") or "3x5"),
        grid_timestamp=_as_bool(data.get("grid_timestamp"), True),
        grid_metadata=_as_bool(data.get("grid_metadata"), True),
        bot_duty_enabled=_as_bool(data.get("bot_duty_enabled"), False),
        bot_duty_active=_bounded_int(data.get("bot_duty_active"), 3, 1, 64),
        bot_duty_shift_seconds=_bounded_int(data.get("bot_duty_shift_seconds"), 480, 0, 86400),
        bot_duty_rest_seconds=_bounded_int(data.get("bot_duty_rest_seconds"), 480, 0, 86400),
        engine=normalize_engine_tuning(data.get("engine")),
    )


def ensure_upload_config(project_dir: Path) -> Path:
    """配置放 data/upload.toml，避免 Docker 单文件挂载导致保存 EBUSY。

    若根目录还有旧的 upload.toml 文件，启动时复制进 data/。
    """
    data_dir = project_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = data_dir / "upload.toml"
    example_path = project_dir / "upload.toml.example"
    legacy = project_dir / "upload.toml"
    if config_path.is_file():
        return config_path
    if legacy.is_file():
        shutil.copy(legacy, config_path)
        logger.info("已将 upload.toml 迁到 %s", config_path)
        return config_path
    if not example_path.exists():
        raise RuntimeError(f"缺少上传配置：{config_path} 且没有 {example_path}")
    shutil.copy(example_path, config_path)
    logger.info("已复制 upload.toml.example -> %s", config_path)
    return config_path


class SettingsHub:
    """upload.toml 的内存副本：整份替换，解析失败保留旧配置。

    过程参数（并发、超时）立刻用新值。
    已入库任务的删文件/重试策略看 Task.policy，不跟热更新走。
    """

    def __init__(self, config_path: Path, project_dir: Path):
        self.config_path = config_path
        self.project_dir = project_dir
        self._settings = load_upload_settings(config_path, project_dir)
        stat = config_path.stat()
        self._mtime = stat.st_mtime
        # 必须转为毫秒时间戳（约 13 位数字），防止超过 JavaScript 的 Number.MAX_SAFE_INTEGER (2^53 - 1，约 16 位)
        # 否则浏览器 JSON.parse 会丢失末尾几位精度，导致 PUT 保存时因 expected_revision 不一致而永远报 409 冲突
        self._revision = int(stat.st_mtime_ns // 1_000_000)
        self._lock = threading.Lock()
        self._policies: dict[int, TaskPolicy] = {}

    def get(self) -> UploadSettings:
        return self._settings

    def public_dict(self) -> dict:
        """给前端的可编辑字段。监听目录一律返回绝对路径及是否存在。"""
        with self._lock:
            snap = self._snapshot()
            snap["engine_schema"] = engine_schema_list()
            return snap

    def _snapshot(self) -> dict:
        settings = self._settings
        observer_infos = [inspect_observer_path(path) for path in settings.observer_paths]
        observer_roots_info = [
            {
                **inspect_observer_path(root.path),
                "enabled": root.enabled,
            }
            for root in settings.observer_roots
        ]
        return {
            "revision": self._revision,
            "schedule_order": settings.schedule_order,
            "chat_id": settings.chat_id,
            "watch_enabled": settings.watch_enabled,
            "observer_paths": [item["path"] for item in observer_infos],
            "observer_path_infos": observer_infos,
            "observer_roots": observer_roots_info,
            "page_dir": _rel_path(self.project_dir, settings.page_dir),
            "archive_dir": _rel_path(self.project_dir, settings.archive_dir),
            "preview": settings.preview.value,
            "grid_layout": settings.grid_layout,
            "grid_timestamp": settings.grid_timestamp,
            "grid_metadata": settings.grid_metadata,
            "bot_duty_enabled": settings.bot_duty_enabled,
            "bot_duty_active": settings.bot_duty_active,
            "bot_duty_shift_seconds": settings.bot_duty_shift_seconds,
            "bot_duty_rest_seconds": settings.bot_duty_rest_seconds,
            "engine": dict(settings.engine),
            "caption_template": settings.caption_template,
            "topic_creation_enabled": settings.topic_creation_enabled,
            "after_success": settings.after_success.value,
            "auto_slice": settings.auto_slice,
            "concurrency": settings.concurrency,
            "max_retries": settings.max_retries,
            "upload_timeout_seconds": settings.upload_timeout_seconds,
            "assigned_timeout_seconds": settings.assigned_timeout_seconds,
            "stable_timeout_seconds": settings.stable_timeout_seconds,
            "watch_extensions": sorted(ext.lstrip(".") for ext in settings.watch_extensions),
            "routes": [
                {
                    "name": route.name,
                    "path": str(route.path),
                    "chat_id": route.chat_id,
                    "topic_enabled": _topic_enabled_for_ui(route),
                    "enabled": route.enabled,
                    "platform": route.platform,
                    "dest_id": route.dest_id or (str(route.chat_id) if route.chat_id else ""),
                    "caption_template": route.caption_template,
                    "preview": None if route.preview is None else route.preview.value,
                    "grid_layout": route.grid_layout,
                    "topic_mode": route.topic_mode,
                    "topic_id": route.topic_id,
                    "auto_blocked": route.auto_blocked,
                    "settle_delay_seconds": int(route.settle_delay_seconds or 0),
                }
                for route in settings.routes
            ],
            "chats": [
                {"chat_id": chat.chat_id, "alias": chat.alias, "title": chat.title}
                for chat in settings.chats
            ],
            "drive_folders": [
                {"name": folder.name, "folder_id": folder.folder_id}
                for folder in settings.drive_folders
            ],
        }

    def save_from_payload(self, payload: dict, expected_revision: int | None = None) -> dict:
        with self._lock:
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise SettingsConflict("配置已在别处修改，请重新加载后再保存")
            return self._write(payload)

    def mutate(self, mutator) -> dict | None:
        """在同一把锁里读出当前配置、改一份、再写回。返回 None 表示调用方取消了写入。"""
        with self._lock:
            current = self._snapshot()
            if mutator(current) is False:
                return None
            return self._write(current)

    def _write(self, payload: dict) -> dict:
        # 统一以 observer_roots 为唯一定义源
        raw_roots = payload.get("observer_roots")
        if isinstance(raw_roots, list):
            payload["observer_roots"] = [
                r for r in raw_roots if isinstance(r, dict) and str(r.get("path") or "").strip()
            ]
        elif "observer_paths" in payload and isinstance(payload["observer_paths"], list):
            # 向下兼容仅传旧 observer_paths 的情况
            payload["observer_roots"] = [
                {"path": str(p), "enabled": True} for p in payload["observer_paths"] if str(p or "").strip()
            ]
        else:
            payload["observer_roots"] = []
        payload["observer_paths"] = [str(r.get("path")) for r in payload["observer_roots"]]
        self._reject_sensitive_roots(payload["observer_paths"])
        text = render_upload_toml(payload)
        temp_path = self.config_path.with_suffix(".toml.tmp")
        temp_path.write_text(text, encoding="utf-8")
        try:
            loaded = load_upload_settings(temp_path, self.project_dir)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        # Docker 把单个文件 bind-mount 时，rename 到挂载点会 EBUSY
        try:
            temp_path.replace(self.config_path)
        except OSError:
            shutil.copy2(temp_path, self.config_path)
            temp_path.unlink(missing_ok=True)
        stat = self.config_path.stat()
        self._settings = loaded
        self._mtime = stat.st_mtime
        new_rev = int(stat.st_mtime_ns // 1_000_000)
        self._revision = max(new_rev, self._revision + 1)
        logger.info(
            "已从 API 写入上传配置: chat_id=%s preview=%s after_success=%s concurrency=%s",
            loaded.chat_id,
            loaded.preview,
            loaded.after_success,
            loaded.concurrency,
        )
        return self._snapshot()

    def _reject_sensitive_roots(self, paths: list[str]) -> None:
        forbidden = (
            (self.project_dir / "data").resolve(),
            (self.project_dir / "sessions").resolve(),
        )
        for raw in paths:
            resolved = _resolve_observer_path(raw)
            for item in forbidden:
                if resolved == item or resolved.is_relative_to(item):
                    raise ValueError("不能监听系统内部 data 或 sessions 目录")

    def policy_for_new_task(self, need_preview: bool) -> TaskPolicy:
        settings = self._settings
        return TaskPolicy(
            need_preview=need_preview,
            after_success=settings.after_success,
            max_retries=settings.max_retries,
        )

    def remember_policy(self, task_id: int, policy: TaskPolicy) -> None:
        self._policies[task_id] = policy
        while len(self._policies) > 2048:
            del self._policies[next(iter(self._policies))]

    def policy_for_row(self, row: dict) -> TaskPolicy:
        task_id = int(row["id"])
        stored = self._policies.get(task_id)
        if stored is not None:
            return stored
        need_preview = bool(row.get("single_page") or row.get("content_page"))
        raw = row.get("after_success")
        try:
            after_success = AfterSuccess(str(raw)) if raw else self._settings.after_success
        except ValueError:
            after_success = self._settings.after_success
        return TaskPolicy(
            need_preview=need_preview,
            after_success=after_success,
            max_retries=int(row.get("max_retries") or self._settings.max_retries),
        )

    def reload_if_changed(self) -> bool:
        """mtime 变了才重读。返回是否真的换了配置。

        解析失败保持上一份，避免前端/人工写成坏 toml 把服务弄死。
        """
        with self._lock:
            try:
                mtime = self.config_path.stat().st_mtime
            except OSError:
                logger.warning("读取上传配置失败，保持旧配置: %s", self.config_path)
                return False
            if mtime == self._mtime:
                return False
            try:
                loaded = load_upload_settings(self.config_path, self.project_dir)
            except Exception:
                logger.exception("upload.toml 无效，保持上一份配置")
                return False
            self._settings = loaded
            self._mtime = mtime
            try:
                new_rev = int(self.config_path.stat().st_mtime_ns // 1_000_000)
                self._revision = max(new_rev, self._revision + 1)
            except OSError:
                self._revision += 1
            logger.info(
                "已热更新上传配置: chat_id=%s preview=%s after_success=%s concurrency=%s",
                loaded.chat_id,
                loaded.preview,
                loaded.after_success,
                loaded.concurrency,
            )
            return True
