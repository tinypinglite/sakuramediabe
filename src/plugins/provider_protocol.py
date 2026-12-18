"""Host-facing media provider bundle protocol (v2).

Provider plugins may import these types without importing host models, services,
or a concrete provider implementation.  The bundle is intentionally opaque to
the host: refs and provider configuration are only stored and passed back.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypeAlias, TypeGuard

from starlette.requests import Request
from starlette.responses import Response

JsonObject: TypeAlias = dict[str, Any]
ScanProgressCallback: TypeAlias = Callable[[JsonObject], None]
PlaybackDelivery: TypeAlias = Literal["proxy", "redirect"]
MergedPlaybackFormat: TypeAlias = Literal["mp4", "hls"]
LibraryMode: TypeAlias = Literal["managed", "external_scan"]
ExternalScanEntryKind: TypeAlias = Literal["video", "subtitle", "nfo", "image", "other"]
DownloadSourceKind: TypeAlias = Literal["magnet", "torrent", "ed2k", "http"]
DownloadQuotaPeriod: TypeAlias = Literal["day", "month", "unknown"]
ContentHashKind: TypeAlias = Literal["md5", "sha1", "gcid"]
CONTENT_HASH_KINDS: frozenset[ContentHashKind] = frozenset({"md5", "sha1", "gcid"})
TransferSkipReason: TypeAlias = Literal[
    "target_not_available",
    "source_missing_sha1",
    "source_missing_md5",
]
TRANSFER_SKIP_REASONS: frozenset[TransferSkipReason] = frozenset(
    {"target_not_available", "source_missing_sha1", "source_missing_md5"}
)
DOWNLOAD_SOURCE_KINDS: frozenset[DownloadSourceKind] = frozenset(
    {"magnet", "torrent", "ed2k", "http"}
)
DEFAULT_DOWNLOAD_SOURCE_KINDS: frozenset[DownloadSourceKind] = frozenset(
    {"magnet", "torrent"}
)
MEDIA_PROVIDER_EXTENSION_KEY = "media.provider"


@dataclass(frozen=True)
class ConnectionHandle:
    """存储连接句柄：承载账号凭据、限流归属与连接级配置。"""

    connection_id: int
    provider_key: str
    connection_config: JsonObject
    account_key: str | None = None


@dataclass(frozen=True)
class LibraryHandle:
    library_id: int
    provider_key: str
    provider_config: JsonObject
    account_key: str | None = None
    library_mode: LibraryMode = "managed"
    library_config: JsonObject | None = None
    connection: ConnectionHandle | None = None

    @property
    def effective_library_config(self) -> JsonObject:
        if self.library_config is not None:
            return self.library_config
        return self.provider_config

    @property
    def effective_connection_config(self) -> JsonObject:
        if self.connection is not None:
            return self.connection.connection_config
        return self.provider_config


@dataclass(frozen=True)
class MediaHandle:
    media_id: int
    library: LibraryHandle
    storage_ref: JsonObject
    file_name: str
    file_size_bytes: int
    duration_seconds: int
    content_md5: str | None = None
    content_sha1: str | None = None
    content_gcid: str | None = None


@dataclass(frozen=True)
class DownloadClientHandle:
    client_id: int
    library: LibraryHandle
    provider_config: JsonObject


@dataclass(frozen=True)
class ConfigField:
    key: str
    label: str
    input: Literal["text", "secret", "path"]
    required: bool
    description: str | None = None
    multiline: bool = False
    read_only: bool = False
    hint: str | None = None
    # 可选多语言展示文案；宿主在返回 provider catalog 时解析。
    label_i18n: dict[str, str] | None = None
    description_i18n: dict[str, str] | None = None
    hint_i18n: dict[str, str] | None = None


ProviderDiagnosticCheckStatus: TypeAlias = Literal["ok", "warning", "failed", "skipped"]
ProviderDiagnosticStatus: TypeAlias = Literal["ok", "warning", "failed"]


@dataclass(frozen=True)
class ProviderDiagnosticCheck:
    key: str
    status: ProviderDiagnosticCheckStatus
    code: str
    message: str
    details: JsonObject | None = None


@dataclass(frozen=True)
class ProviderDiagnosticReport:
    status: ProviderDiagnosticStatus
    checks: tuple[ProviderDiagnosticCheck, ...]


@dataclass(frozen=True)
class PreparedConnection:
    """连接级配置校验与标准化结果。"""

    connection_config: JsonObject
    account_key: str | None
    account_label: str | None = None


@dataclass(frozen=True)
class PreparedLibraryConfig:
    """库级配置校验与标准化结果（不再包含账号凭据与 account_key）。"""

    library_config: JsonObject


@dataclass(frozen=True)
class ScanRootSpec:
    """外部扫描库单个扫描根目录声明。"""

    root_key: str
    root_ref: JsonObject
    display_path: str


@dataclass(frozen=True)
class ExternalScanEntry:
    """外部目录树快照中的单个常规文件条目。"""

    source_ref: JsonObject
    relative_path: str
    name: str
    kind: ExternalScanEntryKind
    size_bytes: int
    modified_at: datetime | None
    external_file_id: str | None = None
    content_md5: str | None = None
    content_sha1: str | None = None
    content_gcid: str | None = None


@dataclass(frozen=True)
class IndexedExternalMedia:
    """原地只读索引外部文件的结果，不发生复制或搬运。"""

    storage_ref: JsonObject
    size_bytes: int
    duration_seconds: int | None
    video_info: JsonObject | None
    resolution: str | None = None
    external_file_id: str | None = None
    content_md5: str | None = None
    content_sha1: str | None = None
    content_gcid: str | None = None


@dataclass(frozen=True)
class PreparedLibrary:
    provider_config: JsonObject
    account_key: str | None


@dataclass(frozen=True)
class WebLoginCookieCapture:
    """Cookie fields the host should collect from a provider login page."""

    url: str
    capture_names: tuple[str, ...]
    required_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class WebLoginLocalStorageCapture:
    """Local-storage entries the host should collect from one web origin."""

    origin: str
    required_json_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class LibraryLoginSpec:
    """Provider-declared web login flow rendered by the host frontend."""

    start_url: str
    allowed_hosts: tuple[str, ...]
    cookie_captures: tuple[WebLoginCookieCapture, ...] = ()
    local_storage_captures: tuple[WebLoginLocalStorageCapture, ...] = ()
    managed_config_keys: tuple[str, ...] = ()
    timeout_seconds: int = 300
    mode: Literal["webview"] = "webview"


@dataclass(frozen=True)
class PreparedLibraryLogin:
    """Result of resolving captured login material into provider credentials."""

    provider_config: JsonObject
    account_key: str | None
    account_label: str | None = None


@dataclass(frozen=True)
class BrowseEntry:
    source_ref: JsonObject
    name: str
    entry_type: Literal["file", "directory"]
    size_bytes: int | None
    modified_at: datetime | None
    is_video: bool


@dataclass(frozen=True)
class BrowsePage:
    entries: tuple[BrowseEntry, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class ImportFile:
    source_ref: JsonObject
    name: str
    relative_path: str
    size_bytes: int
    is_video: bool


@dataclass(frozen=True)
class ImportFileContent:
    content: bytes
    deletion_receipt: JsonObject


@dataclass(frozen=True)
class ImportPlacement:
    relative_path: str


@dataclass(frozen=True)
class StagedMedia:
    storage_ref: JsonObject
    receipt: JsonObject
    size_bytes: int
    duration_seconds: int | None
    video_info: JsonObject | None
    # Optional provider-observed dimensions. The host validates and persists a
    # canonical "WxH" value when creating Media.
    resolution: str | None = None
    content_md5: str | None = None
    content_sha1: str | None = None
    content_gcid: str | None = None


@dataclass(frozen=True)
class MediaContentHashes:
    """Provider-reported native content hashes without downloading file bytes."""

    content_md5: str | None = None
    content_sha1: str | None = None
    content_gcid: str | None = None


@dataclass(frozen=True)
class MediaTransferSourceInfo:
    """Metadata safe to expose from a source provider to a target provider."""

    file_name: str
    size_bytes: int
    content_md5: str | None = None
    content_sha1: str | None = None
    content_gcid: str | None = None


class MediaTransferReader(Protocol):
    """Seekable byte reader deliberately narrower than a local file object."""

    def read(self, size: int = -1) -> bytes: ...

    def seek(self, offset: int, whence: int = 0) -> int: ...


class MediaTransferSource(Protocol):
    """A stable source snapshot whose provider-owned details stay private."""

    info: MediaTransferSourceInfo

    def open_reader(self) -> AbstractContextManager[MediaTransferReader]: ...

    def assert_unchanged(self) -> None: ...


@dataclass(frozen=True)
class StagedMediaTransfer:
    """Opaque result of a target provider's optimized transfer attempt."""

    status: Literal["staged", "not_available"]
    storage_ref: JsonObject | None = None
    receipt: JsonObject | None = None
    file_name: str | None = None
    size_bytes: int | None = None
    reason_code: TransferSkipReason | None = None


