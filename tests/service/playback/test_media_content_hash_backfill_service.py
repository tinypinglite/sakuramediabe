from datetime import datetime

from src.model import Media, MediaLibrary, Movie
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    MediaContentHashes,
    ProviderOperationError,
)
from src.service.playback.media_maintenance_service import (
    backfill_missing_content_hashes,
    has_missing_content_hashes,
)
from src.service.playback.operation_locks import MEDIA_LOCK
from tests.service.test_media_operation_locks import other_session_lock


class Reporter:
    def __init__(self) -> None:
        self.events: list[tuple[int, int, dict]] = []
        self.texts: list[str | None] = []

    def emit(
        self, *, current: int, total: int, summary_patch: dict, text: str | None = None
    ) -> None:
        self.events.append((current, total, dict(summary_patch)))
        self.texts.append(text)


def _media(
    library: MediaLibrary,
    number: str,
    *,
    valid: bool = True,
    content_md5: str | None = None,
    content_sha1: str | None = None,
    content_gcid: str | None = None,
) -> Media:
    movie = Movie.create(movie_number=number, title=number)
    return Media.create(
        movie=movie,
        library=library,
        storage_ref={"path": f"{number}.mp4"},
        file_name=f"{number}.mp4",
        file_size_bytes=100,
        valid=valid,
        content_md5=content_md5,
        content_sha1=content_sha1,
        content_gcid=content_gcid,
    )


def test_backfill_only_fills_missing_declared_hashes_without_bumping_updated_at(
    test_db, monkeypatch
):
    lib_115 = MediaLibrary.create(
        name="cloud115", provider_key="cloud115", provider_config={}
    )
    lib_gy = MediaLibrary.create(
        name="guangya", provider_key="guangyapan", provider_config={}
    )
    lib_local = MediaLibrary.create(
        name="local", provider_key="local", provider_config={}
    )

    m_115_missing = _media(lib_115, "HASH-115-1")
    m_115_done = _media(lib_115, "HASH-115-2", content_sha1="a" * 40)
    m_115_invalid = _media(lib_115, "HASH-115-3", valid=False)

    m_gy_missing = _media(lib_gy, "HASH-GY-1")
    m_gy_partial = _media(lib_gy, "HASH-GY-2", content_md5="b" * 32)
    m_gy_done = _media(
        lib_gy, "HASH-GY-3", content_md5="c" * 32, content_gcid="D" * 40
    )

    m_local_missing = _media(lib_local, "HASH-LOCAL-1")

    old_updated_at = datetime(2025, 1, 1, 0, 0, 0)
    Media.update(updated_at=old_updated_at).where(
        Media.id == m_115_missing.id
    ).execute()

    probed_ids: list[int] = []

    class Cloud115Storage:
        supported_content_hashes = frozenset({"sha1"})

        def probe_content_hashes(self, *, media):
            probed_ids.append(media.media_id)
            return MediaContentHashes(content_sha1="F" * 40)

    class GuangyapanStorage:
        supported_content_hashes = frozenset({"md5", "gcid"})

        def probe_content_hashes(self, *, media):
            probed_ids.append(media.media_id)
            return MediaContentHashes(
                content_md5="E" * 32,
                content_gcid="a" * 40,
            )

    class LocalStorage:
        pass

    storages = {
        lib_115.id: Cloud115Storage(),
        lib_gy.id: GuangyapanStorage(),
        lib_local.id: LocalStorage(),
    }
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "storage_for",
        lambda library: storages[library.library_id],
    )

    assert has_missing_content_hashes() is True
    reporter = Reporter()
    stats = backfill_missing_content_hashes(reporter=reporter)

    assert stats == {
        "missing_media": 3,
        "updated_media": 3,
        "failed_media": 0,
        "skipped_media": 0,
        "incomplete_media": 0,
        "failed_libraries": 0,
    }
    assert probed_ids == [m_115_missing.id, m_gy_missing.id, m_gy_partial.id]

    reloaded_115 = Media.get_by_id(m_115_missing.id)
    assert reloaded_115.content_sha1 == "f" * 40
    assert reloaded_115.content_md5 is None
    assert reloaded_115.updated_at == old_updated_at
    assert Media.get_by_id(m_115_done.id).content_sha1 == "a" * 40
    assert Media.get_by_id(m_115_invalid.id).content_sha1 is None

    reloaded_gy_missing = Media.get_by_id(m_gy_missing.id)
    assert reloaded_gy_missing.content_md5 == "e" * 32
    assert reloaded_gy_missing.content_gcid == "A" * 40

    # 已有 content_md5 保留原值不覆写，只补缺失的 content_gcid
    reloaded_gy_partial = Media.get_by_id(m_gy_partial.id)
    assert reloaded_gy_partial.content_md5 == "b" * 32
    assert reloaded_gy_partial.content_gcid == "A" * 40
    assert Media.get_by_id(m_gy_done.id).content_gcid == "D" * 40
    assert Media.get_by_id(m_local_missing.id).content_md5 is None

    assert has_missing_content_hashes() is False
    assert reporter.events[-1][0] == 3 and reporter.events[-1][1] == 3
    assert "媒体内容哈希补齐" in (reporter.texts[-1] or "")


