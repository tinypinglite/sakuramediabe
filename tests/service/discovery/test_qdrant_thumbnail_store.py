import pytest
from qdrant_client import models
from qdrant_client.http.exceptions import ResponseHandlingException

from src.config.config import settings
from src.service.discovery import qdrant_base
from src.service.discovery.qdrant_movie_similarity_store import (
    QdrantMovieSimilarityStore,
)
from src.service.discovery.qdrant_plot_image_store import QdrantPlotImageStore
from src.service.discovery.qdrant_thumbnail_store import (
    QdrantThumbnailStore,
    ThumbnailVectorRecord,
)


class _ClearClient:
    def __init__(self) -> None:
        self.deleted = []
        self.closed = False

    def collection_exists(self, _collection_name: str) -> bool:
        return True

    def delete_collection(self, *, collection_name: str, timeout: int) -> None:
        self.deleted.append((collection_name, timeout))

    def close(self) -> None:
        self.closed = True


class _RetryClient:
    def __init__(self, *, fail: bool) -> None:
        self.fail = fail
        self.calls = 0
        self.closed = False

    def upsert(self, **_kwargs) -> None:
        self.calls += 1
        if self.fail:
            raise ResponseHandlingException(RuntimeError("connection reset"))

    def close(self) -> None:
        self.closed = True


class _PayloadIndexClient:
    def __init__(self) -> None:
        self.calls = []

    def collection_exists(self, _collection_name: str) -> bool:
        return True

    def create_payload_index(self, **kwargs) -> None:
        self.calls.append(kwargs)


def _record() -> ThumbnailVectorRecord:
    return ThumbnailVectorRecord(
        thumbnail_id=1, media_id=2, movie_id=3, offset_seconds=4, vector=[0.1, 0.2]
    )


def test_qdrant_client_disables_env_proxy_and_loads_models(monkeypatch):
    class _CapturingClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    qdrant_base.load_qdrant_module()
    monkeypatch.setattr(qdrant_base, "QdrantClient", _CapturingClient)
    monkeypatch.setattr(settings.qdrant, "enabled", True)
    monkeypatch.setattr(settings.image_search, "enabled", True)

    store = QdrantThumbnailStore(url="http://qdrant:6333", api_key="secret")
    client = store._conn.create_client(7)

    assert client.kwargs == {
        "url": "http://qdrant:6333",
        "api_key": "secret",
        "timeout": 7,
        "trust_env": False,
        "check_compatibility": False,
    }

    monkeypatch.setattr(qdrant_base, "models", None)
    qdrant_base.load_qdrant_module()
    assert qdrant_base.models is not None


def test_clear_uses_extended_timeout_for_real_qdrant_client(monkeypatch):
    store = QdrantThumbnailStore()
    client = _ClearClient()
    requested_timeouts = []
    monkeypatch.setattr(
        store._conn,
        "create_client",
        lambda timeout: (requested_timeouts.append(timeout), client)[1],
    )

    store.clear()

    assert requested_timeouts == [qdrant_base.CLEAR_TIMEOUT_SECONDS]
    assert client.deleted == [(store.collection_name, qdrant_base.CLEAR_TIMEOUT_SECONDS)]
    assert client.closed is True


@pytest.mark.parametrize("store_kind", ["thumbnail", "similarity"])
def test_upsert_retries_response_handling_failure_with_fresh_client(
    monkeypatch, store_kind
):
    store = (
        QdrantThumbnailStore()
        if store_kind == "thumbnail"
        else QdrantMovieSimilarityStore()
    )
    first_client = _RetryClient(fail=True)
    second_client = _RetryClient(fail=False)
    clients = iter((first_client, second_client))
    sleeps = []
    monkeypatch.setattr(store._conn, "create_client", lambda _timeout: next(clients))
    monkeypatch.setattr("src.service.discovery.qdrant_base.time.sleep", sleeps.append)

    if store_kind == "thumbnail":
        store.upsert_records([_record()])
    else:
        store.upsert_sparse_points("movie_metadata_similarity_v1_test", [(1, [2], [0.5])])

    assert first_client.calls == 1 and first_client.closed is True
    assert second_client.calls == 1
    assert sleeps == [3]


