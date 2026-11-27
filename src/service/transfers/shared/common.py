"""Expressions shared by catalogue subscription state and transfers."""

from __future__ import annotations

from peewee import fn

from src.common.media_import_status import UNFINISHED_IMPORT_STATUSES
from src.model import DownloadTask, MediaLibrary, Movie


def library_import_scope_key(*, library: MediaLibrary) -> str:
    """同库导入/迁移任务按此键 FIFO 排队；执行层保证同键最多一个 running。"""
    return f"library_import:{library.id}"


def _download_task_movie_match_expression():
    return DownloadTask.movie == Movie.movie_number


def active_download_task_exists_expression():
    active_tasks = DownloadTask.select(DownloadTask.id).where(
        _download_task_movie_match_expression()
        & DownloadTask.state.in_(("queued", "downloading", "completed"))
    )
    return fn.EXISTS(active_tasks)


def unfinished_import_download_task_exists_expression():
    tasks = DownloadTask.select(DownloadTask.id).where(
        _download_task_movie_match_expression()
        & DownloadTask.state.in_(("queued", "downloading", "completed"))
        & DownloadTask.import_status.in_(UNFINISHED_IMPORT_STATUSES)
    )
    return fn.EXISTS(tasks)
