"""新增内置合集判定规则表，并一次性迁入旧合集插件配置。"""

import json
from pathlib import Path

import toml
from loguru import logger

from src.config.config import Settings, disable_persisted_plugin, settings_write_lock
from src.model.catalog.movies import MovieCollectionRuleSettings
from src.service.catalog.movie_collection_rule_service import normalize_rule_tokens
from src.service.catalog.ownership_gateway import LEGACY_COLLECTION_PLUGIN_ID

name = "20261228_01_add_movie_collection_rule_settings"


def migrate(database) -> None:
    database.execute_sql(
        "CREATE TABLE IF NOT EXISTS movie_collection_rule_settings ("
        "id SERIAL PRIMARY KEY, duration_threshold_minutes INTEGER NULL DEFAULT 300, "
        "number_prefixes JSONB NOT NULL DEFAULT '[\"CJOB\", \"DVAJ\", \"OFJE\", \"REBD\"]'::jsonb, "
        "number_suffixes JSONB NOT NULL DEFAULT '[]'::jsonb, tag_names JSONB NOT NULL DEFAULT '[]'::jsonb, "
        "created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL, "
        "CONSTRAINT movie_collection_rule_settings_singleton CHECK (id = 1))"
    )
    duration: int | None = MovieCollectionRuleSettings.DEFAULT_DURATION_THRESHOLD_MINUTES
    lists = {"number_features": list(MovieCollectionRuleSettings.DEFAULT_NUMBER_PREFIXES), "suffix_number_features": [], "tag_names": []}
    with settings_write_lock():
        path = Path(Settings.model_config["toml_file"])
        try:
            plugins = toml.load(path).get("plugins") or {} if path.is_file() else {}
        except (OSError, toml.TomlDecodeError):
            plugins = {}
        if isinstance(raw := (plugins.get("settings") or {}).get(LEGACY_COLLECTION_PLUGIN_ID), dict):
            if isinstance(d := raw.get("duration_threshold_minutes"), int) and not isinstance(d, bool) and 1 <= d <= 100000:
                duration = d
            for key, kind in (("number_features", "prefix"), ("suffix_number_features", "suffix"), ("tag_names", "tag")):
                if isinstance(raw.get(key), (list, tuple, set)):
                    lists[key] = normalize_rule_tokens(raw[key], kind, strict=False)
        database.execute_sql(
            "INSERT INTO movie_collection_rule_settings (id, duration_threshold_minutes, number_prefixes, number_suffixes, tag_names, created_at, updated_at) "
            "VALUES (1, %s, %s::jsonb, %s::jsonb, %s::jsonb, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) ON CONFLICT (id) DO NOTHING",
            [duration, json.dumps(lists["number_features"]), json.dumps(lists["suffix_number_features"]), json.dumps(lists["tag_names"])],
        )
        if isinstance(plugins.get("enabled"), list) and LEGACY_COLLECTION_PLUGIN_ID in plugins["enabled"]:
            try:
                disable_persisted_plugin(LEGACY_COLLECTION_PLUGIN_ID)
            except (OSError, toml.TomlDecodeError) as exc:
                logger.warning("停用旧合集插件写盘失败 error={}", exc)
