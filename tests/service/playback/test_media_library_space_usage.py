from types import SimpleNamespace

import pytest

from src.model import MediaLibrary
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
    StorageSpaceUsage,
)
from src.service.playback import media_library_service


@pytest.fixture(autouse=True)
def clear_space_usage_cache():
    media_library_service._SPACE_USAGE_CACHE.clear()
    yield
    media_library_service._SPACE_USAGE_CACHE.clear()


def _library(name="Main", account_key=None):
    return MediaLibrary.create(
        name=name,
        provider_key="demo",
        provider_config={},
        account_key=account_key,
    )


def test_storage_space_usage_reports_values_and_caches_by_account(
    test_db, monkeypatch
):
    first = _library(name="First", account_key="uid-1")
    second = _library(name="Second", account_key="uid-1")
    usage = StorageSpaceUsage(total_bytes=1000, used_bytes=750, free_bytes=250)
    calls: list[int] = []

    def _storage_for(_handle):
        calls.append(1)
        return SimpleNamespace(get_space_usage=lambda: usage)

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", _storage_for)

    assert media_library_service.storage_space_usages() == {
        first.id: usage,
        second.id: usage,
    }
    assert media_library_service.storage_space_usages() == {
        first.id: usage,
        second.id: usage,
    }
    assert len(calls) == 1


@pytest.mark.parametrize(
    "factory",
    [
        lambda _h: SimpleNamespace(),
        lambda _h: (_ for _ in ()).throw(ProviderUnavailableError("demo")),
        lambda _h: (_ for _ in ()).throw(
            ProviderOperationError(
                provider_key="demo",
                operation="get_space_usage",
                code="unavailable",
                safe_message="provider failure",
                retryable=True,
            )
        ),
    ],
)
def test_storage_space_usage_skips_unsupported_or_failing_providers(
    test_db, monkeypatch, factory
):
    _library()
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", factory)

    assert media_library_service.storage_space_usages() == {}