@dataclass(frozen=True)
class PlaybackContext:
    request: Request
    resource_path: str
    delivery: PlaybackDelivery
    url_for: Callable[[str], str]


@dataclass(frozen=True)
class PlaybackLanePolicy:
    max_concurrent_requests: int = 2
    video_slice_bytes: int = 16 * 1024 * 1024
    audio_slice_bytes: int = 2 * 1024 * 1024
    cache_capacity_bytes: int = 32 * 1024 * 1024
    graceful_drain_seconds: float = 0.08
    rate_limit_backoff_seconds: float = 0.0
    retry_delay_seconds: float = 0.4
    max_attempts: int = 3
    upstream_timeout_seconds: float = 30.0
    idle_connection_timeout_seconds: float = 5.0
    rate_limit_body_marker: str | None = None
    refresh_on_statuses: frozenset[int] = frozenset({401, 403, 410})


@dataclass(frozen=True)
class PlaybackResolvedUrl:
    url: str
    headers: dict[str, str]
    expires_at: float | None = None
    total_size: int | None = None
    content_type: str | None = None


@dataclass(frozen=True)
class LocalFilePlaybackSource:
    identity: tuple[object, ...]
    file_path: Path
    file_size: int
    content_type: str
    policy: PlaybackLanePolicy


@dataclass(frozen=True)
class HttpUrlPlaybackSource:
    identity: tuple[object, ...]
    file_size: int | None
    content_type: str | None
    policy: PlaybackLanePolicy
    resolve_url: Callable[[bool], Awaitable[PlaybackResolvedUrl]]


