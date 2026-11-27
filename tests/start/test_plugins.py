"""插件机制护栏测试：目录插件加载、契约、扩展点、注册表与参数化任务。"""

from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.config.config import Plugins
from src.i18n.locale import LanguageState, reset_language_state, set_language_state
from src.plugins import HOST_API_VERSION
from src.plugins.contracts import (
    PluginExtension,
    PluginRegistration,
)
from src.plugins.extensions.ranking import (
    RANKING_SOURCE_EXTENSION_KEY,
    PluginRankingBoard,
    PluginRankingSource,
)
from src.plugins.loader import (
    PLUGIN_LOAD_ERRORS,
    _clear_plugin_modules,
    check_plugin_dir,
    load_enabled_plugins,
)
from src.plugins.manager import PluginManager
from src.scheduler.contracts import JobDefinition
from src.scheduler.ranking_plugin_adapter import apply_plugin_ranking_sources
from src.scheduler.registry import _build_job_registry
from src.service.discovery.ranking_service import (
    RANKING_SOURCE_OWNERS,
    RANKING_SOURCES,
)
from src.start.aps import get_job_cron_setting, resolve_job_cron_expr


def _write_plugin_dir(
    base: Path,
    plugin_id: str,
    *,
    version: str = "1.0.0",
    host_api_version: int = HOST_API_VERSION,
    init_source: str = "",
) -> Path:
    pkg = base / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "manifest.json").write_text(
        json.dumps(
            {
                "plugin_id": plugin_id,
                "display_name": plugin_id,
                "version": version,
                "host_api_version": host_api_version,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text(init_source, encoding="utf-8")
    return pkg


def _empty_register_source() -> str:
    return (
        "from src.plugins import HOST_API_VERSION, PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    return PluginRegistration(plugin_id='__PLUGIN_ID__', display_name='x', "
        "version='1.0.0', host_api_version=HOST_API_VERSION, jobs=())\n"
    )


@pytest.fixture(autouse=True)
def _clear_load_errors():
    PLUGIN_LOAD_ERRORS.clear()
    yield
    PLUGIN_LOAD_ERRORS.clear()


def test_loader_merges_manifest_display_name_i18n(tmp_path):
    plugin_id = "i18n_plugin"
    init_source = (
        "from src.plugins import HOST_API_VERSION, PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    return PluginRegistration(plugin_id='i18n_plugin', display_name='x', "
        "display_name_i18n={'zh-CN': 'I18n 插件'}, version='1.0.0', "
        "host_api_version=HOST_API_VERSION, jobs=())\n"
    )
    pkg = _write_plugin_dir(tmp_path, plugin_id, init_source=init_source)
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    manifest["display_name_i18n"] = {"en": "I18n plugin"}
    (pkg / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    loaded = load_enabled_plugins(Plugins(enabled=[plugin_id]), root_dir=tmp_path)

    assert loaded[0].display_name_i18n == {
        "en": "I18n plugin",
        "zh-CN": "I18n 插件",
    }


def test_loader_passes_plugin_root_to_context_i18n(tmp_path):
    plugin_id = "i18n_plugin"
    init_source = (
        "from src.plugins import HOST_API_VERSION, PluginRegistration\n"
        "TRANSLATED = None\n"
        "def register(context):\n"
        "    global TRANSLATED\n"
        "    TRANSLATED = context.i18n.t('hello', default='fallback')\n"
        "    return PluginRegistration(plugin_id='i18n_plugin', display_name='x', "
        "version='1.0.0', host_api_version=HOST_API_VERSION, jobs=())\n"
    )
    pkg = _write_plugin_dir(tmp_path, plugin_id, init_source=init_source)
    i18n_dir = pkg / "i18n"
    i18n_dir.mkdir()
    (i18n_dir / "zh-CN.json").write_text(
        json.dumps({"hello": "你好"}, ensure_ascii=False), encoding="utf-8"
    )
    (i18n_dir / "en.json").write_text(
        json.dumps({"hello": "Hello"}), encoding="utf-8"
    )

    token = set_language_state(LanguageState(header_language="en"))
    try:
        loaded = load_enabled_plugins(Plugins(enabled=[plugin_id]), root_dir=tmp_path)
        assert [registration.plugin_id for registration in loaded] == [plugin_id]
        module = import_module(f"sakuramedia_plugins.{plugin_id}")
        assert module.TRANSLATED == "Hello"
    finally:
        reset_language_state(token)
        _clear_plugin_modules(plugin_id)


def test_plugin_manager_rejects_duplicate_manifest_ids(tmp_path):
    _write_plugin_dir(tmp_path, "demo_plugin", version="1.0.0")
    backup_dir = _write_plugin_dir(tmp_path, "demo_plugin-backup", version="0.9.0")
    manifest_path = backup_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["plugin_id"] = "demo_plugin"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="插件 plugin_id 重复: demo_plugin"):
        PluginManager(tmp_path).validate_installation()


def test_plugin_manager_rejects_manifest_directory_mismatch(tmp_path):
    plugin_dir = _write_plugin_dir(tmp_path, "demo_plugin-backup")
    manifest_path = plugin_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["plugin_id"] = "demo_plugin"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="目录名与 manifest.plugin_id 不一致"):
        PluginManager(tmp_path).validate_installation()


def test_loader_loads_plugin_with_params_jobs(tmp_path):
    init_source = """\
from pydantic import BaseModel
from src.plugins import HOST_API_VERSION, PluginContext, PluginRegistration
from src.scheduler.contracts import JobDefinition

class FetchParams(BaseModel):
    movie_number: str

def register(context: PluginContext) -> PluginRegistration:
    def run(reporter, params):
        return {"ok": True}
    def fetch(reporter, params):
        return params
    return PluginRegistration(
        plugin_id="demo_plugin",
        display_name="演示插件",
        version="1.0.0",
        host_api_version=HOST_API_VERSION,
        jobs=(
            JobDefinition(
                task_key="demo_sync",
                log_name="demo-sync",
                cli_name="demo-sync",
                cli_help="演示定时任务",
                default_cron="0 5 * * *",
                handler=run,
            ),
            JobDefinition(
                task_key="demo_fetch",
                log_name="demo-fetch",
                cli_name="demo-fetch",
                cli_help="演示带参任务",
                manual_only=True,
                params_schema=FetchParams,
                handler=fetch,
            ),
        ),
    )
"""
    root = tmp_path / "root"
    _write_plugin_dir(root, "demo_plugin", init_source=init_source)

    loaded = load_enabled_plugins(Plugins(enabled=["demo_plugin"]), root_dir=root)
    assert [registration.plugin_id for registration in loaded] == ["demo_plugin"]
    registration = loaded[0]
    assert {job.task_key for job in registration.jobs} == {
        "demo_sync",
        "demo_fetch",
    }
    by_key = {job.task_key: job for job in registration.jobs}
    assert by_key["demo_sync"].plugin_id == "demo_plugin"
    assert by_key["demo_fetch"].manual_only is True
    assert by_key["demo_fetch"].params_schema is not None
    assert by_key["demo_fetch"].params_schema.__name__ == "FetchParams"
    assert by_key["demo_fetch"].params_schema.model_json_schema()["properties"][
        "movie_number"
    ]
    assert get_job_cron_setting(by_key["demo_fetch"]) is None
    assert resolve_job_cron_expr(by_key["demo_fetch"]) is None
    assert (root / "demo_plugin" / "data").is_dir()
    assert PLUGIN_LOAD_ERRORS == {}


def test_loader_isolates_broken_plugin(tmp_path):
    root = tmp_path / "root"
    bad_source = (
        "from src.plugins import PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    raise RuntimeError('boom')\n"
    )
    _write_plugin_dir(root, "bad_plugin", init_source=bad_source)
    _write_plugin_dir(
        root,
        "good_plugin",
        init_source=_empty_register_source().replace("__PLUGIN_ID__", "good_plugin"),
    )

    loaded = load_enabled_plugins(
        Plugins(enabled=["bad_plugin", "good_plugin"]),
        root_dir=root,
    )
    assert [registration.plugin_id for registration in loaded] == ["good_plugin"]
    assert PLUGIN_LOAD_ERRORS["bad_plugin"]["stage"] == "register"
    assert "boom" in PLUGIN_LOAD_ERRORS["bad_plugin"]["message"]


def test_loader_clears_stale_error_on_success(tmp_path):
    root = tmp_path / "root"
    bad_source = (
        "from src.plugins import PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    raise RuntimeError('boom')\n"
    )
    _write_plugin_dir(root, "demo_plugin", init_source=bad_source)
    load_enabled_plugins(Plugins(enabled=["demo_plugin"]), root_dir=root)
    assert PLUGIN_LOAD_ERRORS["demo_plugin"]["stage"] == "register"

    # 修复插件后再次加载：错误应被清除，且不残留旧模块状态。
    good_source = _empty_register_source().replace("__PLUGIN_ID__", "demo_plugin")
    (root / "demo_plugin" / "__init__.py").write_text(good_source, encoding="utf-8")
    loaded = load_enabled_plugins(Plugins(enabled=["demo_plugin"]), root_dir=root)
    assert [registration.plugin_id for registration in loaded] == ["demo_plugin"]
    assert PLUGIN_LOAD_ERRORS == {}


def test_loader_clears_modules_after_failed_import(tmp_path):
    import sys

    root = tmp_path / "root"
    plugin_dir = _write_plugin_dir(
        root,
        "broken_plugin",
        init_source="from .state import VALUE\nraise RuntimeError(VALUE)\n",
    )
    (plugin_dir / "state.py").write_text("VALUE = 'boom'\n", encoding="utf-8")

    loaded = load_enabled_plugins(
        Plugins(enabled=["broken_plugin"]),
        root_dir=root,
    )

    assert loaded == ()
    assert PLUGIN_LOAD_ERRORS["broken_plugin"]["stage"] == "import"
    assert not any(
        name.startswith("sakuramedia_plugins.broken_plugin")
        for name in sys.modules
    )


def test_registration_version_mismatch_rejected(tmp_path):
    root = tmp_path / "root"
    source = (
        "from src.plugins import HOST_API_VERSION, PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    return PluginRegistration(plugin_id='demo_plugin', display_name='x', "
        "version='2.0.0', host_api_version=HOST_API_VERSION, jobs=())\n"
    )
    _write_plugin_dir(root, "demo_plugin", init_source=source)

    load_enabled_plugins(Plugins(enabled=["demo_plugin"]), root_dir=root)
    assert PLUGIN_LOAD_ERRORS["demo_plugin"]["stage"] == "validate_registration"


def test_plugin_settings_are_deeply_readonly(tmp_path):
    root = tmp_path / "root"
    good_source = (
        "from src.plugins import HOST_API_VERSION, PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    return PluginRegistration(plugin_id='demo_plugin', display_name="
        "str(context.settings['scrape']['overlap_days']), version='1.0.0', "
        "host_api_version=HOST_API_VERSION, jobs=())\n"
    )
    _write_plugin_dir(root, "demo_plugin", init_source=good_source)
    plugin_settings = Plugins(
        enabled=["demo_plugin"],
        settings={"demo_plugin": {"scrape": {"overlap_days": 7}}},
    )
    loaded = load_enabled_plugins(plugin_settings, root_dir=root)
    assert loaded[0].display_name == "7"

    # 嵌套 dict 也禁止修改：插件尝试写入应导致 register 阶段失败。
    bad_source = good_source.replace(
        "return PluginRegistration(",
        "context.settings['scrape']['overlap_days'] = 1\n    return PluginRegistration(",
    )
    (root / "demo_plugin" / "__init__.py").write_text(bad_source, encoding="utf-8")
    load_enabled_plugins(plugin_settings, root_dir=root)
    assert PLUGIN_LOAD_ERRORS["demo_plugin"]["stage"] == "register"


def test_check_plugin_dir_validates_and_cleans_modules(tmp_path):
    good_source = _empty_register_source().replace("__PLUGIN_ID__", "demo_plugin")
    plugin_dir = _write_plugin_dir(tmp_path, "demo_plugin", init_source=good_source)

    registration = check_plugin_dir(plugin_dir=plugin_dir)
    assert registration.plugin_id == "demo_plugin"
    import sys

    assert not any(
        name.startswith("sakuramedia_plugins.demo_plugin")
        for name in sys.modules
    )

    bad_source = (
        "from src.plugins import PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    raise RuntimeError('boom')\n"
    )
    (plugin_dir / "__init__.py").write_text(bad_source, encoding="utf-8")
    with pytest.raises(RuntimeError, match="register"):
        check_plugin_dir(plugin_dir=plugin_dir)


def test_check_plugin_dir_does_not_reuse_stale_plugin_submodules(tmp_path):
    import sys

    from src.plugins.loader import _load_plugin_dir

    old_plugin_dir = _write_plugin_dir(
        tmp_path / "old",
        "demo_plugin",
        init_source="from .plugin import register\n",
    )
    new_plugin_dir = _write_plugin_dir(
        tmp_path / "new",
        "demo_plugin",
        init_source="from .plugin import register\n",
    )

    def write_plugin_module(plugin_dir, version: str) -> None:
        plugin_path = plugin_dir / "plugin.py"
        plugin_path.write_text(
            "from src.plugins import HOST_API_VERSION, PluginRegistration\n"
            f"VERSION = {version!r}\n"
            "def register(context):\n"
            "    return PluginRegistration("
            "plugin_id='demo_plugin', display_name='x', version=VERSION, "
            "host_api_version=HOST_API_VERSION, jobs=())\n",
            encoding="utf-8",
        )

    write_plugin_module(old_plugin_dir, "1.0.0")
    _load_plugin_dir(
        plugin_id="demo_plugin",
        plugin_dir=old_plugin_dir,
        plugin_settings=Plugins(),
    )
    assert "sakuramedia_plugins.demo_plugin.plugin" in sys.modules

    (new_plugin_dir / "manifest.json").write_text(
        (new_plugin_dir / "manifest.json").read_text(encoding="utf-8").replace(
            '"version": "1.0.0"', '"version": "2.0.0"'
        ),
        encoding="utf-8",
    )
    write_plugin_module(new_plugin_dir, "2.0.0")

    registration = check_plugin_dir(plugin_dir=new_plugin_dir)
    assert registration.version == "2.0.0"


def test_job_definition_requires_handler_and_valid_schedule():
    with pytest.raises(ValidationError):
        JobDefinition(
            task_key="x",
            log_name="x",
            cli_name="x",
            cli_help="x",
            manual_only=True,
            default_cron="0 5 * * *",
            handler=lambda reporter, params: None,
        )
    with pytest.raises(ValidationError):
        JobDefinition(
            task_key="x",
            log_name="x",
            cli_name="x",
            cli_help="x",
            default_cron="0 5 * * *",
        )


def test_job_definition_binds_null_params_to_empty_object():
    calls = []

    job_def = JobDefinition(
        task_key="demo_handler",
        log_name="demo-handler",
        cli_name="demo-handler",
        cli_help="handler",
        default_cron="0 5 * * *",
        handler=lambda reporter, params: calls.append(params) or {},
    )

    job_def.build_executor(None)(object())
    job_def.build_executor({"value": 7})(object())

    assert calls == [{}, {"value": 7}]


def test_job_definition_rejects_non_object_params():
    job_def = JobDefinition(
        task_key="demo_handler",
        log_name="demo-handler",
        cli_name="demo-handler",
        cli_help="handler",
        manual_only=True,
        handler=lambda reporter, params: {},
    )
    with pytest.raises(ValueError, match="JSON object"):
        job_def.build_executor(["invalid"])


@pytest.mark.parametrize("version", (HOST_API_VERSION,))
def test_host_api_version_accepts_released_range(version):
    from src.plugins.contracts import PluginRegistration

    registration = PluginRegistration(
        plugin_id="x",
        display_name="x",
        version="1.0.0",
        host_api_version=version,
    )
    assert registration.host_api_version == version


@pytest.mark.parametrize("version", (HOST_API_VERSION - 1, HOST_API_VERSION + 1))
def test_host_api_version_rejects_out_of_range(version):
    from src.plugins.contracts import PluginRegistration

    with pytest.raises(ValidationError):
        PluginRegistration(
            plugin_id="x",
            display_name="x",
            version="1.0.0",
            host_api_version=version,
        )


def test_plugin_id_length_matches_storage_contract():
    from src.plugins.manifest import PluginManifest

    plugin_id = "a" + ("b" * 64)
    with pytest.raises(ValidationError):
        PluginRegistration(
            plugin_id=plugin_id,
            display_name="x",
            version="1.0.0",
        )
    with pytest.raises(ValidationError):
        PluginManifest(
            plugin_id=plugin_id,
            display_name="x",
            version="1.0.0",
            host_api_version=HOST_API_VERSION,
        )


def test_manifest_host_api_version_range_enforced(tmp_path):
    """manifest 是版本唯一声明入口：声明越界直接拒绝加载（register 默认值会漂移）。"""
    import json

    from src.config.config import Plugins
    from src.plugins.loader import PLUGIN_LOAD_ERRORS, load_enabled_plugins

    plugin_id = "v3_plugin"
    pkg = tmp_path / plugin_id
    pkg.mkdir()
    (pkg / "manifest.json").write_text(
        json.dumps(
            {
                "plugin_id": plugin_id,
                "display_name": "v3",
                "version": "1.0.0",
                "host_api_version": HOST_API_VERSION + 1,
            }
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text(
        "from src.plugins import PluginContext, PluginRegistration\n"
        "def register(context):\n"
        f"    return PluginRegistration(plugin_id={plugin_id!r}, display_name='v3', version='1.0.0', jobs=())\n",
        encoding="utf-8",
    )

    loaded = load_enabled_plugins(
        Plugins(enabled=[plugin_id]),
        root_dir=tmp_path,
    )
    assert loaded == ()
    assert PLUGIN_LOAD_ERRORS[plugin_id]["stage"] == "validate_manifest"


def test_loader_rejects_incompatible_manifest_before_plugin_import(tmp_path):
    import json

    from src.config.config import Plugins
    from src.plugins.loader import PLUGIN_LOAD_ERRORS, load_enabled_plugins

    plugin_id = "future_plugin"
    package = tmp_path / plugin_id
    package.mkdir()
    (package / "manifest.json").write_text(
        json.dumps(
            {
                "plugin_id": plugin_id,
                "display_name": "future",
                "version": "1.0.0",
                "host_api_version": HOST_API_VERSION + 1,
            }
        ),
        encoding="utf-8",
    )
    (package / "__init__.py").write_text(
        "raise RuntimeError('plugin import must not run')\n",
        encoding="utf-8",
    )

    assert load_enabled_plugins(Plugins(enabled=[plugin_id]), root_dir=tmp_path) == ()
    assert PLUGIN_LOAD_ERRORS[plugin_id]["stage"] == "validate_manifest"


def test_manifest_register_version_mismatch_rejects_legacy_plugin(tmp_path):
    """旧 Host API 不再通过兼容分支加载。"""
    import json

    from src.config.config import Plugins
    from src.plugins.loader import PLUGIN_LOAD_ERRORS, load_enabled_plugins

    plugin_id = "v1_legacy"
    pkg = tmp_path / plugin_id
    pkg.mkdir()
    (pkg / "manifest.json").write_text(
        json.dumps(
            {
                "plugin_id": plugin_id,
                "display_name": "legacy",
                "version": "1.0.0",
                "host_api_version": 1,
            }
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text(
        "from src.plugins import PluginContext, PluginRegistration\n"
        "def register(context):\n"
        "    # v1 时代的老插件不显式声明 host_api_version（默认跟随宿主）。\n"
        f"    return PluginRegistration(plugin_id={plugin_id!r}, display_name='legacy', version='1.0.0', jobs=())\n",
        encoding="utf-8",
    )

    loaded = load_enabled_plugins(Plugins(enabled=[plugin_id]), root_dir=tmp_path)
    assert loaded == ()
    assert PLUGIN_LOAD_ERRORS[plugin_id]["stage"] == "validate_manifest"


def test_registry_skips_plugin_job_conflicting_with_queue_key():
    def run(reporter, params):
        return {}

    registration = PluginRegistration(
        plugin_id="bad_plugin",
        display_name="bad",
        version="1.0.0",
        jobs=(
            JobDefinition(
                task_key="library_import",
                log_name="bad-job",
                cli_name="bad-job",
                cli_help="x",
                default_cron="0 5 * * *",
                handler=run,
            ),
        ),
    )
    jobs = _build_job_registry([], (registration,))
    assert all(job.plugin_id != "bad_plugin" for job in jobs)
    assert PLUGIN_LOAD_ERRORS["bad_plugin"]["stage"] == "registry_conflict"


def test_registry_isolates_plugin_job_conflicting_with_builtin():
    def run(reporter, params):
        return {}

    builtin = JobDefinition(
        task_key="builtin_x",
        log_name="builtin-x",
        cli_name="builtin-x",
        cli_help="x",
        cron_setting="movie_stats_sync_cron",
        handler=run,
    )
    plugin_job = JobDefinition(
        task_key="builtin_x",
        log_name="plugin-x",
        cli_name="plugin-x",
        cli_help="x",
        default_cron="0 5 * * *",
        handler=run,
    ).model_copy(update={"plugin_id": "bad_plugin"})
    registration = PluginRegistration(
        plugin_id="bad_plugin",
        display_name="bad",
        version="1.0.0",
        jobs=(plugin_job,),
    )
    jobs = _build_job_registry([builtin], (registration,))
    assert [job.task_key for job in jobs] == ["builtin_x"]
    assert PLUGIN_LOAD_ERRORS["bad_plugin"]["stage"] == "registry_conflict"


def test_plugin_extension_validates_shape():
    # key 必须符合点分命名空间格式
    with pytest.raises(ValidationError):
        PluginExtension(key="Bad.Key", data={"x": 1})
    # data 不能为空
    with pytest.raises(ValidationError):
        PluginExtension(key="discovery.ranking_source", data=None)
    # 合法声明通过
    PluginExtension(key="discovery.ranking_source", data={"x": 1})


def test_loader_rejects_unknown_extension_key(tmp_path):
    root = tmp_path / "root"
    source = (
        "from src.plugins import HOST_API_VERSION, PluginContext, PluginExtension, "
        "PluginRegistration\n"
        "def register(context):\n"
        "    return PluginRegistration(plugin_id='bad_plugin', display_name='x', "
        "version='1.0.0', host_api_version=HOST_API_VERSION, "
        "extensions=(PluginExtension(key='foo.bar', data={'x': 1}),))\n"
    )
    _write_plugin_dir(root, "bad_plugin", init_source=source)

    load_enabled_plugins(Plugins(enabled=["bad_plugin"]), root_dir=root)
    assert PLUGIN_LOAD_ERRORS["bad_plugin"]["stage"] == "validate_extensions"


_MULTI_RANKING_REGISTER_SOURCE = """\
from src.plugins import (
    HOST_API_VERSION,
    RANKING_SOURCE_EXTENSION_KEY,
    PluginContext,
    PluginExtension,
    PluginRankingBoard,
    PluginRankingSource,
    PluginRegistration,
)


def _source(source_key):
    return PluginRankingSource(
        source_key=source_key,
        name=source_key,
        boards=(
            PluginRankingBoard(
                key="hot",
                name="hot",
                supported_periods=("daily",),
                fetch_numbers=lambda period: ["ABP-123"],
            ),
        ),
    )


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(
        plugin_id="multi_rank",
        display_name="multi",
        version="1.0.0",
        host_api_version=HOST_API_VERSION,
        extensions=tuple(
            PluginExtension(key=RANKING_SOURCE_EXTENSION_KEY, data=_source(key))
            for key in ("rank_a", "rank_b")
        ),
    )
"""


def test_loader_rejects_duplicate_single_value_extension_key(tmp_path):
    root = tmp_path / "root"
    source = (
        "from src.plugins import HOST_API_VERSION, PluginContext, PluginExtension, "
        "PluginMetadataSource, PluginRegistration\n"
        "def register(context):\n"
        "    data = PluginMetadataSource(fetch_movie=lambda number: None)\n"
        "    return PluginRegistration(plugin_id='bad_plugin', display_name='x', "
        "version='1.0.0', host_api_version=HOST_API_VERSION, "
        "extensions=(PluginExtension(key='catalog.metadata_source', data=data), "
        "PluginExtension(key='catalog.metadata_source', data=data)))\n"
    )
    _write_plugin_dir(root, "bad_plugin", init_source=source)

    load_enabled_plugins(Plugins(enabled=["bad_plugin"]), root_dir=root)
    assert PLUGIN_LOAD_ERRORS["bad_plugin"]["stage"] == "validate_extensions"


def test_loader_accepts_optional_actor_movie_capability(tmp_path):
    root = tmp_path / "root"
    source = (
        "from src.plugins import (\n"
        "    HOST_API_VERSION, METADATA_SOURCE_EXTENSION_KEY, PluginActorMoviePage,\n"
        "    PluginContext, PluginExtension, PluginMetadataSource, PluginRegistration,\n"
        ")\n"
        "def fetch_actor_movies(query):\n"
        "    return PluginActorMoviePage(movie_numbers=['ABP-123'])\n"
        "def register(context):\n"
        "    data = PluginMetadataSource(\n"
        "        fetch_movie=lambda number: None,\n"
        "        fetch_actor_movies=fetch_actor_movies,\n"
        "    )\n"
        "    return PluginRegistration(\n"
        "        plugin_id='actor_movies', display_name='x', version='1.0.0',\n"
        "        host_api_version=HOST_API_VERSION,\n"
        "        extensions=(\n"
        "            PluginExtension(key=METADATA_SOURCE_EXTENSION_KEY, data=data),\n"
        "        ),\n"
        "    )\n"
    )
    _write_plugin_dir(root, "actor_movies", init_source=source)

    registrations = load_enabled_plugins(
        Plugins(enabled=["actor_movies"]), root_dir=root
    )

    assert len(registrations) == 1
    extension = registrations[0].extensions[0]
    assert extension.data.fetch_actor_movies is not None


def test_loader_accepts_multiple_ranking_sources(tmp_path):
    root = tmp_path / "root"
    _write_plugin_dir(
        root, "multi_rank", init_source=_MULTI_RANKING_REGISTER_SOURCE
    )

    registrations = load_enabled_plugins(
        Plugins(enabled=["multi_rank"]), root_dir=root
    )

    assert "multi_rank" not in PLUGIN_LOAD_ERRORS
    assert [ext.key for ext in registrations[0].extensions] == [
        RANKING_SOURCE_EXTENSION_KEY,
        RANKING_SOURCE_EXTENSION_KEY,
    ]


def test_loader_accepts_multiple_ranking_sources_on_current_host(tmp_path):
    root = tmp_path / "root"
    _write_plugin_dir(
        root,
        "multi_rank",
        host_api_version=HOST_API_VERSION,
        init_source=_MULTI_RANKING_REGISTER_SOURCE,
    )

    loaded = load_enabled_plugins(Plugins(enabled=["multi_rank"]), root_dir=root)

    assert [plugin.plugin_id for plugin in loaded] == ["multi_rank"]
    assert "multi_rank" not in PLUGIN_LOAD_ERRORS


def test_loader_rejects_bad_ranking_extension_payload(tmp_path):
    root = tmp_path / "root"
    source = (
        "from src.plugins import HOST_API_VERSION, PluginContext, PluginExtension, "
        "PluginRegistration, RANKING_SOURCE_EXTENSION_KEY\n"
        "def register(context):\n"
        "    return PluginRegistration(plugin_id='bad_plugin', display_name='x', "
        "version='1.0.0', host_api_version=HOST_API_VERSION, "
        "extensions=(PluginExtension(key=RANKING_SOURCE_EXTENSION_KEY, "
        "data={'source_key': 'bad', 'name': 'x', 'boards': []}),))\n"
    )
    _write_plugin_dir(root, "bad_plugin", init_source=source)

    load_enabled_plugins(Plugins(enabled=["bad_plugin"]), root_dir=root)
    assert PLUGIN_LOAD_ERRORS["bad_plugin"]["stage"] == "validate_extensions"


def test_plugin_ranking_board_validates_periods():
    # 静态与动态周期二选一
    with pytest.raises(ValidationError):
        PluginRankingBoard(
            key="hot",
            name="hot",
            supported_periods=("daily",),
            supported_periods_provider=lambda: ("daily",),
            fetch_numbers=lambda period: [],
        )
    # default_period 必须属于静态周期
    with pytest.raises(ValidationError):
        PluginRankingBoard(
            key="hot",
            name="hot",
            supported_periods=("daily",),
            default_period="weekly",
            fetch_numbers=lambda period: [],
        )
    # 单期榜不允许 default_period
    with pytest.raises(ValidationError):
        PluginRankingBoard(
            key="hot",
            name="hot",
            default_period="daily",
            fetch_numbers=lambda period: [],
        )
    # 合法声明通过
    PluginRankingBoard(
        key="hot",
        name="hot",
        supported_periods=("daily", "weekly"),
        default_period="daily",
        fetch_numbers=lambda period: [],
    )


def test_apply_plugin_ranking_sources_merges_and_isolates_conflicts():
    def fetch_a(period):
        return ["ABP-123"]

    def fetch_b(period):
        return ["IPX-456"]

    reg_a = PluginRegistration(
        plugin_id="rank_a",
        display_name="A",
        version="1.0.0",
        extensions=(
            PluginExtension(
                key=RANKING_SOURCE_EXTENSION_KEY,
                data=PluginRankingSource(
                    source_key="aaa",
                    name="AAA",
                    boards=(
                        PluginRankingBoard(
                            key="hot",
                            name="hot",
                            fetch_numbers=fetch_a,
                        ),
                    ),
                ),
            ),
        ),
    )
    reg_b = PluginRegistration(
        plugin_id="rank_b",
        display_name="B",
        version="1.0.0",
        extensions=(
            PluginExtension(
                key=RANKING_SOURCE_EXTENSION_KEY,
                data=PluginRankingSource(
                    source_key="aaa",
                    name="AAA2",
                    boards=(
                        PluginRankingBoard(
                            key="hot",
                            name="hot",
                            fetch_numbers=fetch_b,
                        ),
                    ),
                ),
            ),
            PluginExtension(
                key=RANKING_SOURCE_EXTENSION_KEY,
                data=PluginRankingSource(
                    source_key="bbb",
                    name="BBB",
                    boards=(
                        PluginRankingBoard(
                            key="hot",
                            name="hot",
                            fetch_numbers=fetch_b,
                        ),
                    ),
                ),
            ),
        ),
    )

    rejected = apply_plugin_ranking_sources((reg_a, reg_b))
    assert rejected == {"rank_b"}
    assert set(RANKING_SOURCES) == {"aaa"}
    assert RANKING_SOURCE_OWNERS == {"aaa": "rank_a"}
    assert RANKING_SOURCES["aaa"].plugin_id == "rank_a"
    assert RANKING_SOURCES["aaa"].boards[0].fetch_numbers("daily") == ["ABP-123"]
    assert PLUGIN_LOAD_ERRORS["rank_b"]["stage"] == "ranking_conflict"

    # 空插件集合恢复空注册表（排行榜不是默认功能）
    apply_plugin_ranking_sources(())
    assert RANKING_SOURCES == {}
    assert RANKING_SOURCE_OWNERS == {}


def test_apply_plugin_ranking_sources_accepts_multiple_sources_per_plugin():
    def fetch(period):
        return ["ABP-123"]

    def build_source(source_key):
        return PluginRankingSource(
            source_key=source_key,
            name=source_key.upper(),
            boards=(
                PluginRankingBoard(key="hot", name="hot", fetch_numbers=fetch),
            ),
        )

    registration = PluginRegistration(
        plugin_id="rank_multi",
        display_name="multi",
        version="1.0.0",
        extensions=(
            PluginExtension(
                key=RANKING_SOURCE_EXTENSION_KEY,
                data=build_source("aaa"),
            ),
            PluginExtension(
                key=RANKING_SOURCE_EXTENSION_KEY,
                data=build_source("bbb"),
            ),
        ),
    )

    rejected = apply_plugin_ranking_sources((registration,))

    assert rejected == set()
    assert set(RANKING_SOURCES) == {"aaa", "bbb"}
    assert RANKING_SOURCE_OWNERS == {"aaa": "rank_multi", "bbb": "rank_multi"}
    assert RANKING_SOURCES["bbb"].plugin_id == "rank_multi"
    assert RANKING_SOURCES["bbb"].boards[0].fetch_numbers("daily") == ["ABP-123"]

    apply_plugin_ranking_sources(())
    assert RANKING_SOURCES == {}
    assert RANKING_SOURCE_OWNERS == {}


def test_bootstrap_plugins_clears_ranking_sources_when_job_conflict_rejects_plugin(
    monkeypatch,
):
    from src.scheduler import registry

    def fetch(period):
        return ["ABP-123"]

    conflicting_job = JobDefinition(
        task_key="movie_stats_sync",
        log_name="conflict-log",
        cli_name="conflict-cli",
        cli_help="conflict",
        default_cron="0 4 * * *",
        handler=lambda reporter, params: {},
    ).model_copy(update={"plugin_id": "bad_rank_plugin"})
    bad_plugin = PluginRegistration(
        plugin_id="bad_rank_plugin",
        display_name="Bad",
        version="1.0.0",
        jobs=(conflicting_job,),
        extensions=(
            PluginExtension(
                key=RANKING_SOURCE_EXTENSION_KEY,
                data=PluginRankingSource(
                    source_key="bad_source",
                    name="Bad",
                    boards=(
                        PluginRankingBoard(key="hot", name="hot", fetch_numbers=fetch),
                    ),
                ),
            ),
        ),
    )
    monkeypatch.setattr(registry, "load_enabled_plugins", lambda *a, **kw: (bad_plugin,))
    monkeypatch.setattr(registry, "refresh_media_provider_registry", lambda *_a: None)
    monkeypatch.setattr(registry.MetadataSourceService, "register", lambda *_a: None)
    monkeypatch.setattr(registry.MovieReviewSourceService, "register", lambda *_a: None)
    monkeypatch.setattr(registry.MovieStatsSourceService, "register", lambda *_a: None)
    monkeypatch.setattr(registry.PluginTestService, "register", lambda *_a: None)
    try:
        active = registry.bootstrap_plugins(force=True)
        assert active == ()
        assert "bad_source" not in RANKING_SOURCES
        assert "bad_source" not in RANKING_SOURCE_OWNERS
        assert PLUGIN_LOAD_ERRORS["bad_rank_plugin"]["stage"] == "registry_conflict"
    finally:
        apply_plugin_ranking_sources(())
        monkeypatch.undo()
        registry.bootstrap_plugins(force=True)