def test_backfill_handles_partial_none_invalid_and_library_errors(
    test_db, monkeypatch
):
    good_lib = MediaLibrary.create(
        name="good", provider_key="guangyapan", provider_config={}
    )
    bad_lib = MediaLibrary.create(
        name="bad", provider_key="cloud115", provider_config={}
    )
    m_partial = _media(good_lib, "HASH-P")
    m_none = _media(good_lib, "HASH-N")
    m_bad_hex = _media(good_lib, "HASH-BADHEX")
    m_err = _media(good_lib, "HASH-ERR")
    _media(bad_lib, "HASH-BADLIB")

    class GoodStorage:
        supported_content_hashes = frozenset({"md5", "gcid"})

        def probe_content_hashes(self, *, media):
            if media.media_id == m_partial.id:
                return MediaContentHashes(content_gcid="a" * 40)
            if media.media_id == m_none.id:
                return None
            if media.media_id == m_bad_hex.id:
                return MediaContentHashes(content_md5="not-md5")
            raise ProviderOperationError(
                provider_key="guangyapan",
                operation="probe_content_hashes",
                code="unavailable",
                safe_message="unavailable",
                retryable=True,
            )

    def storage_for(library):
        if library.library_id == bad_lib.id:
            raise RuntimeError("bad config")
        return GoodStorage()

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", storage_for)

    stats = backfill_missing_content_hashes(reporter=Reporter())

    assert stats == {
        "missing_media": 4,
        "updated_media": 1,
        "failed_media": 2,
        "skipped_media": 1,
        "incomplete_media": 1,
        "failed_libraries": 1,
    }
    assert Media.get_by_id(m_partial.id).content_gcid == "A" * 40
    assert Media.get_by_id(m_partial.id).content_md5 is None
    assert Media.get_by_id(m_err.id).content_md5 is None


def test_backfill_ignores_undeclared_hashes_handles_whitespace_and_lock_busy(
    test_db, monkeypatch
):
    library = MediaLibrary.create(
        name="cloud115", provider_key="cloud115", provider_config={}
    )
    m_whitespace = _media(library, "HASH-WS", content_sha1="   ")
    m_empty_probe = _media(library, "HASH-EMPTY")
    m_bad_type = _media(library, "HASH-TYPE")
    m_busy = _media(library, "HASH-BUSY")
    m_already_present = _media(library, "HASH-KEEP", content_sha1="")

    class Strict115Storage:
        supported_content_hashes = frozenset({"sha1"})

        def probe_content_hashes(self, *, media):
            if media.media_id == m_whitespace.id:
                # 模拟列表扫完之后、逐条处理前，另一并发任务先写好了 m_already_present
                Media.update(content_sha1="e" * 40).where(
                    Media.id == m_already_present.id
                ).execute()
                # 返回未声明且格式无效的 content_md5，不应影响已声明的 content_sha1 写入
                return MediaContentHashes(
                    content_md5="undeclared-invalid",
                    content_sha1="A" * 40,
                )
            if media.media_id == m_empty_probe.id:
                return MediaContentHashes()
            if media.media_id == m_bad_type.id:
                return {"content_sha1": "B" * 40}
            return MediaContentHashes(content_sha1="C" * 40)

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _lib: Strict115Storage()
    )

    with other_session_lock(MEDIA_LOCK, m_busy.id):
        stats = backfill_missing_content_hashes(reporter=Reporter())

    assert stats == {
        "missing_media": 5,
        "updated_media": 1,
        "failed_media": 1,
        "skipped_media": 3,
        "incomplete_media": 0,
        "failed_libraries": 0,
    }
    saved_ws = Media.get_by_id(m_whitespace.id)
    assert saved_ws.content_sha1 == "a" * 40
    assert saved_ws.content_md5 is None
    assert Media.get_by_id(m_busy.id).content_sha1 is None
    assert Media.get_by_id(m_already_present.id).content_sha1 == "e" * 40


def test_backfill_short_circuits_library_on_auth_failure_and_skips_empty_probe(
    test_db, monkeypatch
):
    auth_fail_lib = MediaLibrary.create(
        name="auth-fail", provider_key="guangyapan", provider_config={}
    )
    healthy_lib = MediaLibrary.create(
        name="healthy", provider_key="cloud115", provider_config={}
    )
    empty_lib = MediaLibrary.create(
        name="empty", provider_key="guangyapan", provider_config={}
    )
    _media(auth_fail_lib, "HASH-AUTH-1")
    _media(auth_fail_lib, "HASH-AUTH-2")
    healthy_media = _media(healthy_lib, "HASH-OK-1")
    _media(empty_lib, "HASH-INV", valid=False)

    storage_calls: list[int] = []
    probe_calls: list[int] = []

    class AuthFailStorage:
        supported_content_hashes = frozenset({"md5", "gcid"})

        def probe_content_hashes(self, *, media):
            probe_calls.append(media.media_id)
            raise ProviderOperationError(
                provider_key="guangyapan",
                operation="probe_content_hashes",
                code="authentication_failed",
                safe_message="expired",
                retryable=False,
            )

    class HealthyStorage:
        supported_content_hashes = frozenset({"sha1"})

        def probe_content_hashes(self, *, media):
            probe_calls.append(media.media_id)
            return MediaContentHashes(content_sha1="D" * 40)

    def storage_for(library):
        storage_calls.append(library.library_id)
        if library.library_id == auth_fail_lib.id:
            return AuthFailStorage()
        if library.library_id == healthy_lib.id:
            return HealthyStorage()
        raise AssertionError("empty library without valid media must not build storage")

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", storage_for)

    assert has_missing_content_hashes() is True
    assert empty_lib.id not in storage_calls

    stats = backfill_missing_content_hashes(reporter=Reporter())

    assert stats == {
        "missing_media": 3,
        "updated_media": 1,
        "failed_media": 1,
        "skipped_media": 1,
        "incomplete_media": 0,
        "failed_libraries": 0,
    }
    # auth_fail_lib 只尝试第 1 条便熔断，第 2 条跳过；healthy_lib 照常完成
    assert len(probe_calls) == 2
    assert Media.get_by_id(healthy_media.id).content_sha1 == "d" * 40
