"""内置影片存量补简介与标题/简介翻译测试。"""

from __future__ import annotations

import json
from datetime import datetime
from importlib import import_module

import httpx
import pytest
import toml

from src.config.config import Settings, settings
from src.model import (
    BACKFILL_STATUS_FOUND,
    BACKFILL_STATUS_NOT_FOUND,
    DEFAULT_TRANSLATION_BASE_URL,
    DEFAULT_TRANSLATION_MIN_RELEASE_YEAR,
    TRANSLATION_STATUS_PENDING,
    TRANSLATION_STATUS_SKIPPED,
    TRANSLATION_STATUS_TRANSLATED,
    Movie,
    MovieTranslation,
    MovieTranslationSettings,
)
from src.service.catalog import (
    movie_translation_service,
    movie_translation_settings_service,
)
from src.service.catalog.movie_translation_client import (
    OpenAITranslationClient,
    TranslationError,
    normalize_translation,
)
from src.service.catalog.ownership_gateway import (
    LEGACY_TRANSLATE_PLUGIN_OWNER,
    MANUAL_MOVIE_FIELD_OWNER,
    TRANSLATION_FIELD_OWNER,
    update_movie_host_manual,
    update_movie_host_translation,
    update_movie_host_unowned,
)
from src.service.catalog.plugin_sources import (
    MetadataSourceFailure,
    MetadataSourceService,
)


def _create_movie(
    movie_number: str,
    *,
    title: str = "オリジナルタイトル",
    summary: str = "",
    release_year: int = 2025,
    is_subscribed: bool = False,
    field_owners: dict[str, str] | None = None,
) -> Movie:
    return Movie.create(
        movie_number=movie_number,
        title=title,
        summary=summary,
        release_date=datetime(release_year, 5, 1),
        duration_minutes=120,
        is_subscribed=is_subscribed,
        field_owners=field_owners or {},
    )


class _FakeTranslationClient:
    def __init__(self, _config, *, responses: dict[str, str] | None = None, error=None):
        self.responses = responses or {}
        self.error = error
        self.calls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def translate(self, *, system_prompt: str, source_text: str) -> str:
        self.calls.append(source_text)
        if self.error is not None:
            raise self.error
        return self.responses.get(source_text, f"译:{source_text}")


def test_normalize_translation_strips_think_and_empty_marker():
    assert normalize_translation("<think>思考</think> 简体中文标题 ") == "简体中文标题"
    assert normalize_translation("<think>x</think>无有效内容") == ""


def test_openai_translation_client_chat_and_responses_and_abort():
    captured_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content))
        if str(request.url).endswith("/v1/responses"):
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "中文响应"}],
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "中文标题"}}]},
        )

    transport = httpx.MockTransport(handler)
    chat_cfg = movie_translation_settings_service.EffectiveTranslationConfig(
        enabled=True,
        api_key="sk-test",
        base_url="https://api.deepseek.com",
        model="deepseek-flash",
        api_type="chat_completions",
        reasoning_effort="none",
        timeout_seconds=10.0,
        min_release_year=2015,
    )
    with OpenAITranslationClient(chat_cfg, transport=transport) as client:
        assert client.translate(system_prompt="sys", source_text="src") == "中文标题"

    resp_cfg = movie_translation_settings_service.EffectiveTranslationConfig(
        enabled=True,
        api_key="sk-test",
        base_url="https://api.openai.com",
        model="gpt-5-mini",
        api_type="responses",
        reasoning_effort="auto",
        timeout_seconds=10.0,
        min_release_year=2015,
    )
    with OpenAITranslationClient(resp_cfg, transport=transport) as client:
        assert client.translate(system_prompt="sys", source_text="src") == "中文响应"

    assert captured_payloads == [
        {
            "model": "deepseek-flash",
            "reasoning_effort": "none",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "src"},
            ],
        },
        {
            "model": "gpt-5-mini",
            "instructions": "sys",
            "input": "src",
        },
    ]

    # 连续 3 次 429 触发熔断 abort_batch。
    rate_limit_transport = httpx.MockTransport(lambda _req: httpx.Response(429))
    with OpenAITranslationClient(chat_cfg, transport=rate_limit_transport) as client:
        for _ in range(2):
            with pytest.raises(TranslationError) as exc1:
                client.translate(system_prompt="sys", source_text="src")
            assert not exc1.value.abort_batch
        with pytest.raises(TranslationError) as exc3:
            client.translate(system_prompt="sys", source_text="src")
        assert exc3.value.abort_batch


