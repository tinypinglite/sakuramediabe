from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import ModuleType

from peewee import Database

from src.model import SchemaMigration

VERSIONS_DIR = Path(__file__).resolve().parent / "versions"
# Nuitka 编译后没有 versions/*.py 文件；构建期生成模块名清单，运行时按清单导入。
VERSIONS_MANIFEST = Path(__file__).resolve().parent / "versions.json"

CONSOLIDATED_MIGRATION_NAME = "20260821_01_consolidate_task_runtime"
DROP_MOVIE_EXTRA_MIGRATION_NAME = "20260925_01_drop_movie_extra"
DROP_IMAGE_DERIVED_SIZES_MIGRATION_NAME = "20260930_01_drop_image_derived_sizes"


@dataclass(frozen=True)
class MigrationExecution:
    name: str
    applied: bool


@dataclass(frozen=True)
class MigrationRunSummary:
    executed: list[MigrationExecution]

    @property
    def applied_count(self) -> int:
        return sum(1 for item in self.executed if item.applied)

    @property
    def skipped_count(self) -> int:
        return sum(1 for item in self.executed if not item.applied)


def _migration_names() -> list[str]:
    """返回迁移模块名；源码开发扫描目录，编译产物读取构建期清单。"""
    if VERSIONS_MANIFEST.is_file():
        names = json.loads(VERSIONS_MANIFEST.read_text(encoding="utf-8"))
        if not isinstance(names, list) or not all(
            isinstance(name, str) and name for name in names
        ):
            raise ValueError("migration_manifest_invalid")
        return sorted(names)
    return sorted(
        path.stem
        for path in VERSIONS_DIR.glob("*.py")
        if path.name != "__init__.py"
    )


def _list_migration_modules() -> list[ModuleType]:
    return [
        import_module(f"src.start.migrations.versions.{name}")
        for name in _migration_names()
    ]


def _is_empty_schema(database: Database) -> bool:
    # run_pending_migrations 会先创建审计表；除此之外没有业务表才算全新数据库。
    return set(database.get_tables()) <= {"schema_migration"}


def _validate_migration_source(database: Database, applied_names: set[str]) -> None:
    if CONSOLIDATED_MIGRATION_NAME in applied_names:
        return
    if not applied_names and _is_empty_schema(database):
        return
    raise ValueError(
        "unsupported_migration_source: this release only supports upgrading from "
        "v0.6.x; fresh databases are also supported"
    )


def run_pending_migrations(database: Database) -> MigrationRunSummary:
    # 迁移记录表的查询和写入必须绑定到目标数据库，避免被全局 proxy 残留状态污染。
    with database.bind_ctx([SchemaMigration], bind_refs=False, bind_backrefs=False):
        # 迁移记录表由迁移命令显式托管，不依赖 initdb/aps 启动期补库。
        database.create_tables([SchemaMigration], safe=True)
        applied_names = {item.name for item in SchemaMigration.select(SchemaMigration.name)}
        _validate_migration_source(database, applied_names)
        executed: list[MigrationExecution] = []

        if _is_empty_schema(database):
            if CONSOLIDATED_MIGRATION_NAME not in applied_names:
                migration_name = CONSOLIDATED_MIGRATION_NAME
                with database.atomic():
                    SchemaMigration.create(name=migration_name)
                return MigrationRunSummary(
                    executed=[MigrationExecution(name=migration_name, applied=True)]
                )
            # 新库只记录 consolidated marker，业务迁移由当前模型建表，不应尝试执行。
            return MigrationRunSummary(executed=[])

        for module in _list_migration_modules():
            migration_name = str(getattr(module, "name", "")).strip()
            migrate_callable = getattr(module, "migrate", None)
            if not migration_name:
                raise ValueError(f"migration_name_missing: {module.__name__}")
            if not callable(migrate_callable):
                raise TypeError(f"migration_callable_missing: {migration_name}")
            if migration_name in applied_names:
                executed.append(MigrationExecution(name=migration_name, applied=False))
                continue

            with database.atomic():
                migrate_callable(database)
                SchemaMigration.create(name=migration_name)
            applied_names.add(migration_name)
            executed.append(MigrationExecution(name=migration_name, applied=True))

        return MigrationRunSummary(executed=executed)