PlaybackSource: TypeAlias = LocalFilePlaybackSource | HttpUrlPlaybackSource


@dataclass(frozen=True)
class ThumbnailArtifact:
    offset_seconds: int
    relative_path: str


@dataclass(frozen=True)
class ThumbnailGeneration:
    expected_count: int
    artifacts: tuple[ThumbnailArtifact, ...]


class ThumbnailGenerationDeferred(RuntimeError):
    """The source exists but is not ready for thumbnail generation yet."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        max_deferred_attempts: int,
        deferred_backoff_base_seconds: int,
    ) -> None:
        self.error_code = error_code
        self.max_deferred_attempts = max_deferred_attempts
        self.deferred_backoff_base_seconds = deferred_backoff_base_seconds
        super().__init__(message)


class ThumbnailBackendUnavailable(RuntimeError):
    """A library-scoped thumbnail backend failure; do not fail each media."""

    def __init__(self, message: str, *, error_code: str) -> None:
        self.error_code = error_code
        super().__init__(message)


@dataclass(frozen=True)
class ClipArtifact:
    relative_path: str


@dataclass(frozen=True)
class DownloadSubmission:
    source_uri: str
    display_name: str
    # 页面上传的完整种子；支持该能力的 provider 优先使用它，避免纯磁力丢失 tracker。
    torrent_bytes: bytes | None = None
    source_kind: DownloadSourceKind | None = None
    resource_key: str | None = None


@dataclass(frozen=True)
class RemoteDownloadTask:
    remote_id: str
    name: str
    state: Literal["queued", "downloading", "completed", "failed"]
    progress: float
    completed_source_ref: JsonObject | None

    def __post_init__(self) -> None:
        if not isinstance(self.remote_id, str) or not self.remote_id.strip():
            raise ValueError("remote_id must be a non-empty string")
        if self.state not in {"queued", "downloading", "completed", "failed"}:
            raise ValueError(f"unsupported download state: {self.state}")
        if not 0 <= self.progress <= 1:
            raise ValueError("download progress must be between 0 and 1")
        if self.state == "completed" and (
            not isinstance(self.completed_source_ref, dict) or not self.completed_source_ref
        ):
            raise ValueError("completed download must include a non-empty completed_source_ref")
        if self.state != "completed" and self.completed_source_ref is not None:
            raise ValueError("only completed download may include completed_source_ref")


class ProviderOperationError(RuntimeError):
    """Safe, structured error exposed by a provider operation."""

    provider_key: str
    operation: str
    code: Literal[
        "invalid_config",
        "authentication_failed",
        "source_not_found",
        "task_not_managed",
        "source_blacklisted",
        "quota_exceeded",
        "unsupported",
        "unavailable",
    ]
    safe_message: str
    retryable: bool
    reset_at: datetime | None

    def __init__(
        self,
        provider_key: str,
        operation: str,
        code: Literal[
            "invalid_config",
            "authentication_failed",
            "source_not_found",
            "task_not_managed",
            "source_blacklisted",
            "quota_exceeded",
            "unsupported",
            "unavailable",
        ],
        safe_message: str,
        retryable: bool,
        *,
        reset_at: datetime | None = None,
    ) -> None:
        if not isinstance(code, str) or code not in {
            "invalid_config",
            "authentication_failed",
            "source_not_found",
            "task_not_managed",
            "source_blacklisted",
            "quota_exceeded",
            "unsupported",
            "unavailable",
        }:
            raise ValueError(f"unsupported provider operation error code: {code!r}")
        self.provider_key = provider_key
        self.operation = operation
        self.code = code
        self.safe_message = safe_message
        self.retryable = retryable
        self.reset_at = reset_at
        super().__init__(safe_message)


@dataclass(frozen=True)
class DownloadQuota:
    """Provider-reported offline download submission quota."""

    remaining: int | None = None
    total: int | None = None
    used: int | None = None
    period: DownloadQuotaPeriod = "unknown"
    reset_at: datetime | None = None


class DownloadProvider(Protocol):
    def submit(self, *, submission: DownloadSubmission) -> RemoteDownloadTask: ...

    def list_tasks(self) -> tuple[RemoteDownloadTask, ...]: ...

    def delete_task(self, *, remote_id: str, delete_files: bool) -> None: ...


class DownloadQuotaProvider(Protocol):
    """Optional capability for reporting remaining offline download quota."""

    def get_download_quota(self) -> DownloadQuota: ...


class StorageProvider(Protocol):
    def browse(
        self, *, parent_ref: JsonObject | None, cursor: str | None, limit: int
    ) -> BrowsePage: ...

    def scan_import_source(
        self, *, source_ref: JsonObject,
        progress_callback: ScanProgressCallback | None = None,
    ) -> Iterable[ImportFile]: ...

    def read_import_file(self, *, source: ImportFile) -> ImportFileContent: ...

    def delete_import_file(self, *, receipt: JsonObject) -> None: ...

    def stage_import_file(
        self,
        *,
        source: ImportFile,
        placement: ImportPlacement,
        source_disposition: Literal["keep", "delete_after_commit", "in_place"],
        operation_key: str,
    ) -> StagedMedia: ...

    def finalize_import(self, *, receipt: JsonObject) -> None: ...

    def abort_import(self, *, receipt: JsonObject) -> None: ...

    def delete_media(self, *, media: MediaHandle) -> None: ...

    def compute_file_hash(self, *, media: MediaHandle) -> str: ...

    async def handle_playback(
        self, *, media: MediaHandle, context: PlaybackContext
    ) -> Response: ...

    def generate_thumbnails(
        self, *, media: MediaHandle, workspace: Path,
        progress_callback: Callable[[str], None] | None = None,
    ) -> ThumbnailGeneration: ...

    def create_clip(
        self,
        *,
        media: MediaHandle,
        start_offset_seconds: int,
        end_offset_seconds: int,
        workspace: Path,
    ) -> ClipArtifact: ...


class StoragePlaybackSourceProvider(Protocol):
    """可选能力：返回可供宿主统一切片车道与虚拟 MP4 重交错使用的底层播放源。"""

    async def open_playback_source(
        self, *, media: MediaHandle, context: PlaybackContext
    ) -> PlaybackSource: ...


class StorageMergedPlaybackProvider(Protocol):
    """Optional capability for playing ordered media parts as one stream."""

    async def handle_merged_playback(
        self,
        *,
        medias: tuple[MediaHandle, ...],
        context: PlaybackContext,
    ) -> Response: ...


class StorageMergedPlaybackPreflightProvider(Protocol):
    """Optional capability for validating a merged stream before its URL is issued."""

    def preflight_merged_playback(self, *, medias: tuple[MediaHandle, ...]) -> None: ...


class MediaProviderMergedPlaybackBundle(Protocol):
    """Optional bundle declaration paired with ``StorageMergedPlaybackProvider``."""

    merged_playback_format: MergedPlaybackFormat


class StorageImportSourceIdentityProvider(Protocol):
    """Optional capability for recognizing an unchanged import source at its current location.

    Equal identities must represent the same unchanged source at the same location;
    renaming or moving a source must produce a different identity.
    """

    def get_import_source_identity(self, *, source: ImportFile) -> str | None: ...


class StorageImportSourceValidationProvider(Protocol):
    """可选能力：同步拒绝与媒体库根重叠的导入源。"""

    def validate_import_source(
        self, *, source_ref: JsonObject, source_disposition: str
    ) -> None: ...


class StorageMediaTransferSourceProvider(Protocol):
    """Optional capability to expose one managed media file as raw bytes."""

    def open_transfer_source(
        self, *, media: MediaHandle
    ) -> AbstractContextManager[MediaTransferSource]: ...


class StorageMediaTransferSourceCleanupProvider(Protocol):
    """Delete only the unchanged source of the currently open transfer session."""

    def cleanup_transfer_source(
        self, *, media: MediaHandle, source: MediaTransferSource
    ) -> None: ...


class StorageMediaTransferTargetProvider(Protocol):
    """Optional capability to stage an optimized copy from a source session."""

    def stage_transfer(
        self,
        *,
        source: MediaTransferSource,
        placement: ImportPlacement,
        operation_key: str,
    ) -> StagedMediaTransfer:
        """Stage a transfer idempotently for ``operation_key``.

        The host may invoke this method again after a retryable failure. Providers
        must reuse an already staged matching file instead of creating a duplicate.
        """
        ...

    def finalize_transfer(self, *, receipt: JsonObject) -> None: ...

    def abort_transfer(self, *, receipt: JsonObject) -> None: ...


class StorageMediaRefScanner(Protocol):
    """Optional capability for enumerating provider-native media refs."""

    def scan_media_refs(self, *, source_ref: JsonObject) -> Iterable[JsonObject]: ...


class StorageManagedMediaRefScanner(Protocol):
    """Optional capability for reconciling the current library's managed media."""

    def scan_managed_media_ref_keys(self) -> set[str]: ...

    def managed_media_ref_key(self, *, media_ref: JsonObject) -> str: ...


