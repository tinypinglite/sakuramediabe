from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.config.config import Plugins
from src.plugins import HOST_API_VERSION
from src.plugins.contracts import PluginExtension
from src.plugins.extensions.media_provider import (
    MEDIA_PROVIDER_EXTENSION_KEY,
    validate_media_provider_extension,
)
from src.plugins.loader import PLUGIN_LOAD_ERRORS, load_enabled_plugins
from src.plugins.provider_protocol import (
    STORAGE_PROVIDER_METHODS,
    BrowsePage,
    ClipArtifact,
    ConfigField,
    DownloadClientHandle,
    LibraryHandle,
    LibraryLoginSpec,
    MediaProviderRegistry,
    PreparedLibrary,
    PreparedLibraryLogin,
    ProviderOperationError,
    RemoteDownloadTask,
    StorageSpaceUsage,
    ThumbnailGeneration,
    WebLoginCookieCapture,
    WebLoginLocalStorageCapture,
    supports_import_source_validation,
    supports_space_usage,
)


def _make_storage_class():
    # 只用于协议检查与 lazy 构造验证，方法体无业务逻辑。
    class _Storage:
        browse = lambda self, *, parent_ref, cursor, limit: BrowsePage(entries=(), next_cursor=None)
        scan_import_source = lambda self, *, source_ref: ()
        read_import_file = lambda self, *, source: None
        delete_import_file = lambda self, *, receipt: None
        stage_import_file = lambda self, *, source, placement, source_disposition, operation_key: None
        finalize_import = lambda self, *, receipt: None
        abort_import = lambda self, *, receipt: None
        delete_media = lambda self, *, media: None
        compute_file_hash = lambda self, *, media: "test-file-hash"
        generate_thumbnails = lambda self, *, media, workspace: ThumbnailGeneration(expected_count=0, artifacts=())
        create_clip = lambda self, *, media, start_offset_seconds, end_offset_seconds, workspace: ClipArtifact(relative_path="clip.mp4")
        get_space_usage = lambda self: StorageSpaceUsage(total_bytes=100, used_bytes=40, free_bytes=60)

        async def handle_playback(self, *, media, context):
            raise NotImplementedError

    return _Storage


_Storage = _make_storage_class()


class _Bundle:
    provider_key = "demo"
    display_name = "Demo"
    library_config_fields = (
        ConfigField(key="cookie", label="Cookie", input="secret", required=True),
    )
    playback_deliveries = ("proxy",)
    downloads = None
    library_login = None

    def __init__(self):
        self.calls: list[str] = []

    def prepare_library(self, *, submitted_config, previous):
        self.calls.append("prepare_library")
        return PreparedLibrary(provider_config=submitted_config, account_key=None)

    def build_storage(self, *, library):
        self.calls.append("build_storage")
        return _Storage()

    def resolve_library_login(self, *, captured):
        return PreparedLibraryLogin(
            provider_config={"cookie": captured["cookie"]},
            account_key="account",
        )


class _DownloadProvider:
    def submit(self, *, submission):
        return RemoteDownloadTask(
            remote_id="1",
            name=submission.display_name,
            state="queued",
            progress=0,
            completed_source_ref=None,
        )

    def list_tasks(self):
        return ()

    def delete_task(self, *, remote_id, delete_files):
        return None


class _Downloads:
    config_fields = ()

    def prepare_client(self, *, submitted_config, library, previous):
        return submitted_config

    def test_client(self, *, submitted_config, library):
        return None

    def build(self, *, client):
        return _DownloadProvider()


def _validate(bundle: _Bundle):
    return validate_media_provider_extension(
        plugin_id="demo_plugin",
        extension=PluginExtension(key=MEDIA_PROVIDER_EXTENSION_KEY, data=bundle),
    )


def test_import_source_validation_is_optional_provider_capability():
    assert "validate_import_source" not in STORAGE_PROVIDER_METHODS
    assert supports_import_source_validation(object()) is False
    assert supports_import_source_validation(_Storage()) is False

    class ValidatingStorage:
        def validate_import_source(self, *, source_ref, source_disposition):
            return None

    assert supports_import_source_validation(ValidatingStorage()) is True


