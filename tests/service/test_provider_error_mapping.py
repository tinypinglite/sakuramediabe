import pytest

from src.plugins.provider_protocol import ProviderOperationError
from src.service.playback.provider_helpers import provider_error
from src.service.transfers.downloads.common import (
    provider_error as downloads_provider_error,
)


@pytest.mark.parametrize("mapper", [provider_error, downloads_provider_error])
@pytest.mark.parametrize(
    ("code", "status_code"),
    [
        ("authentication_failed", 401),
        ("unavailable", 503),
        ("invalid_config", 422),
        ("unsupported", 422),
        ("source_not_found", 404),
        ("task_not_managed", 409),
        ("source_blacklisted", 422),
    ],
)
def test_provider_error_mappers_use_bundle_contract_statuses(mapper, code, status_code):
    error = ProviderOperationError(
        provider_key="demo",
        operation="test",
        code=code,
        safe_message="provider failure",
        retryable=True,
    )

    api_error = mapper(error)
    assert api_error.status_code == status_code
    assert api_error.code == f"provider_{code}"
    assert api_error.details == {"provider_key": "demo", "operation": "test"}


def test_provider_error_can_omit_details():
    error = ProviderOperationError(
        provider_key="demo",
        operation="test",
        code="source_blacklisted",
        safe_message="blocked",
        retryable=False,
    )

    api_error = provider_error(error, include_details=False)
    assert api_error.status_code == 422
    assert api_error.details is None