class StorageCoverSourceProvider(Protocol):
    """Optional capability for opening a video source used to generate its cover."""

    def open_cover_source(self, *, media: MediaHandle) -> AbstractContextManager[Any]: ...


class StorageDurationProbeProvider(Protocol):
    """Optional capability for resolving the duration of an existing media file."""

    def probe_duration_seconds(self, *, media: MediaHandle) -> int: ...


class StorageResolutionProbeProvider(Protocol):
    """Optional capability for resolving dimensions of an existing media file."""

    def probe_resolution(self, *, media: MediaHandle) -> str | None: ...


class StorageVideoInfoProbeProvider(Protocol):
    """Optional capability for probing original-file technical metadata."""

    def probe_video_info(self, *, media: MediaHandle) -> JsonObject | None: ...


class StorageContentHashesProvider(Protocol):
    """Optional capability for reporting provider-native content hashes."""

    supported_content_hashes: frozenset[ContentHashKind]

    def probe_content_hashes(
        self, *, media: MediaHandle
    ) -> MediaContentHashes | None: ...


@dataclass(frozen=True)
class StorageSpaceUsage:
    """Provider-reported capacity of the storage backend behind one library.

    115 等账号级存储返回的是整个账号的空间；本地磁盘返回的是挂载文件系统。
    """

    total_bytes: int | None = None
    used_bytes: int | None = None
    free_bytes: int | None = None