def test_host_translation_ownership_and_refresh_sync(test_db):
    movie = _create_movie("SSIS-001", title="日文原标题", summary="日文原简介")
    movie_translation_service.record_imported_movie_source_text(
        movie, raw_title="日文原标题", raw_summary="日文原简介"
    )

    assert update_movie_host_translation(
        movie.id, {"title": "中文标题", "summary": "中文简介"}
    )
    refreshed = Movie.get_by_id(movie.id)
    assert refreshed.title == "中文标题"
    assert refreshed.field_owners["title"] == TRANSLATION_FIELD_OWNER
    assert refreshed.field_owners["summary"] == TRANSLATION_FIELD_OWNER

    # 模拟元数据刷新：update_movie_host_unowned 不会把已翻译中文冲回日文。
    update_movie_host_unowned(
        movie.id, {"title": "日文原标题", "summary": "更新后的日文原简介"}
    )
    movie_translation_service.sync_refreshed_movie_source_text(
        Movie.get_by_id(movie.id),
        raw_title="日文原标题",
        raw_summary="更新后的日文原简介",
    )
    after_refresh = Movie.get_by_id(movie.id)
    assert after_refresh.title == "中文标题"
    assert after_refresh.summary == "中文简介"

    tr_row = MovieTranslation.get(MovieTranslation.movie == movie.id)
    # 标题原文未变保持原状态，简介原文变化自动重新标为 pending。
    assert tr_row.raw_summary == "更新后的日文原简介"
    assert tr_row.summary_status == TRANSLATION_STATUS_PENDING

    # 人工编辑后，内置翻译绝不覆盖。
    update_movie_host_manual([movie.id], {"title": "人工标题"})
    assert not update_movie_host_translation(movie.id, {"title": "不应写入"})
    assert Movie.get_by_id(movie.id).title == "人工标题"
    assert Movie.get_by_id(movie.id).field_owners["title"] == MANUAL_MOVIE_FIELD_OWNER


def test_summary_backfill_persists_found_and_not_found_preventing_rescan(
    test_db, monkeypatch
):
    m_found = _create_movie("SSIS-100", summary="")
    m_missing = _create_movie("SSIS-101", summary="")
    calls: list[str] = []

    def fake_fetch_summary(_cls, number: str):
        calls.append(number)
        if number == "SSIS-100":
            return "补回的日文简介", "sakuramedia_dmm_metadata", ()
        return None, None, ()

    monkeypatch.setattr(
        MetadataSourceService, "fetch_summary_only", classmethod(fake_fetch_summary)
    )

    stats1 = movie_translation_service.run_summary_backfill()
    assert stats1["found"] == 1
    assert stats1["not_found"] == 1
    assert Movie.get_by_id(m_found.id).summary == "补回的日文简介"
    row_found = MovieTranslation.get(MovieTranslation.movie == m_found.id)
    assert row_found.summary_backfill_status == BACKFILL_STATUS_FOUND
    assert row_found.raw_summary == "补回的日文简介"
    assert row_found.summary_status == TRANSLATION_STATUS_PENDING

    row_missing = MovieTranslation.get(MovieTranslation.movie == m_missing.id)
    assert row_missing.summary_backfill_status == BACKFILL_STATUS_NOT_FOUND

    # 第二次执行不会再重复请求已确认 not_found 的老片。
    calls.clear()
    stats2 = movie_translation_service.run_summary_backfill()
    assert calls == []
    assert stats2["checked"] == 0


def test_summary_backfill_aborts_on_consecutive_rate_limits(test_db, monkeypatch):
    for i in range(4):
        _create_movie(f"SSIS-20{i}", summary="")

    monkeypatch.setattr(
        MetadataSourceService,
        "fetch_summary_only",
        classmethod(
            lambda _cls, _n: (
                None,
                None,
                (
                    MetadataSourceFailure(
                        plugin_id="dmm", source_name="DMM", detail="HTTP 429"
                    ),
                ),
            )
        ),
    )
    stats = movie_translation_service.run_summary_backfill()
    assert stats["aborted"] == 1
    assert stats["checked"] == 3


def test_translation_sync_skips_legacy_plugin_and_manual_and_translates_fc2(
    test_db,
):
    from src.schema.system.movie_translation import (
        MovieTranslationSettingsUpdateRequest,
    )

    updated = movie_translation_settings_service.update(
        MovieTranslationSettingsUpdateRequest(
            enabled=True,
            api_key="sk-secret",
            base_url="https://api.deepseek.com",
            model="deepseek-flash",
        )
    )
    assert updated.has_api_key is True

    m_fc2 = _create_movie("FC2-PPV-4972378", title="FC2日文标题", summary="FC2日文简介")
    m_legacy = _create_movie(
        "SSIS-300",
        title="旧插件已翻标题",
        summary="旧插件已翻简介",
        field_owners={
            "title": LEGACY_TRANSLATE_PLUGIN_OWNER,
            "summary": LEGACY_TRANSLATE_PLUGIN_OWNER,
        },
    )

    fake_client = _FakeTranslationClient(None)
    stats = movie_translation_service.run_translation_sync(
        client_factory=lambda cfg: fake_client
    )
    assert stats["translated_fields"] == 2
    assert Movie.get_by_id(m_fc2.id).title == "译:FC2日文标题"
    assert Movie.get_by_id(m_fc2.id).summary == "译:FC2日文简介"
    assert Movie.get_by_id(m_legacy.id).title == "旧插件已翻标题"
    assert MovieTranslation.get(MovieTranslation.movie == m_fc2.id).title_status == (
        TRANSLATION_STATUS_TRANSLATED
    )
    assert MovieTranslation.get(MovieTranslation.movie == m_legacy.id).title_status == (
        TRANSLATION_STATUS_SKIPPED
    )


