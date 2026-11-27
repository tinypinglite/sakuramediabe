"""全局选种策略默认值、持久化、预览与候选评估入口。"""

from __future__ import annotations

from peewee import IntegrityError
from pydantic import ValidationError

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.model import DownloadSelectionPolicy, Indexer
from src.schema.transfers.download_selection import (
    GIB,
    DownloadSelectionPolicyResource,
    DownloadSelectionPolicyUpdateRequest,
    DownloadSelectionPreviewRequest,
    DownloadSelectionPreviewResponse,
    DownloadSelectionRanking,
    DownloadSelectionRules,
)
from src.schema.transfers.downloads import (
    DownloadCandidateResource,
    DownloadCandidateSelectionEvaluationResource,
)
from src.service.transfers.downloads.search_service import DownloadSearchService
from src.service.transfers.downloads.selection_evaluator import evaluate_and_rank

MIN_SIZE_BYTES = 1 * GIB
MAX_SIZE_BYTES = 40 * GIB
MAX_REJECTED_CANDIDATES = 5


def legacy_selection_rules() -> DownloadSelectionRules:
    """严格复刻引入选种策略前的自动下载行为。"""
    return DownloadSelectionRules(
        min_size_bytes=MIN_SIZE_BYTES,
        max_size_bytes=MAX_SIZE_BYTES,
        min_seeders=1,
        ranking=[DownloadSelectionRanking.SIZE_DESC],
    )


def new_user_selection_rules() -> DownloadSelectionRules:
    """新安装默认：体积优先，再做种数与发布时间稳定排序。"""
    return DownloadSelectionRules(
        min_size_bytes=MIN_SIZE_BYTES,
        max_size_bytes=MAX_SIZE_BYTES,
        min_seeders=1,
        ranking=[
            DownloadSelectionRanking.SIZE_DESC,
            DownloadSelectionRanking.SEEDERS_DESC,
            DownloadSelectionRanking.PUBLISHED_AT_DESC,
        ],
    )


def default_selection_rules(*, fresh_install: bool) -> DownloadSelectionRules:
    return new_user_selection_rules() if fresh_install else legacy_selection_rules()


def seed_default_selection_policy(database, *, fresh_install: bool) -> bool:
    """策略表为空时补入对应默认值；已有策略永不覆盖。"""
    with database.atomic():
        if DownloadSelectionPolicy.select(DownloadSelectionPolicy.id).where(
            DownloadSelectionPolicy.id == 1
        ).exists():
            return False
        DownloadSelectionPolicy.create(
            id=1,
            rules=default_selection_rules(fresh_install=fresh_install).model_dump(
                mode="json"
            ),
            version=1,
        )
        return True


