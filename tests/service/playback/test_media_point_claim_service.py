from src.config.config import settings
from src.model import (
    Image,
    Media,
    MediaLibrary,
    MediaPoint,
    MediaThumbnail,
    MomentCollection,
    MomentCollectionItem,
    Movie,
)
from src.service.playback import media_point_claim_service, media_state_migration_service
from src.service.playback.operation_locks import MediaOperationBusy


class Reporter:
    def __init__(self) -> None:
        self.events: list[tuple[int, int, dict]] = []

    def emit(
        self, *, current: int, total: int, summary_patch: dict, text: str | None = None
    ) -> None:
        self.events.append((current, total, dict(summary_patch)))


def _media(
    movie: Movie,
    *,
    file_name: str = "target.mp4",
    duration_seconds: int = 100,
    valid: bool = True,
    thumbnail_state: str = Media.THUMBNAIL_STATE_SUCCEEDED,
) -> Media:
    library = MediaLibrary.get_or_none(MediaLibrary.name == "claim") or MediaLibrary.create(
        name="claim", provider_key="demo", provider_config={}
    )
    return Media.create(
        movie=movie,
        library=library,
        file_name=file_name,
        duration_seconds=duration_seconds,
        valid=valid,
        thumbnail_generation_state=thumbnail_state,
    )


def _orphan_point(movie: Movie, offset: int, origin: str) -> MediaPoint:
    return MediaPoint.create(
        media=None,
        image=Image.create(origin=origin),
        movie_number=movie.movie_number,
        offset_seconds=offset,
    )


def test_claim_reattaches_orphan_points_to_valid_media(test_db):
    movie = Movie.create(movie_number="CLAIM-001", title="CLAIM-001")
    target = _media(movie)
    thumbnail = MediaThumbnail.create(
        media=target, image=Image.create(origin="thumb.webp"), offset=20
    )
    point = _orphan_point(movie, 20, "point.webp")
    collection = MomentCollection.create(name="saved")
    MomentCollectionItem.create(collection=collection, point=point, position=0)
    reporter = Reporter()

    stats = media_point_claim_service.claim_orphan_points(reporter=reporter)

    claimed = MediaPoint.get_by_id(point.id)
    assert claimed.media_id == target.id
    assert claimed.thumbnail_id == thumbnail.id
    assert MomentCollectionItem.get(
        MomentCollectionItem.collection == collection
    ).point_id == point.id
    assert stats["claimed_points"] == 1
    assert stats["claimable_movies"] == 1
    assert reporter.events[-1][:2] == (1, 1)


def test_claim_merges_duplicate_offset_and_keeps_out_of_range_orphan(
    test_db, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))
    movie = Movie.create(movie_number="CLAIM-002", title="CLAIM-002")
    target = _media(movie, duration_seconds=100)
    existing = MediaPoint.create(
        media=target,
        image=Image.create(origin="existing.webp"),
        movie_number=movie.movie_number,
        offset_seconds=30,
    )
    (tmp_path / "duplicate.webp").write_bytes(b"x")
    duplicate = _orphan_point(movie, 30, "duplicate.webp")
    out_of_range = _orphan_point(movie, 500, "out-of-range.webp")
    collection = MomentCollection.create(name="merge")
    item = MomentCollectionItem.create(collection=collection, point=duplicate, position=0)

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert MediaPoint.get_or_none(MediaPoint.id == duplicate.id) is None
    assert not (tmp_path / "duplicate.webp").exists()
    assert MomentCollectionItem.get_by_id(item.id).point_id == existing.id
    assert MediaPoint.get_by_id(out_of_range.id).media_id is None
    assert stats["merged_points"] == 1
    assert stats["out_of_range_points"] == 1
    assert stats["claimed_points"] == 0


def test_claim_ignores_movies_without_valid_media(test_db):
    movie = Movie.create(movie_number="CLAIM-003", title="CLAIM-003")
    _media(movie, valid=False)
    point = _orphan_point(movie, 10, "orphan.webp")

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert MediaPoint.get_by_id(point.id).media_id is None
    assert stats["orphan_points"] == 1
    assert stats["claimable_movies"] == 0


def test_claim_waits_while_target_thumbnails_are_pending(test_db):
    movie = Movie.create(movie_number="CLAIM-004", title="CLAIM-004")
    _media(movie, thumbnail_state=Media.THUMBNAIL_STATE_PENDING)
    point = _orphan_point(movie, 10, "orphan.webp")

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert MediaPoint.get_by_id(point.id).media_id is None
    assert stats["waiting_thumbnail_movies"] == 1
    assert stats["claimed_points"] == 0