def _write_legacy_config(tmp_path, monkeypatch, payload: dict):
    config_path = tmp_path / "config.toml"
    config_path.write_text(toml.dumps(payload), encoding="utf-8")
    monkeypatch.setitem(Settings.model_config, "toml_file", config_path)
    enabled = list(payload.get("plugins", {}).get("enabled", []))
    monkeypatch.setattr(settings.plugins, "enabled", enabled)
    return config_path


def test_legacy_translation_plugin_migration_copies_settings_and_disables_plugin(
    test_db, tmp_path, monkeypatch
):
    movie_translation_settings_service.seed_default_movie_translation_settings(test_db)
    config_path = _write_legacy_config(
        tmp_path,
        monkeypatch,
        {
            "plugins": {
                "enabled": [
                    "sakuramedia_javbus_metadata",
                    "sakuramedia_movie_scrape_translate",
                ],
                "settings": {
                    "sakuramedia_movie_scrape_translate": {
                        "translation_enabled": True,
                        "api_key": "sk-legacy-123",
                        "base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat",
                        "api_type": "responses",
                        "reasoning_effort": "low",
                        "translation_timeout_seconds": 45.0,
                        "request_timeout_seconds": 15.0,
                        "request_interval_seconds": 2.0,
                    }
                },
            }
        },
    )

    migration = import_module(
        "src.start.migrations.versions.20261213_02_migrate_legacy_translation_plugin_settings"
    )
    migration.migrate(test_db)

    row = MovieTranslationSettings.get_by_id(1)
    assert row.enabled is True
    assert row.api_key == "sk-legacy-123"
    assert row.base_url == "https://api.deepseek.com"
    assert row.model == "deepseek-chat"
    assert row.api_type == "responses"
    assert row.reasoning_effort == "low"
    assert row.timeout_seconds == 45.0
    assert row.min_release_year == DEFAULT_TRANSLATION_MIN_RELEASE_YEAR

    persisted = toml.load(config_path)
    assert persisted["plugins"]["enabled"] == ["sakuramedia_javbus_metadata"]
    assert "sakuramedia_movie_scrape_translate" in persisted["plugins"]["settings"]
    assert settings.plugins.enabled == ["sakuramedia_javbus_metadata"]


def test_legacy_translation_plugin_migration_defaults_non_deepseek_effort_to_auto(
    test_db, tmp_path, monkeypatch
):
    movie_translation_settings_service.seed_default_movie_translation_settings(test_db)
    config_path = _write_legacy_config(
        tmp_path,
        monkeypatch,
        {
            "plugins": {
                "enabled": ["sakuramedia_movie_scrape_translate"],
                "settings": {
                    "sakuramedia_movie_scrape_translate": {
                        "translation_enabled": True,
                        "api_key": "",
                        "base_url": "http://ollama:11434/v1",
                        "model": "qwen3:8b",
                    }
                },
            }
        },
    )

    assert movie_translation_settings_service.migrate_legacy_translate_plugin_settings(
        test_db
    ) is True

    row = MovieTranslationSettings.get_by_id(1)
    assert row.enabled is True
    assert row.api_key == ""
    assert row.base_url == "http://ollama:11434"
    assert row.model == "qwen3:8b"
    assert row.reasoning_effort == "auto"
    assert toml.load(config_path)["plugins"]["enabled"] == []


def test_legacy_translation_plugin_migration_keeps_disabled_when_plugin_was_disabled(
    test_db, tmp_path, monkeypatch
):
    movie_translation_settings_service.seed_default_movie_translation_settings(test_db)
    config_path = _write_legacy_config(
        tmp_path,
        monkeypatch,
        {
            "plugins": {
                "enabled": ["sakuramedia_javbus_metadata"],
                "settings": {
                    "sakuramedia_movie_scrape_translate": {
                        "translation_enabled": True,
                        "api_key": "sk-disabled-plugin",
                        "base_url": "https://api.deepseek.com",
                        "model": "deepseek-flash",
                    }
                },
            }
        },
    )
    before_text = config_path.read_text(encoding="utf-8")

    assert movie_translation_settings_service.migrate_legacy_translate_plugin_settings(
        test_db
    ) is True

    row = MovieTranslationSettings.get_by_id(1)
    assert row.enabled is False
    assert row.api_key == "sk-disabled-plugin"
    # 插件本来就未启用时，不应改写 config.toml。
    assert config_path.read_text(encoding="utf-8") == before_text


