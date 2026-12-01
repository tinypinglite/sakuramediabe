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

    client = TorznabClient()
    try:
        assert client.client.timeout.read == 75.0
    finally:
        client.client.close()