def test_claim_leaves_attached_points_alone(test_db):
    movie = Movie.create(movie_number="CLAIM-005", title="CLAIM-005")
    target = _media(movie)
    attached = MediaPoint.create(
        media=target,
        image=Image.create(origin="attached.webp"),
        movie_number=movie.movie_number,
        offset_seconds=10,
    )

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert MediaPoint.get_by_id(attached.id).media_id == target.id
    assert stats["orphan_points"] == 0
    assert stats["claimable_movies"] == 0


def test_claim_merges_orphans_sharing_the_same_offset(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))
    movie = Movie.create(movie_number="CLAIM-006", title="CLAIM-006")
    target = _media(movie)
    first = _orphan_point(movie, 40, "first.webp")
    second = _orphan_point(movie, 40, "second.webp")

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert MediaPoint.get_by_id(first.id).media_id == target.id
    assert MediaPoint.get_or_none(MediaPoint.id == second.id) is None
    assert stats["claimed_points"] == 1
    assert stats["merged_points"] == 1


def test_claim_waits_while_target_thumbnails_are_retrying(test_db):
    movie = Movie.create(movie_number="CLAIM-007", title="CLAIM-007")
    _media(movie, thumbnail_state=Media.THUMBNAIL_STATE_RETRY_WAIT)
    point = _orphan_point(movie, 10, "orphan.webp")

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert MediaPoint.get_by_id(point.id).media_id is None
    assert stats["waiting_thumbnail_movies"] == 1


def test_claim_picks_best_valid_media_and_leaves_thumbnail_empty_without_offset_match(
    test_db,
):
    movie = Movie.create(movie_number="CLAIM-008", title="CLAIM-008")
    _media(movie, file_name="small.mp4")
    best = _media(movie, file_name="best.mp4")
    Media.update(file_size_bytes=9_000).where(Media.id == best.id).execute()
    point = _orphan_point(movie, 25, "orphan.webp")

    media_point_claim_service.claim_orphan_points(reporter=Reporter())

    claimed = MediaPoint.get_by_id(point.id)
    assert claimed.media_id == best.id
    assert claimed.thumbnail_id is None


def test_claim_does_not_touch_video_item_orphans(test_db):
    movie = Movie.create(movie_number="CLAIM-009", title="CLAIM-009")
    _media(movie)
    video_point = MediaPoint.create(
        media=None,
        image=Image.create(origin="video.webp"),
        movie_number=None,
        video_item_id=1,
        offset_seconds=10,
    )

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert MediaPoint.get_by_id(video_point.id).media_id is None
    assert stats["orphan_points"] == 0


def test_claim_counts_busy_movie_and_continues(test_db, monkeypatch):
    busy_movie = Movie.create(movie_number="CLAIM-010", title="CLAIM-010")
    free_movie = Movie.create(movie_number="CLAIM-011", title="CLAIM-011")
    _media(busy_movie)
    free_media = _media(free_movie)
    busy_point = _orphan_point(busy_movie, 10, "busy.webp")
    free_point = _orphan_point(free_movie, 10, "free.webp")
    real_lock = media_point_claim_service.media_operation_lock

    def lock(namespace, resource_id):
        if resource_id == busy_movie.id:
            raise MediaOperationBusy()
        return real_lock(namespace, resource_id)

    monkeypatch.setattr(media_point_claim_service, "media_operation_lock", lock)

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert stats["busy_movies"] == 1
    assert MediaPoint.get_by_id(busy_point.id).media_id is None
    assert MediaPoint.get_by_id(free_point.id).media_id == free_media.id


def test_claim_rolls_back_failed_movie_and_continues(test_db, monkeypatch):
    failing_movie = Movie.create(movie_number="CLAIM-012", title="CLAIM-012")
    ok_movie = Movie.create(movie_number="CLAIM-013", title="CLAIM-013")
    failing_media = _media(failing_movie)
    ok_media = _media(ok_movie)
    failing_point = _orphan_point(failing_movie, 10, "failing.webp")
    ok_point = _orphan_point(ok_movie, 10, "ok.webp")
    real_migrate = media_state_migration_service.migrate_orphan_points

    def migrate(target):
        result = real_migrate(target)
        if target.id == failing_media.id:
            raise RuntimeError("boom")
        return result

    monkeypatch.setattr(media_state_migration_service, "migrate_orphan_points", migrate)

    stats = media_point_claim_service.claim_orphan_points(reporter=Reporter())

    assert stats["failed_movies"] == 1
    assert MediaPoint.get_by_id(failing_point.id).media_id is None
    assert MediaPoint.get_by_id(ok_point.id).media_id == ok_media.id
