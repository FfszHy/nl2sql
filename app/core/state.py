from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Annotated, Any, Literal, NotRequired, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError


Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Label = Annotated[str, Field(min_length=1, max_length=300)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Identity(StrictModel):
    model_config = ConfigDict(frozen=True)

    user_id: Identifier
    roles: tuple[Identifier, ...] = Field(max_length=100)
    allowed_org_ids: tuple[Identifier, ...] = Field(max_length=500)
    locale: str = Field(default="zh-CN", max_length=35, pattern=r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
    timezone: str = Field(default="UTC", max_length=80)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Expected an IANA time zone") from error
        return value

    @property
    def scope_fingerprint(self) -> str:
        value = json.dumps([self.user_id, sorted(set(self.roles)), sorted(set(self.allowed_org_ids))])
        return hashlib.sha256(value.encode()).hexdigest()


class JoinEdge(StrictModel):
    src_table: Identifier
    src_col: Identifier
    dst_table: Identifier
    dst_col: Identifier

    @property
    def pair(self) -> tuple[tuple[str, str], tuple[str, str]]:
        src = (self.src_table, self.src_col)
        dst = (self.dst_table, self.dst_col)
        return (src, dst) if src <= dst else (dst, src)


class MetricRef(StrictModel):
    asset_id: Identifier
    version: Identifier


class Measure(StrictModel):
    expression: str = Field(min_length=1, max_length=2000,
                            description="SQL expression using original qualified physical fields. Inline CTE definitions here.")
    output_column: Identifier


class TimeAnchor(StrictModel):
    table_name: Identifier
    column_name: Identifier
    start_date: date | None = None
    end_date_exclusive: date | None = None

    @model_validator(mode="after")
    def ordered(self) -> TimeAnchor:
        if self.start_date and self.end_date_exclusive and self.start_date >= self.end_date_exclusive:
            raise PydanticCustomError("invalid_time_bounds", "The exclusive end date must follow the start date")
        return self


class SourceFilter(StrictModel):
    table_name: Identifier
    predicate: str = Field(min_length=1, max_length=3000)


class SemanticContract(StrictModel):
    metric_ref: MetricRef | None = Field(description="An observed metric and version, or null for an ad hoc question.")
    calculation_type: Literal["ratio", "sum", "count", "average", "rank", "other"]
    grain: Label
    numerator: Measure | None
    denominator: Measure | None = Field(default=None, validate_default=True,
                                        description="Required when calculation_type is ratio.")
    ratio_column: Identifier | None = None
    group_by: list[Measure] = Field(default_factory=list, max_length=8,
                                    description="Result dimensions for grouped measures or published population ratios. Use physical SQL expressions and output names. Explicitly send [] for a ratio total across the entire scope.")
    time_anchor: TimeAnchor | None = Field(description="Physical business-date field and half-open period, or null if no time anchor applies.")
    point_in_time_rule: str | None = Field(max_length=500)
    snapshot_date: date | None = Field(default=None, description="One confirmed calendar date for a catalog snapshot relationship, if applicable.")
    join_path_id: Identifier | None = Field(default=None, description="Catalog path ID when choosing an observed route with a relationship policy.")
    join_path: list[JoinEdge] = Field(max_length=40)
    cohort_filters: list[Annotated[str, Field(min_length=1, max_length=3000)]] = Field(max_length=20)
    source_filters: list[SourceFilter] = Field(default_factory=list, max_length=20,
                                             description="Filters applied to the declared source before joining or aggregating it.")

    @field_validator("denominator")
    @classmethod
    def require_ratio_denominator(cls, value: Measure | None, info: ValidationInfo) -> Measure | None:
        if info.data.get("calculation_type") == "ratio" and value is None:
            raise PydanticCustomError("ratio_components_required", "A ratio requires a denominator")
        return value

    @model_validator(mode="after")
    def output_shape(self) -> SemanticContract:
        if self.calculation_type == "ratio":
            if self.numerator is None or self.denominator is None or self.ratio_column is None:
                raise PydanticCustomError("ratio_components_required", "A ratio requires numerator, denominator and ratio_column")
            names = {self.numerator.output_column, self.denominator.output_column, self.ratio_column,
                     *(dimension.output_column for dimension in self.group_by)}
            if len(names) != 3 + len(self.group_by):
                raise PydanticCustomError("duplicate_output_columns", "Each ratio component and result dimension needs a distinct output name")
        elif self.denominator is not None or self.ratio_column is not None:
            raise PydanticCustomError("unexpected_ratio_fields", "A denominator and ratio_column require calculation_type=ratio")
        elif self.group_by:
            if self.numerator is None:
                raise PydanticCustomError("grouped_measure_required", "Grouped measures require a numerator with its output name")
            names = {self.numerator.output_column, *(dimension.output_column for dimension in self.group_by)}
            if len(names) != 1 + len(self.group_by):
                raise PydanticCustomError("duplicate_output_columns", "Each grouped measure and dimension needs a distinct output name")
        if len({edge.pair for edge in self.join_path}) != len(self.join_path):
            raise PydanticCustomError("duplicate_join_edge", "A join edge must appear only once")
        return self


class ClarificationOption(StrictModel):
    id: Identifier
    label: Label


class ClarificationQuestion(StrictModel):
    id: Identifier
    prompt: Label
    options: list[ClarificationOption] = Field(min_length=2, max_length=8)
    multiple: bool = False
    recommended: list[Identifier] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def valid_options(self) -> ClarificationQuestion:
        option_ids = {option.id for option in self.options}
        if len(option_ids) != len(self.options) or not set(self.recommended) <= option_ids:
            raise ValueError("Clarification options must be unique and include the recommended options")
        if len(set(self.recommended)) != len(self.recommended) or (not self.multiple and len(self.recommended) > 1):
            raise ValueError("Invalid recommendation for clarification question")
        return self


class EvidenceState(TypedDict):
    unlocked_columns: dict[str, dict[str, str]]
    disclosed_schemas: dict[str, dict[str, Any]]
    join_paths: list[dict[str, Any]]
    knowledge_refs: list[dict[str, Any]]
    metric_candidates: NotRequired[list[dict[str, str]]]
    metric_candidates_truncated: NotRequired[bool]
    metric_confirmation: NotRequired[dict[str, str]]
    probed_values: dict[str, dict[str, dict[str, Any]]]
    clarifications: list[dict[str, Any]]
    relationship_intents: dict[str, dict[str, Any]]
    committed_contract: dict[str, Any] | None


def initial_evidence() -> EvidenceState:
    return {
        "unlocked_columns": {},
        "disclosed_schemas": {},
        "join_paths": [],
        "knowledge_refs": [],
        "probed_values": {},
        "clarifications": [],
        "relationship_intents": {},
        "committed_contract": None,
    }


class ToolInputIssue(TypedDict):
    path: list[str | int]
    code: str


class ToolValidation(TypedDict):
    step: int
    tool: str
    stage: str
    outcome: Literal["accepted", "rejected", "clarification", "unavailable"]
    reason: str | None
    validation_rule: NotRequired[str]
    invalid_fields: NotRequired[list[str]]
    input_issues: NotRequired[list[ToolInputIssue]]
    retrieval_mode: NotRequired[Literal["complete", "hybrid", "lexical", "lexical_fallback"]]


class QueryState(TypedDict, total=False):
    trace_id: str
    principal: dict[str, Any]
    scope_fingerprint: str
    request: dict[str, str]
    catalog_generation: int
    as_of: str
    evidence: EvidenceState
    trajectory: list[dict[str, Any]]
    reasoning_profile: str | None
    pending_call: dict[str, Any] | None
    pending_questions: list[dict[str, Any]]
    steps: int
    repair_attempts: int
    repair_pending: bool
    pending_main: dict[str, str] | None
    draft_feedback: dict[str, str] | None
    ambiguous_groups: dict[str, list[str]]
    clarifiable_relationship_groups: list[str]
    pending_metric_confirmation: dict[str, str] | None
    metric_grounding_rejected: bool
    published_metric_match: bool
    execution: dict[str, Any] | None
    diagnostics: list[dict[str, Any]]
    diagnostics_incomplete: bool
    diagnostics_failed_count: int
    terminal_error: dict[str, Any] | None
