import pytest

from src.service.catalog import movie_image_service
from src.service.catalog.movie_image_service import (
    ImagePersistTask,
    PreparedImageFile,
    should_skip_thin_cover_crop,
)


@pytest.mark.parametrize(
    ("movie_number", "expected"),
    [
        ("FC2-4811064", True),
        ("fc2-123", True),
        ("FC2-PPV-3717154", True),
        ("HEYZO-0733", True),
        ("tushyraw.19.06.23", True),
        ("Blacked.2026.05.13", True),
        ("051325_100", True),
        ("050725-001", True),
        ("130104_597_01", True),
        ("  FC2-4811064  ", True),
        ("SSIS-001", False),
        ("GANA-2514", False),
        ("0602meyd424", False),
        ("", False),
    ],
)
def test_should_skip_thin_cover_crop(movie_number, expected):
    assert should_skip_thin_cover_crop(movie_number) is expected


def _prepared_cover(tmp_path) -> tuple[ImagePersistTask, PreparedImageFile]:
    cover_path = tmp_path / "cover.jpg"
    cover_path.write_bytes(b"cover")
    cover_task = ImagePersistTask(
        image_type="cover",
        image_url="",
        relative_path="movies/65/FC2-4811064/cover.jpg",
        absolute_path=tmp_path / "final" / "cover.jpg",
    )
    return cover_task, PreparedImageFile(
        image_task=cover_task, temp_path=cover_path, temp_root=tmp_path
    )


@pytest.mark.parametrize(
    ("movie_number", "portrait_index", "expected_splits"),
    [
        ("FC2-4811064", None, 0),
        ("FC2-4811064", 0, 0),
        ("SSIS-001", None, 1),
    ],
)
def test_prepared_resolution_respects_skip_rules_and_portrait_fallback(
    tmp_path, monkeypatch, movie_number, portrait_index, expected_splits
):
    split_calls = []
    monkeypatch.setattr(
        movie_image_service,
        "split_cover_image",
        lambda *args, **kwargs: (split_calls.append(args), False)[1],
    )
    monkeypatch.setattr(
        movie_image_service,
        "_select_portrait_plot_index",
        lambda _items: portrait_index,
    )
    cover_task, prepared_cover = _prepared_cover(tmp_path)

    resolution = movie_image_service.resolve_thin_cover_from_prepared_images(
        movie_number, cover_task, [], [prepared_cover]
    )

    assert len(split_calls) == expected_splits
    assert resolution.generated_task is None
    assert resolution.selected_plot_index == portrait_index