def test_upsert_reraises_after_response_handling_retries_are_exhausted(monkeypatch):
    store = QdrantThumbnailStore()
    clients = [
        _RetryClient(fail=True)
        for _ in range(len(qdrant_base.UPSERT_RETRY_DELAYS_SECONDS) + 1)
    ]
    client_iterator = iter(clients)
    sleeps = []
    monkeypatch.setattr(
        store._conn, "create_client", lambda _timeout: next(client_iterator)
    )
    monkeypatch.setattr("src.service.discovery.qdrant_base.time.sleep", sleeps.append)

    with pytest.raises(ResponseHandlingException):
        store.upsert_records([_record()])

    assert [client.calls for client in clients] == [1] * len(clients)
    assert all(client.closed for client in clients)
    assert sleeps == list(qdrant_base.UPSERT_RETRY_DELAYS_SECONDS)


@pytest.mark.parametrize(
    ("store_type", "expected_fields"),
    [
        (QdrantThumbnailStore, ("movie_id", "media_id")),
        (QdrantPlotImageStore, ("movie_id",)),
    ],
)
def test_scalar_indices_use_on_disk_exact_match_integer_schema(
    store_type, expected_fields
):
    client = _PayloadIndexClient()
    store = store_type(client=client)

    store.ensure_scalar_indices()

    assert [call["field_name"] for call in client.calls] == list(expected_fields)
    assert all(call["collection_name"] == store.collection_name for call in client.calls)
    assert all(call["wait"] is True for call in client.calls)
    assert [
        call["field_schema"].model_dump(mode="json", exclude_none=True)
        for call in client.calls
    ] == [
        {
            "type": models.IntegerIndexType.INTEGER.value,
            "lookup": True,
            "range": False,
            "on_disk": True,
        }
        for _ in expected_fields
    ]


def test_discard_client_waits_for_in_flight_borrow_before_closing(monkeypatch):
    store = QdrantThumbnailStore()
    first = _RetryClient(fail=False)
    second = _RetryClient(fail=False)
    clients = iter((first, second))
    monkeypatch.setattr(store._conn, "create_client", lambda _timeout: next(clients))

    with store._conn.borrow_client() as borrowed:
        assert borrowed is first
        store._conn.discard_client(first)
        # 并发读仍在途时不能立刻 close，新调用会拿到重建后的 client。
        assert first.closed is False
        assert store._conn.get_client() is second

    assert first.closed is True


def test_dense_vector_search_returns_empty_on_404_without_warning(monkeypatch):
    from qdrant_client.http.exceptions import UnexpectedResponse

    class _MissingCollectionClient:
        def query_points(self, **_kwargs):
            raise UnexpectedResponse(
                status_code=404,
                reason_phrase="Not Found",
                content=b"not found",
                headers={},
            )

    warnings: list[str] = []
    monkeypatch.setattr(
        qdrant_base.logger, "warning", lambda msg, *args: warnings.append(msg)
    )
    store = QdrantThumbnailStore(client=_MissingCollectionClient())

    assert store.search([0.1, 0.2], limit=5) == []
    assert warnings == []


def test_dense_store_bulk_indexing_mode_toggles_threshold():
    class _ToggleClient:
        def __init__(self) -> None:
            self.updates = []

        def collection_exists(self, _name: str) -> bool:
            return True

        def update_collection(self, **kwargs) -> None:
            self.updates.append(kwargs)

    client = _ToggleClient()
    store = QdrantThumbnailStore(client=client)

    store.set_bulk_indexing_mode(True)
    store.set_bulk_indexing_mode(False)

    assert [call["optimizers_config"].indexing_threshold for call in client.updates] == [
        0,
        QdrantThumbnailStore.INDEXING_THRESHOLD,
    ]


