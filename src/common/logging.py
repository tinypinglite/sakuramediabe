import logging
import sys

from loguru import logger

from src.config.config import settings

_LOGURU_STDERR_SINK_ID: int | None = None
_DEFAULT_LOGURU_SINK_REMOVED = False
_STDLIB_LOG_FORMAT = (
    "%(asctime)s | %(levelname)s | %(name)s:%(funcName)s:%(lineno)d - %(message)s"
)
_MANAGED_LOGGER_NAMES = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "peewee",
)
_QUIET_LOGGER_LEVELS = {
    "httpx": "WARNING",
    "httpcore": "WARNING",
}
_SUPPORTED_LOG_LEVELS = {
    "DEBUG",
    "INFO",
    "WARNING",
    "ERROR",
    "CRITICAL",
}
_LOG_LEVEL_ALIASES = {
    "WARN": "WARNING",
    "FATAL": "CRITICAL",
}


def get_logging_level_name() -> str:
    configured_level = str(settings.logging.level).strip().upper()
    normalized_level = _LOG_LEVEL_ALIASES.get(configured_level, configured_level)
    if normalized_level not in _SUPPORTED_LOG_LEVELS:
        raise ValueError(f"Unsupported log level: {settings.logging.level}")
    return normalized_level


def _format_loguru_record(record: dict) -> str:
    task_tag = " [task={extra[task]}]" if record["extra"].get("task") else ""
    return (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan>"
        f"{task_tag} - <level>{{message}}</level>\n{{exception}}"
    )


def configure_logging() -> None:
    global _DEFAULT_LOGURU_SINK_REMOVED
    global _LOGURU_STDERR_SINK_ID

    level_name = get_logging_level_name()
    root_logger = logging.getLogger()
    # 每次都刷新 root stream handler，避免测试/CLI 多次调用后仍持有已关闭的 stderr。
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(logging.Formatter(_STDLIB_LOG_FORMAT))
    root_logger.addHandler(stream_handler)
    root_logger.setLevel(level_name)
    # 捕获 Python warnings（如第三方库弃用/运行警告），使其带时间戳进入统一 stderr。
    logging.captureWarnings(True)

    for logger_name in _MANAGED_LOGGER_NAMES:
        logging.getLogger(logger_name).setLevel(level_name)
    for logger_name, logger_level in _QUIET_LOGGER_LEVELS.items():
        logging.getLogger(logger_name).setLevel(logger_level)

    if not _DEFAULT_LOGURU_SINK_REMOVED:
        try:
            logger.remove(0)
        except ValueError:
            pass
        _DEFAULT_LOGURU_SINK_REMOVED = True

    if _LOGURU_STDERR_SINK_ID is not None:
        try:
            logger.remove(_LOGURU_STDERR_SINK_ID)
        except ValueError:
            pass

    # diagnose=False：关闭 loguru 的“诊断模式”回溯，避免异常回溯里把途经栈帧的
    # 局部变量（如客户端凭据等）明文打进日志。
    _LOGURU_STDERR_SINK_ID = logger.add(
        sys.stderr,
        level=level_name,
        format=_format_loguru_record,
        diagnose=False,
    )


def get_task_logger(task_name: str):
    """返回携带 task 标签的统一 logger；不再按任务单独落盘，统一经 stderr 汇入 app.log。"""
    return logger.bind(task=task_name)
