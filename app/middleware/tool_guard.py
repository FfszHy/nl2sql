from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import Field, ValidationError

from app.core.errors import AgentError
from app.core.grounding import can_confirm_metric, confirmed_metric_reference, conflicting_relationships, metric_intent_match
from app.core.state import EvidenceState, Identifier, JoinEdge, MetricRef, SemanticContract, StrictModel, ToolInputIssue
from app.middleware.ast_checker import (
    catalog_source_filters, check_contract_expressions, contracted_output_columns, metric_expression_signature,
    snapshot_predicates, validate_metric_filters, validate_result_measures,
)
from app.tools.contract import ClarificationInput


class DomainInput(StrictModel):
    domain_id: Identifier | None = None


class SearchInput(StrictModel):
    query: str = Field(min_length=1, max_length=600)
    scope: Literal["all", "tables", "metrics_and_docs"] = "all"
    limit: int = Field(default=12, ge=1, le=20)


class PathsInput(StrictModel):
    tables: list[Identifier] = Field(min_length=1, max_length=10)


class SchemaInput(StrictModel):
    table_name: Identifier
    sub_intent: str = Field(default="", max_length=500)
    column_keywords: list[Identifier] = Field(default_factory=list, max_length=20)


class DocInput(StrictModel):
    asset_ids: list[Identifier] = Field(min_length=1, max_length=8)


class ProbeInput(StrictModel):
    table_name: Identifier
    column_name: Identifier


class PreviewInput(StrictModel):
    table_name: Identifier
    columns: list[Identifier] = Field(min_length=1, max_length=12)
    limit: int = Field(default=3, ge=1, le=3)


class ExecuteInput(StrictModel):
    sql: str = Field(min_length=1, max_length=20_000)
    intent: Literal["main", "diagnostic"] = "main"


@dataclass(frozen=True)
class ToolDefinition:
    arguments: type[StrictModel]
    description: str
    stage: str


TOOL_DEFINITIONS = {
    "list_domains_and_clusters": ToolDefinition(DomainInput, "Browse authorized business domains and subject clusters.", "discovery"),
    "search_assets": ToolDefinition(SearchInput, "Find relevant authorized assets hybridly. Returns IDs and summaries only.", "discovery"),
    "find_join_paths": ToolDefinition(PathsInput, "Connect the tables actually required by the question. The catalog supplies bridge tables and applicable relationship roles.", "relationships"),
    "inspect_table_schema": ToolDefinition(SchemaInput, "Unlock authorized table columns actually returned, including structural columns.", "schema"),
    "read_knowledge_doc": ToolDefinition(DocInput, "Read the full definition and version for selected metric, document or dialect assets.", "schema"),
    "probe_column_values": ToolDefinition(ProbeInput, "Verify enumerated filter values for an already disclosed column.", "probing"),
    "preview_sample_rows": ToolDefinition(PreviewInput, "Verify formats and units from at most three scoped, masked rows.", "probing"),
    "ask_clarification": ToolDefinition(ClarificationInput, "Ask for a discovered relationship_group, confirm a fully read metric_ref when the intended measure is ambiguous, or ask a small set of other decision questions. Pause until the user replies.", "clarification"),
    "commit_query_contract": ToolDefinition(SemanticContract, "Commit the business definition before a main query. Read positively matched metrics and bind the applicable version. Use a null metric reference for an explicitly requested, grounded ad hoc calculation.", "contract"),
    "execute_postgresql": ToolDefinition(ExecuteInput, "Execute one validated Postgres statement. Diagnostic intent is only available after an empty main result.", "execution"),
}


def model_tools() -> list[dict[str, Any]]:
    return [{"type": "function", "function": {
        "name": name, "description": tool.description, "parameters": tool.arguments.model_json_schema(),
    }} for name, tool in TOOL_DEFINITIONS.items()]


_INPUT_HINTS = {
    "json_invalid": "Supply one valid JSON object with correctly escaped quotes.",
    "model_type": "Supply a JSON object for the indicated argument.",
    "missing": "Supply each required field. Use null only where the tool schema permits it.",
    "extra_forbidden": "Remove properties that are absent from the indicated object's schema.",
    "string_type": "Supply a string for the indicated field.",
    "list_type": "Supply a JSON array for the indicated field.",
    "literal_error": "Choose one of the values listed in the tool schema for the indicated field.",
    "date_type": "Use a YYYY-MM-DD calendar date for the indicated field.",
    "date_parsing": "Use a YYYY-MM-DD calendar date for the indicated field.",
    "date_from_datetime_parsing": "Use a YYYY-MM-DD calendar date for the indicated field.",
    "invalid_time_bounds": "Use the confirmed inclusive start and a later exclusive end.",
    "ratio_components_required": "Supply numerator, denominator and ratio_column for a ratio.",
    "unexpected_ratio_fields": "Use denominator and ratio_column only for calculation_type=ratio.",
    "duplicate_output_columns": "Give each result measure and dimension a distinct output column.",
    "grouped_measure_required": "Declare the numerator expression and output column when using group_by.",
    "duplicate_join_edge": "List each disclosed join edge once.",
    "clarification_mode": "Supply one of questions, a discovered relationship_group or a read metric_ref.",
    "schema_constraint": "Check the indicated input against the tool schema.",
}


