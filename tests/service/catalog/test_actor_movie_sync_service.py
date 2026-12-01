from src.config.config import settings
from src.model import Actor, Movie, MovieActor
from src.plugins import (
    PluginActorMoviePage,
    PluginMetadataSource,
)
from src.service.catalog import subscribed_actor_movie_sync_service
from src.service.catalog.plugin_sources import MetadataSourceService


class _Reporter:
    def __init__(self):
        self.progress = []

    def emit(self, **kwargs):
        self.progress.append(kwargs)


class _FakeSource:
    def __init__(self, pages):
        self.pages = pages
        self.queries = []

    def fetch(self, query):
        self.queries.append(query)
        result = self.pages.get((query.actor.actor_id, query.cursor))
        if isinstance(result, Exception):
            raise result
        return result


def _install_sources(monkeypatch, sources):
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        tuple((pid, pid, {}, source) for pid, source in sources),
    )
    monkeypatch.setattr(settings.plugins, "enabled", [pid for pid, _ in sources])


def _source(pages):
    fake = _FakeSource(pages)
    return (
        PluginMetadataSource(fetch_movie=lambda _n: None, fetch_actor_movies=fake.fetch),
        fake,
    )


def _plain_source():
    return PluginMetadataSource(fetch_movie=lambda _n: None)


def _install_import(monkeypatch, *, failed_numbers=()):
    calls = []

    def fake_import(movie_number, _import_service, *, force_subscribed=False):
        calls.append((movie_number, force_subscribed))
        if movie_number in failed_numbers:
            raise RuntimeError("import failed")
        return Movie.create(movie_number=movie_number, title=movie_number), True

    monkeypatch.setattr(MetadataSourceService, "import_by_number", staticmethod(fake_import))
    return calls


def test_sync_paginates_dedupes_across_capable_sources_and_skips_plain(
    test_db, monkeypatch
):
    subscribed = Actor.create(name="订阅女优", is_subscribed=True, gender=1)
    subscribed_male = Actor.create(name="订阅男优", is_subscribed=True, gender=2)
    Actor.create(name="未订阅女优", is_subscribed=False, gender=1)
    first, first_fake = _source(
        {
            (subscribed.id, None): PluginActorMoviePage(
                movie_numbers=[" ABC-001 ", "", "abc-001", "ABC-002"], next_cursor="page-2"
            ),
            (subscribed.id, "page-2"): PluginActorMoviePage(movie_numbers=["ABC-003"]),
        }
    )
    second, second_fake = _source(
        {(subscribed.id, None): PluginActorMoviePage(movie_numbers=["ABC-002", "ABC-004"])}
    )
    _install_sources(monkeypatch, [("plain", _plain_source()), ("first", first), ("second", second)])
    import_calls = _install_import(monkeypatch)
    reporter = _Reporter()

    result = subscribed_actor_movie_sync_service.sync_subscribed_actor_movies(reporter=reporter)

    assert result["status"] == "ok" and result["total_actors"] == 2
    assert (result["discovered_movies"], result["imported_movies"], result["source_failures"]) == (4, 4, 0)
    assert sorted(import_calls) == [("ABC-001", False), ("ABC-002", False), ("ABC-003", False), ("ABC-004", False)]
    assert Movie.select().count() == 4 and MovieActor.select().count() == 4
    assert {q.actor.actor_id for q in first_fake.queries} == {subscribed.id, subscribed_male.id}
    assert all(q.mode == "incremental" for q in first_fake.queries + second_fake.queries)
    assert reporter.progress


def test_sync_full_mode_isolates_source_cursor_and_movie_failures(test_db, monkeypatch):
    actor = Actor.create(name="演员", is_subscribed=True, gender=1)
    broken, broken_fake = _source({(actor.id, None): RuntimeError("source down")})
    good, good_fake = _source(
        {
            (actor.id, None): PluginActorMoviePage(movie_numbers=["ABC-010"], next_cursor="same"),
            (actor.id, "same"): PluginActorMoviePage(movie_numbers=["ABC-011"], next_cursor="same"),
        }
    )
    _install_sources(monkeypatch, [("broken", broken), ("good", good)])
    _install_import(monkeypatch, failed_numbers={"ABC-010"})

    result = subscribed_actor_movie_sync_service.sync_subscribed_actor_movies(
        reporter=_Reporter(), params={"mode": "full"}
    )

    assert result["mode"] == "full"
    # 1 次来源异常 + 1 次游标重复保护均记入 source_failures，不阻断正常导入。
    assert result["source_failures"] == 2
    assert result["failed_movies"] == 1 and result["imported_movies"] == 1
    assert Movie.get_or_none(Movie.movie_number == "ABC-011") is not None
    assert [q.mode for q in broken_fake.queries] == ["full"]
    assert [q.mode for q in good_fake.queries] == ["full", "full"]


def test_sync_counts_unresolved_and_failed_actors_and_skips_when_no_source(
    test_db, monkeypatch
):
    unresolved = Actor.create(name="无法识别", is_subscribed=True, gender=1)
    failed = Actor.create(name="来源失败", is_subscribed=True, gender=1)
    source, _ = _source({(unresolved.id, None): None, (failed.id, None): RuntimeError("down")})
    _install_sources(monkeypatch, [("source", source)])

    result = subscribed_actor_movie_sync_service.sync_subscribed_actor_movies(reporter=_Reporter())
    assert (result["unresolved_actors"], result["failed_actors"], result["source_failures"], result["imported_movies"]) == (1, 1, 1, 0)

    _install_sources(monkeypatch, [("plain", _plain_source())])
    skipped = subscribed_actor_movie_sync_service.sync_subscribed_actor_movies(reporter=_Reporter())
    assert skipped["status"] == "skipped" and skipped["reason"] == "no_actor_movie_source"


def test_sync_links_existing_movie_but_respects_manual_actor_owner(test_db, monkeypatch):
    actor = Actor.create(name="演员", is_subscribed=True, gender=1)
    existing = Movie.create(movie_number="ABC-030", title="existing")
    manual = Movie.create(movie_number="ABC-031", title="manual", field_owners={"actors": "host:manual"})
    source, _ = _source({(actor.id, None): PluginActorMoviePage(movie_numbers=["ABC-030", "ABC-031"])})
    _install_sources(monkeypatch, [("source", source)])
    import_calls = _install_import(monkeypatch)

    result = subscribed_actor_movie_sync_service.sync_subscribed_actor_movies(reporter=_Reporter())

    assert result["existing_movies"] == 2 and result["imported_movies"] == 0 and import_calls == []
    assert MovieActor.select().where(MovieActor.movie == existing, MovieActor.actor == actor).exists()
    assert not MovieActor.select().where(MovieActor.movie == manual, MovieActor.actor == actor).exists()
