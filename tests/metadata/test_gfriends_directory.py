import gzip
import json
import os

import pytest

from src.metadata.gfriends import GfriendsActorImageResolver


def _write_bundled_filetree(path, payload):
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)


def _write_filetree(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _resolver(tmp_path, cache_path=None, bundled_path=None):
    return GfriendsActorImageResolver(
        filetree_url="https://example.invalid/Filetree.json",
        cdn_base_url="https://cdn.example.invalid/gfriends",
        cache_path=str(cache_path or tmp_path / "missing.json"),
        cache_ttl_hours=24,
        bundled_filetree_path=bundled_path,
    )


def test_bundled_filetree_hydrates_and_searches_without_network(tmp_path):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {"Content": {"三上悠亚.jpg": "三上悠亚/三上悠亚.jpg"}},
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)

    candidates = directory.search("三上", limit=5)

    assert candidates
    assert candidates[0].name
    assert candidates[0].candidate_id
    assert candidates[0].avatar_url.startswith(
        "https://cdn.example.invalid/gfriends/"
    )
    assert directory.candidate(candidates[0].candidate_id) == candidates[0]


def test_filetree_searches_and_resolves_han_script_variants(tmp_path):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {"Content": {"亜美.jpg": "亜美/亜美.jpg"}},
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)

    for query in ("亚美", "亜美", "亞美"):
        candidates = directory.search(query)
        assert [candidate.name for candidate in candidates] == ["亜美"]
    assert directory.resolve(["亚美"]).endswith("/亜美/亜美.jpg")


def test_filetree_search_prefers_original_form_for_equal_matches(tmp_path):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {
            "Content": {
                "亚美.jpg": "characters/亚美/亚美.jpg",
                "亜美.jpg": "characters/亜美/亜美.jpg",
            }
        },
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)

    assert [candidate.name for candidate in directory.search("亚美")] == [
        "亚美",
        "亜美",
    ]


def test_filetree_builds_sqlite_index_and_reuses_it_without_reading_json(
    tmp_path, monkeypatch
):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {"Content": {"三上悠亚.jpg": "三上悠亚/三上悠亚.jpg"}},
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)

    assert directory.search("三上")

    assert directory.index_path == tmp_path / "missing.sqlite"
    assert directory.index_path.is_file()

    def fail_read():
        pytest.fail("index reuse must not parse the source JSON")

    directory._next_disk_check = 0.0
    monkeypatch.setattr(directory, "_read_bundled_payload", fail_read)
    second_directory = _resolver(tmp_path, bundled_path=bundled_path)
    monkeypatch.setattr(second_directory, "_read_bundled_payload", fail_read)

    assert directory.search("三上")[0].name == "三上悠亚"
    assert second_directory.resolve(["三上悠亚"]).endswith(
        "/三上悠亚/三上悠亚.jpg"
    )


def test_filetree_rebuilds_index_when_cache_source_changes(tmp_path, monkeypatch):
    cache_path = tmp_path / "gfriends-filetree.json"
    _write_filetree(
        cache_path,
        {"Content": {"三上悠亚.jpg": "三上悠亚/三上悠亚.jpg"}},
    )
    directory = _resolver(tmp_path, cache_path=cache_path)
    monkeypatch.setattr(
        GfriendsActorImageResolver,
        "_DISK_RECHECK_INTERVAL_SECONDS",
        0.0,
    )

    assert directory.search("三上")[0].name == "三上悠亚"

    _write_filetree(
        cache_path,
        {"Content": {"新垣结衣.jpg": "新垣结衣/新垣结衣.jpg"}},
    )
    source_stat = cache_path.stat()
    os.utime(
        cache_path,
        ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns + 1_000_000_000),
    )

    assert [candidate.name for candidate in directory.search("新垣")] == [
        "新垣结衣"
    ]
    assert directory.search("三上") == []


def test_filetree_search_treats_sql_wildcard_characters_literally(tmp_path):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {
            "Content": {
                "100%_special.jpg": "100%_special/100%_special.jpg",
                "1000special.jpg": "1000special/1000special.jpg",
            }
        },
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)

    assert [candidate.name for candidate in directory.search("100%_special")] == [
        "100%_special"
    ]


