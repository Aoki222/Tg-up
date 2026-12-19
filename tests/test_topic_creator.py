import asyncio
from pathlib import Path
from types import SimpleNamespace

from src.database.connection import pool_is_open
from src.utils.topic_creactor import TopicCreator, TopicSessionUnavailable


class FakeTopicRepo:
    def __init__(self):
        self.topics: dict[tuple[int, str], int] = {}

    async def get_chat_topic(self, chat_id: int, topic_path: str) -> int | None:
        return self.topics.get((chat_id, topic_path))

    async def save_chat_topic(self, chat_id: int, topic_id: int, topic_path: str) -> None:
        self.topics[(chat_id, topic_path)] = topic_id


class BlockingClient:
    def __init__(self):
        self.in_flight = 0
        self.max_in_flight = 0
        self.creates = 0
        self.release = asyncio.Event()

    async def __call__(self, _request):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await self.release.wait()
            self.creates += 1
            return SimpleNamespace(updates=[SimpleNamespace(message=SimpleNamespace(id=self.creates))])
        finally:
            self.in_flight -= 1


async def test_existing_topic_skips_telegram(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder = tmp_path / "show"
    folder.mkdir()
    repo.topics[(-100, str(folder.resolve()))] = 42
    calls = {"n": 0}

    class Boom:
        async def __call__(self, _request):
            calls["n"] += 1
            raise AssertionError("should not create")

    creator = TopicCreator(lambda: Boom(), repo)
    topic_id = await creator.get_or_create_topic(str(folder), "show", -100)
    assert topic_id == 42
    assert calls["n"] == 0


async def test_same_folder_creates_once(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder = tmp_path / "same"
    folder.mkdir()
    client = BlockingClient()
    creator = TopicCreator(lambda: client, repo)
    first = asyncio.create_task(creator.get_or_create_topic(str(folder), "same", -100))
    second = asyncio.create_task(creator.get_or_create_topic(str(folder), "same", -100))
    for _ in range(50):
        if client.max_in_flight == 1 and client.in_flight == 1:
            break
        await asyncio.sleep(0.01)
    assert client.max_in_flight == 1
    client.release.set()
    ids = await asyncio.gather(first, second)
    assert ids == [1, 1]
    assert client.creates == 1
    assert pool_is_open() is False


async def test_different_folders_create_in_parallel(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder_a = tmp_path / "a"
    folder_b = tmp_path / "b"
    folder_a.mkdir()
    folder_b.mkdir()
    client = BlockingClient()
    creator = TopicCreator(lambda: client, repo)
    first = asyncio.create_task(creator.get_or_create_topic(str(folder_a), "a", -100))
    second = asyncio.create_task(creator.get_or_create_topic(str(folder_b), "b", -100))
    for _ in range(50):
        if client.max_in_flight == 2:
            break
        await asyncio.sleep(0.01)
    assert client.max_in_flight == 2
    client.release.set()
    ids = await asyncio.gather(first, second)
    assert sorted(ids) == [1, 2]
    assert client.creates == 2


async def test_waits_until_session_connects(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder = tmp_path / "late"
    folder.mkdir()
    client = BlockingClient()
    client.release.set()
    holder: dict[str, object | None] = {"client": None}

    async def connect_later() -> None:
        await asyncio.sleep(0.05)
        holder["client"] = client

    creator = TopicCreator(lambda: holder["client"], repo, client_wait_seconds=2)
    connecting = asyncio.create_task(connect_later())
    topic_id = await creator.get_or_create_topic(str(folder), "late", -100)
    await connecting
    assert topic_id == 1
    assert client.creates == 1


class NamedTopicClient:
    def __init__(self, topics: list[tuple[int, str]]):
        self.topics = topics
        self.creates = 0

    async def get_entity(self, _chat_id):
        return SimpleNamespace(forum=True)

    async def __call__(self, request):
        name = type(request).__name__
        if name == "GetForumTopicsRequest":
            topics = [
                SimpleNamespace(id=topic_id, title=title)
                for topic_id, title in self.topics
            ]
            return SimpleNamespace(topics=topics, messages=[], count=len(topics))
        if name == "CreateForumTopicRequest":
            self.creates += 1
            return SimpleNamespace(updates=[SimpleNamespace(message=SimpleNamespace(id=900))])
        raise AssertionError(name)


async def test_reuses_existing_topic_with_the_same_name(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder = tmp_path / "show"
    folder.mkdir()
    client = NamedTopicClient([(40, "other"), (12, "show"), (30, "show")])
    creator = TopicCreator(lambda: client, repo)
    topic_id = await creator.get_or_create_topic(str(folder), " show ", -100)
    assert topic_id == 12
    assert client.creates == 0
    assert repo.topics[(-100, str(folder.resolve()))] == 12


async def test_creates_when_no_topic_has_that_name(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder = tmp_path / "fresh"
    folder.mkdir()
    client = NamedTopicClient([(3, "other")])
    creator = TopicCreator(lambda: client, repo)
    topic_id = await creator.get_or_create_topic(str(folder), "fresh", -100)
    assert topic_id == 900
    assert client.creates == 1


async def test_missing_session_raises_without_creating(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder = tmp_path / "empty"
    folder.mkdir()
    creator = TopicCreator(lambda: None, repo, client_wait_seconds=0)
    try:
        await creator.get_or_create_topic(str(folder), "empty", -100)
    except TopicSessionUnavailable:
        pass
    else:
        raise AssertionError("expected TopicSessionUnavailable")
    assert repo.topics == {}


async def test_uses_user_client_to_fetch_topics_instead_of_bot(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder = tmp_path / "WonderFeetWoman"
    folder.mkdir()

    class BotOnlyClient:
        def __init__(self):
            self.creates = 0
            self.fetches = 0

        async def get_entity(self, _chat_id):
            return SimpleNamespace(forum=True)

        async def __call__(self, request):
            name = type(request).__name__
            if name == "GetForumTopicsRequest":
                self.fetches += 1
                raise AssertionError("bot should not call GetForumTopicsRequest")
            if name == "CreateForumTopicRequest":
                self.creates += 1
                return SimpleNamespace(updates=[SimpleNamespace(message=SimpleNamespace(id=999))])
            raise AssertionError(name)

    bot_client = BotOnlyClient()
    user_client = NamedTopicClient([(88, "wonderfeetwoman")])

    async def get_user():
        return "user_1", user_client, ""

    creator = TopicCreator(lambda: bot_client, repo, get_user_client=get_user)
    topic_id = await creator.get_or_create_topic(str(folder), "WonderFeetWoman", -100123)
    assert topic_id == 88
    assert bot_client.fetches == 0
    assert bot_client.creates == 0
    assert repo.topics[(-100123, str(folder.resolve()))] == 88


async def test_refresh_cooldown_prevents_repeated_forum_fetches(tmp_path: Path) -> None:
    repo = FakeTopicRepo()
    folder_a = tmp_path / "alpha"
    folder_b = tmp_path / "beta"
    folder_a.mkdir()
    folder_b.mkdir()

    fetch_count = {"n": 0}

    class CountingUserClient(NamedTopicClient):
        async def __call__(self, request):
            if type(request).__name__ == "GetForumTopicsRequest":
                fetch_count["n"] += 1
            return await super().__call__(request)

    user_client = CountingUserClient([(10, "existing")])

    async def get_user():
        return "user_1", user_client, ""

    creator = TopicCreator(
        lambda: user_client,
        repo,
        get_user_client=get_user,
        refresh_cooldown_seconds=60.0,
    )
    await creator.get_or_create_topic(str(folder_a), "alpha", -100123)
    await creator.get_or_create_topic(str(folder_b), "beta", -100123)
    assert fetch_count["n"] == 1
    assert user_client.creates == 2

