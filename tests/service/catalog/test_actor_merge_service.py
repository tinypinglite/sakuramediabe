from datetime import date, datetime

import pytest

from src.api.exception.errors import ApiError
from src.model import Actor, Image, Movie, MovieActor
from src.service.catalog import actor_merge_service, actor_service, movie_query_service
from src.service.system import status_service


def _create_movie(number: str) -> Movie:
    return Movie.create(
        movie_number=number,
        title=number,
        release_date=datetime(2024, 5, 1),
    )


def _create_image(path: str) -> Image:
    return Image.create(origin=path)


def test_merge_moves_movie_links_and_dedupes_shared_movies(test_db):
    target = Actor.create(name="三上悠亚")
    source = Actor.create(name="鬼头桃菜")
    shared = _create_movie("MERGE-001")
    only_source = _create_movie("MERGE-002")
    MovieActor.create(movie=shared, actor=target)
    MovieActor.create(movie=shared, actor=source)
    MovieActor.create(movie=only_source, actor=source)

    detail = actor_merge_service.merge_actors(target.id, [source.id])

    assert detail.id == target.id
    assert detail.movie_count == 2
    assert {
        link.movie_id
        for link in MovieActor.select().where(MovieActor.actor == target.id)
    } == {shared.id, only_source.id}
    assert MovieActor.select().where(MovieActor.actor == source.id).count() == 0
    tombstone = Actor.get_by_id(source.id)
    assert tombstone.merged_into_id == target.id
    assert tombstone.is_subscribed is False


def test_merge_combines_alias_and_subscription(test_db):
    earlier = datetime(2024, 1, 1, 8, 0, 0)
    target = Actor.create(
        name="三上悠亚",
        alias_name="三上悠亞",
    )
    source = Actor.create(
        name="鬼头桃菜",
        alias_name="鬼頭桃菜 / きとうももな",
        display_name_override="桃子",
        is_subscribed=True,
        subscribed_at=earlier,
    )

    actor_merge_service.merge_actors(target.id, [source.id])

    merged = Actor.get_by_id(target.id)
    assert merged.is_subscribed is True
    assert merged.subscribed_at == earlier
    assert merged.alias_name.split(" / ")[0] == "三上悠亚"
    for name in ("三上悠亞", "鬼头桃菜", "鬼頭桃菜", "きとうももな", "桃子"):
        assert name in merged.alias_name
    tombstone = Actor.get_by_id(source.id)
    assert tombstone.is_subscribed is False
    assert tombstone.subscribed_at is None


def test_merge_gap_fills_profile_and_skips_manual_source_fields(test_db):
    target = Actor.create(name="保留", gender=0)
    source = Actor.create(
        name="来源",
        gender=1,
        birthday=date(1998, 4, 12),
        height_cm=160,
        cup="F",
        field_owners={"birthday": "host:manual", "height_cm": "host:metadata"},
    )

    actor_merge_service.merge_actors(target.id, [source.id])

    merged = Actor.get_by_id(target.id)
    assert merged.gender == 1
    assert merged.birthday is None
    assert merged.height_cm == 160
    assert merged.cup == "F"
    assert merged.field_owners.get("height_cm") == "host:metadata"
    assert merged.mutation_revision == 1


def test_merge_takes_over_source_image_only_when_target_has_none(test_db):
    source_image = _create_image("actors/merge-source.webp")
    target_with_image = _create_image("actors/merge-target.webp")

    target = Actor.create(name="无头像")
    source = Actor.create(
        name="有头像", profile_image_override=source_image
    )
    actor_merge_service.merge_actors(target.id, [source.id])

    merged = Actor.get_by_id(target.id)
    assert merged.profile_image_override_id == source_image.id
    assert Actor.get_by_id(source.id).profile_image_override_id is None

    target_full = Actor.create(
        name="已带头像", profile_image=target_with_image
    )
    source_skip = Actor.create(
        name="来源头像", profile_image_override=source_image
    )
    actor_merge_service.merge_actors(target_full.id, [source_skip.id])

    assert Actor.get_by_id(target_full.id).profile_image_override_id is None
    assert Actor.get_by_id(source_skip.id).profile_image_override_id == source_image.id


def test_merge_cascades_existing_tombstones(test_db):
    first = Actor.create(name="第一")
    second = Actor.create(name="第二")
    third = Actor.create(name="第三")
    actor_merge_service.merge_actors(first.id, [second.id])

    actor_merge_service.merge_actors(third.id, [first.id])

    assert Actor.get_by_id(first.id).merged_into_id == third.id
    assert Actor.get_by_id(second.id).merged_into_id == third.id