class StorageSpaceProvider(Protocol):
    """Optional capability for reporting the storage backend's capacity."""

    def get_space_usage(self) -> StorageSpaceUsage: ...


class ConnectionOperations(Protocol):
    """绑定在 ConnectionHandle 上的连接级能力（与具体媒体库无关）。"""

    def browse(
        self,
        *,
        parent_ref: JsonObject | None,
        cursor: str | None,
        limit: int,
    ) -> BrowsePage: ...

    def get_space_usage(self) -> StorageSpaceUsage | None: ...

    def test_connection(self) -> ProviderDiagnosticReport: ...


class StorageExternalScanProvider(Protocol):
    """存储 Provider 的外部只读扫描原语（Local / Cloud115 / Guangyapan）。"""

    def validate_scan_roots(
        self,
        *,
        scan_roots: tuple[ScanRootSpec, ...],
    ) -> tuple[ScanRootSpec, ...]: ...

    def check_scan_root_available(
        self,
        *,
        root_ref: JsonObject,
    ) -> None: ...

    def scan_external_root(
        self,
        *,
        root_ref: JsonObject,
        progress_callback: ScanProgressCallback | None = None,
    ) -> Iterable[ExternalScanEntry]: ...

    def index_external_media(
        self,
        *,
        entry: ExternalScanEntry,
        probe_metadata: bool = True,
    ) -> IndexedExternalMedia: ...

    def read_sidecar_bytes(
        self,
        *,
        source_ref: JsonObject,
        max_bytes: int,
    ) -> bytes: ...