def test_provider_operation_error_rejects_unknown_code():
    with pytest.raises(ValueError, match="unsupported provider operation error code"):
        ProviderOperationError(
            provider_key="demo",
            operation="test",
            code="unknown",  # type: ignore[arg-type]
            safe_message="provider failure",
            retryable=False,
        )


def test_media_provider_validator_does_not_construct_provider():
    bundle = _Bundle()
    assert _validate(bundle) is bundle
    assert bundle.calls == []


@pytest.mark.parametrize(
    ("deliveries", "message"),
    (
        ((), "不能为空"),
        (("redirect",), "必须包含 proxy"),
        (("proxy", "proxy"), "不可重复"),
        (("proxy", "unknown"), "包含不支持的方式"),
    ),
)
def test_media_provider_validator_requires_supported_playback_deliveries(
    deliveries, message
):
    bundle = _Bundle()
    bundle.playback_deliveries = deliveries

    with pytest.raises(ValueError, match=message):
        _validate(bundle)


@pytest.mark.parametrize(
    ("target", "field_name", "value", "error", "message"),
    (
        ("bundle", "display_name_i18n", "Local", TypeError, "display_name_i18n"),
        ("bundle", "display_name_i18n", {"en": 1}, TypeError, "display_name_i18n"),
        ("bundle", "display_name_i18n", {"": "Local"}, ValueError, "display_name_i18n"),
        ("field", "label_i18n", "Token", TypeError, "label_i18n"),
        ("field", "description_i18n", ["Description"], TypeError, "description_i18n"),
        ("field", "hint_i18n", {"en": 1}, TypeError, "hint_i18n"),
        ("field", "label_i18n", {"": "Token"}, ValueError, "label_i18n"),
    ),
)
def test_media_provider_validator_rejects_invalid_i18n_maps(
    target, field_name, value, error, message
):
    bundle = _Bundle()
    if target == "bundle":
        setattr(bundle, field_name, value)
    else:
        bundle.library_config_fields = (
            ConfigField(
                key="cookie",
                label="Cookie",
                input="secret",
                required=True,
                **{field_name: value},
            ),
        )

    with pytest.raises(error, match=message):
        _validate(bundle)


def test_media_provider_validator_accepts_config_field_i18n():
    bundle = _Bundle()
    bundle.library_config_fields = (
        ConfigField(
            key="cookie",
            label="Cookie",
            input="secret",
            required=True,
            label_i18n={"en": "Cookie"},
            description_i18n={"en": "Session cookie"},
            hint_i18n={"en": "Paste it"},
        ),
    )
    assert _validate(bundle) is bundle


def test_media_provider_validator_library_login_contract():
    bundle = _Bundle()
    bundle.library_login = LibraryLoginSpec(
        start_url="https://example.com/login",
        allowed_hosts=("example.com",),
        cookie_captures=(
            WebLoginCookieCapture(
                url="https://example.com/",
                capture_names=("SESSION",),
                required_names=("SESSION",),
            ),
        ),
        local_storage_captures=(
            WebLoginLocalStorageCapture(
                origin="https://example.com",
                required_json_keys=("refresh_token",),
            ),
        ),
        managed_config_keys=("cookie",),
    )
    assert _validate(bundle) is bundle

    bundle.resolve_library_login = None
    with pytest.raises(TypeError, match="resolve_library_login"):
        _validate(bundle)


