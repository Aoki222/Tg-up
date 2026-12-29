"""多 VPS 共享 PostgreSQL 核心能力测试：
1. node_id 任务严格隔离 + 全集群汇总查询；
2. 跨节点并发建话题 pg_advisory_xact_lock 防重复；
3. shared_settings 策略热同步；
4. 老版 SQLite app.db 只读幂等迁移。
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from src.adapters.db.shared_settings import (
    bootstrap_shared_settings,
    push_hub_to_pg,
    sync_hub_from_pg_if_newer,
)
from src.adapters.task_store import TaskRepository
from src.database.connection import close_pool, open_pool
from src.database.init import init_db, list_registered_nodes, register_node_heartbeat
from src.database.migration import import_legacy_sqlite_to_pg
from src.domain.settings_hub import SettingsHub, ensure_upload_config
from src.utils.topic_creactor import TopicCreator


async def test_multi_node_task_isolation_and_global_board() -> None:
    await init_db(auto_import_legacy=False)
    try:
        await register_node_heartbeat("jp-tokyo", "东京节点")
        await register_node_heartbeat("us-rn", "美西主力")
        nodes = await list_registered_nodes()
        assert {n["node_id"] for n in nodes} == {"jp-tokyo", "us-rn"}

        repo_jp = TaskRepository(node_id="jp-tokyo")
        repo_us = TaskRepository(node_id="us-rn")

        # 两台 VPS 容器内出现相同路径 /app/download/Demo/ep1.mp4，互不阻断
        same_path = "/app/download/Demo/ep1.mp4"
        jp_id = await repo_jp.add_task(same_path, "ep1.mp4", 100, "Demo", -1001)
        assert await repo_us.find_active_by_file_path(same_path) is None
        us_id = await repo_us.add_task(same_path, "ep1.mp4", 100, "Demo", -1001)
        assert jp_id != us_id

        # 各自只捞自己 node_id 的 pending，且不能跨机抢单
        jp_pending = await repo_jp.fetch_pending_tasks(10)
        us_pending = await repo_us.fetch_pending_tasks(10)
        assert [r["id"] for r in jp_pending] == [jp_id]
        assert [r["id"] for r in us_pending] == [us_id]
        assert await repo_us.claim_task(jp_id, "us-bot") is None

        # US 认领并开始上传后，JP 重启对账不会误伤 US 的在途任务
        token = await repo_us.claim_task(us_id, "us-bot")
        assert token is not None
        assert await repo_us.mark_task_uploading(us_id, token) is True
        assert await repo_jp.reconcile_stale_tasks() == 0
        us_row = await repo_us.get_task_by_id(us_id)
        assert us_row is not None and us_row["status"] == "uploading"

        # 看板汇总查询（node_id='all'）能同时看到两台 VPS
        all_board = await repo_us.list_board_tasks(node_id="all")
        assert {r["id"] for r in all_board} == {jp_id, us_id}
        all_counts = await repo_us.count_board_statuses(node_id="all")
        assert all_counts["pending"] == 1
        assert all_counts["uploading"] == 1
    finally:
        await close_pool()


async def test_concurrent_topic_creation_deduped_by_pg_advisory_lock(tmp_path: Path) -> None:
    await init_db(auto_import_legacy=False)
    try:
        from telethon.tl.functions.messages import CreateForumTopicRequest

        calls = {"create": 0}

        class FakeClient:
            async def get_entity(self, _chat_id):
                return SimpleNamespace(forum=True)

            async def __call__(self, request):
                if isinstance(request, CreateForumTopicRequest):
                    calls["create"] += 1
                    await asyncio.sleep(0.15)
                    return SimpleNamespace(updates=[SimpleNamespace(id=888)])
                return SimpleNamespace(topics=[])

        fake = FakeClient()
        # 两个独立的 TopicCreator 模拟两台不同 VPS（没有共享内存锁，仅靠 PG 咨询锁互斥）
        creator_jp = TopicCreator(lambda: fake, TaskRepository(node_id="jp-tokyo"))
        creator_us = TopicCreator(lambda: fake, TaskRepository(node_id="us-rn"))

        target_dir = str(tmp_path / "SharedAuthor")
        t1, t2 = await asyncio.gather(
            creator_jp.get_or_create_topic(target_dir, "SharedAuthor", -100777),
            creator_us.get_or_create_topic(target_dir, "SharedAuthor", -100777),
        )
        assert t1 == 888
        assert t2 == 888
        assert calls["create"] == 1
    finally:
        await close_pool()


async def test_shared_settings_hot_sync_across_nodes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TARGET_CHAT_ID", "-100123456")
    await init_db(auto_import_legacy=False)
    try:
        import shutil
        from src.config import PROJECT_DIR

        proj_a = tmp_path / "node_a"
        proj_b = tmp_path / "node_b"
        (proj_a / "data").mkdir(parents=True)
        (proj_b / "data").mkdir(parents=True)
        shutil.copy(PROJECT_DIR / "upload.toml.example", proj_a / "upload.toml.example")
        shutil.copy(PROJECT_DIR / "upload.toml.example", proj_b / "upload.toml.example")

        hub_a = SettingsHub(ensure_upload_config(proj_a), proj_a)
        hub_b = SettingsHub(ensure_upload_config(proj_b), proj_b)

        await bootstrap_shared_settings(hub_a, "node-a")
        await bootstrap_shared_settings(hub_b, "node-b")

        # 节点 A 修改全局策略并推送到 PG
        payload = hub_a.public_dict()
        payload["chat_id"] = -100555666
        payload["after_success"] = "delete"
        hub_a.save_from_payload(payload)
        rev = await push_hub_to_pg(hub_a, "node-a")
        assert rev is not None and rev >= 2

        # 节点 B 自动检测到 PG revision 变新并热加载生效
        changed = await sync_hub_from_pg_if_newer(hub_b)
        assert changed is True
        assert hub_b.get().chat_id == -100555666
        assert hub_b.get().after_success.value == "delete"
    finally:
        await close_pool()


async def test_legacy_sqlite_readonly_import_is_idempotent(tmp_path: Path) -> None:
    await init_db(auto_import_legacy=False)
    legacy = tmp_path / "app.db"
    with sqlite3.connect(legacy) as conn:
        conn.execute(
            """CREATE TABLE chat_topic (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                topic_id INTEGER NOT NULL,
                topic_path TEXT NOT NULL,
                UNIQUE(chat_id, topic_path)
            )"""
        )
        conn.execute(
            "INSERT INTO chat_topic (chat_id, topic_id, topic_path) VALUES (-1001, 42, '/app/download/A')"
        )
    try:
        s1 = await import_legacy_sqlite_to_pg(legacy, default_node_id="main-vps")
        assert s1["chat_topic_imported"] == 1
        s2 = await import_legacy_sqlite_to_pg(legacy, default_node_id="main-vps")
        assert s2["chat_topic_imported"] == 0
        repo = TaskRepository(node_id="main-vps")
        assert await repo.get_chat_topic(-1001, "/app/download/A") == 42
    finally:
        await close_pool()


async def test_nodes_and_tasks_api_endpoints_support_node_filter() -> None:
    import json
    from src.adapters.admin_auth import ensure_initial_admin, issue_session
    from src.adapters.progress import ProgressHub
    from src.api.app import create_api
    from src.database.connection import get_db

    await init_db(auto_import_legacy=False)
    try:
        await ensure_initial_admin()
        async with get_db() as db:
            await db.execute("UPDATE admin_users SET must_change_password = 0 WHERE id = 1")
            await db.commit()
        fake_req = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
        sid = await issue_session("admin", fake_req)

        await register_node_heartbeat("jp-tokyo", "东京节点")
        await register_node_heartbeat("us-rn", "美西主力")

        repo_jp = TaskRepository(node_id="jp-tokyo")
        repo_us = TaskRepository(node_id="us-rn")
        jp_id = await repo_jp.add_task("/app/download/jp.mp4", "jp.mp4", 123, "A", -1001)
        us_id = await repo_us.add_task("/app/download/us.mp4", "us.mp4", 456, "B", -1001)

        app = create_api(ProgressHub(), task_repository=repo_us)

        async def get_json(path: str, query: bytes = b"") -> tuple[int, dict]:
            body = bytearray()
            status = {"code": 500}

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                if msg["type"] == "http.response.start":
                    status["code"] = msg["status"]
                elif msg["type"] == "http.response.body":
                    body.extend(msg.get("body") or b"")

            await app(
                {
                    "type": "http",
                    "asgi": {"spec_version": "2.3", "version": "3.0"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": query,
                    "headers": [(b"cookie", f"tgup_sid={sid}".encode())],
                    "client": ("127.0.0.1", 12345),
                    "server": ("test", 80),
                },
                receive,
                send,
            )
            return status["code"], json.loads(body.decode("utf-8"))

        code, nodes_resp = await get_json("/api/nodes")
        assert code == 200
        assert {n["node_id"] for n in nodes_resp["nodes"]} == {"jp-tokyo", "us-rn"}

        # 默认仅看本节点 (us-rn)
        code, local_tasks = await get_json("/api/tasks")
        assert code == 200
        assert [item["id"] for item in local_tasks["items"]] == [us_id]
        assert local_tasks["items"][0]["node_id"] == "us-rn"

        # ?node_id=all 查看全集群
        code, all_tasks = await get_json("/api/tasks", b"node_id=all")
        assert code == 200
        assert {item["id"] for item in all_tasks["items"]} == {jp_id, us_id}
        assert {item["node_id"] for item in all_tasks["items"]} == {"jp-tokyo", "us-rn"}

        # ?node_id=jp-tokyo 精准查看单节点
        code, jp_tasks = await get_json("/api/tasks", b"node_id=jp-tokyo")
        assert code == 200
        assert [item["id"] for item in jp_tasks["items"]] == [jp_id]
    finally:
        await close_pool()
