import pytest

from src.config.config import settings
from src.plugins.extensions.reviews import PluginMovieReview
from src.service.catalog.plugin_sources import (
    MovieReviewSourceService,
    MovieReviewsUnavailable,
)


class _RecordingReviewSource:
    def __init__(
        self, name: str, calls: list[str], result: list[PluginMovieReview] | None
    ) -> None:
        self._name = name
        self._calls = calls
        self._result = result

    def fetch_reviews(self, *_args):
        self._calls.append(self._name)
        return self._result


def _install_review_sources(monkeypatch, sources, *, review_source: str | None = None):
    monkeypatch.setattr(
        MovieReviewSourceService,
        "sources",
        tuple((plugin_id, plugin_id, {}, source) for plugin_id, source in sources),
    )
    monkeypatch.setattr(
        settings.plugins, "enabled", [plugin_id for plugin_id, _ in sources]
    )
    monkeypatch.setattr(settings.plugins, "review_source", review_source)


def test_review_source_none_returns_empty_without_calling_sources(monkeypatch):
    calls: list[str] = []
    _install_review_sources(
        monkeypatch,
        [
            ("first", _RecordingReviewSource("first", calls, None)),
            ("second", _RecordingReviewSource("second", calls, [])),
        ],
    )

    result = MovieReviewSourceService.fetch(
        "ABP-001", page=1, page_size=20, sort="recently"
    )

    assert result == []
    assert calls == []


def test_review_source_uses_bound_plugin_only(monkeypatch):
    calls: list[str] = []
    _install_review_sources(
        monkeypatch,
        [
            (
                "first",
                _RecordingReviewSource(
                    "first", calls, [PluginMovieReview(id=1, content="first")]
                ),
            ),
            (
                "bound",
                _RecordingReviewSource(
                    "bound", calls, [PluginMovieReview(id=2, content="bound")]
                ),
            ),
        ],
        review_source="bound",
    )

    result = MovieReviewSourceService.fetch(
        "ABP-001", page=1, page_size=20, sort="recently"
    )

    assert [item.id for item in result] == [2]
    assert calls == ["bound"]


def test_review_source_bound_none_result_does_not_fall_back(monkeypatch):
    calls: list[str] = []
    _install_review_sources(
        monkeypatch,
        [
            ("bound", _RecordingReviewSource("bound", calls, None)),
            (
                "other",
                _RecordingReviewSource(
                    "other", calls, [PluginMovieReview(id=1, content="other")]
                ),
            ),
        ],
        review_source="bound",
    )

    result = MovieReviewSourceService.fetch(
        "ABP-001", page=1, page_size=20, sort="recently"
    )

    assert result == []
    assert calls == ["bound"]


def test_review_source_bound_plugin_unavailable_raises(monkeypatch):
    _install_review_sources(
        monkeypatch,
        [("enabled", _RecordingReviewSource("enabled", [], []))],
        review_source="missing",
    )

    with pytest.raises(MovieReviewsUnavailable):
        MovieReviewSourceService.fetch(
            "ABP-001", page=1, page_size=20, sort="recently"
        )