@pytest.mark.parametrize(
    ("spec", "message"),
    (
        (
            LibraryLoginSpec(
                start_url="http://example.com/login",
                allowed_hosts=("example.com",),
                managed_config_keys=("cookie",),
            ),
            "HTTPS",
        ),
        (
            LibraryLoginSpec(
                start_url="https://example.com/login",
                allowed_hosts=("https://example.com",),
                managed_config_keys=("cookie",),
            ),
            "主机名",
        ),
        (
            LibraryLoginSpec(
                start_url="https://example.com/login",
                allowed_hosts=("example.com",),
                cookie_captures=(
                    WebLoginCookieCapture(
                        url="https://example.com/",
                        capture_names=("SESSION",),
                        required_names=("MISSING",),
                    ),
                ),
                managed_config_keys=("cookie",),
            ),
            "required_names",
        ),
        (
            LibraryLoginSpec(
                start_url="https://example.com/login",
                allowed_hosts=("example.com",),
                managed_config_keys=("unknown",),
            ),
            "未知字段",
        ),
    ),
)
def test_media_provider_validator_rejects_invalid_library_login(spec, message):
    bundle = _Bundle()
    bundle.library_login = spec

    with pytest.raises(ValueError, match=message):
        _validate(bundle)


def test_media_provider_registry_builds_and_unloads_storage():
    bundle = _Bundle()
    bundle.downloads = _Downloads()
    registration = type(
        "Registration",
        (),
        {
            "plugin_id": "demo_plugin",
            "host_api_version": HOST_API_VERSION,
            "extensions": (
                PluginExtension(key=MEDIA_PROVIDER_EXTENSION_KEY, data=bundle),
            ),
        },
    )()
    registry = MediaProviderRegistry()
    assert registry.replace((registration,)) == set()
    library = LibraryHandle(
        library_id=1,
        provider_key="demo",
        provider_config={"cookie": "opaque"},
        account_key=None,
    )
    storage = registry.storage_for(library=library)
    assert isinstance(storage, _Storage)
    assert supports_space_usage(storage)
    assert bundle.calls == ["build_storage"]
    client = DownloadClientHandle(client_id=1, library=library, provider_config={})
    assert isinstance(registry.download_for(client), _DownloadProvider)

    bundle.downloads = None
    with pytest.raises(ProviderOperationError) as error:
        registry.download_for(client)
    assert error.value.code == "unsupported"
    assert error.value.provider_key == "demo"


def test_remote_download_task_requires_ref_only_when_completed():
    with pytest.raises(ValueError):
        RemoteDownloadTask(
            remote_id="1", name="x", state="completed", progress=1, completed_source_ref=None
        )
    with pytest.raises(ValueError):
        RemoteDownloadTask(
            remote_id="1", name="x", state="completed", progress=1, completed_source_ref={}
        )
    with pytest.raises(ValueError):
        RemoteDownloadTask(
            remote_id="1",
            name="x",
            state="queued",
            progress=0,
            completed_source_ref={"opaque": True},
        )


@pytest.mark.parametrize("remote_id", (None, "", " ", 123))
def test_remote_download_task_requires_non_empty_remote_id(remote_id):
    with pytest.raises(ValueError):
        RemoteDownloadTask(
            remote_id=remote_id,
            name="x",
            state="queued",
            progress=0,
            completed_source_ref=None,
        )


def _write_bundle_plugin(root: Path, plugin_id: str, provider_key: str) -> None:
    package = root / plugin_id
    package.mkdir(parents=True)
    (package / "manifest.json").write_text(
        json.dumps(
            {
                "plugin_id": plugin_id,
                "display_name": plugin_id,
                "version": "1.0.0",
                "host_api_version": HOST_API_VERSION,
            }
        ),
        encoding="utf-8",
    )
    (package / "__init__.py").write_text(
        f"""from src.plugins import HOST_API_VERSION, PluginExtension, PluginRegistration
from src.plugins.provider_protocol import BrowsePage, ClipArtifact, PreparedLibrary, ThumbnailGeneration

class Storage:
    def browse(self, *, parent_ref, cursor, limit): return BrowsePage(entries=(), next_cursor=None)
    def scan_import_source(self, *, source_ref): return ()
    def read_import_file(self, *, source): raise NotImplementedError
    def delete_import_file(self, *, receipt): pass
    def stage_import_file(self, *, source, placement, source_disposition, operation_key): raise NotImplementedError
    def finalize_import(self, *, receipt): pass
    def abort_import(self, *, receipt): pass
    def delete_media(self, *, media): pass
    def compute_file_hash(self, *, media): return 'test-file-hash'
    async def handle_playback(self, *, media, context): raise NotImplementedError
    def generate_thumbnails(self, *, media, workspace): return ThumbnailGeneration(expected_count=0, artifacts=())
    def create_clip(self, *, media, start_offset_seconds, end_offset_seconds, workspace): return ClipArtifact(relative_path='clip.mp4')

class Bundle:
    provider_key = {provider_key!r}
    display_name = 'Demo'
    library_config_fields = ()
    playback_deliveries = ('proxy',)
    downloads = None
    def prepare_library(self, *, submitted_config, previous): return PreparedLibrary(provider_config=submitted_config, account_key=None)
    def build_storage(self, *, library): return Storage()

def register(context):
    return PluginRegistration(
        plugin_id={plugin_id!r}, display_name='Demo', version='1.0.0',
        host_api_version=HOST_API_VERSION,
        extensions=(PluginExtension(key='media.provider', data=Bundle()),),
    )
""",
        encoding="utf-8",
    )


