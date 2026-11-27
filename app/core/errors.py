from typing import Any


VALIDATION_RULES = frozenset({
    "aggregate_input", "cohort_filter", "cohort_threshold", "column_scope", "contract_revision",
    "diagnostic_shape", "enum_literal", "group_dimensions", "join_path", "join_predicate", "join_type",
    "measure_projection", "metric_calculation", "metric_intent", "partition_window", "pii_scope", "ratio_formula",
    "ratio_population", "relation_scope", "result_projection", "snapshot_predicate", "source_filter",
    "source_grain", "source_join_type", "source_left_preservation", "sql_structure", "time_anchor",
})


def validated_rule(value: Any) -> str | None:
    return value if isinstance(value, str) and value in VALIDATION_RULES else None


class AgentError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}
