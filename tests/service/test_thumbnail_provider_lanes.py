from types import SimpleNamespace

from src.service.playback import media_thumbnail_service
from src.service.playback.media_thumbnail_service import (
    ThumbnailGenerationOutcome,
)


def test_thumbnail_backend_failure_pauses_only_its_library(monkeypatch):
    calls = []
    events = []
    monkeypatch.setattr(
        media_thumbnail_service,
        "_candidate_entries",
        lambda: [(1, ("cloud115", 1)), (2, ("cloud115", 1)), (3, ("local", 2))],
    )

    def generate(media_id, progress_callback):
        calls.append(media_id)
        if media_id == 1:
            return ThumbnailGenerationOutcome(
                "backend_unavailable", error_code="cloud115_thumbnail_unavailable"
            )
        return ThumbnailGenerationOutcome("succeeded", generated_count=2)

    monkeypatch.setattr(media_thumbnail_service, "_generate_one", generate)

    result = media_thumbnail_service.generate_pending_thumbnails(
        reporter=SimpleNamespace(emit=lambda **kwargs: events.append(kwargs))
    )

    assert calls == [1, 3]
    assert result["backend_failed_lanes"] == 1
    assert result["backend_deferred_media"] == 2
    assert result["successful_media"] == 1
    assert result["generated_thumbnails"] == 2
    assert events[0]["current"] == 0
    assert events[-1]["current"] == events[-1]["total"] == 3
    assert "任务完成" in events[-1]["text"]
    assert "延后 2" in events[-1]["text"]
