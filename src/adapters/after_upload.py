"""上传成功后的本地收尾。

行为来自 task.policy.after_success（入库快照），不是此刻的 upload.toml。
keep：不动文件。delete：删视频和封面。move_to_archive：按相对监听目录挪到 uploaded/。
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from ..domain.settings_hub import SettingsHub
from ..domain.task import AfterSuccess, Task
from ..logger import get_logger
from ..utils.video_preview import resolve_thumb_path

logger = get_logger(__name__)


class ConfigurableAfterUpload:
    """归档目录用当前 SettingsHub（路径可能热更新）；删不删文件看 task.policy。"""

    def __init__(self, settings_hub: SettingsHub):
        self.settings_hub = settings_hub

    async def handle(self, task: Task) -> None:
        raw_video = (task.artifacts.video_path or "").strip()
        if not raw_video:
            return
        # 用入库时拍下的策略，避免热更新改到一半的任务
        action = task.policy.after_success
        video_path = Path(raw_video)
        page_path = Path(task.artifacts.page_path) if task.artifacts.page_path else None
        settings = self.settings_hub.get()
        page_dir = settings.page_dir
        thumb_path = resolve_thumb_path(video_path, page_dir=page_dir, task_id=task.id)

        if action is AfterSuccess.KEEP:
            await asyncio.to_thread(_cleanup_previews, page_path, thumb_path, page_dir)
            return
        if action is AfterSuccess.DELETE:
            await asyncio.to_thread(_delete_files, video_path, page_path, thumb_path)
            logger.info("已按配置删除本地文件: %s", task.file_path)
            return
        if action is AfterSuccess.MOVE_TO_ARCHIVE:
            await asyncio.to_thread(
                _move_video_and_cleanup,
                video_path,
                page_path,
                thumb_path,
                settings.observer_paths,
                settings.archive_dir,
                page_dir,
            )
            logger.info("已按配置归档: %s -> %s", task.file_path, settings.archive_dir)


def _is_inside(path: Path, directory: Path) -> bool:
    try:
        return path.resolve().is_relative_to(directory.resolve())
    except (OSError, ValueError):
        return False


def _cleanup_previews(page_path: Path | None, thumb_path: Path, page_dir: Path) -> None:
    thumb_path.unlink(missing_ok=True)
    if page_path is not None and _is_inside(page_path, page_dir):
        page_path.unlink(missing_ok=True)


def _delete_files(video_path: Path, page_path: Path | None, thumb_path: Path) -> None:
    video_path.unlink(missing_ok=True)
    thumb_path.unlink(missing_ok=True)
    if page_path is not None:
        page_path.unlink(missing_ok=True)


def _unique_destination(destination: Path) -> Path:
    if not destination.exists():
        return destination
    stem = destination.stem
    suffix = destination.suffix
    index = 1
    while True:
        candidate = destination.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def _move_video_and_cleanup(
    video_path: Path,
    page_path: Path | None,
    thumb_path: Path,
    observer_paths: tuple[Path, ...],
    archive_dir: Path,
    page_dir: Path,
) -> None:
    if video_path.exists():
        destination = _unique_destination(_archive_destination(video_path, observer_paths, archive_dir))
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(video_path), str(destination))
    _cleanup_previews(page_path, thumb_path, page_dir)


def _archive_destination(source: Path, observer_paths: tuple[Path, ...], archive_dir: Path) -> Path:
    """尽量保留 download/a/b.mp4 → uploaded/a/b.mp4；对不上任一监听根则只保留文件名。"""
    resolved = source.resolve()
    for root in observer_paths:
        try:
            relative = resolved.relative_to(root.resolve())
            return archive_dir / relative
        except ValueError:
            continue
    return archive_dir / source.name
