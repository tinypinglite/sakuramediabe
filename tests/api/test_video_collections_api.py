from src.model import VideoCollection, VideoCollectionItem, VideoItem


def test_add_list_and_remove_collection_videos(client, auth_headers):
    collection = VideoCollection.create(name="接口合集", description="")
    first = VideoItem.create(title="第一集")
    second = VideoItem.create(title="第二集")

    # 幂等加入：重复 PUT 仍 204，不产生重复成员。
    for video in (first, first, second):
        assert (
            client.put(
                f"/video-collections/{collection.id}/videos/{video.id}", headers=auth_headers
            ).status_code
            == 204
        )
    assert VideoCollectionItem.select().count() == 2

    listed = client.get(f"/video-collections/{collection.id}/videos", headers=auth_headers)
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert [item["video"]["id"] for item in items] == [first.id, second.id]
    assert [item["position"] for item in items] == [0, 1]
    assert all("item_id" not in item for item in items)

    # 幂等移出 + 未知合集 404。
    for _ in range(2):
        assert (
            client.delete(
                f"/video-collections/{collection.id}/videos/{first.id}", headers=auth_headers
            ).status_code
            == 204
        )
    assert VideoCollectionItem.select().count() == 1
    assert (
        client.delete(f"/video-collections/999999/videos/{first.id}", headers=auth_headers).status_code
        == 404
    )


def test_set_collection_videos_covers_reorder_batch_and_missing(client, auth_headers):
    collection = VideoCollection.create(name="接口整体设置", description="")
    first = VideoItem.create(title="第一集")
    second = VideoItem.create(title="第二集")

    response = client.put(
        f"/video-collections/{collection.id}/videos",
        json={"video_item_ids": [second.id, first.id, second.id]},
        headers=auth_headers,
    )
    assert response.status_code == 204
    links = list(VideoCollectionItem.select().order_by(VideoCollectionItem.position))
    assert [link.video_item_id for link in links] == [second.id, first.id]
    assert [link.position for link in links] == [0, 1]

    replaced = client.put(
        f"/video-collections/{collection.id}/videos",
        json={"video_item_ids": [first.id]},
        headers=auth_headers,
    )
    assert replaced.status_code == 204
    assert [
        link.video_item_id
        for link in VideoCollectionItem.select().order_by(VideoCollectionItem.position)
    ] == [first.id]

    missing = client.put(
        f"/video-collections/{collection.id}/videos",
        json={"video_item_ids": [999999]},
        headers=auth_headers,
    )
    assert missing.status_code == 404
