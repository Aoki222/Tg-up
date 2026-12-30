"""upload.toml 渲染与通用 TOML 标量解析辅助。"""

from __future__ import annotations

import json
from pathlib import Path

from .engine_tuning import render_engine_toml
from .schedule_key import canonical_schedule_order


def _toml_string(value: str) -> str:
    """转义字符串并包装成可写入 upload.toml 的 TOML 基本字符串（含换行等控制字符）。"""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _resolve_observer_path(value: str) -> Path:
    """相对路径相对进程 cwd，绝对路径原样 resolve。不创建目录。"""
    path = Path(value.strip().strip('"').strip("'")).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def _bounded_int(raw: object, default: int, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(low, min(high, value))


def _as_bool(raw: object, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _as_settle_delay(raw: object) -> int:
    """落稳等待秒数。非法、负数当 0。上限一天，避免把入库队列拖住一整天以上。"""
    if isinstance(raw, bool) or raw in (None, ""):
        return 0
    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    if value < 0:
        return 0
    return min(value, 86400)


def render_upload_toml(payload: dict) -> str:
    """把前端配置载荷序列化成完整 upload.toml，兼容旧字段并补默认值。"""
    if payload.get("watch_extensions") is not None:
        extensions = payload.get("watch_extensions")
    else:
        extensions = payload.get("video_extensions") or []
    if isinstance(extensions, str):
        extensions = [part.strip() for part in extensions.split(",") if part.strip()]
    cleaned = []
    for item in extensions:
        text = str(item).strip().lower().lstrip(".")
        if text:
            cleaned.append(text)
    ext_list = ", ".join(_toml_string(item) for item in cleaned)
    topic = "true" if payload.get("topic_creation_enabled", True) else "false"
    watch_enabled_str = "true" if payload.get("watch_enabled", True) else "false"
    return (
        "# 由配置页写入。保存后热加载，不必重启。\n"
        f"chat_id = {int(payload['chat_id'])}\n"
        f"watch_enabled = {watch_enabled_str}\n"
        f"page_dir = {_toml_string(str(payload.get('page_dir') or 'page'))}\n"
        f"archive_dir = {_toml_string(str(payload.get('archive_dir') or 'uploaded'))}\n"
        f"preview = {_toml_string(str(payload.get('preview') or 'off'))}\n"
        f"grid_layout = {_toml_string(str(payload.get('grid_layout') or '3x5'))}\n"
        f"grid_timestamp = {'true' if payload.get('grid_timestamp') is not False else 'false'}\n"
        f"grid_metadata = {'true' if payload.get('grid_metadata') is not False else 'false'}\n"
        f"caption_template = {_toml_string(str(payload.get('caption_template') or '')[:2000])}\n"
        f"topic_creation_enabled = {topic}\n"
        f"after_success = {_toml_string(str(payload.get('after_success') or 'keep'))}\n"
        f"auto_slice = {'true' if payload.get('auto_slice') else 'false'}\n"
        f"schedule_order = {_toml_string(canonical_schedule_order(payload.get('schedule_order')))}\n"
        f"concurrency = {_bounded_int(payload.get('concurrency'), 1, 1, 32)}\n"
        f"bot_duty_enabled = {'true' if _as_bool(payload.get('bot_duty_enabled'), False) else 'false'}\n"
        f"bot_duty_active = {_bounded_int(payload.get('bot_duty_active'), 3, 1, 64)}\n"
        f"bot_duty_shift_seconds = {_bounded_int(payload.get('bot_duty_shift_seconds'), 480, 0, 86400)}\n"
        f"bot_duty_rest_seconds = {_bounded_int(payload.get('bot_duty_rest_seconds'), 480, 0, 86400)}\n"
        f"max_retries = {max(1, int(payload.get('max_retries', 3)))}\n"
        f"upload_timeout_seconds = {max(1, int(payload.get('upload_timeout_seconds', 1200)))}\n"
        f"assigned_timeout_seconds = {max(1, int(payload.get('assigned_timeout_seconds', 600)))}\n"
        f"stable_timeout_seconds = {max(1.0, float(payload.get('stable_timeout_seconds', 1800)))}\n"
        f"watch_extensions = [{ext_list}]\n"
        f"{render_engine_toml(payload.get('engine'))}"
        f"{_render_observer_roots(payload)}"
        f"{_render_chats(payload)}"
        f"{_render_drive_folders(payload)}"
        f"{_render_routes(payload)}"
    )


def _render_routes(payload: dict) -> str:
    """渲染目录路由；无效或无目标路由跳过，供主 TOML 渲染器拼接。"""
    raw = payload.get("routes") or []
    if not isinstance(raw, list) or not raw:
        return ""
    chunks: list[str] = ["\n# 目录路由：未命中不上传。topic_enabled 省略则跟随全局。\n"]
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
            chat_id = 0
        if platform == "telegram" and not dest_id and chat_id:
            dest_id = str(chat_id)
        if platform == "telegram" and chat_id == 0 and dest_id.lstrip("-").isdigit():
            chat_id = int(dest_id)
        auto_blocked = bool(item.get("auto_blocked", False))
        if not dest_id and not auto_blocked:
            continue
        if not dest_id and auto_blocked:
            dest_id = "blocked"
        name = str(item.get("name") or "")
        block = (
            "[[routes]]\n"
            f"name = {_toml_string(name)}\n"
            f"path = {_toml_string(str(_resolve_observer_path(path_text)))}\n"
            f"platform = {_toml_string(platform)}\n"
            f"dest_id = {_toml_string(dest_id)}\n"
            f"chat_id = {chat_id}\n"
        )
        topic_mode = item.get("topic_mode", None)
        if topic_mode not in {"off", "auto", "fixed"}:
            if item.get("topic_enabled") is True:
                topic_mode = "auto"
            elif item.get("topic_enabled") is False:
                topic_mode = "off"
        if topic_mode in {"off", "auto", "fixed"}:
            block += f"topic_mode = {_toml_string(str(topic_mode))}\n"
        topic_id = item.get("topic_id", None)
        if topic_mode == "fixed" and topic_id:
            block += f"topic_id = {int(topic_id)}\n"
        if "caption_template" in item and item.get("caption_template") is not None:
            block += f"caption_template = {_toml_string(str(item.get('caption_template') or '')[:2000])}\n"
        preview = item.get("preview", None)
        if preview:
            block += f"preview = {_toml_string(str(preview))}\n"
        grid_layout = item.get("grid_layout", None)
        if grid_layout:
            block += f"grid_layout = {_toml_string(str(grid_layout))}\n"
        enabled = item.get("enabled", True)
        if enabled is False:
            block += "enabled = false\n"
        if auto_blocked:
            block += "auto_blocked = true\n"
        settle_delay = _as_settle_delay(item.get("settle_delay_seconds", 0))
        if settle_delay > 0:
            block += f"settle_delay_seconds = {settle_delay}\n"
        chunks.append(block)
    if len(chunks) == 1:
        return ""
    return "".join(chunks)


def _render_observer_roots(payload: dict) -> str:
    """渲染带独立启停状态的物理根目录列表。若仅提供旧 observer_paths 则自动转为 roots 渲染。"""
    raw = payload.get("observer_roots")
    if not isinstance(raw, list) or not raw:
        legacy = payload.get("observer_paths") or payload.get("observer_path") or []
        if isinstance(legacy, str):
            legacy = [legacy]
        if isinstance(legacy, (list, tuple)) and legacy:
            raw = [{"path": str(p), "enabled": True} for p in legacy if str(p).strip()]
        else:
            return ""
    chunks: list[str] = ["\n# 物理监听根目录（支持独立开启/暂停）。\n"]
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path_text = str(item.get("path") or "").strip()
        if not path_text:
            continue
        resolved_str = str(_resolve_observer_path(path_text))
        if resolved_str in seen:
            continue
        seen.add(resolved_str)
        enabled = item.get("enabled", True)
        block = (
            "[[observer_roots]]\n"
            f"path = {_toml_string(resolved_str)}\n"
            f"enabled = {'true' if enabled is not False else 'false'}\n"
        )
        chunks.append(block)
    if len(chunks) == 1:
        return ""
    return "".join(chunks)


def _render_chats(payload: dict) -> str:
    """渲染群组别名表，按 chat_id 去重后输出 TOML 数组块。"""
    raw = payload.get("chats") or []
    if not isinstance(raw, list) or not raw:
        return ""
    chunks: list[str] = ["\n# 群/频道自定义名，空 alias 表示用 Telegram 官方标题。\n"]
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
        alias = str(item.get("alias") or "").strip()
        title = str(item.get("title") or "").strip()
        seen.add(chat_id)
        block = (
            "[[chats]]\n"
            f"chat_id = {chat_id}\n"
            f"alias = {_toml_string(alias)}\n"
        )
        if title:
            block += f"title = {_toml_string(title)}\n"
        chunks.append(block)
    if len(chunks) == 1:
        return ""
    return "".join(chunks)


def _render_drive_folders(payload: dict) -> str:
    raw = payload.get("drive_folders") or []
    if not isinstance(raw, list) or not raw:
        return ""
    chunks = ["\n# Google Drive 文件夹。\n"]
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        folder_id = str(item.get("folder_id") or "").strip()
        if not folder_id or folder_id in seen:
            continue
        seen.add(folder_id)
        chunks.append(
            "[[drive_folders]]\n"
            f"name = {_toml_string(str(item.get('name') or '').strip())}\n"
            f"folder_id = {_toml_string(folder_id)}\n"
        )
    if len(chunks) == 1:
        return ""
    return "".join(chunks)
