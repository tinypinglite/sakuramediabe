import pytest

from src.model import MediaLibrary


@pytest.fixture()
def auth_headers(client, account_user) -> dict[str, str]:
    response = client.post(
        "/auth/tokens",
        json={"username": account_user.username, "password": "password123"},
    )
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture()
def make_library(test_db):
    counter = 0

    def _create(
        name: str | None = None,
        *,
        provider_key: str = "demo",
        provider_config: dict | None = None,
        account_key: str | None = None,
    ) -> MediaLibrary:
        nonlocal counter
        counter += 1
        return MediaLibrary.create(
            name=name or f"library-{counter}",
            provider_key=provider_key,
            provider_config=provider_config or {},
            account_key=account_key,
        )

    return _create
