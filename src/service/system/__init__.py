"""系统域公开导出（按需懒加载，避免包级循环导入）。"""

from importlib import import_module

_SUBMODULES = frozenset(
    {
        "activity",
        "activity_cleanup_service",
        "announcement_service",
        "auth_service",
        "batch_operation_service",
        "config_service",
        "job_service",
        "language_service",
        "log_export_service",
        "plugin_admin_service",
        "plugin_test_service",
        "status_service",
        "task_queue_service",
        "telemetry_service",
    }
)

_LAZY_EXPORTS = {
    "API_KEY_PREFIX": ".auth_service",
    "AnnouncementService": ".announcement_service",
    "NotificationDraft": ".activity",
    "PluginBindingInUseError": ".plugin_admin_service",
    "PluginInUseError": ".plugin_admin_service",
    "TaskQueueConflictError": ".task_queue_service",
    "TaskRunConflictError": ".activity",
    "TaskRunFinalizedError": ".activity",
    "TaskRunReporter": ".activity",
    "get_activity_bootstrap": ".activity",
}

__all__ = [
    "API_KEY_PREFIX",
    "AnnouncementService",
    "NotificationDraft",
    "PluginBindingInUseError",
    "PluginInUseError",
    "TaskQueueConflictError",
    "TaskRunConflictError",
    "TaskRunFinalizedError",
    "TaskRunReporter",
    "activity",
    "activity_cleanup_service",
    "auth_service",
    "config_service",
    "get_activity_bootstrap",
    "log_export_service",
    "plugin_admin_service",
    "status_service",
    "task_queue_service",
]


def __getattr__(name: str):
    if name in _SUBMODULES:
        module = import_module(f".{name}", __name__)
        globals()[name] = module
        return module
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
