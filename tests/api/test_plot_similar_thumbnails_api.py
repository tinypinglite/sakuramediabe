from types import SimpleNamespace

import pytest

from src import model
from src.service.discovery import image_search_service, qdrant_base
from src.service.discovery import qdrant_plot_image_store as plot_qdrant
from src.service.discovery import qdrant_thumbnail_store as thumb_qdrant


def test_plot_similar_thumbnails_api(client, auth_headers, monkeypatch):
    lib = model.MediaLibrary.create(name="jav", kind="jav", provider_key="local", provider_config={})
    movie = model.Movie.create(movie_number="PLOT-001", title="Plot Movie")
    media = model.Media.create(movie=movie, library=lib, file_name="p.mp4", storage_ref={}, duration_seconds=3600)
    plot = model.MoviePlotImage.create(movie=movie, image=model.Image.create(origin="m/p.jpg"), image_search_index_status=model.MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS)
    thumbs = [model.MediaThumbnail.create(media=media, image=model.Image.create(origin=f"m/t-{o}.webp"), offset=o) for o in (100, 110, 220)]
    model.ImageSearchIndexState.create(id=1, indexed_space_id="joytag-v1")
    hits = [thumb_qdrant.ThumbnailVectorSearchHit(thumbnail_id=t.id, media_id=media.id, movie_id=movie.id, offset_seconds=t.offset, score=0.95 - i * 0.02) for i, t in enumerate(thumbs)]
    seen = {}
    monkeypatch.setattr("src.config.config.settings.qdrant.enabled", True)
    monkeypatch.setattr("src.config.config.settings.image_search.enabled", True)
    monkeypatch.setattr(image_search_service, "get_qdrant_plot_image_store", lambda: SimpleNamespace(retrieve_vectors=lambda ids, **kw: {plot.id: [0.1, 0.9]}))
    monkeypatch.setattr(image_search_service, "get_qdrant_thumbnail_store", lambda: SimpleNamespace(search=lambda v, limit=20, offset=0, **kw: (seen.update(kw), hits[offset : offset + limit])[1]))
    res = client.get(f"/media/{media.id}/plot-similar-thumbnails", headers=auth_headers, params={"image_id": plot.image_id, "limit": 2})
    assert res.status_code == 200 and [x["offset_seconds"] for x in res.json()] == [100, 220] and seen["media_ids"] == [media.id] and seen["raise_on_error"]
    assert client.get(f"/media/{media.id}/plot-similar-thumbnails", headers={**auth_headers, "Accept-Language": "en"}, params={"image_id": model.Image.create(origin="m/x.jpg").id}).json()["error"]["message"] == "Plot image not found"
    video_m = model.Media.create(video_item=model.VideoItem.create(title="v"), library=model.MediaLibrary.create(name="v", kind="video", provider_key="local", provider_config={}), file_name="v.mp4", storage_ref={})
    assert client.get(f"/media/{video_m.id}/plot-similar-thumbnails", headers={**auth_headers, "Accept-Language": "zh-CN"}, params={"image_id": plot.image_id}).json()["error"]["message"] == "该媒体未关联影片"
    monkeypatch.setattr(image_search_service, "get_qdrant_plot_image_store", lambda: SimpleNamespace(retrieve_vectors=lambda *a, **kw: (_ for _ in ()).throw(qdrant_base.QdrantStoreError("down"))))
    assert client.get(f"/media/{media.id}/plot-similar-thumbnails", headers={**auth_headers, "Accept-Language": "zh-CN"}, params={"image_id": plot.image_id}).status_code == 503
    qdrant_base.load_qdrant_module()
    with pytest.raises(TypeError):
        plot_qdrant.QdrantPlotImageStore().search([0.1], media_ids=[1])  # type: ignore[call-arg]
    assert thumb_qdrant.QdrantThumbnailStore()._build_filter(extra_must=[qdrant_base.models.FieldCondition(key="media_id", match=qdrant_base.models.MatchAny(any=[1]))]) is not None
