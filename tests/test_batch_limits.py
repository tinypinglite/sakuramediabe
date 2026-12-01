"""批量写请求统一 1000 条上限的契约测试。"""

import pytest
from pydantic import ValidationError

from src.schema.catalog.actors import ActorMergeRequest
from src.schema.catalog.movies import (
    MovieBlacklistBatchRequest,
    MovieCollectionMarkRequest,
    MovieSubscriptionBatchRequest,
)
from src.schema.catalog.subscriptions import MovieSubscriptionSearchResetRequest
from src.schema.collections.clips import ClipCollectionSetClipsRequest
from src.schema.collections.moments import MomentCollectionSetPointsRequest
from src.schema.collections.playlists import PlaylistMovieBatchAddRequest
from src.schema.common.batch import MAX_BATCH_ITEMS
from src.schema.playback.media import (
    MediaThumbnailResetRequest,
    MultiVersionProcessedRequest,
)
from src.schema.system.activity import NotificationUpdateRequest
from src.schema.system.batch_operations import BatchOperationRequest
from src.schema.transfers.downloads import DownloadTaskBatchImportRequest
from src.schema.transfers.media_transfer import MediaStorageTransferSelectionRequest
from src.schema.videos.collections import VideoCollectionSetVideosRequest


def _ids(size: int) -> list[int]:
    return list(range(1, size + 1))


def _numbers(size: int) -> list[str]:
    return [f"BATCH-{index:04d}" for index in range(1, size + 1)]


_BATCH_FACTORIES = [
    lambda n: BatchOperationRequest(operation="media_delete", ids=_ids(n)),
    lambda n: MediaThumbnailResetRequest(media_ids=_ids(n)),
    lambda n: MediaStorageTransferSelectionRequest(media_ids=_ids(n)),
    lambda n: MultiVersionProcessedRequest(media_ids=_ids(n)),
    lambda n: NotificationUpdateRequest(ids=_ids(n), is_read=True),
    lambda n: DownloadTaskBatchImportRequest(task_ids=_ids(n)),
    lambda n: ClipCollectionSetClipsRequest(clip_ids=_ids(n)),
    lambda n: MomentCollectionSetPointsRequest(point_ids=_ids(n)),
    lambda n: VideoCollectionSetVideosRequest(
        video_item_ids=_ids(n), candidate_id="candidate", name="name"
    ),
    lambda n: ActorMergeRequest(source_actor_ids=_ids(n)),
    lambda n: MovieSubscriptionSearchResetRequest(movie_ids=_ids(n)),
    lambda n: MovieCollectionMarkRequest(movie_numbers=_numbers(n), collection_type="single"),
    lambda n: MovieSubscriptionBatchRequest(movie_numbers=_numbers(n)),
    lambda n: MovieBlacklistBatchRequest(movie_numbers=_numbers(n)),
    lambda n: PlaylistMovieBatchAddRequest(movie_numbers=_numbers(n)),
]


def test_batch_models_enforce_max_batch_items():
    for factory in _BATCH_FACTORIES:
        assert factory(MAX_BATCH_ITEMS) is not None
        with pytest.raises(ValidationError):
            factory(MAX_BATCH_ITEMS + 1)