def test_legacy_translation_plugin_migration_preserves_existing_builtin_config_but_disables_plugin(
    test_db, tmp_path, monkeypatch
):
    from src.schema.system.movie_translation import (
        MovieTranslationSettingsUpdateRequest,
    )

    movie_translation_settings_service.update(
        MovieTranslationSettingsUpdateRequest(
            enabled=False,
            api_key="",
            base_url="http://local-ollama:11434",
            model="qwen3:4b",
        )
    )
    config_path = _write_legacy_config(
        tmp_path,
        monkeypatch,
        {
            "plugins": {
                "enabled": ["sakuramedia_movie_scrape_translate"],
                "settings": {
                    "sakuramedia_movie_scrape_translate": {
                        "translation_enabled": True,
                        "api_key": "sk-should-not-overwrite",
                        "base_url": "https://api.deepseek.com",
                        "model": "deepseek-flash",
                    }
                },
            }
        },
    )

    assert movie_translation_settings_service.migrate_legacy_translate_plugin_settings(
        test_db
    ) is True

    row = MovieTranslationSettings.get_by_id(1)
    assert row.enabled is False
    assert row.api_key == ""
    assert row.base_url == "http://local-ollama:11434"
    assert row.model == "qwen3:4b"
    assert toml.load(config_path)["plugins"]["enabled"] == []


@pytest.mark.parametrize(
    "legacy_settings",
    [
        {
            "translation_enabled": True,
            "api_key": "sk-custom-provider",
            "base_url": "ftp://invalid-scheme",
            "model": "custom-model",
        },
        {
            "translation_enabled": True,
            "api_key": "",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
        },
    ],
)
def test_legacy_translation_plugin_migration_falls_back_safely_on_invalid_config(
    test_db, tmp_path, monkeypatch, legacy_settings
):
    movie_translation_settings_service.seed_default_movie_translation_settings(test_db)
    config_path = _write_legacy_config(
        tmp_path,
        monkeypatch,
        {
            "plugins": {
                "enabled": ["sakuramedia_movie_scrape_translate"],
                "settings": {"sakuramedia_movie_scrape_translate": legacy_settings},
            }
        },
    )

    assert movie_translation_settings_service.migrate_legacy_translate_plugin_settings(
        test_db
    ) is True

    row = MovieTranslationSettings.get_by_id(1)
    assert row.enabled is False
    assert row.base_url == DEFAULT_TRANSLATION_BASE_URL
    assert toml.load(config_path)["plugins"]["enabled"] == []


def test_legacy_translation_plugin_migration_runs_once_via_schema_migration(
    clean_db, tmp_path, monkeypatch
):
    from src.schema.system.movie_translation import (
        MovieTranslationSettingsUpdateRequest,
    )
    from src.start.migrations.runner import run_pending_migrations
    from tests.conftest import TEST_MODELS

    run_pending_migrations(clean_db)
    clean_db.bind(TEST_MODELS, bind_refs=False, bind_backrefs=False)
    clean_db.create_tables(TEST_MODELS)

    _write_legacy_config(
        tmp_path,
        monkeypatch,
        {
            "plugins": {
                "enabled": ["sakuramedia_movie_scrape_translate"],
                "settings": {
                    "sakuramedia_movie_scrape_translate": {
                        "translation_enabled": True,
                        "api_key": "sk-once",
                        "base_url": "https://api.deepseek.com",
                        "model": "deepseek-flash",
                    }
                },
            }
        },
    )

    summary_first = run_pending_migrations(clean_db)
    assert any(
        item.name == "20261213_02_migrate_legacy_translation_plugin_settings"
        and item.applied
        for item in summary_first.executed
    )
    assert MovieTranslationSettings.get_by_id(1).api_key == "sk-once"

    # 用户之后手动清空密钥并关闭翻译，再次跑迁移绝不能把旧插件配置复活回来。
    movie_translation_settings_service.update(
        MovieTranslationSettingsUpdateRequest(enabled=False, api_key="")
    )
    summary_second = run_pending_migrations(clean_db)
    assert summary_second.applied_count == 0
    row = MovieTranslationSettings.get_by_id(1)
    assert row.enabled is False
    assert row.api_key == ""
