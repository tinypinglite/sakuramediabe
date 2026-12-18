from datetime import datetime

from pydantic import model_validator

from src.schema.common.base import SchemaModel
from src.schema.system.activity import TaskRunResource


class JobMetadataResource(SchemaModel):
    task_key: str
    plugin_id: str | None = None
    log_name: str
    cli_name: str
    # 面向界面的任务展示名，按请求语言读时解析；不是 CLI --help 原文。
    cli_help: str
    # manual_only 任务没有 cron 配置与表达式，返回 null。
    cron_setting: str | None = None
    cron_expr: str | None = None
    disabled_reason: str | None = None
    is_schedulable: bool = False
    schedule_enabled: bool = True
    next_run_at: datetime | None = None
    manual_trigger_allowed: bool
    # 有参数任务时输出 JSON Schema，前端据此渲染请求体表单。
    params_schema: dict | None = None
    last_task_run: TaskRunResource | None = None


class JobScheduleUpdateRequest(SchemaModel):
    schedule_enabled: bool | None = None
    cron_expr: str | None = None

    @model_validator(mode="after")
    def _require_any_field(self) -> "JobScheduleUpdateRequest":
        if self.schedule_enabled is None and self.cron_expr is None:
            raise ValueError("必须至少提供 schedule_enabled 或 cron_expr")
        return self


class ManualJobTriggerResponse(SchemaModel):
    task_run_id: int
    task_key: str
    state: str