class DownloadComponent(Protocol):
    config_fields: tuple[ConfigField, ...]
    # 缺省由宿主按 magnet/torrent 处理；新 provider 显式声明可接受的来源类型。
    supported_source_kinds: frozenset[DownloadSourceKind]

    def prepare_client(
        self,
        *,
        submitted_config: JsonObject,
        library: LibraryHandle,
        previous: DownloadClientHandle | None,
    ) -> JsonObject: ...

    def test_client(
        self,
        *,
        submitted_config: JsonObject,
        library: LibraryHandle,
    ) -> ProviderDiagnosticReport: ...

    def build(self, *, client: DownloadClientHandle) -> DownloadProvider: ...


class MediaProviderBundle(Protocol):
    provider_key: str
    display_name: str
    # 可选多语言展示名；缺失时回退 display_name。宿主在返回 provider 目录时解析。
    display_name_i18n: dict[str, str] | None
    library_config_fields: tuple[ConfigField, ...]
    # 首项为插件默认传输方式；其余项为可显式请求的方式。
    playback_deliveries: tuple[PlaybackDelivery, ...]
    downloads: DownloadComponent | None
    # 可选 WebView 登录声明；缺失或 None 表示沿用原有配置表单。
    library_login: LibraryLoginSpec | None

    def prepare_library(
        self,
        *,
        submitted_config: JsonObject,
        previous: LibraryHandle | None,
    ) -> PreparedLibrary: ...

    def build_storage(self, *, library: LibraryHandle) -> StorageProvider: ...


STORAGE_PROVIDER_METHODS: tuple[str, ...] = (
    "browse",
    "scan_import_source",
    "read_import_file",
    "delete_import_file",
    "stage_import_file",
    "finalize_import",
    "abort_import",
    "delete_media",
    "compute_file_hash",
    "handle_playback",
    "generate_thumbnails",
    "create_clip",
)
DOWNLOAD_PROVIDER_METHODS: tuple[str, ...] = (
    "submit",
    "list_tasks",
    "delete_task",
)


def _validate_storage_provider(provider: object) -> StorageProvider:
    _require_methods(provider, STORAGE_PROVIDER_METHODS, "StorageProvider")
    return provider  # type: ignore[return-value]


def _validate_download_provider(provider: object) -> DownloadProvider:
    _require_methods(provider, DOWNLOAD_PROVIDER_METHODS, "DownloadProvider")
    return provider  # type: ignore[return-value]


def _require_methods(value: object, methods: Iterable[str], kind: str) -> None:
    missing = [name for name in methods if not callable(getattr(value, name, None))]
    if missing:
        raise TypeError(f"{kind} 缺少必需操作: {', '.join(missing)}")


def supports_media_transfer_source(
    provider: object,
) -> TypeGuard[StorageMediaTransferSourceProvider]:
    """Runtime check for the optional source direction without invoking it."""
    return callable(getattr(provider, "open_transfer_source", None))


def supports_media_transfer_source_cleanup(
    provider: object,
) -> TypeGuard[StorageMediaTransferSourceCleanupProvider]:
    return callable(getattr(provider, "cleanup_transfer_source", None))


def supports_media_transfer_target(
    provider: object,
) -> TypeGuard[StorageMediaTransferTargetProvider]:
    """Runtime check for the optional target direction without invoking it."""
    return all(
        callable(getattr(provider, name, None))
        for name in ("stage_transfer", "finalize_transfer", "abort_transfer")
    )


def supports_import_source_validation(
    provider: object,
) -> TypeGuard[StorageImportSourceValidationProvider]:
    return callable(getattr(provider, "validate_import_source", None))


def supports_playback_source(
    provider: object,
) -> TypeGuard[StoragePlaybackSourceProvider]:
    """检查存储提供方是否实现了可选的统一播放源接口。"""
    return callable(getattr(provider, "open_playback_source", None))


def supports_space_usage(provider: object) -> TypeGuard[StorageSpaceProvider]:
    return callable(getattr(provider, "get_space_usage", None))


def supports_download_quota(provider: object) -> TypeGuard[DownloadQuotaProvider]:
    return callable(getattr(provider, "get_download_quota", None))


def is_v21_connection_bundle(bundle: object) -> bool:
    """判断 bundle 是否实现了 Host API 20 连接拆层协议。"""
    return callable(getattr(bundle, "prepare_connection", None)) and hasattr(
        bundle, "connection_config_fields"
    )


def supports_connection_ops(bundle: object) -> bool:
    return callable(getattr(bundle, "build_connection_ops", None))


def supports_external_scan_bundle(bundle: object) -> bool:
    return bool(getattr(bundle, "supports_external_scan", False))


def supports_external_scan_sidecars_bundle(bundle: object) -> bool:
    return bool(getattr(bundle, "supports_external_scan_sidecars", False))