def _declared_field_path(model: type[StrictModel], location: tuple[str | int, ...]) -> list[str | int]:
    annotation: Any = model
    path: list[str | int] = []
    for part in location:
        if get_origin(annotation) in (Union, UnionType):
            variants = [item for item in get_args(annotation) if item is not type(None)]
            if len(variants) != 1:
                break
            annotation = variants[0]
        if isinstance(part, int) and get_origin(annotation) is list:
            annotation, = get_args(annotation)
        elif isinstance(part, str) and (field := getattr(annotation, "model_fields", {}).get(part)):
            annotation = field.annotation
        else:
            break
        path.append(part)
    return path


def tool_input_feedback(model: type[StrictModel], error: ValidationError) -> dict[str, Any]:
    issues: list[ToolInputIssue] = []
    fields = set()
    seen = set()
    for problem in error.errors(include_input=False, include_context=False, include_url=False):
        path = _declared_field_path(model, problem["loc"])
        if path and isinstance(path[0], str):
            fields.add(path[0])
        code = problem["type"] if problem["type"] in _INPUT_HINTS else "schema_constraint"
        key = tuple(path), code
        if key not in seen and len(issues) < 8:
            seen.add(key)
            issues.append({"path": path, "code": code})
    hints = dict.fromkeys(_INPUT_HINTS[item["code"]] for item in issues)
    return {
        "code": "INVALID_TOOL_INPUT", "message": " ".join(hints) or _INPUT_HINTS["schema_constraint"],
        **({"invalid_fields": sorted(fields)[:8]} if fields else {}),
        "input_issues": issues,
    }


def unlock_schema(evidence: EvidenceState, schema: dict[str, Any]) -> None:
    name = schema["table_name"]
    columns = evidence["unlocked_columns"].setdefault(name, {})
    for item in schema["columns"]:
        column = item["column_name"]
        level = item.get("security_level")
        if level in {"PUBLIC", "PII"}:
            columns[column] = level
        else:
            columns.pop(column, None)
    previous = evidence["disclosed_schemas"].get(name, {})
    disclosed = {item["column_name"]: item for item in previous.get("columns", [])}
    disclosed.update({item["column_name"]: item for item in schema["columns"]})
    evidence["disclosed_schemas"][name] = {
        **schema, "columns": [disclosed[column] for column in columns],
    }


def relationship_fields(edges: list[dict]) -> set[tuple[str, str]]:
    fields = {(edge[side + "_table"], edge[side + "_col"]) for edge in edges for side in ("src", "dst")}
    fields.update((field["table_name"], field["column_name"]) for edge in edges for field in edge.get("on_fields", []))
    fields.update(
        (edge["dst_table"], column)
        for edge in edges if (window := edge.get("snapshot_window"))
        for column in (window["valid_from"], window["valid_until"])
    )
    return fields


def require_metric_calculation(evidence: EvidenceState, contract: SemanticContract, calculation: dict) -> None:
    message = "Bind the published calculation type and measure expressions from the metric definition."
    if contract.calculation_type != calculation["calculation_type"]:
        raise AgentError("METRIC_CALCULATION_MISMATCH", message, 422)
    for field in ("numerator", "denominator"):
        expected = calculation.get(field)
        if expected is None:
            continue
        binding = getattr(contract, field)
        if binding is None or metric_expression_signature(evidence, binding.expression) != metric_expression_signature(
            evidence, expected, require_qualified=True,
        ):
            raise AgentError("METRIC_CALCULATION_MISMATCH", message, 422)


