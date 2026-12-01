"""MovieOwnershipGateway 与 save/update 护栏回归测试（v2-lite）。

覆盖文档验收的最低保证：字段 owner 与值同语句提交、revision 乐观并发、
宿主窄更新不覆盖已接管字段、save/update 运行时护栏。白名单当前真实开放
title / summary / is_collection，测试直接跑真实配置。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from src.model import Image, Movie
from src.service.catalog import ownership_gateway


def _create_movie(test_db, **overrides) -> Movie:
    fields = {
        "movie_number": "ABP-001",
        "title": "旧标题",
        "summary": "旧简介",
    }
    fields.update(overrides)
    return Movie.create(**fields)


def test_patch_plugin_takes_ownership_and_increments_revision(test_db):
    movie = _create_movie(test_db)

    assert ownership_gateway.patch_movie_plugin(
        movie.id, "ranking", {"title": "插件标题"}, expected_revision=0
    ) is True

    movie = Movie.get_by_id(movie.id)
    assert movie.title == "插件标题"
    assert movie.mutation_revision == 1
    assert movie.field_owners == {"title": "plugin:ranking"}


def test_patch_plugin_stale_revision_rejected(test_db):
    """两个插件/两次写基于同一旧 revision 时，后到者整次零修改（乐观并发）。"""
    movie = _create_movie(test_db)
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"title": "A 标题"}, expected_revision=0
    ) is True

    # 同 revision 的第二次 patch：字段已有 owner 且不是自己 + revision 已变，双条件失败。
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-b", {"title": "B 标题"}, expected_revision=0
    ) is False

    movie = Movie.get_by_id(movie.id)
    assert movie.title == "A 标题"
    assert movie.mutation_revision == 1
    assert movie.field_owners == {"title": "plugin:plugin-a"}


def test_patch_plugin_owner_cannot_steal_other_plugin_field(test_db):
    movie = _create_movie(test_db)
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"title": "A 标题"}, expected_revision=0
    ) is True

    # 拿到最新 revision 的第三方也无法接管：owner 不是自己。
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-b", {"title": "B 标题"}, expected_revision=1
    ) is False

    movie = Movie.get_by_id(movie.id)
    assert movie.title == "A 标题"
    assert movie.field_owners == {"title": "plugin:plugin-a"}


def test_patch_plugin_owner_can_continue_with_new_revision(test_db):
    movie = _create_movie(test_db)
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"title": "第一版"}, expected_revision=0
    ) is True
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"title": "第二版"}, expected_revision=1
    ) is True

    movie = Movie.get_by_id(movie.id)
    assert movie.title == "第二版"
    assert movie.mutation_revision == 2


def test_patch_plugin_rejects_non_protected_field_and_wrong_value_types(test_db):
    movie = _create_movie(test_db)
    with pytest.raises(ValueError, match="非受保护字段"):
        ownership_gateway.patch_movie_plugin(
            movie.id, "plugin-a", {"heat": 999}, expected_revision=0
        )
    for bad_fields in (
        {"title": 12345},
        {"title": None},
        {"title": "不能写入", "is_blacklisted": 1},
    ):
        with pytest.raises(ValueError, match="值类型错误"):
            ownership_gateway.patch_movie_plugin(
                movie.id, "plugin-a", bad_fields, expected_revision=0
            )
    fresh = Movie.get_by_id(movie.id)
    assert fresh.title == movie.title
    assert fresh.field_owners == {}
    assert fresh.mutation_revision == 0


def test_patch_plugin_can_take_collection_ownership(test_db):
    movie = _create_movie(test_db)

    assert ownership_gateway.patch_movie_plugin(
        movie.id,
        "collection-plugin",
        {"is_collection": True},
        expected_revision=0,
    ) is True

    movie = Movie.get_by_id(movie.id)
    assert movie.is_collection is True
    assert movie.field_owners == {"is_collection": "plugin:collection-plugin"}
    assert movie.mutation_revision == 1


def test_patch_blacklist_checks_subscription_after_waiting_for_row_lock(test_db):
    movie = _create_movie(test_db)
    started = Event()

    def patch():
        with test_db.connection_context():
            started.set()
            return ownership_gateway.patch_movie_plugin(
                movie.id, "filter", {"is_blacklisted": True, "title": "不能写入"}, 0,
            )

    with ThreadPoolExecutor(max_workers=1) as executor:
        with test_db.atomic():
            Movie.update(is_subscribed=True).where(Movie.id == movie.id).execute()
            future = executor.submit(patch)
            assert started.wait(timeout=5)
        assert future.result(timeout=5) is False
    fresh = Movie.get_by_id(movie.id)
    assert fresh.is_subscribed is True
    assert fresh.is_blacklisted is False
    assert fresh.title == movie.title
    assert fresh.field_owners == {}
    assert fresh.mutation_revision == 0


def test_update_host_unowned_skips_owned_field(test_db):
    movie = _create_movie(test_db)
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"title": "插件标题"}, expected_revision=0
    ) is True

    # 宿主刷新：title 已被接管，不覆盖；summary 未接管，正常更新。
    affected = ownership_gateway.update_movie_host_unowned(
        movie.id,
        {"title": "宿主标题", "summary": "宿主简介"},
    )
    assert affected == 1

    movie = Movie.get_by_id(movie.id)
    assert movie.title == "插件标题"
    assert movie.summary == "宿主简介"
    # 只 summary 变化：revision 只 +1。
    assert movie.mutation_revision == 2


def test_update_host_unowned_unchanged_values_keep_revision(test_db):
    """NULL-safe 变化检测：值未变时 revision 与 updated_at 都不动。"""
    movie = _create_movie(test_db)

    affected = ownership_gateway.update_movie_host_unowned(
        movie.id,
        {"title": "旧标题", "summary": "旧简介"},
    )
    assert affected == 1
    assert Movie.get_by_id(movie.id).mutation_revision == 0

    ownership_gateway.update_movie_host_unowned(movie.id, {"summary": "新简介"})
    assert Movie.get_by_id(movie.id).mutation_revision == 1


def test_update_host_unowned_accepts_none_for_nullable_fields(test_db):
    """宿主写路径放行 None：远端缺失厂商/导演时以 NULL 落库（列可空，SQL 已 NULL-safe）。"""
    movie = _create_movie(test_db, maker_name="旧厂商", director_name="旧导演")

    affected = ownership_gateway.update_movie_host_unowned(
        movie.id,
        {"maker_name": None, "director_name": None},
    )
    assert affected == 1
    movie = Movie.get_by_id(movie.id)
    assert movie.maker_name is None and movie.director_name is None
    # 两个字段都从非空变为 NULL：各算一次变化，revision +2。
    assert movie.mutation_revision == 2

    # 未接管字段从 None 再写 None：值未变，revision 不动。
    ownership_gateway.update_movie_host_unowned(
        movie.id, {"maker_name": None, "director_name": None}
    )
    assert Movie.get_by_id(movie.id).mutation_revision == 2


def test_update_host_manual_overrides_plugin_and_blocks_auto_updates(test_db):
    movie = _create_movie(test_db)
    assert ownership_gateway.patch_movie_plugin(
        movie.id, "collection-plugin", {"is_collection": True}, expected_revision=0
    ) is True

    assert ownership_gateway.update_movie_host_manual(
        [movie.id], {"is_collection": False}
    ) == 1
    movie = Movie.get_by_id(movie.id)
    assert movie.is_collection is False
    assert movie.field_owners == {"is_collection": "host:manual"}
    assert movie.mutation_revision == 2

    ownership_gateway.update_movie_host_unowned(movie.id, {"is_collection": True})
    movie = Movie.get_by_id(movie.id)
    assert movie.is_collection is False
    assert movie.mutation_revision == 2


@pytest.mark.parametrize(
    "only_fields",
    [[Movie.title], ["title"], [Movie.is_collection], ["is_collection"], [Movie.is_blacklisted]],
)
def test_save_guard_rejects_full_save_and_protected_only_fields(test_db, only_fields):
    movie = _create_movie(test_db)
    movie.title = "直接改"
    with pytest.raises(RuntimeError, match="必须传 only"):
        movie.save()
    with pytest.raises(RuntimeError, match="受保护字段禁止直接写入"):
        movie.save(only=only_fields)

    # 非保护字段窄更新（Field 对象与字符串形式）放行。
    movie.heat = 123
    movie.save(only=[Movie.heat])
    movie.heat = 456
    movie.save(only=["heat"])
    assert Movie.get_by_id(movie.id).heat == 456


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        ((), {"title": "批量改"}),
        (({Movie.title: "批量改"},), {}),
        (({Movie.is_collection: True},), {}),
        ((), {"is_blacklisted": True}),
        (({Movie.is_collection: True},), {"title": "混合改"}),
    ],
)
def test_update_guard_rejects_protected_fields_and_allows_unprotected(
    test_db, args, kwargs
):
    movie = _create_movie(test_db)
    with pytest.raises(RuntimeError, match="禁止直接 UPDATE"):
        Movie.update(*args, **kwargs).where(Movie.id == movie.id).execute()

    Movie.update({Movie.heat: 123}).where(Movie.id == movie.id).execute()
    fresh = Movie.get_by_id(movie.id)
    assert fresh.heat == 123
    assert fresh.title == "旧标题"
    assert fresh.is_collection is False


def test_release_plugin_owners_all_fields(test_db):
    movie = _create_movie(test_db)
    ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"title": "A"}, expected_revision=0
    )
    ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"summary": "B"}, expected_revision=1
    )

    assert ownership_gateway.release_movie_plugin_owners("plugin-a") == 1
    movie = Movie.get_by_id(movie.id)
    assert movie.field_owners == {}
    assert movie.title == "A"
    assert movie.mutation_revision == 3


def test_release_plugin_owners_specific_fields_only_removes_target_owner(test_db):
    """指定字段时只摘除属于目标插件的 key，其他插件接管与不匹配场景必须零破坏。"""
    movie = _create_movie(test_db)
    ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-a", {"title": "A"}, expected_revision=0
    )
    ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-b", {"summary": "B"}, expected_revision=1
    )
    ownership_gateway.patch_movie_plugin(
        movie.id, "plugin-c", {"maker_name": "C 社"}, expected_revision=2
    )

    # 目标插件不持有任何列出的字段时零修改。
    assert ownership_gateway.release_movie_plugin_owners("plugin-a", ("summary",)) == 0
    assert Movie.get_by_id(movie.id).field_owners["title"] == "plugin:plugin-a"

    # 列表混入其他插件字段：只摘除 plugin-a 的 title，保留 summary/maker_name。
    assert ownership_gateway.release_movie_plugin_owners(
        "plugin-a", ("title", "summary", "maker_name")
    ) == 1
    movie = Movie.get_by_id(movie.id)
    assert movie.field_owners == {
        "summary": "plugin:plugin-b",
        "maker_name": "plugin:plugin-c",
    }
    assert movie.title == "A"


def test_image_owner_take_replace_and_release(test_db):
    """图片 owner 与文本字段共用 field_owners：可接管、可续写、可解绑。"""
    movie = _create_movie(test_db)
    cover = Image.create(origin="movies/00/ABP-001/cover.jpg")

    assert ownership_gateway.replace_movie_cover_image(
        movie.id, "plugin-a", cover.id, expected_revision=0
    )
    movie = Movie.get_by_id(movie.id)
    assert movie.cover_image_id == cover.id
    assert movie.field_owners == {"cover_image": "plugin:plugin-a"}
    assert movie.mutation_revision == 1

    # 续写自己的图片字段允许；别的插件被挡；版本过期同样拒绝。
    assert ownership_gateway.take_movie_plot_images_ownership(
        movie.id, "plugin-a", expected_revision=1
    )
    assert not ownership_gateway.take_movie_plot_images_ownership(
        movie.id, "plugin-b", expected_revision=2
    )
    assert not ownership_gateway.replace_movie_cover_image(
        movie.id, "plugin-b", cover.id, expected_revision=2
    )

    assert ownership_gateway.release_movie_plugin_owners("plugin-a", ("cover_image",)) == 1
    movie = Movie.get_by_id(movie.id)
    assert movie.cover_image_id == cover.id
    assert movie.field_owners == {"plot_images": "plugin:plugin-a"}
    assert movie.mutation_revision == 3