def test_filetree_resolve_prefers_exact_form_and_candidate_round_trips(tmp_path):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {
            "Content": {
                "亜美.jpg": "characters/亜美/亜美.jpg",
                "亚美.jpg": "characters/亚美/亚美.jpg",
            }
        },
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)

    assert directory.resolve(["亚美"]).endswith("/characters/亚美/亚美.jpg")
    candidate = directory.search("亚美")[0]
    assert candidate.name == "亚美"
    assert directory.candidate(candidate.candidate_id) == candidate


def test_corrupt_cache_falls_back_to_bundled_without_repeated_rebuilds(
    tmp_path, monkeypatch
):
    cache_path = tmp_path / "gfriends-filetree.json"
    cache_path.write_text("{invalid json", encoding="utf-8")
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {"Content": {"三上悠亚.jpg": "三上悠亚/三上悠亚.jpg"}},
    )
    directory = _resolver(tmp_path, cache_path=cache_path, bundled_path=bundled_path)
    monkeypatch.setattr(
        GfriendsActorImageResolver,
        "_DISK_RECHECK_INTERVAL_SECONDS",
        0.0,
    )

    build_calls = 0
    original_write_index = directory._write_index

    def counting_write_index(entries, source_sig):
        nonlocal build_calls
        build_calls += 1
        return original_write_index(entries, source_sig)

    monkeypatch.setattr(directory, "_write_index", counting_write_index)

    assert directory.search("三上")[0].name == "三上悠亚"
    assert directory.search("三上")[0].name == "三上悠亚"
    assert build_calls == 1
    assert not directory.index_path.with_suffix(".sqlite.lock").exists()


def test_refresh_with_empty_payload_preserves_existing_valid_cache(
    tmp_path, monkeypatch
):
    cache_path = tmp_path / "gfriends-filetree.json"
    valid_payload = {"Content": {"三上悠亚.jpg": "三上悠亚/三上悠亚.jpg"}}
    _write_filetree(cache_path, valid_payload)
    directory = _resolver(tmp_path, cache_path=cache_path)
    assert directory.search("三上")

    monkeypatch.setattr(directory, "request_json", lambda *_args, **_kwargs: {})
    result = directory.refresh(force=True)

    assert result["source"] == "stale_cache"
    assert result["entries"] == 1
    assert json.loads(cache_path.read_text(encoding="utf-8")) == valid_payload


def test_corrupted_sqlite_index_self_heals_on_next_query(tmp_path):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {"Content": {"三上悠亚.jpg": "三上悠亚/三上悠亚.jpg"}},
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)
    assert directory.search("三上")[0].name == "三上悠亚"

    # 破坏已有 sqlite 文件，首次查询报错后自动清理并允许下一次重建自愈。
    directory.index_path.write_bytes(b"corrupted-sqlite-bytes")
    assert directory.search("三上") == []
    assert not directory.index_path.exists()
    assert directory.search("三上")[0].name == "三上悠亚"


def test_find_related_names_returns_grouped_aliases_without_network(tmp_path):
    bundled_path = tmp_path / "gfriends-filetree.json.gz"
    _write_bundled_filetree(
        bundled_path,
        {
            "Content": {
                "S1": {
                    "三上悠亜.jpg": "S1/三上悠亜.jpg",
                    "鬼頭桃菜.jpg": "S1/三上悠亜.jpg",
                },
                "MOODYZ": {
                    "葵.jpg": "MOODYZ/葵.jpg",
                    "葵つかさ.jpg": "MOODYZ/葵つかさ.jpg",
                },
            }
        },
    )
    directory = _resolver(tmp_path, bundled_path=bundled_path)

    related = directory.find_related_names(["三上悠亚"])

    assert set(related) == {"三上悠亜", "鬼頭桃菜"}
    assert "葵" not in related
    assert directory.find_related_names(["葵"]) == ["葵"]
    assert directory.find_related_names(["不存在的演员"]) == []