def resolve_metric_definition(
    evidence: EvidenceState, metric_ref: MetricRef | None, question: str | None,
) -> dict[str, Any] | None:
    if evidence.get("metric_candidates_truncated"):
        raise AgentError("AMBIGUOUS_METRIC", "Too many published metrics match the question. Ask for a complete, more specific metric name.", 422)
    definitions = {(item["asset_id"], item["version"]): item for item in evidence["knowledge_refs"]
                   if item.get("asset_type") == "METRIC"}
    reference = (metric_ref.asset_id, metric_ref.version) if metric_ref else None
    selected = confirmed_metric_reference(evidence)
    if selected is not None and reference != selected:
        raise AgentError("METRIC_REFERENCE_REQUIRED", "Use the catalog metric and version confirmed by the user.", 422)
    discovered = {(item["asset_id"], item["version"]) for item in evidence.get("metric_candidates", [])}
    if discovered - definitions.keys():
        raise AgentError("UNDISCLOSED_METRIC", "Read the full definitions and versions listed in metric_candidates before submitting a contract.", 422)

    named_definitions = {
        ref for ref, definition in definitions.items()
        if question and any(definition.get(field) for field in ("calculation", "time_field", "required_filters", "source_policies"))
        and metric_intent_match(question, definition) is True
    }
    if selected is None and named_definitions and reference not in named_definitions:
        raise AgentError("METRIC_REFERENCE_REQUIRED", "Use the published metric named in the question and its read version.", 422)
    if reference is None:
        return None
    metric = definitions.get(reference)
    if metric is None:
        raise AgentError("UNDISCLOSED_METRIC", "请先读取指标的完整定义与版本。", 422)
    intent = metric_intent_match(question or "", metric)
    if intent is False:
        confirmation = evidence.get("metric_confirmation")
        if (not confirmation or confirmation != metric_ref.model_dump(mode="json") or discovered
                or any(metric_intent_match(question or "", definition) is True for definition in definitions.values())
                or not can_confirm_metric(question or "", metric)):
            raise AgentError(
                "METRIC_NOT_GROUNDED", "This metric's published intent does not match the original question. Review the catalog for the requested measure.", 422,
            )
    if discovered and reference not in discovered and intent is not True:
        raise AgentError("METRIC_REFERENCE_REQUIRED", "Use the metric grounded in the question and its read version.", 422)
    return metric


