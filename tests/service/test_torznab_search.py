from datetime import datetime

import httpx
import pytest

from src.config.config import settings
from src.model import (
    DownloadClient,
    Indexer,
    IndexerDownloadClient,
    MediaLibrary,
)
from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY
from src.service.transfers.downloads import search_service
from src.service.transfers.downloads.search_service import (
    TorznabClient,
    TorznabClientError,
)

TORZNAB_RESPONSE = """
<rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
  <channel>
    <title>good-indexer</title>
    <item>
      <title>SSNI-001 1080p</title>
      <pubDate>Thu, 29 Oct 2026 12:00:00 +0000</pubDate>
      <size>1024</size>
      <torznab:attr name="seeders" value="5" />
      <link>magnet:?xt=urn:btih:good-result</link>
    </item>
  </channel>
</rss>
"""

TORZNAB_HTML_TITLE_RESPONSE = """
<rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
  <channel>
    <title>good-indexer</title>
    <item>
      <title>SSNI-001</title>
      <description>uncensored&lt;/br&gt; 1080p &amp;amp; remux</description>
      <size>1024</size>
      <torznab:attr name="seeders" value="5" />
      <link>magnet:?xt=urn:btih:good-result</link>
    </item>
  </channel>
</rss>
"""


class _FakeHttpClient:
    def __init__(self, *, failing_urls=None, body: str = TORZNAB_RESPONSE):
        self.calls: list[str] = []
        self.failing_urls = (
            {"http://bad-indexer/api"} if failing_urls is None else set(failing_urls)
        )
        self.body = body

    def get(self, url, *, params):
        self.calls.append(url)
        if url in self.failing_urls:
            raise httpx.ConnectError(
                "connection failed",
                request=httpx.Request("GET", url),
            )
        return httpx.Response(
            200,
            text=self.body,
            request=httpx.Request("GET", url, params=params),
        )


def _seed_indexers() -> tuple[DownloadClient, DownloadClient]:
    library = MediaLibrary.create(
        name="torznab-lib", provider_key="test", provider_config={}
    )
    bad_client = DownloadClient.create(
        name="bad-client", library=library, provider_config={}
    )
    good_client = DownloadClient.create(
        name="good-client", library=library, provider_config={}
    )
    bad_indexer = Indexer.create(
        name="bad-indexer", url="http://bad-indexer/api", kind="pt"
    )
    good_indexer = Indexer.create(
        name="good-indexer", url="http://good-indexer/api", kind="pt"
    )
    IndexerDownloadClient.create(indexer=bad_indexer, download_client=bad_client)
    IndexerDownloadClient.create(indexer=good_indexer, download_client=good_client)
    return bad_client, good_client


def test_download_search_continues_when_one_indexer_fails_and_errors_when_all_fail(
    test_db,
):
    _seed_indexers()
    http_client = _FakeHttpClient()

    candidates = search_service.search_candidates(
        movie_number="SSNI-001",
        torznab_client=TorznabClient(client=http_client),
    )

    assert len(candidates) == 1
    assert candidates[0].indexer_name == "good-indexer"
    assert http_client.calls == ["http://bad-indexer/api", "http://good-indexer/api"]

    all_fail = _FakeHttpClient(
        failing_urls={"http://bad-indexer/api", "http://good-indexer/api"}
    )
    with pytest.raises(TorznabClientError):
        TorznabClient(client=all_fail).search("SSNI-001", continue_on_error=True)
    assert all_fail.calls == ["http://bad-indexer/api", "http://good-indexer/api"]


def test_torznab_search_is_strict_by_default_and_can_target_one_client(test_db):
    _, good_client = _seed_indexers()
    strict_http = _FakeHttpClient()

    with pytest.raises(TorznabClientError):
        TorznabClient(client=strict_http).search("SSNI-001")
    assert strict_http.calls == ["http://bad-indexer/api"]

    targeted_http = _FakeHttpClient()
    candidates = TorznabClient(client=targeted_http).search(
        "SSNI-001", download_client_id=good_client.id
    )
    assert len(candidates) == 1
    assert candidates[0].resolved_client_id == good_client.id
    assert candidates[0].download_clients[0].id == good_client.id
    assert targeted_http.calls == ["http://good-indexer/api"]