def test_loader_isolates_duplicate_media_provider_key(tmp_path):
    _write_bundle_plugin(tmp_path, "first", "same")
    _write_bundle_plugin(tmp_path, "second", "same")
    PLUGIN_LOAD_ERRORS.clear()
    loaded = load_enabled_plugins(
        Plugins(enabled=["first", "second"]),
        root_dir=tmp_path,
    )
    assert [registration.plugin_id for registration in loaded] == ["first"]
    assert PLUGIN_LOAD_ERRORS["second"]["stage"] == "provider_registry"


def test_media_provider_registry_handles_optional_capability_attributes_gracefully():
    bundle = _Bundle()
    bundle.downloads = _Downloads()
    registration = type(
        "Reg",
        (),
        {
            "plugin_id": "demo_plugin",
            "host_api_version": HOST_API_VERSION,
            "extensions": (
                PluginExtension(key=MEDIA_PROVIDER_EXTENSION_KEY, data=bundle),
            ),
        },
    )()
    registry = MediaProviderRegistry()
    assert registry.replace((registration,)) == set()
    # _Bundle 未声明 supports_in_place_import，_Downloads 未声明 supports_torrent_bytes / supported_source_kinds
    assert registry.supports_in_place_import("demo") is False
    assert registry.supports_torrent_bytes("demo") is False
    assert registry.supported_source_kinds("demo") == frozenset({"magnet", "torrent"})


def test_download_quota_protocol_and_error_mapping():
    from datetime import datetime, timezone

    from src.plugins.provider_protocol import DownloadQuota, supports_download_quota
    from src.service.playback.provider_helpers import provider_error

    assert supports_download_quota(_DownloadProvider()) is False

    class QuotaProvider(_DownloadProvider):
        def get_download_quota(self) -> DownloadQuota:
            return DownloadQuota(remaining=10, total=100, used=90, period="month")

    provider = QuotaProvider()
    assert supports_download_quota(provider) is True
    assert provider.get_download_quota().remaining == 10

    reset_at = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
    api_err = provider_error(
        ProviderOperationError(
            provider_key="demo",
            operation="submit_download",
            code="quota_exceeded",
            safe_message="配额已用尽",
            retryable=False,
            reset_at=reset_at,
        )
    )
    assert api_err.status_code == 429
    assert api_err.code == "provider_quota_exceeded"
    assert api_err.details == {
        "provider_key": "demo",
        "operation": "submit_download",
        "reset_at": "2026-12-11T00:00:00+00:00",
    }


def test_supported_content_hashes_for_validates_declaration_and_probe():
    from src.plugins.provider_protocol import (
        MediaContentHashes,
        supported_content_hashes_for,
    )

    assert supported_content_hashes_for(object()) == frozenset()

    class BadProbeOnly:
        supported_content_hashes = frozenset({"sha1"})

    assert supported_content_hashes_for(BadProbeOnly()) == frozenset()

    class GoodStorage:
        supported_content_hashes = {"sha1", "unknown_kind"}

        def probe_content_hashes(self, *, media):
            return MediaContentHashes(content_sha1="a" * 40)

    assert supported_content_hashes_for(GoodStorage()) == frozenset({"sha1"})

