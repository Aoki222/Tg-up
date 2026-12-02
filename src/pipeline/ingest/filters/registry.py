"""临时文件过滤器注册中心（提供 O(1) 预分流与按需匹配）。"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .base import FilterResult, TransientFilter
from .generic import GENERIC_SUFFIX_MAP
from .youtube import YouTubeFilter


# 末尾已是正式后缀、中间仍带着这些标记的，也是还没写完的文件，例如 file.tmp.ts。
_INNER_TRANSIENT_SUFFIXES = frozenset({".tmp", ".part", ".temp"})


def _hidden_check_parts(
    file_path: Path, relative_to: Path | Sequence[Path] | None
) -> tuple[str, ...]:
    """隐藏目录检查只看监听根/路由之下的部分，不看根上面的祖先目录。"""
    if relative_to is None:
        return file_path.parts
    if isinstance(relative_to, Path):
        roots: tuple[Path, ...] = (relative_to,)
    else:
        roots = tuple(relative_to)
    try:
        resolved = file_path.resolve()
    except OSError:
        resolved = file_path
    best: tuple[str, ...] | None = None
    best_depth = -1
    for root in roots:
        try:
            root_resolved = root.resolve()
            if resolved.is_relative_to(root_resolved) and len(root_resolved.parts) > best_depth:
                best_depth = len(root_resolved.parts)
                best = resolved.relative_to(root_resolved).parts
        except (OSError, ValueError):
            continue
    if best is not None:
        return best
    if file_path.is_absolute():
        return (file_path.name,)
    return file_path.parts


class FilterRegistry:
    def __init__(self) -> None:
        # 1. 静态后缀哈希表 (O(1))
        self._suffix_map = dict(GENERIC_SUFFIX_MAP)

        # 2. 动态来源平台 Filter 列表（未来有 B站、TikTok 等可直接添加）
        self._platform_filters: list[TransientFilter] = [
            YouTubeFilter(),
        ]

    def register_filter(self, flt: TransientFilter) -> None:
        """方便后续扩展动态注册新来源平台。"""
        self._platform_filters.append(flt)

    def check(
        self, file_path: Path, *, relative_to: Path | Sequence[Path] | None = None
    ) -> FilterResult:
        name = file_path.name
        suffix = file_path.suffix.lower()

        # Step 1: 隐藏文件与隐藏目录中的临时文件（如 .metube/... 或 ._xxx，排除当前路径符 '.' 和 '..'）
        # 只检查监听根之下的部分，根自身及其祖先目录带点不算。
        if any(
            part.startswith(".") and part not in {".", ".."}
            for part in _hidden_check_parts(file_path, relative_to)
        ):
            return FilterResult(
                is_transient=True,
                source_platform="generic",
                reason="隐藏目录或系统临时文件",
            )

        # Step 2: O(1) 秒级拦截已知临时后缀（无需遍历、无需正则）
        if suffix in self._suffix_map:
            source, reason = self._suffix_map[suffix]
            return FilterResult(
                is_transient=True,
                source_platform=source,
                reason=reason,
            )

        # Step 3: Fast-Path 预筛选（针对 .mp4, .webm 等文件）
        # 只有文件名中包含某个 Filter 声明的 fast_keywords，才会进入正则深检
        for flt in self._platform_filters:
            if any(kw in name for kw in flt.fast_keywords):
                res = flt.check(file_path)
                if res is not None and res.is_transient:
                    return res

        # Step 4: 中间后缀。file.tmp.ts 的最终后缀是 .ts，上面的表看不住。
        # 放在平台过滤器之后，让 .temp.mp4 仍由 YouTube 过滤器解释。
        for part in file_path.suffixes:
            nested = part.lower()
            if nested in _INNER_TRANSIENT_SUFFIXES:
                source, reason = self._suffix_map[nested]
                return FilterResult(
                    is_transient=True,
                    source_platform=source,
                    reason=reason,
                )

        # 完全正常的文件，直接放行
        return FilterResult(is_transient=False)


# 全局单例
_default_registry = FilterRegistry()


def check_transient_file(
    file_path: Path, *, relative_to: Path | Sequence[Path] | None = None
) -> FilterResult:
    """对外的统一入口，返回包含拦截原因的详细结果。"""
    return _default_registry.check(file_path, relative_to=relative_to)


def is_transient_file(
    file_path: Path, *, relative_to: Path | Sequence[Path] | None = None
) -> bool:
    """快捷布尔判断。"""
    return _default_registry.check(file_path, relative_to=relative_to).is_transient