def test_torznab_search_parses_fields_and_strips_html(test_db):
    _, good_client = _seed_indexers()

    standard = TorznabClient(client=_FakeHttpClient()).search(
        "SSNI-001", download_client_id=good_client.id
    )[0]
    assert standard.title == "SSNI-001 1080p"
    assert standard.release_title == "SSNI-001 1080p"
    assert standard.description == ""
    assert standard.published_at == datetime(2026, 10, 29, 12, 0, 0)

    html_candidate = search_service.search_candidates(
        movie_number="SSNI-001",
        torznab_client=TorznabClient(
            client=_FakeHttpClient(body=TORZNAB_HTML_TITLE_RESPONSE)
        ),
    )[0]
    assert html_candidate.title == "SSNI-001 uncensored 1080p & remux"


def test_torznab_client_default_uses_configured_timeout(monkeypatch):
    monkeypatch.setattr(settings.downloads, "torznab_timeout_seconds", 75.0)

    with TorznabClient()._request_client() as http_client:
        assert http_client.timeout.read == 75.0


def test_torznab_search_routes_by_capability_falls_back_ed2k_size_and_ignores_non_uri_guid(
    test_db, monkeypatch
):
    bt_library = MediaLibrary.create(
        name="bt-lib", provider_key="local", provider_config={}
    )
    cloud_library = MediaLibrary.create(
        name="cloud-lib", provider_key="cloud115", provider_config={}
    )
    qb_client = DownloadClient.create(
        name="qB", library=bt_library, provider_config={}
    )
    cloud_client = DownloadClient.create(
        name="115", library=cloud_library, provider_config={}
    )
    mixed_indexer = Indexer.create(
        name="mixed-indexer", url="http://mixed-indexer/api", kind="bt"
    )
    bt_only_indexer = Indexer.create(
        name="bt-only-indexer", url="http://bt-only-indexer/api", kind="bt"
    )
    IndexerDownloadClient.create(indexer=mixed_indexer, download_client=qb_client)
    IndexerDownloadClient.create(indexer=mixed_indexer, download_client=cloud_client)
    IndexerDownloadClient.create(indexer=bt_only_indexer, download_client=qb_client)

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "supported_source_kinds",
        lambda provider_key: (
            frozenset({"magnet", "torrent", "ed2k", "http"})
            if provider_key == "cloud115"
            else frozenset({"magnet", "torrent"})
        ),
    )

    ed2k_size = 5 * 1024**3
    ed2k_uri = (
        f"ed2k://|file|SSNI-001.mp4|{ed2k_size}|0123456789abcdef0123456789abcdef|/"
    )
    mixed_xml = f"""
    <rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <item>
          <title>SSNI-001-LTX</title>
          <guid isPermaLink="false">{ed2k_uri}</guid>
          <link>{ed2k_uri}</link>
          <size>0</size>
          <torznab:attr name="seeders" value="0" />
        </item>
        <item>
          <title>SSNI-001 Magnet</title>
          <guid isPermaLink="false">ltxlib:SSNI-001</guid>
          <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567" />
          <size>2048</size>
          <torznab:attr name="seeders" value="8" />
        </item>
      </channel>
    </rss>
    """
    bt_only_xml = f"""
    <rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <item>
          <title>SSNI-001-ED2K-ONLY</title>
          <link>{ed2k_uri}</link>
          <size>0</size>
          <torznab:attr name="seeders" value="0" />
        </item>
      </channel>
    </rss>
    """

    class _RoutingHttpClient:
        def get(self, url, *, params):
            body = mixed_xml if "mixed-indexer" in url else bt_only_xml
            return httpx.Response(
                200, text=body, request=httpx.Request("GET", url, params=params)
            )

    candidates = search_service.search_candidates(
        movie_number="SSNI-001",
        torznab_client=TorznabClient(client=_RoutingHttpClient()),
    )
    by_title = {item.title: item for item in candidates}

    ed2k_mixed = by_title["SSNI-001-LTX"]
    assert ed2k_mixed.source_kind == "ed2k"
    assert ed2k_mixed.has_compatible_client is True
    assert ed2k_mixed.resolved_client_id == cloud_client.id
    assert [c.id for c in ed2k_mixed.download_clients] == [cloud_client.id]
    assert ed2k_mixed.size_bytes == ed2k_size

    magnet_mixed = by_title["SSNI-001 Magnet"]
    assert magnet_mixed.source_uri.startswith("magnet:")
    assert magnet_mixed.source_kind == "magnet"
    assert magnet_mixed.has_compatible_client is True
    assert magnet_mixed.resolved_client_id == qb_client.id
    assert [c.id for c in magnet_mixed.download_clients] == [
        qb_client.id,
        cloud_client.id,
    ]

    ed2k_bt_only = by_title["SSNI-001-ED2K-ONLY"]
    assert ed2k_bt_only.source_kind == "ed2k"
    assert ed2k_bt_only.has_compatible_client is False
    assert ed2k_bt_only.resolved_client_id == qb_client.id
    assert [c.id for c in ed2k_bt_only.download_clients] == [qb_client.id]