_EXTERNAL_SCAN_METHODS: tuple[str, ...] = (
    "validate_scan_roots",
    "check_scan_root_available",
    "scan_external_root",
    "index_external_media",
    "read_sidecar_bytes",
)


def supports_external_scan_storage(
    provider: object,
) -> TypeGuard[StorageExternalScanProvider]:
    return all(
        callable(getattr(provider, name, None)) for name in _EXTERNAL_SCAN_METHODS
    )


def supported_content_hashes_for(provider: object) -> frozenset[ContentHashKind]:
    """Return provider-declared native content hash kinds when probe is callable."""
    declared = getattr(provider, "supported_content_hashes", None)
    probe = getattr(provider, "probe_content_hashes", None)
    if not callable(probe) or not isinstance(declared, (frozenset, set)):
        return frozenset()
    return frozenset(kind for kind in declared if kind in CONTENT_HASH_KINDS)


class ProviderUnavailableError(LookupError):
    """No active bundle is registered for a provider key."""


class MediaProviderRegistry:
    """Startup registry keyed solely by ``provider_key``."""

    def __init__(self) -> None:
        self._bundles: dict[str, tuple[str, MediaProviderBundle]] = {}

    def supports_in_place_import(self, provider_key: str) -> bool:
        """Whether the active bundle opts into ``in_place`` import disposition."""
        entry = self._bundles.get(provider_key)
        return entry is not None and bool(
            getattr(entry[1], "supports_in_place_import", False)
        )

    def supports_external_scan(self, provider_key: str) -> bool:
        """Whether the active bundle declares external read-only scan support."""
        entry = self._bundles.get(provider_key)
        return entry is not None and supports_external_scan_bundle(entry[1])

    def supports_external_scan_sidecars(self, provider_key: str) -> bool:
        """Whether the active bundle allows reading external scan sidecars (NFO/images/subtitles)."""
        entry = self._bundles.get(provider_key)
        return entry is not None and supports_external_scan_sidecars_bundle(entry[1])

    def supports_torrent_bytes(self, provider_key: str) -> bool:
        """Whether the active download component accepts uploaded torrent bytes."""
        entry = self._bundles.get(provider_key)
        downloads = entry[1].downloads if entry is not None else None
        return downloads is not None and bool(
            getattr(downloads, "supports_torrent_bytes", False)
        )

    def supported_source_kinds(
        self, provider_key: str
    ) -> frozenset[DownloadSourceKind]:
        """Return the source kinds declared by the active download component."""
        entry = self._bundles.get(provider_key)
        downloads = entry[1].downloads if entry is not None else None
        if downloads is None:
            return frozenset()
        declared = getattr(
            downloads, "supported_source_kinds", DEFAULT_DOWNLOAD_SOURCE_KINDS
        )
        return frozenset(
            kind for kind in declared if kind in DOWNLOAD_SOURCE_KINDS
        )

    def require(self, provider_key: str) -> MediaProviderBundle:
        entry = self._bundles.get(provider_key)
        bundle = entry[1] if entry is not None else None
        if bundle is None:
            raise ProviderUnavailableError(provider_key)
        return bundle

    def list_bundles(self) -> tuple[MediaProviderBundle, ...]:
        """Return the active bundles in stable provider-key order."""
        return tuple(
            bundle
            for _plugin_id, bundle in sorted(
                self._bundles.values(), key=lambda item: item[1].provider_key
            )
        )

    def provider_keys_for_plugin(self, plugin_id: str) -> tuple[str, ...]:
        """Return active media-provider keys owned by one plugin."""
        return tuple(
            provider_key
            for provider_key, (owner_plugin_id, _bundle) in sorted(
                self._bundles.items()
            )
            if owner_plugin_id == plugin_id
        )

    def replace(self, registrations: Iterable[Any]) -> set[str]:
        """Build the startup provider table and return conflicting plugin IDs."""
        bundles: dict[str, tuple[str, MediaProviderBundle]] = {}
        rejected: set[str] = set()
        for registration in registrations:
            for extension in registration.extensions:
                if extension.key != MEDIA_PROVIDER_EXTENSION_KEY:
                    continue
                bundle = extension.data
                provider_key = bundle.provider_key
                if provider_key in bundles:
                    rejected.add(registration.plugin_id)
                else:
                    bundles[provider_key] = (registration.plugin_id, bundle)
        self._bundles = bundles
        return rejected

    def storage_for(self, library: LibraryHandle) -> StorageProvider:
        bundle = self.require(library.provider_key)
        return _validate_storage_provider(bundle.build_storage(library=library))

    def connection_ops_for(
        self, connection: ConnectionHandle
    ) -> ConnectionOperations:
        bundle = self.require(connection.provider_key)
        builder = getattr(bundle, "build_connection_ops", None)
        if not callable(builder):
            raise ProviderOperationError(
                provider_key=connection.provider_key,
                operation="connection_ops",
                code="unsupported",
                safe_message="该存储提供方不支持连接级浏览与探测",
                retryable=False,
            )
        ops = builder(connection=connection)
        _require_methods(
            ops,
            ("browse", "get_space_usage", "test_connection"),
            "ConnectionOperations",
        )
        return ops  # type: ignore[return-value]

    def download_for(self, client: DownloadClientHandle) -> DownloadProvider:
        bundle = self.require(client.library.provider_key)
        if bundle.downloads is None:
            raise ProviderOperationError(
                provider_key=client.library.provider_key,
                operation="download",
                code="unsupported",
                safe_message="该媒体库未提供下载能力",
                retryable=False,
            )
        return _validate_download_provider(bundle.downloads.build(client=client))