def test_recommendation_recompute_skips_when_catalog_signature_unchanged(test_db):
    from src.model import Actor, Movie, MovieActor
    from src.service.discovery import recommendation_service

    class _FakeSimilarityStore:
        COLLECTION_PREFIX = "movie_metadata_similarity_v1_"

        def __init__(self) -> None:
            self.active: str | None = None
            self.created: list[str] = []
            self.counts: dict[str, int] = {}

        def get_alias_target(self) -> str | None:
            return self.active

        def list_index_collections(self) -> list[str]:
            return list(self.created)

        def create_collection(self, name: str) -> None:
            self.created.append(name)
            self.counts[name] = 0

        def upsert_sparse_points(self, name: str, points) -> None:
            self.counts[name] += len(points)

        def count(self, name: str) -> int:
            return self.counts[name]

        def activate_collection(self, name: str) -> str | None:
            old = self.active
            self.active = name
            return old

        def delete_collection(self, name: str) -> None:
            if name in self.created:
                self.created.remove(name)

    movie = Movie.create(movie_number="SIM-001", title="sim")
    actor = Actor.create(name="actor-1", alias_name="")
    MovieActor.create(movie=movie, actor=actor)
    fake_store = _FakeSimilarityStore()

    first = recommendation_service.recompute_all(store=fake_store)
    assert first["indexed_movies"] == 1
    assert len(fake_store.created) == 1

    # 片库特征未变时再次运行应直接跳过，不再新建集合。
    second = recommendation_service.recompute_all(store=fake_store)
    assert second["status"] == "skipped"
    assert second["reason"] == "catalog_unchanged"
    assert len(fake_store.created) == 1

    # force=True 强制重建。
    forced = recommendation_service.recompute_all(store=fake_store, force=True)
    assert forced["indexed_movies"] == 1

    # 新增一部影片后签名变化，正常重建。
    movie2 = Movie.create(movie_number="SIM-002", title="sim2")
    MovieActor.create(movie=movie2, actor=actor)
    rebuilt = recommendation_service.recompute_all(store=fake_store)
    assert rebuilt["indexed_movies"] == 2

    # 原地变更 actor_id 后签名同样变化，触发重建。
    actor2 = Actor.create(name="actor-2", alias_name="")
    MovieActor.update(actor=actor2).where(MovieActor.movie == movie2).execute()
    rebuilt_after_update = recommendation_service.recompute_all(store=fake_store)
    assert rebuilt_after_update["indexed_movies"] == 2


def test_qdrant_store_restore_runtime_config_recovers_zero_indexing_threshold():
    from types import SimpleNamespace

    class _FakeClient:
        def __init__(self):
            self.updates: list[dict] = []

        def collection_exists(self, _name: str) -> bool:
            return True

        def get_collection(self, _name: str):
            return SimpleNamespace(
                config=SimpleNamespace(
                    optimizer_config=SimpleNamespace(
                        max_optimization_threads=QdrantThumbnailStore.MAX_OPTIMIZATION_THREADS,
                        indexing_threshold=0,
                        max_segment_size=QdrantThumbnailStore.MAX_SEGMENT_SIZE,
                    ),
                    hnsw_config=SimpleNamespace(
                        max_indexing_threads=QdrantThumbnailStore.HNSW_MAX_INDEXING_THREADS,
                    ),
                )
            )

        def update_collection(self, **kwargs):
            self.updates.append(kwargs)

    client = _FakeClient()
    store = QdrantThumbnailStore(url="http://qdrant:6333", client=client)

    store.restore_runtime_config()

    assert len(client.updates) == 1
    assert (
        client.updates[0]["optimizers_config"].indexing_threshold
        == QdrantThumbnailStore.INDEXING_THRESHOLD
    )