def authorize_contract(
    evidence: EvidenceState, contract: SemanticContract, *, question: str | None = None,
    grounded_snapshot_dates: frozenset[date] = frozenset(),
) -> dict[str, Any]:
    metric_filters = []
    source_policies = []
    calculation = None
    partition_offsets = None
    metric = resolve_metric_definition(evidence, contract.metric_ref, question)
    if metric is not None:
        metric_filters = metric.get("required_filters", [])
        source_policies = metric.get("source_policies", [])
        calculation = metric.get("calculation")
        if metric.get("time_field"):
            declared = contract.time_anchor
            time_field = metric["time_field"]
            if declared is None or (declared.table_name, declared.column_name) != (time_field["table_name"], time_field["column_name"]):
                raise AgentError("INCORRECT_METRIC_TIME_ANCHOR", f"The metric requires business time from {time_field['table_name']}.{time_field['column_name']}.", 422)
            partition_offsets = time_field.get("partition_offsets")

    validate_result_measures(evidence, contract.numerator.expression if contract.numerator else None,
                             contract.denominator.expression if contract.denominator else None,
                             grouped=bool(contract.group_by) and contract.calculation_type != "ratio")

    paths = evidence["join_paths"]
    if contract.join_path_id:
        paths = [path for path in paths if path["path_id"] == contract.join_path_id]
        if not paths:
            raise AgentError("UNDISCLOSED_JOIN", "Use an observed relationship path ID.", 422)
    observed = set()
    relations: dict[str, dict[tuple, dict]] = {}
    for path in paths:
        for edge in path["edges"]:
            pair = JoinEdge.model_validate({key: edge[key] for key in JoinEdge.model_fields}).pair
            observed.add(pair)
            if edge.get("relation_key"):
                relations.setdefault(edge["relation_key"], {})[pair] = edge
    requested = {edge.pair for edge in contract.join_path}
    if not requested <= observed or (contract.join_path_id and requested != observed):
        raise AgentError("UNDISCLOSED_JOIN", "请先检索并确认所需关联路径。", 422)
    complete = {key: pairs for key, pairs in relations.items() if set(pairs) <= requested}
    grouped_pairs = {pair for edges in relations.values() for pair in edges}
    complete_pairs = {pair for edges in complete.values() for pair in edges}
    if requested & (grouped_pairs - complete_pairs):
        raise AgentError("INCOMPLETE_JOIN", "请使用业务关系的完整关联键。", 422)
    if conflicting_relationships(next(iter(edges.values())) for edges in complete.values()):
        raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "Use a single relationship from each catalog-defined exclusive group.", 422)

    policies = []
    for key, edges in complete.items():
        first = next(iter(edges.values()))
        if not (first.get("on_predicates") or first.get("snapshot_window")):
            continue
        if any(set(edges) & set(other) for other_key, other in complete.items() if other_key != key):
            raise AgentError("AMBIGUOUS_JOIN", "Choose the exact catalog path for overlapping relationship policies.", 422)
        policies.append((key, edges, first))

    snapshot_date = contract.snapshot_date
    selecting_snapshot = any(first.get("snapshot_window") for _, _, first in policies)
    if selecting_snapshot:
        if snapshot_date is None and len(grounded_snapshot_dates) == 1:
            snapshot_date = next(iter(grounded_snapshot_dates))
        if snapshot_date is None:
            raise AgentError("SNAPSHOT_DATE_REQUIRED", "Confirm a single calendar date for the catalog snapshot.", 422)
        if snapshot_date not in grounded_snapshot_dates:
            raise AgentError("SNAPSHOT_DATE_NOT_GROUNDED", "Use the snapshot date confirmed by the user.", 422)
    elif snapshot_date is not None:
        raise AgentError("UNEXPECTED_SNAPSHOT_DATE", "A snapshot date requires a selected catalog snapshot relationship.", 422)

    secured_snapshot = snapshot_date.isoformat() if snapshot_date is not None else None
    join_rules = []
    required_fields = relationship_fields([edge.model_dump() for edge in contract.join_path])
    for key, edges, first in policies:
        required_fields.update(relationship_fields(list(edges.values())))
        rule = {
            "relation_key": key, "src_table": first["src_table"], "dst_table": first["dst_table"],
            "join_type": first["join_type"], "on_predicates": list(first.get("on_predicates", [])),
            "key_pairs": [{"src_col": edge["src_col"], "dst_col": edge["dst_col"]} for edge in edges.values()],
        }
        if window := first.get("snapshot_window"):
            rule["snapshot_window"] = window.copy()
            rule["on_predicates"].extend(snapshot_predicates(first["dst_table"], window, secured_snapshot))
        join_rules.append(rule)
    inspect = sorted({table for table, column in required_fields if column not in evidence["unlocked_columns"].get(table, {})})
    if inspect:
        raise AgentError("UNDISCLOSED_JOIN_FIELDS", "Inspect unlocked relationship keys on these specific endpoint or bridge tables: "
                         + ", ".join(inspect), 422)
    has_population = bool(calculation and calculation.get("population_keys"))
    if contract.calculation_type == "ratio" and not has_population and contract.group_by:
        raise AgentError("POPULATION_POLICY_REQUIRED", "Structured group_by requires a published ratio population.", 422,
                         details={"validation_rule": "ratio_population"})
    secured = contract.model_dump(mode="json", exclude={"snapshot_date", "group_by"})
    if secured_snapshot is not None:
        secured["snapshot_date"] = secured_snapshot
    secured["join_rules"] = join_rules
    secured["metric_filters"] = metric_filters
    secured["cohort_filters"] = list(dict.fromkeys([*metric_filters, *secured["cohort_filters"]]))
    secured["source_policies"] = source_policies
    if partition_offsets is not None:
        secured["metric_partition_offsets"] = partition_offsets
    if calculation is not None:
        require_metric_calculation(evidence, contract, calculation)
        secured["metric_calculation"] = calculation
    previous = evidence["committed_contract"]
    explicit_total = contract.calculation_type == "ratio" and not contract.group_by and (
        "group_by" in (contract.model_fields_set if previous is None else previous)
    )
    if has_population or contract.group_by or explicit_total:
        secured["group_by"] = [item.model_dump(mode="json") for item in contract.group_by]
    # Previously committed contracts remain valid across worker upgrades.
    if previous is None or "output_columns" in previous:
        if columns := contracted_output_columns(secured):
            secured["output_columns"] = columns
    source_filters = [*catalog_source_filters(secured), *secured["source_filters"]]
    unique_filters = {(entry["table_name"], entry["predicate"]): entry for entry in source_filters}
    secured["source_filters"] = list(unique_filters.values())
    for policy in source_policies:
        require_unlocked(evidence, policy["table_name"], policy["aggregate_by"])
    check_contract_expressions(evidence, secured, check_measures=False)
    for rule in join_rules:
        validate_metric_filters(evidence, rule["on_predicates"])
    if previous is not None and secured != previous:
        raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "口径已有确认。请先澄清变化，再提交新口径。", 422,
                         details={"validation_rule": "contract_revision"})
    return secured


def require_unlocked(evidence: EvidenceState, table: str, columns: list[str]) -> None:
    allowed = evidence["unlocked_columns"].get(table, {})
    if not set(columns) <= allowed.keys():
        raise AgentError("UNDISCLOSED_COLUMN", "请先披露本次使用的表与字段。", 422)