MEDIA_PROVIDER_REGISTRY = MediaProviderRegistry()


def refresh_media_provider_registry(
    registrations: Iterable[Any],
) -> set[str]:
    return MEDIA_PROVIDER_REGISTRY.replace(registrations)


__all__ = [
    "CONTENT_HASH_KINDS",
    "DEFAULT_DOWNLOAD_SOURCE_KINDS",
    "DOWNLOAD_SOURCE_KINDS",
    "MEDIA_PROVIDER_EXTENSION_KEY",
    "MEDIA_PROVIDER_REGISTRY",
    "TRANSFER_SKIP_REASONS",
    "BrowseEntry",
    "BrowsePage",
    "ClipArtifact",
    "ConfigField",
    "ConnectionHandle",
    "ConnectionOperations",
    "ContentHashKind",
    "DownloadClientHandle",
    "DownloadComponent",
    "DownloadProvider",
    "DownloadQuota",
    "DownloadQuotaPeriod",
    "DownloadQuotaProvider",
    "DownloadSourceKind",
    "DownloadSubmission",
    "ExternalScanEntry",
    "ExternalScanEntryKind",
    "HttpUrlPlaybackSource",
    "ImportFile",
    "ImportFileContent",
    "ImportPlacement",
    "IndexedExternalMedia",
    "JsonObject",
    "LibraryHandle",
    "LibraryLoginSpec",
    "LibraryMode",
    "LocalFilePlaybackSource",
    "MediaContentHashes",
    "MediaHandle",
    "MediaProviderBundle",
    "MediaProviderRegistry",
    "MediaTransferReader",
    "MediaTransferSource",
    "MediaTransferSourceInfo",
    "PlaybackContext",
    "PlaybackDelivery",
    "PlaybackLanePolicy",
    "PlaybackResolvedUrl",
    "PlaybackSource",
    "PreparedConnection",
    "PreparedLibrary",
    "PreparedLibraryConfig",
    "PreparedLibraryLogin",
    "ProviderDiagnosticCheck",
    "ProviderDiagnosticReport",
    "ProviderOperationError",
    "ProviderUnavailableError",
    "RemoteDownloadTask",
    "ScanRootSpec",
    "StagedMedia",
    "StagedMediaTransfer",
    "StorageContentHashesProvider",
    "StorageDurationProbeProvider",
    "StorageExternalScanProvider",
    "StorageImportSourceIdentityProvider",
    "StorageImportSourceValidationProvider",
    "StorageManagedMediaRefScanner",
    "StorageMediaTransferSourceCleanupProvider",
    "StorageMediaTransferSourceProvider",
    "StorageMediaTransferTargetProvider",
    "StorageMergedPlaybackPreflightProvider",
    "StoragePlaybackSourceProvider",
    "StorageProvider",
    "StorageResolutionProbeProvider",
    "StorageSpaceProvider",
    "StorageSpaceUsage",
    "StorageVideoInfoProbeProvider",
    "ThumbnailArtifact",
    "ThumbnailGeneration",
    "TransferSkipReason",
    "WebLoginCookieCapture",
    "WebLoginLocalStorageCapture",
    "is_v21_connection_bundle",
    "refresh_media_provider_registry",
    "supported_content_hashes_for",
    "supports_connection_ops",
    "supports_download_quota",
    "supports_external_scan_bundle",
    "supports_external_scan_sidecars_bundle",
    "supports_external_scan_storage",
    "supports_import_source_validation",
    "supports_media_transfer_source",
    "supports_media_transfer_source_cleanup",
    "supports_media_transfer_target",
    "supports_playback_source",
    "supports_space_usage",
]
