"""上传引擎调优参数单表注册（Schema-Driven）。

所有参数默认值、安全边界、TOML 序列化、Web 控制台说明均源于此表，
避免在 settings_hub / API / 前端 / Go 之间重复硬编码。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EngineParamSpec:
    key: str
    kind: str  # "int" | "select"
    default: int | str
    group: str
    group_label: str
    label: str
    description: str
    unit: str = ""
    min_value: int | None = None
    max_value: int | None = None
    options: tuple[dict[str, str], ...] = ()
    warning: str = ""

    def to_schema_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "default": self.default,
            "group": self.group,
            "group_label": self.group_label,
            "label": self.label,
            "description": self.description,
            "unit": self.unit,
            "min": self.min_value,
            "max": self.max_value,
            "options": list(self.options),
            "warning": self.warning,
        }


ENGINE_PARAM_SPECS: tuple[EngineParamSpec, ...] = (
    EngineParamSpec(
        key="upload_engine",
        kind="select",
        default="go",
        group="engine",
        group_label="引擎与并发",
        label="默认上传引擎",
        description="控制大文件分片上传优先使用多核 Go 引擎还是纯 Python FastTelethon；保存后对新开始的任务立即生效。",
        options=(
            {"value": "go", "label": "Go 多核引擎（推荐）"},
            {"value": "python", "label": "Python FastTelethon"},
        ),
        warning="切换为 Python 会回退到单核加密发送，适合对比排查或应急兜底。",
    ),
    EngineParamSpec(
        key="fast_upload_workers",
        kind="int",
        default=6,
        min_value=1,
        max_value=8,
        unit="条",
        group="engine",
        group_label="引擎与并发",
        label="单文件并发连接数",
        description="单个视频上传时同时建立多少条 DC 发送协程/连接并行传 512KB 分片。配合外部多 Bot 使用时一般保持 4~6 即可。",
        warning="拉满到 8 可能略微提升单文件峰值，但也更容易在同时传多个文件时触发 FloodWait。",
    ),
    EngineParamSpec(
        key="go_big_file_threshold_mb",
        kind="int",
        default=10,
        min_value=10,
        max_value=200,
        unit="MB",
        group="engine",
        group_label="引擎与并发",
        label="Go 引擎接管体积阈值",
        description="大于此体积的视频才交给 Go 引擎上传；小于等于该体积的小文件继续走 Python（无需多核开销）。",
        warning="Telegram InputFileBig 协议要求最低 10 MB，因此最小值为 10。",
    ),
    EngineParamSpec(
        key="go_initial_part_interval_ms",
        kind="int",
        default=32,
        min_value=0,
        max_value=100,
        unit="ms",
        group="pacer",
        group_label="Go 限流与加速曲线",
        label="限流起步发包间隔",
        description="每次触发短 FloodWait 后，账号限流器重置的初始分片发送间隔。512KB / 32ms ≈ 16 MB/s；设得越小起步越猛。",
        warning="设为 0~15ms 起步极快，但若短时间内多文件并发，更容易连续撞上 Telegram FloodWait。",
    ),
    EngineParamSpec(
        key="go_min_part_interval_ms",
        kind="int",
        default=15,
        min_value=0,
        max_value=50,
        unit="ms",
        group="pacer",
        group_label="Go 限流与加速曲线",
        label="全速解锁阈值",
        description="每成功上传一个文件，发包间隔会自动减少 2ms；当间隔降到此阈值以下并再次成功时，限流器清零并恢复全速无间隔发送。",
    ),
    EngineParamSpec(
        key="go_max_part_interval_ms",
        kind="int",
        default=250,
        min_value=50,
        max_value=1000,
        unit="ms",
        group="pacer",
        group_label="Go 限流与加速曲线",
        label="退避封顶间隔",
        description="连续多次遇到 FloodWait 时，发包间隔每次翻倍退避，但不会慢过这个上限（250ms ≈ 2 MB/s）。",
    ),
    EngineParamSpec(
        key="go_inline_flood_max_seconds",
        kind="int",
        default=15,
        min_value=0,
        max_value=60,
        unit="秒",
        group="pacer",
        group_label="Go 限流与加速曲线",
        label="内联短 FloodWait 上限",
        description="遇到不超过此秒数的 FloodWait 时，Go 会在当前上传流程中原地睡完并继续，不中断已建立的连接；超过则保存断点交回 Python 调度休眠。",
    ),
    EngineParamSpec(
        key="go_inline_flood_max_events",
        kind="int",
        default=20,
        min_value=1,
        max_value=50,
        unit="次",
        group="pacer",
        group_label="Go 限流与加速曲线",
        label="单文件内联等待次数上限",
        description="单个文件上传期间最多允许 Go 原地消化多少次短 FloodWait；超过此次数后保存已完成分片并计为 1 次 Go 失败。",
    ),
    EngineParamSpec(
        key="go_upload_attempts",
        kind="int",
        default=3,
        min_value=1,
        max_value=5,
        unit="次",
        group="retry",
        group_label="3+3 容错与断点",
        label="Go 阶段最大尝试次数",
        description="同一文件优先由 Go 引擎尝试上传，连续失败（或超内联 FloodWait 次数）达到该次数后，保留断点自动交棒给 Python。",
    ),
    EngineParamSpec(
        key="py_upload_attempts",
        kind="int",
        default=3,
        min_value=1,
        max_value=5,
        unit="次",
        group="retry",
        group_label="3+3 容错与断点",
        label="Python 兜底重试次数",
        description="Go 阶段耗尽后由 Python FastTelethon 携带已完成分片继续重试的次数；仍全部失败则标为 failed 等待手动重试。",
    ),
)

_SPEC_BY_KEY = {spec.key: spec for spec in ENGINE_PARAM_SPECS}


def default_engine_tuning() -> dict[str, Any]:
    return {spec.key: spec.default for spec in ENGINE_PARAM_SPECS}


def engine_schema_list() -> list[dict[str, Any]]:
    return [spec.to_schema_dict() for spec in ENGINE_PARAM_SPECS]


def normalize_engine_tuning(raw: object) -> dict[str, Any]:
    """将任意载荷规整为合法的引擎调优参数字典，越界自动钳制，缺失填默认值。"""
    source = raw if isinstance(raw, dict) else {}
    result: dict[str, Any] = {}
    for spec in ENGINE_PARAM_SPECS:
        value = source.get(spec.key, spec.default)
        if spec.kind == "select":
            allowed = {opt["value"] for opt in spec.options}
            text = str(value or spec.default).strip().lower()
            result[spec.key] = text if text in allowed else spec.default
            continue
        try:
            num = int(value)
        except (TypeError, ValueError):
            num = int(spec.default)
        if spec.min_value is not None:
            num = max(spec.min_value, num)
        if spec.max_value is not None:
            num = min(spec.max_value, num)
        result[spec.key] = num
    return result


def render_engine_toml(raw: object) -> str:
    """渲染 upload.toml 的 [engine] 段。"""
    cfg = normalize_engine_tuning(raw)
    lines = ["\n[engine]"]
    for spec in ENGINE_PARAM_SPECS:
        val = cfg[spec.key]
        if isinstance(val, str):
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{spec.key} = "{escaped}"')
        else:
            lines.append(f"{spec.key} = {val}")
    return "\n".join(lines) + "\n"