def test_merge_validation_and_idempotency(test_db):
    target = Actor.create(name="保留")
    other = Actor.create(name="来源")

    with pytest.raises(ApiError) as self_error:
        actor_merge_service.merge_actors(target.id, [target.id])
    assert self_error.value.code == "invalid_actor_merge"
    assert self_error.value.details["reason"] == "merge_self"

    with pytest.raises(ApiError) as missing_error:
        actor_merge_service.merge_actors(target.id, [999999])
    assert missing_error.value.status_code == 404

    actor_merge_service.merge_actors(target.id, [other.id])
    again = actor_merge_service.merge_actors(target.id, [other.id])
    assert again.id == target.id

    third = Actor.create(name="另一个保留")
    with pytest.raises(ApiError) as merged_error:
        actor_merge_service.merge_actors(third.id, [other.id])
    assert merged_error.value.details["reason"] == "source_already_merged"


def test_tombstone_hidden_and_resolved_across_queries(test_db):
    target = Actor.create(name="新名", gender=1)
    source = Actor.create(name="旧名", gender=1)
    movie = _create_movie("MERGE-READ-1")
    MovieActor.create(movie=movie, actor=source)

    actor_merge_service.merge_actors(target.id, [source.id])

    page = actor_service.list_actors(query="旧名", page=1, page_size=10)
    assert [(item.id, item.name) for item in page.items] == [(target.id, "新名")]
    assert actor_service.list_actors().total == 1
    assert actor_service.get_filter_options().actor_count == 1

    assert actor_service.get_actor_detail(source.id).id == target.id
    assert actor_service.get_actor_movie_ids(source.id) == [movie.id]
    years = actor_service.get_actor_years(source.id)
    assert [(item.year, item.movie_count) for item in years] == [(2024, 1)]

    movies = movie_query_service.list_movies(actor_id=source.id)
    assert [item.id for item in movies.items] == [movie.id]

    actor_service.set_subscription(source.id, True)
    assert Actor.get_by_id(target.id).is_subscribed is True

    status = status_service.get_status()
    assert status.actors.female_total == 1
    assert status.actors.female_subscribed == 1


def test_merge_preserves_profile_image_override_owner_and_bumps_revision(test_db):
    source_image = _create_image("actors/plugin-override.webp")
    target = Actor.create(name="目标")
    source = Actor.create(
        name="来源",
        profile_image_override=source_image,
        field_owners={"profile_image_override": "plugin:avatar_plugin"},
    )

    actor_merge_service.merge_actors(target.id, [source.id])

    merged = Actor.get_by_id(target.id)
    assert merged.profile_image_override_id == source_image.id
    assert (merged.field_owners or {}).get("profile_image_override") == "plugin:avatar_plugin"
    assert merged.mutation_revision == 1


def test_get_merge_candidates_discovers_gfriends_similar_and_birthday_matches(
    test_db, monkeypatch
):
    class _FakeDirectory:
        def find_related_names(self, names, *, limit=20):
            if any("三上" in name for name in names):
                return ["三上悠亜", "鬼頭桃菜"]
            return []

    monkeypatch.setattr(
        actor_merge_service, "get_gfriends_directory", lambda: _FakeDirectory()
    )

    target = Actor.create(
        name="三上悠亚",
        gender=1,
        birthday=date(1993, 8, 16),
    )
    # 不同名字但通过 GFriends 同人别名交叉命中，且挂有最多影片。
    gfriends_hit = Actor.create(name="鬼头桃菜", gender=1)
    m1 = _create_movie("CAND-1")
    m2 = _create_movie("CAND-2")
    MovieActor.create(movie=m1, actor=gfriends_hit)
    MovieActor.create(movie=m2, actor=gfriends_hit)

    # 去括号/繁简近似名 + 同生日双命中。
    similar_and_bday = Actor.create(
        name="三上悠亜（旧）",
        gender=1,
        birthday=date(1993, 8, 16),
    )
    # 仅同生日且性别兼容。
    bday_only = Actor.create(name="同年同月同日生", gender=1, birthday=date(1993, 8, 16))
    # 同生日但性别明确不兼容（男优），以及已合并墓碑、两字短名子串均不应误报。
    Actor.create(name="同日男优", gender=2, birthday=date(1993, 8, 16))
    Actor.create(name="已合并旧卡", gender=1, birthday=date(1993, 8, 16), merged_into=target)
    short_target = Actor.create(name="佐藤", gender=1)
    Actor.create(name="佐藤遥希", gender=1)

    candidates = actor_merge_service.get_merge_candidates(target.id, limit=10)

    assert [item.actor.id for item in candidates] == [
        gfriends_hit.id,
        similar_and_bday.id,
        bday_only.id,
    ]
    assert [r.value for r in candidates[0].reasons] == ["gfriends_alias"]
    assert candidates[0].actor.movie_count == 2
    assert [r.value for r in candidates[1].reasons] == ["similar_name", "same_birthday"]
    assert [r.value for r in candidates[2].reasons] == ["same_birthday"]

    # 两字短名不会触发任意包含子串误报。
    assert actor_merge_service.get_merge_candidates(short_target.id, limit=10) == []
