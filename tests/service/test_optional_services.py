import pytest
import toml

from src.api.exception.errors import ApiError
from src.config.config import (
    ImageSearch,
    Qdrant,
    Settings,
    ensure_runtime_config,
    initialize_optional_services,
    settings,
)
from src.config.optional_services import (
    capabilities,
    job_disabled_reason,
    require_image_search,
)
from src.service.system import config_service


@pytest.mark.parametrize("existing", [False, True])
def test_initialization_distinguishes_existing_database_and_preserves_choices(
    tmp_path, monkeypatch, existing
):
    path = tmp_path / "config.toml"
    path.write_text('[logging]\nlevel="DEBUG"\n', encoding="utf-8")
    monkeypatch.setitem(Settings.model_config, "toml_file", path)
    monkeypatch.setattr(settings, "qdrant", Qdrant())
    monkeypatch.setattr(settings, "image_search", ImageSearch())

    initialize_optional_services(existing_deployment=existing)
    values = toml.load(path)
    assert values["qdrant"]["enabled"] is existing
    assert values["image_search"]["enabled"] is existing
    assert values["logging"]["level"] == "DEBUG"

    values["qdrant"]["enabled"] = False
    values["image_search"]["enabled"] = True
    path.write_text(toml.dumps(values), encoding="utf-8")
    initialize_optional_services(existing_deployment=not existing)
    assert toml.load(path) == values


@pytest.mark.parametrize("existing", [False, True])
def test_initialization_missing_config_behavior(tmp_path, monkeypatch, existing):
    path = tmp_path / "config.toml"
    monkeypatch.setitem(Settings.model_config, "toml_file", path)
    monkeypatch.setattr(settings, "qdrant", Qdrant())
    monkeypatch.setattr(settings, "image_search", ImageSearch())

    initialize_optional_services(existing_deployment=existing)
    if existing:
        values = toml.load(path)
        assert values["qdrant"]["enabled"] is True
        assert values["image_search"]["enabled"] is True
    else:
        assert not path.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_runtime_bootstrap_sets_optional_service_defaults(
    tmp_path, monkeypatch, existing
):
    path = tmp_path / "config.toml"
    monkeypatch.setitem(Settings.model_config, "toml_file", path)
    monkeypatch.setattr(settings.auth, "secret_key", "test-secret")
    monkeypatch.setattr(settings.auth, "file_signature_secret", "test-file-secret")

    assert ensure_runtime_config(existing_deployment=existing) is True
    values = toml.load(path)
    assert values["qdrant"]["enabled"] is existing
    assert values["image_search"]["enabled"] is existing


@pytest.mark.parametrize(
    ("qdrant", "image", "expected"),
    [(False, False, False), (True, False, False), (True, True, True), (False, True, False)],
)
def test_effective_capabilities(monkeypatch, qdrant, image, expected):
    monkeypatch.setattr(settings.qdrant, "enabled", qdrant)
    monkeypatch.setattr(settings.image_search, "enabled", image)

    assert capabilities() == {"movie_similarity": qdrant, "image_search": expected}
    assert bool(job_disabled_reason("image_search_index")) is not expected
    assert bool(job_disabled_reason("movie_visual_appeal_sync")) is not expected
    assert bool(job_disabled_reason("movie_similarity_recompute")) is not qdrant
    assert job_disabled_reason("media_thumbnail") is None
    if not expected:
        with pytest.raises(ApiError):
            require_image_search()


def test_saving_optional_services_requires_restart_and_keeps_runtime(
    monkeypatch, tmp_path
):
    path = tmp_path / "config.toml"
    path.write_text(
        "[qdrant]\nenabled=false\n[image_search]\nenabled=false\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(Settings.model_config, "toml_file", path)
    monkeypatch.setattr(settings.qdrant, "enabled", False)
    monkeypatch.setattr(settings.image_search, "enabled", False)

    with pytest.raises(ApiError):
        config_service.update_config({"image_search": {"enabled": True}})

    result = config_service.update_config(
        {"qdrant": {"enabled": True}, "image_search": {"enabled": True}}
    )
    assert result.restart_required == ["app"]
    assert toml.load(path)["qdrant"]["enabled"] is True
    assert settings.qdrant.enabled is False