@pytest.mark.parametrize("requested", ["FC2-5006412", "FC2-PPV-5006412"])
def test_torznab_search_treats_fc2_ppv_and_compact_numbers_as_same_movie(
    test_db, requested
):
    _seed_indexers()
    body = """
    <rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <title>good-indexer</title>
        <item>
          <title>FC2-PPV-5006412 1080p</title>
          <link>magnet:?xt=urn:btih:fc2-1</link>
        </item>
        <item>
          <title>FC2 5006412 720p</title>
          <link>magnet:?xt=urn:btih:fc2-2</link>
        </item>
        <item>
          <title>FC2-PPV-5006413 1080p</title>
          <link>magnet:?xt=urn:btih:fc2-3</link>
        </item>
      </channel>
    </rss>
    """

    candidates = search_service.search_candidates(
        movie_number=requested,
        torznab_client=TorznabClient(client=_FakeHttpClient(body=body)),
    )

    assert [candidate.title for candidate in candidates] == [
        "FC2-PPV-5006412 1080p",
        "FC2 5006412 720p",
    ]


def test_torznab_search_preserves_prefixed_numbers_and_prefers_release_title(test_db):
    _seed_indexers()
    prefixed_body = """
    <rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <title>good-indexer</title>
        <item>
          <title>259LUXU-077 1080p</title>
          <link>magnet:?xt=urn:btih:luxu-1</link>
        </item>
        <item>
          <title>LUXU-077 720p</title>
          <link>magnet:?xt=urn:btih:luxu-2</link>
        </item>
        <item>
          <title>259LUXU-078 1080p</title>
          <link>magnet:?xt=urn:btih:luxu-3</link>
        </item>
      </channel>
    </rss>
    """
    prefixed_candidates = search_service.search_candidates(
        movie_number="259LUXU-077",
        torznab_client=TorznabClient(client=_FakeHttpClient(body=prefixed_body)),
    )
    assert [c.title for c in prefixed_candidates] == [
        "259LUXU-077 1080p",
        "LUXU-077 720p",
    ]

    desc_noise_body = """
    <rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <title>good-indexer</title>
        <item>
          <title>SSNI-001 1080p</title>
          <description>same uploader as FC2-123456</description>
          <link>magnet:?xt=urn:btih:ssni-1</link>
        </item>
      </channel>
    </rss>
    """
    desc_candidates = search_service.search_candidates(
        movie_number="SSNI-001",
        torznab_client=TorznabClient(client=_FakeHttpClient(body=desc_noise_body)),
    )
    assert [c.release_title for c in desc_candidates] == ["SSNI-001 1080p"]

    # 主标题无番号且含 [HD1080] 编码标签、真实番号在 description 时不能误杀。
    hd_tag_body = """
    <rss xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <title>good-indexer</title>
        <item>
          <title>高清无码 [HD1080] 中文字幕</title>
          <description>SSNI-001 完整版</description>
          <link>magnet:?xt=urn:btih:ssni-2</link>
        </item>
      </channel>
    </rss>
    """
    hd_candidates = search_service.search_candidates(
        movie_number="SSNI-001",
        torznab_client=TorznabClient(client=_FakeHttpClient(body=hd_tag_body)),
    )
    assert [c.release_title for c in hd_candidates] == ["高清无码 [HD1080] 中文字幕"]
