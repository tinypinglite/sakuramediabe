"""内置影片翻译设置、连通性测试与单部触发翻译 API 测试。"""

from __future__ import annotations

from datetime import datetime

from src.model import (
    TRANSLATION_STATUS_PENDING,
    TRANSLATION_STATUS_TRANSLATED,
    BackgroundTaskRun,
    Movie,
    MovieTranslation,
)
from src.service.catalog import movie_translation_service
from src.service.catalog.plugin_sources import MetadataSourceService


class _FakeClient:
    def __init__(self, _config, prompts: list[str]):
        self._prompts = prompts

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def translate(self, *, system_prompt: str, source_text: str) -> str:
        self._prompts.append(system_prompt)
        return f"译:{source_text}"


def test_movie_translation_settings_and_single_translate_api(
    client, auth_headers, monkeypatch
):
    initial = client.get("/system/movie-translation/settings", headers=auth_headers)
    assert initial.status_code == 200, initial.text
    assert initial.json()["enabled"] is False
    assert initial.json()["has_api_key"] is False
    assert initial.json()["target_language"] == "zh-CN"

    # 不支持的翻译目标语言应校验失败。
    invalid_lang = client.put(
        "/system/movie-translation/settings",
        headers=auth_headers,
        json={"target_language": "ja"},
    )
    assert invalid_lang.status_code == 422

    # 启用 DeepSeek 但未填密钥应校验失败。
    missing_key = client.put(
        "/system/movie-translation/settings",
        headers=auth_headers,
        json={"enabled": True, "base_url": "https://api.deepseek.com"},
    )
    assert missing_key.status_code == 422

    # 正常保存配置，返回不暴露明文 api_key。
    saved = client.put(
        "/system/movie-translation/settings",
        headers=auth_headers,
        json={
            "enabled": True,
            "api_key": "sk-secret",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
            "min_release_year": 2018,
            "target_language": "en",
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["enabled"] is True
    assert saved.json()["has_api_key"] is True
    assert "api_key" not in saved.json()
    assert saved.json()["min_release_year"] == 2018
    assert saved.json()["target_language"] == "en"

    movie = Movie.create(
        movie_number="ABP-900",
        title="日文原标题",
        summary="",
        release_date=datetime(2025, 5, 1),
        duration_minutes=120,
    )

    recorded_prompts: list[str] = []
    monkeypatch.setattr(
        MetadataSourceService,
        "fetch_summary_only",
        classmethod(lambda _cls, _n: ("DMM 补回简介", "dmm", ())),
    )
    monkeypatch.setattr(
        movie_translation_service,
        "OpenAITranslationClient",
        lambda cfg: _FakeClient(cfg, recorded_prompts),
    )

    resp = client.post(
        "/movies/ABP-900/translate",
        headers=auth_headers,
        json={"force": True, "backfill_summary": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary_backfilled"] is True
    assert body["title_translated"] is True
    assert body["summary_translated"] is True
    assert body["title"] == "译:日文原标题"
    assert body["summary"] == "译:DMM 补回简介"
    assert Movie.get_by_id(movie.id).summary == "译:DMM 补回简介"
    assert len(recorded_prompts) == 2
    assert all("English" in prompt for prompt in recorded_prompts)

    test_resp = client.post(
        "/system/movie-translation/test",
        headers=auth_headers,
        json={},
    )
    assert test_resp.status_code == 200, test_resp.text
    assert test_resp.json()["ok"] is True
    assert test_resp.json()["sample_output"] == "译:こんにちは"
    assert "English" in recorded_prompts[-1]

    # 草稿覆盖目标语言为 zh-CN 时应使用中文测试提示词。
    zh_test_resp = client.post(
        "/system/movie-translation/test",
        headers=auth_headers,
        json={"target_language": "zh-CN"},
    )
    assert zh_test_resp.status_code == 200, zh_test_resp.text
    assert "简体中文" in recorded_prompts[-1]

    # 重置翻译状态接口：将已翻译影片重置为 pending。
    row_before = MovieTranslation.get(MovieTranslation.movie == movie.id)
    assert row_before.title_status == TRANSLATION_STATUS_TRANSLATED
    reset_resp = client.post("/system/movie-translation/reset", headers=auth_headers)
    assert reset_resp.status_code == 200, reset_resp.text
    assert reset_resp.json() == {"reset_count": 1}
    row_after = MovieTranslation.get(MovieTranslation.movie == movie.id)
    assert row_after.title_status == TRANSLATION_STATUS_PENDING
    assert row_after.summary_status == TRANSLATION_STATUS_PENDING

    # 翻译任务进行中时重置返回 409。
    BackgroundTaskRun.create(
        task_key=movie_translation_service.MOVIE_TRANSLATION_SYNC_TASK_KEY,
        task_name="Movie translation",
        trigger_type="manual",
        state="running",
    )
    conflict_resp = client.post("/system/movie-translation/reset", headers=auth_headers)
    assert conflict_resp.status_code == 409
    assert conflict_resp.json()["error"]["code"] == "movie_translation_sync_running"