class DownloadSelectionPolicyService:
    @staticmethod
    def _get_or_create_row(*, for_update: bool = False):
        query = DownloadSelectionPolicy.select().where(DownloadSelectionPolicy.id == 1)
        if for_update:
            query = query.for_update()
        row = query.get_or_none()
        if row is not None:
            return row
        try:
            return DownloadSelectionPolicy.create(
                id=1,
                rules=legacy_selection_rules().model_dump(mode="json"),
                version=1,
            )
        except IntegrityError:
            row = (
                DownloadSelectionPolicy.select()
                .where(DownloadSelectionPolicy.id == 1)
                .get_or_none()
            )
            if row is None:
                raise
            return row

    @staticmethod
    def _resource(row) -> DownloadSelectionPolicyResource:
        try:
            return DownloadSelectionPolicyResource.from_model(row)
        except ValidationError as exc:
            raise ApiError(
                500,
                "download_selection_policy_invalid",
                "Download selection policy is invalid",
                {"errors": exc.errors(include_url=False, include_context=False)},
            ) from exc

    @classmethod
    def get_resource(cls) -> DownloadSelectionPolicyResource:
        return cls._resource(cls._get_or_create_row())

    @classmethod
    def get_rules(cls) -> DownloadSelectionRules:
        return cls.get_resource().rules

    @staticmethod
    def _validate_indexer_references(rules: DownloadSelectionRules) -> None:
        known_names = {
            row[0].casefold()
            for row in Indexer.select(Indexer.name).tuples()
            if row[0]
        }
        referenced = {
            name.casefold()
            for name in [*rules.indexer_names, *rules.indexer_priority_names]
        }
        missing = sorted(referenced - known_names)
        if missing:
            raise ApiError(
                422,
                "invalid_download_selection_indexers",
                "Download selection policy references unknown indexers",
                {"indexers": missing},
            )

    @classmethod
    def update(cls, payload: DownloadSelectionPolicyUpdateRequest):
        cls._validate_indexer_references(payload.rules)
        with DownloadSelectionPolicy._meta.database.atomic():
            row = cls._get_or_create_row(for_update=True)
            if row.version != payload.expected_version:
                raise ApiError(
                    409,
                    "download_selection_policy_version_conflict",
                    "Download selection policy has changed",
                    {
                        "expected_version": payload.expected_version,
                        "actual_version": row.version,
                    },
                )
            row.rules = payload.rules.model_dump(mode="json")
            row.version += 1
            row.save(only=[DownloadSelectionPolicy.rules, DownloadSelectionPolicy.version])
        return cls._resource(row)

    @staticmethod
    def _evaluated_resources(
        candidates: list[DownloadCandidateResource],
        rules: DownloadSelectionRules,
    ):
        result = evaluate_and_rank(list(candidates), rules, now=utc_now_for_db())
        annotated = {}
        for candidate in candidates:
            evaluation = result.evaluations[id(candidate)]
            annotated[id(candidate)] = candidate.model_copy(
                update={
                    "selection_evaluation": DownloadCandidateSelectionEvaluationResource(
                        eligible=evaluation.eligible,
                        rejection_reasons=evaluation.rejection_reasons,
                        matched_required_group_labels=(
                            evaluation.matched_required_group_labels
                        ),
                        matched_preferred_group_label=(
                            evaluation.matched_preferred_group_label
                        ),
                        preference_rank=evaluation.preference_rank,
                        selection_rank=evaluation.selection_rank,
                        within_attempt_limit=(
                            evaluation.selection_rank is not None
                            and evaluation.selection_rank <= MAX_REJECTED_CANDIDATES
                        ),
                    )
                }
            )
        return result, annotated

    @classmethod
    def evaluate_for_manual(
        cls, candidates: list[DownloadCandidateResource]
    ) -> list[DownloadCandidateResource]:
        if not candidates:
            return []
        _result, annotated = cls._evaluated_resources(candidates, cls.get_rules())
        return [annotated[id(candidate)] for candidate in candidates]

    @classmethod
    def preview(
        cls, payload: DownloadSelectionPreviewRequest
    ) -> DownloadSelectionPreviewResponse:
        if payload.rules is not None:
            cls._validate_indexer_references(payload.rules)
            rules = payload.rules
            policy_version = None
            draft = True
        else:
            policy = cls.get_resource()
            rules = policy.rules
            policy_version = policy.version
            draft = False

        search_result = DownloadSearchService().search_candidates_with_stats(
            movie_number=payload.movie_number
        )
        result, annotated = cls._evaluated_resources(search_result.candidates, rules)
        ordered_candidates = [
            annotated[id(candidate)] for candidate in result.preview_order
        ]
        selected_source_uri = (
            ordered_candidates[0].source_uri if result.ranked_eligible else None
        )
        return DownloadSelectionPreviewResponse(
            draft=draft,
            policy_version=policy_version,
            raw_candidate_count=search_result.raw_candidate_count,
            system_candidate_count=search_result.system_candidate_count,
            eligible_candidate_count=result.eligible_count,
            policy_filtered_count=(
                search_result.system_candidate_count - result.eligible_count
            ),
            rejection_counts=result.rejection_counts,
            selected_source_uri=selected_source_uri,
            candidates=ordered_candidates,
        )
