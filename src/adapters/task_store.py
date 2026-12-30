"""upload_tasks / upload_slices 的统一写入口。

外部调用方与测试仍只依赖 `TaskRepository`；内部按查询、生命周期、切片职责拆分为 Mixin。
"""

from __future__ import annotations

from ..config import get_node_id
from .task_lifecycle import TaskLifecycleMixin, _bot_limit, _requeue_ids
from .task_queries import TaskQueriesMixin, _local_today_utc_bounds, _same_fingerprint
from .task_slices import TaskSlicesMixin

__all__ = [
    "TaskRepository",
    "_bot_limit",
    "_local_today_utc_bounds",
    "_requeue_ids",
    "_same_fingerprint",
]


class TaskRepository(TaskQueriesMixin, TaskLifecycleMixin, TaskSlicesMixin):
    """upload_tasks 持久化（支持多 VPS 按 node_id 隔离任务，看板可按节点或全集群查看）。"""

    def __init__(self, node_id: str | None = None) -> None:
        self._explicit_node_id = (node_id or "").strip() or None

    def _node_id(self) -> str:
        return self._explicit_node_id or get_node_id()

    def _resolve_filter_node(self, node_id: str | None) -> str | None:
        """node_id=None 默认只看本机；node_id='all' 查看全集群；其余看指定节点。"""
        if not isinstance(node_id, str):
            return self._node_id()
        cleaned = node_id.strip()
        if cleaned.lower() == "all":
            return None
        return cleaned or self._node_id()
