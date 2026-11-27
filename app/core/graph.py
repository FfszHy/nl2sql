from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Iterator
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from app.audit.store import json_text, json_value
from app.core.errors import AgentError, validated_rule
from app.core.grounding import (
    METRIC_CHOICE_QUESTION_ID, METRIC_CONFIRMATION_QUESTION_ID, RESTATE_METRIC_OPTION_ID, can_confirm_metric,
    confirmed_metric_reference, knowledge_with_metric_matches, matching_aliases, metric_option_id, shared_metric_choices,
)
from app.core.prompts import model_messages
from app.core.state import Identity, JoinEdge, MetricRef, QueryState, ToolValidation
from app.core.temporal import SNAPSHOT_QUESTION_ID, grounded_snapshot_dates, snapshot_date_candidates
from app.middleware.ast_checker import catalog_source_filters, contract_enum_requirements, observed_enum_values
from app.middleware.pii_masker import model_result_summary
from app.middleware.tool_guard import (
    TOOL_DEFINITIONS, ExecuteInput, authorize_contract, model_tools, relationship_fields, require_unlocked,
    resolve_metric_definition, tool_input_feedback, unlock_schema,
)
from app.tools.contract import ClarificationInput, verify_clarification


MAX_STEPS = 14
MAX_REPAIRS = 2
NUMERIC_TYPES = {"int2", "int4", "int8", "float4", "float8", "numeric"}
TEMPORAL_TYPES = {"date", "timestamp", "timestamptz"}
LABEL_TYPES = {"text", "varchar", "bpchar", "name", "uuid", *TEMPORAL_TYPES}
SNAPSHOT_DATE_ERRORS = {"SNAPSHOT_DATE_REQUIRED", "SNAPSHOT_DATE_NOT_GROUNDED"}
TERMINAL_TOOL_ERRORS = {"COST_EXCEEDED", "REPAIR_LIMIT", "RLS_UNAVAILABLE", "TIMEZONE_UNAVAILABLE"}
_TOOL_VALIDATION_REASONS = {
    *SNAPSHOT_DATE_ERRORS, *TERMINAL_TOOL_ERRORS, "AMBIGUOUS_JOIN", "AMBIGUOUS_METRIC", "CATALOG_CHANGED",
    "CONTRACT_REQUIRED", "DATABASE_UNAVAILABLE", "DATA_ACCESS_DENIED", "DIAGNOSTIC_NOT_AVAILABLE",
    "INCOMPLETE_JOIN", "INCORRECT_METRIC_TIME_ANCHOR", "INVALID_CLARIFICATION", "INVALID_TOOL_CALL",
    "INVALID_TOOL_INPUT", "METRIC_CALCULATION_MISMATCH", "METRIC_NOT_GROUNDED", "METRIC_REFERENCE_REQUIRED",
    "POPULATION_POLICY_REQUIRED", "PROBE_BUDGET", "QUERY_ALREADY_EXECUTED", "RESULT_TOO_LARGE",
    "SEMANTIC_OR_SCOPE_DRIFT", "SYNTAX_OR_TYPE_ERROR", "UNDISCLOSED_COLUMN", "UNDISCLOSED_JOIN",
    "UNDISCLOSED_JOIN_FIELDS", "UNDISCLOSED_METRIC", "UNEXPECTED_SNAPSHOT_DATE", "UNVERIFIED_ENUM_VALUE",
}


def error_record(error: AgentError) -> dict:
    return {"code": error.code, "message": error.message}


def tool_error_record(error: AgentError) -> dict[str, str]:
    record = error_record(error)
    if rule := validated_rule(error.details.get("validation_rule")):
        record["validation_rule"] = rule
    return record


def metric_option(metric: dict) -> dict[str, str]:
    reference = metric["asset_id"], metric["version"]
    suffix = f" ({reference[0]}, {reference[1]})"
    title = metric.get("title", "")[:max(0, 300 - len(suffix))]
    return {"id": metric_option_id(reference), "label": (title + suffix).strip()[:300]}


def remember_tools(state: QueryState, turn: dict, observations: list[dict]) -> list[dict]:
    calls = turn.get("calls", [turn])
    assistant: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": []}
    messages = [assistant]
    for index, call in enumerate(calls):
        arguments = call["arguments"]
        try:
            if len(arguments) > 60_000 or not isinstance(json.loads(arguments), dict):
                arguments = "{}"
        except (TypeError, ValueError):
            arguments = "{}"
        assistant["tool_calls"].append({
            "id": call["id"], "type": "function",
            "function": {"name": call["name"], "arguments": arguments},
        })
        observation = observations[index] if index < len(observations) else {"error": {
            "code": "TOOL_CALL_SKIPPED", "message": "Replan this tool call using the latest evidence and user choices.",
        }}
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": json_text(observation)})
    history = state.get("trajectory", [])
    if state.get("reasoning_profile"):
        if isinstance(turn.get("reasoning_content"), str):
            assistant["reasoning_content"] = turn["reasoning_content"]
    else:
        history = history[-2:]
    return [*history, {"messages": messages}]


def remember_turn(state: QueryState, call: dict, observation: dict) -> list[dict]:
    return remember_tools(state, call, [observation])


def unique_by_id(previous: list[dict], recent: list[dict], key: str) -> list[dict]:
    return list({record[key]: record for record in [*previous, *recent]}.values())


def candidate_roles(path: dict) -> dict[tuple, list[str]]:
    return {(item.get("relation_key"), JoinEdge.model_validate(
        {key: item[key] for key in JoinEdge.model_fields}).pair): item.get("role_aliases", []) for item in path["edges"]}


def candidate_keys(path: dict) -> set[tuple]:
    return {pair for _, pair in candidate_roles(path)}


def summary_measure_column(result: dict, contract: dict) -> str | None:
    numerator = contract.get("numerator")
    if numerator is None or contract.get("group_by") or result["is_truncated"] or len(result["rows"]) != 1:
        return None
    measure = numerator["output_column"]
    expected = {measure}
    if contract["calculation_type"] == "ratio":
        measure = contract["ratio_column"]
        expected.update((measure, contract["denominator"]["output_column"]))
    columns, types = result["columns"], result.get("column_types", [])
    if len(columns) == len(types) == len(expected) and set(columns) == expected:
        if types[columns.index(measure)] in NUMERIC_TYPES:
            return measure
    return None


def chart_for(result: dict, ratio_column: str | None) -> dict | None:
    columns, rows = result["columns"], result["rows"]
    if not rows or len(rows) > 100:
        return None
    column_types = result.get("column_types", [])
    if len(column_types) != len(columns):
        samples = [next((row[index] for row in rows if row[index] is not None), None) for index in range(len(columns))]
        names = {int: "int8", float: "float8", Decimal: "numeric", date: "date", datetime: "timestamp", str: "text"}
        column_types = [names.get(type(value)) for value in samples]
    dimension = next((index for index, kind in enumerate(column_types) if kind in LABEL_TYPES), None)
    measure = columns.index(ratio_column) if ratio_column in columns else next((
        index for index, kind in enumerate(column_types) if kind in NUMERIC_TYPES
    ), None)
    if dimension is None or measure is None or dimension == measure:
        return None
    return {"type": "line" if column_types[dimension] in TEMPORAL_TYPES else "bar", "x_column": columns[dimension],
            "y_column": columns[measure]}


class AnalyticsGraph:
    def __init__(self, model: Any, catalog: Any, schema: Any, probes: Any, executor: Any, results: Any,
                 generation: Any = None, *, strict_model_results: bool = True,
                 on_tool_validation: Callable[[ToolValidation], None] | None = None) -> None:
        self.model = model
        self.catalog = catalog
        self.schema = schema
        self.probes = probes
        self.executor = executor
        self.results = results
        self.generation = generation
        self.strict_model_results = strict_model_results
        self.on_tool_validation = on_tool_validation
        self.tool_schemas = model_tools()

    def compile(self, checkpointer: Any) -> Any:
        builder = StateGraph(QueryState)
        builder.add_node("decide", self.decide)
        builder.add_node("tool", self.tool)
        builder.add_node("clarify", self.clarify)
        builder.add_node("diagnose", self.diagnose)
        builder.add_node("execute_draft", self.execute_draft)
        builder.add_edge(START, "decide")
        builder.add_conditional_edges("decide", self.after_decision, {"tool": "tool", "end": END})
        branches = {"decide": "decide", "clarify": "clarify", "diagnose": "diagnose", "draft": "execute_draft", "end": END}
        builder.add_conditional_edges("tool", self.after_tool, branches)
        builder.add_conditional_edges("execute_draft", self.after_tool, branches)
        builder.add_edge("clarify", "decide")
        builder.add_edge("diagnose", END)
        return builder.compile(checkpointer=checkpointer)

    @staticmethod
    def after_decision(state: QueryState) -> str:
        return "tool" if state.get("pending_call") else "end"

    @staticmethod
    def after_tool(state: QueryState) -> str:
        if state.get("terminal_error"):
            return "end"
        if state.get("pending_questions"):
            return "clarify"
        if state.get("execution"):
            return "end" if state["execution"]["row_count"] > 0 else "diagnose"
        if state.get("pending_main") and state["evidence"]["committed_contract"]:
            return "draft"
        return "decide"

    async def decide(self, state: QueryState) -> dict:
        if self.generation is not None and await self.generation() != state["catalog_generation"]:
            return {"pending_call": None, "terminal_error": error_record(self.catalog_changed()), "execution": None}
        if state.get("terminal_error"):
            return {"pending_call": None}
        if state.get("steps", 0) >= MAX_STEPS:
            if state.get("execution"):
                return {"pending_call": None}
            return {"pending_call": None, "terminal_error": {
                "code": "STEP_LIMIT", "message": "本次问数已达到探索步数上限。",
            }}
        reasoning_profile = getattr(self.model, "reasoning_profile", None)
        if state.get("trajectory") and state.get("reasoning_profile") != reasoning_profile:
            locale = state["principal"]["locale"].lower()
            message = "模型思考配置已变更，请重新提问。" if locale.startswith("zh") else "The model reasoning configuration changed. Start a new query."
            return {"pending_call": None, "terminal_error": {"code": "MODEL_CONFIGURATION_CHANGED", "message": message}}
        try:
            response = await self.model.complete(model_messages(state, strict_results=self.strict_model_results), self.tool_schemas)
        except AgentError as error:
            return {"pending_call": None, "terminal_error": None if state.get("execution") else error_record(error)}
        if "name" in response or response.get("calls"):
            return {"pending_call": response, "steps": state.get("steps", 0) + 1, "reasoning_profile": reasoning_profile}
        error = None if state.get("execution") else {
            "code": "NO_VERIFIED_RESULT", "message": "当前证据不足，未得到可验证的查询结果。",
        }
        return {"pending_call": None, "terminal_error": error}

    async def tool(self, state: QueryState) -> dict:
        turn = state["pending_call"]
        calls = turn.get("calls", [turn])
        first_step = state.get("steps", 1)
        observations: list[dict] = []
        updates: dict[str, Any] = {"pending_call": None}
        for step, call in enumerate(calls[:MAX_STEPS - first_step + 1], start=first_step):
            delta, observation = await self.run_tool({**state, **updates}, call)
            if self.on_tool_validation is not None:
                self.on_tool_validation(self.tool_validation(step, call["name"], delta, observation))
            if observation is None and not delta.get("pending_questions"):
                return {"pending_call": None, **delta}
            updates.update(delta, steps=step)
            if observation is None:
                updates["pending_call"] = {**turn, "prior_observations": observations}
                return updates
            observations.append(json_value(observation))
            # A later proposal may rely on an action that failed or has since changed the query.
            if "error" in observation or updates.get("execution") or (
                updates.get("pending_main", state.get("pending_main")) and updates["evidence"]["committed_contract"]
            ):
                break
        updates["trajectory"] = remember_tools(state, turn, observations)
        return updates

    @staticmethod
    def tool_validation(step: int, name: str, delta: dict, observation: dict | None) -> ToolValidation:
        definition = TOOL_DEFINITIONS.get(name)
        observation = observation or {}
        error = observation.get("error") or delta.get("terminal_error")
        reason = None
        if error:
            outcome = "rejected"
            code = error.get("code") if isinstance(error, dict) else None
            reason = code if isinstance(code, str) and code in _TOOL_VALIDATION_REASONS else "OTHER"
        elif delta.get("pending_questions"):
            outcome = "clarification"
        elif observation.get("status") == "unavailable":
            outcome = "unavailable"
        else:
            outcome = "accepted"
        summary: ToolValidation = {"step": step, "tool": name if definition else "unknown",
                                   "stage": definition.stage if definition else "unknown",
                                   "outcome": outcome, "reason": reason}
        if isinstance(error, dict) and (rule := validated_rule(error.get("validation_rule"))):
            summary["validation_rule"] = rule
        if reason == "INVALID_TOOL_INPUT":
            if fields := error.get("invalid_fields"):
                summary["invalid_fields"] = fields
            if issues := error.get("input_issues"):
                summary["input_issues"] = issues
        if outcome == "accepted" and name in {"search_assets", "inspect_table_schema"}:
            mode = observation.get("retrieval_mode")
            if mode in ("complete", "hybrid", "lexical", "lexical_fallback"):
                summary["retrieval_mode"] = mode
        return summary

    async def run_tool(self, state: QueryState, call: dict) -> tuple[dict, dict | None]:
        name = call["name"]
        updates: dict[str, Any] = {"evidence": deepcopy(state["evidence"])}
        try:
            definition = TOOL_DEFINITIONS.get(name)
            if definition is None or not isinstance(call["arguments"], str) or len(call["arguments"]) > 60_000:
                raise AgentError("INVALID_TOOL_CALL", "工具或参数无效。", 422)
            try:
                arguments = definition.arguments.model_validate_json(call["arguments"])
            except ValidationError as error:
                return updates, {"error": tool_input_feedback(definition.arguments, error)}
            if self.generation is not None and await self.generation() != state["catalog_generation"]:
                raise self.catalog_changed()
            get_stream_writer()({"event": "stage_progress", "stage": definition.stage})
            identity = Identity.model_validate(state["principal"])
            observation = await self.perform(name, arguments, identity, state, updates)
            if self.generation is not None and await self.generation() != state["catalog_generation"]:
                return {"terminal_error": error_record(self.catalog_changed()), "execution": None}, None
        except ValueError:
            observation = {"error": {"code": "INVALID_TOOL_INPUT", "message": "请按工具参数结构重试。"}}
        except AgentError as error:
            observation = {"error": tool_error_record(error)}
            if error.code == "METRIC_NOT_GROUNDED":
                updates["metric_grounding_rejected"] = True
            if error.code == "SYNTAX_OR_TYPE_ERROR" and error.details.get("sqlstate"):
                observation["error"]["sqlstate"] = error.details["sqlstate"]
            if error.code == "CATALOG_CHANGED":
                return {"terminal_error": error_record(error), "execution": None}, None
            if error.code in TERMINAL_TOOL_ERRORS and not state.get("execution"):
                updates["terminal_error"] = error_record(error)
            if error.code == "SYNTAX_OR_TYPE_ERROR" and not state.get("execution"):
                attempts = updates.get("repair_attempts", state.get("repair_attempts", 0))
                if attempts >= MAX_REPAIRS:
                    updates["terminal_error"] = error_record(AgentError("REPAIR_LIMIT", "两次修复后仍无法执行查询。"))
                else:
                    updates["repair_pending"] = True
        return updates, observation

    @staticmethod
    def catalog_changed() -> AgentError:
        return AgentError("CATALOG_CHANGED", "业务目录已更新，请重新提交问题。", 409)

    async def perform(self, name: str, arguments: Any, identity: Identity, state: QueryState, updates: dict) -> dict | None:
        evidence = updates["evidence"]
        if state.get("execution") and name != "execute_postgresql":
            raise AgentError("QUERY_ALREADY_EXECUTED", "已保留主查询原口径。仅允许空结果诊断。", 422)
        if name == "list_domains_and_clusters":
            return await self.catalog.list_domains_and_clusters(identity, **arguments.model_dump())
        if name == "search_assets":
            found = await self.catalog.search_assets(identity, **arguments.model_dump(),
                                                     original_question=state["request"]["question"])
            matched = [{"asset_id": item["asset_id"], "version": item["version"]} for item in found["assets"]
                       if item.get("kind") == "METRIC" and item.get("matches_original_question") is True]
            matched.extend(found.get("additional_metric_candidates", []))
            if matched:
                evidence["metric_candidates"] = unique_by_id(evidence.get("metric_candidates", []), matched, "asset_id")
            if found.get("metric_candidates_truncated"):
                evidence["metric_candidates_truncated"] = True
            return found
        if name == "find_join_paths":
            found = json_value(await self.catalog.find_join_paths(identity, arguments.tables))
            candidates = [*found.get("paths", []), *found.get("self_relationships", [])]
            evidence["join_paths"] = unique_by_id(evidence["join_paths"], candidates, "path_id")
            if found.get("ambiguous"):
                self.record_path_choices(found, state, updates)
            return found
        if name == "inspect_table_schema":
            found = json_value(await self.schema.inspect_table_schema(identity, **arguments.model_dump()))
            if found.get("status", "ok") == "ok" and found.get("table_name") and found.get("columns"):
                unlock_schema(evidence, found)
            return found
        if name == "read_knowledge_doc":
            found = json_value(await self.schema.read_knowledge_doc(identity, arguments.asset_ids))
            evidence["knowledge_refs"] = unique_by_id(evidence["knowledge_refs"], found.get("assets", []), "asset_id")
            return {**found, "assets": knowledge_with_metric_matches(state["request"]["question"], found.get("assets", []))}
        if name == "probe_column_values":
            require_unlocked(evidence, arguments.table_name, [arguments.column_name])
            found = json_value(await self.probes.probe_column_values(identity, evidence, **arguments.model_dump()))
            evidence["probed_values"].setdefault(arguments.table_name, {})[arguments.column_name] = found
            return found
        if name == "preview_sample_rows":
            require_unlocked(evidence, arguments.table_name, arguments.columns)
            return await self.probes.preview_sample_rows(identity, evidence, **arguments.model_dump())
        if name == "ask_clarification":
            if arguments.metric_ref is not None:
                return await self.request_metric_confirmation(arguments.metric_ref, identity, state, updates)
            if group := arguments.relationship_group:
                if group not in state.get("clarifiable_relationship_groups", ()):
                    raise AgentError("INVALID_CLARIFICATION", "Use a relationship_group returned by find_join_paths.", 422)
                if selected := self.selected_paths(state).get(group):
                    return {"status": "already_answered", "path_id": selected}
                ids = state.get("ambiguous_groups", {}).get(group, ())
                candidates = [path for path in evidence["join_paths"] if path["path_id"] in ids]
                if len(candidates) != len(ids):
                    raise AgentError("UNDISCLOSED_JOIN", "Discover the available relationship paths again.", 422)
                self.ask_about_paths(group, candidates, identity, updates)
                return None
            pending = arguments.model_dump(mode="json")["questions"]
            if len({question["id"] for question in pending}) != len(pending):
                raise AgentError("INVALID_CLARIFICATION", "请为各澄清问题使用唯一标识。", 422)
            answered = {record["id"] for record in evidence["clarifications"]}
            pending = [question for question in pending if question["id"] not in answered]
            if not pending:
                return {"status": "already_answered", "answers": evidence["clarifications"],
                        "next_step": "Do not ask again. Use the pinned answers and continue with schema or contract."}
            if any(question["id"].startswith("join-") or question["id"] in (
                SNAPSHOT_QUESTION_ID, METRIC_CHOICE_QUESTION_ID, METRIC_CONFIRMATION_QUESTION_ID,
            ) for question in pending):
                raise AgentError("INVALID_CLARIFICATION", "Use the catalog controls for metric, relationship and snapshot choices.", 422)
            updates["pending_questions"] = pending
            return None
        if name == "commit_query_contract":
            if state.get("metric_grounding_rejected") and arguments.metric_ref is None:
                raise AgentError("METRIC_NOT_GROUNDED", "The requested measure needs a grounded metric. An ad hoc substitute is unavailable.", 422)
            question = state["request"]["question"]
            if self.committed_metric_error(question, evidence):
                evidence["committed_contract"] = None
                updates["pending_main"] = None
            if (arguments.metric_ref is None and evidence["committed_contract"] is None
                    and not evidence.get("metric_candidates") and not evidence.get("metric_candidates_truncated")
                    and confirmed_metric_reference(evidence) is None):
                matched = state.get("published_metric_match")
                if matched is None:
                    matched = await self.catalog.has_matching_metric(identity, question, require_definition=True)
                    updates["published_metric_match"] = matched
                if matched:
                    raise AgentError(
                        "METRIC_REFERENCE_REQUIRED",
                        "A published metric definition matches the original question. Use search_assets with scope "
                        "metrics_and_docs or all, then read the full definition before committing.", 422,
                        details={"validation_rule": "metric_intent"},
                    )
            path_id = arguments.join_path_id or self.inferred_confirmed_path(state, arguments.join_path)
            chosen = {edge.pair for edge in arguments.join_path}
            if not self.confirmed_edges(state, chosen, path_id):
                raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "Use the relationship established by the question or the user's answer.", 422)
            pending = self.pending_path_choice(state, chosen, path_id)
            metric_choices = self.metric_choices(question, evidence, arguments.metric_ref)
            grounded_dates = grounded_snapshot_dates(question, evidence["clarifications"])
            try:
                contract = authorize_contract(evidence, arguments.model_copy(update={"join_path_id": path_id}),
                                              question=question, grounded_snapshot_dates=grounded_dates)
            except AgentError as error:
                if pending is not None and error.code in {"AMBIGUOUS_JOIN", "UNEXPECTED_SNAPSHOT_DATE", *SNAPSHOT_DATE_ERRORS}:
                    pass
                elif error.code in SNAPSHOT_DATE_ERRORS and not grounded_dates:
                    self.ask_snapshot_date(question, identity, updates)
                    return None
                else:
                    raise
            if pending is not None:
                group, paths = pending
                self.ask_about_paths(group, paths, identity, updates)
                return None
            if metric_choices:
                self.ask_about_metrics(metric_choices, identity, updates)
                return None
            await self.probe_contract_values(identity, evidence, contract)
            evidence["committed_contract"] = contract
            updates["metric_grounding_rejected"] = False
            return {"status": "committed", "grain": contract["grain"], "cohort_filters": contract["cohort_filters"],
                    "source_filters": contract["source_filters"], "source_policies": contract["source_policies"],
                    "join_rules": contract["join_rules"], "snapshot_date": contract.get("snapshot_date")}
        return await self.execute(arguments, identity, state, updates)

    async def probe_contract_values(self, identity: Identity, evidence: dict, contract: dict) -> None:
        requirements = contract_enum_requirements(evidence, contract)
        certified = contract_enum_requirements(evidence, {
            "cohort_filters": contract.get("metric_filters", []), "source_filters": catalog_source_filters(contract),
        })
        pending = [(table, column) for table, column in sorted(requirements)
                   if requirements[table, column] - certified.get((table, column), set())
                   if column not in evidence["probed_values"].get(table, {})]
        if len(pending) > 6:
            raise AgentError("PROBE_BUDGET", "Please narrow or verify the categorical filters before committing.", 422)
        if pending:
            get_stream_writer()({"event": "stage_progress", "stage": "probing"})
        results = await asyncio.gather(*(self.probes.probe_column_values(identity, evidence, table, column)
                                         for table, column in pending))
        for (table, column), result in zip(pending, results, strict=True):
            evidence["probed_values"].setdefault(table, {})[column] = json_value(result)
        for (table, column), required in requirements.items():
            observed = observed_enum_values(evidence["probed_values"].get(table, {}).get(column, {}).get("values", []))
            observed.update(certified.get((table, column), set()))
            if not required <= observed:
                raise AgentError("UNVERIFIED_ENUM_VALUE", f"The proposed value for {table}.{column} did not match the scoped probe. Review the observed values or clarify the business label.", 422)

    def record_path_choices(self, found: dict, state: QueryState, updates: dict) -> None:
        original = found["paths"]
        paths = [path for path in original if self.confirmed_edges(state, candidate_keys(path), path["path_id"])]
        if not paths:
            raise AgentError("SEMANTIC_OR_SCOPE_DRIFT", "Use the relationship already established for the question.", 422)
        if len(paths) == 1 and len(original) > 1:
            found.update(paths=paths, ambiguous=False)
            return
        ids = sorted(path["path_id"] for path in paths)
        group = "join-" + hashlib.sha256(json_text(ids).encode()).hexdigest()[:16]
        updates["ambiguous_groups"] = {**state.get("ambiguous_groups", {}), group: ids}
        found["paths"] = paths
        if found.get("alternatives_truncated"):
            return
        if 2 <= len(ids) <= 8:
            found["relationship_group"] = group
            updates["clarifiable_relationship_groups"] = sorted({*state.get("clarifiable_relationship_groups", ()), group})
        role_maps = {path["path_id"]: candidate_roles(path) for path in paths}
        common = set.intersection(*(set(roles) for roles in role_maps.values()))
        named_choices = {path_id: {role: aliases for role, aliases in roles.items() if role not in common and aliases}
                         for path_id, roles in role_maps.items()}
        question = state["request"]["question"]
        matches = {path_id: matching_aliases(question, [alias for aliases in roles.values() for alias in aliases])
                   for path_id, roles in named_choices.items()}
        grounded = [path for path in paths if matches[path["path_id"]]]
        if len(grounded) != 1:
            return
        path, = grounded
        path_id = path["path_id"]
        matched_tables = {table for (_, pair), aliases in named_choices[path_id].items()
                          if matching_aliases(question, aliases) for table, _ in pair}
        matched_groups = {edge["exclusive_group"] for edge in path["edges"]
                          if edge.get("exclusive_group") and matching_aliases(question, edge.get("role_aliases", []))}
        resolved_relations = {edge["relation_key"] for candidate in paths for edge in candidate["edges"]
                              if edge.get("exclusive_group") in matched_groups}
        terminals = set(path["tables"]) - set(path.get("bridge_tables", ()))
        # A role on one edge can identify a candidate without resolving another endpoint's role.
        for table in terminals - matched_tables:
            terminal_choices = {
                frozenset(role for role in roles if role[0] not in resolved_relations
                          and any(endpoint == table for endpoint, _ in role[1]))
                for roles in named_choices.values()
            }
            if len(terminal_choices) > 1:
                return
        record = {"path_id": path_id, "matched_aliases": list(matches[path_id])}
        updates["evidence"].setdefault("relationship_intents", {})[group] = record
        found.pop("relationship_group", None)
        found.update(paths=grounded, ambiguous=False, relationship_intent=record)

    @classmethod
    def committed_metric_error(cls, question: str, evidence: dict) -> AgentError | None:
        contract = evidence["committed_contract"]
        if contract is None:
            return None
        reference = MetricRef.model_validate(contract["metric_ref"]) if contract.get("metric_ref") else None
        try:
            resolve_metric_definition(evidence, reference, question)
            if cls.metric_choices(question, evidence, reference):
                raise AgentError("AMBIGUOUS_METRIC", "Recommit after reviewing the discovered metric definitions to confirm the intended measure.", 422)
        except AgentError as error:
            return error
        return None

    @staticmethod
    def metric_choices(question: str, evidence: dict, reference: MetricRef | None) -> list[dict]:
        proposed = (reference.asset_id, reference.version) if reference is not None else None
        docs = evidence["knowledge_refs"]
        selected = confirmed_metric_reference(evidence)
        if selected is not None:
            if proposed != selected:
                raise AgentError("METRIC_REFERENCE_REQUIRED", "Use the catalog metric and version confirmed by the user.", 422)
            return []
        options = shared_metric_choices(question, docs, proposed)
        if options and proposed not in {(doc["asset_id"], doc["version"]) for doc in options}:
            raise AgentError("METRIC_REFERENCE_REQUIRED", "Use a catalog metric named in the question.", 422)
        return options if len(options) > 1 else []

    @staticmethod
    def ask_about_metrics(candidates: list[dict], identity: Identity, updates: dict) -> None:
        if len(candidates) > 8:
            raise AgentError("AMBIGUOUS_METRIC", "Ask for the complete name of a metric from the catalog.", 422)
        chinese = identity.locale.lower().startswith("zh")
        question = {"id": METRIC_CHOICE_QUESTION_ID, "multiple": False,
                    "options": [metric_option(metric) for metric in candidates], "recommended": [],
                    "prompt": "本次统计使用哪个指标？" if chinese else "Which catalog metric should this query use?"}
        updates["pending_questions"] = ClarificationInput(questions=[question]).model_dump(mode="json")["questions"]

    async def request_metric_confirmation(self, reference: MetricRef, identity: Identity, state: QueryState,
                                          updates: dict) -> dict | None:
        evidence = updates["evidence"]
        requested = reference.asset_id, reference.version
        if selected := confirmed_metric_reference(evidence):
            if selected != requested:
                raise AgentError("METRIC_REFERENCE_REQUIRED", "Use the catalog metric and version confirmed by the user.", 422)
            return {"status": "already_answered", "metric_ref": reference.model_dump(mode="json")}
        metric = next((item for item in evidence["knowledge_refs"] if item.get("asset_type") == "METRIC"
                       and (item["asset_id"], item["version"]) == requested), None)
        if metric is None:
            raise AgentError("UNDISCLOSED_METRIC", "Read the full published metric and its exact version first.", 422)
        question = state["request"]["question"]
        if (evidence["committed_contract"] is not None or evidence.get("metric_candidates")
                or evidence.get("metric_candidates_truncated") or not can_confirm_metric(question, metric)
                or await self.catalog.has_matching_metric(identity, question)):
            raise AgentError("INVALID_CLARIFICATION", "Ask for metric confirmation only when the catalog leaves the measure unresolved and permits the proposal.", 422)
        chinese = identity.locale.lower().startswith("zh")
        pending = {
            "id": METRIC_CONFIRMATION_QUESTION_ID, "multiple": False, "recommended": [],
            "prompt": "本次使用以下已发布指标吗？" if chinese else "Should this query use the following published metric?",
            "options": [metric_option(metric), {
                "id": RESTATE_METRIC_OPTION_ID, "label": "重新说明想查询的口径" if chinese else "Restate the measure",
            }],
        }
        updates["pending_questions"] = ClarificationInput(questions=[pending]).model_dump(mode="json")["questions"]
        updates["pending_metric_confirmation"] = reference.model_dump(mode="json")
        return None

    @staticmethod
    def ask_snapshot_date(question: str, identity: Identity, updates: dict) -> None:
        dates = [day.isoformat() for day in snapshot_date_candidates(question)]
        prompt = "本次统计应使用哪个快照日期？" if identity.locale.lower().startswith("zh") else "Which snapshot date should this query use?"
        pending = {"id": SNAPSHOT_QUESTION_ID, "prompt": prompt, "multiple": False, "recommended": []}
        if 2 <= len(dates) <= 8:
            pending["options"] = [{"id": value, "label": value} for value in dates]
        else:
            pending.update(input_type="date", options=[])
        updates["pending_questions"] = [pending]

    @staticmethod
    def ask_about_paths(group: str, candidates: list[dict], identity: Identity, updates: dict) -> None:
        by_id = {candidate["path_id"]: candidate for candidate in candidates}
        ids = sorted(by_id)
        if not 2 <= len(ids) <= 8:
            raise AgentError("AMBIGUOUS_JOIN", "请缩小关联范围到两个业务对象，再确认关系角色。", 422)
        chinese = identity.locale.lower().startswith("zh")
        options = []
        for path_id in ids:
            path = by_id[path_id]
            relationships = list(dict.fromkeys(edge["semantic_desc"] for edge in path["edges"] if edge.get("semantic_desc")))
            label = " / ".join(relationships) or " → ".join(path["tables"])
            options.append({"id": path_id, "label": label[:300]})
        question = {"id": group, "prompt": "本次统计应采用哪条业务关联？" if chinese else "Which business relationship should this query use?",
                    "options": options, "multiple": False, "recommended": []}
        updates["pending_questions"] = ClarificationInput(questions=[question]).model_dump(mode="json")["questions"]

    @staticmethod
    def selected_paths(state: QueryState) -> dict[str, str]:
        evidence = state["evidence"]
        grounded = {group: record["path_id"] for group, record in evidence.get("relationship_intents", {}).items()}
        grounded.update({answer["id"]: answer["option_ids"][0] for answer in evidence["clarifications"]
                         if answer["id"] in state.get("ambiguous_groups", {})})
        return grounded

    @staticmethod
    def inferred_confirmed_path(state: QueryState, edges: list[JoinEdge]) -> str | None:
        if not edges:
            return None
        confirmed = set(AnalyticsGraph.selected_paths(state).values())
        pairs = {edge.pair for edge in edges}
        matches = [path["path_id"] for path in state["evidence"]["join_paths"]
                   if path["path_id"] in confirmed and candidate_keys(path) == pairs]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def applicable_path_groups(state: QueryState, chosen: set[tuple], path_id: str | None) -> Iterator[tuple[str, list[dict]]]:
        if not chosen:
            return
        paths = {path["path_id"]: path for path in state["evidence"]["join_paths"]}
        for group, ids in state.get("ambiguous_groups", {}).items():
            candidates = [paths[option] for option in ids]
            roles = [set(candidate_roles(path)) for path in candidates]
            differences = set.union(*roles) - set.intersection(*roles)
            role_pairs = {pair for _, pair in differences}
            if path_id in ids or chosen & role_pairs or (not differences and candidate_keys(candidates[0]) <= chosen):
                yield group, candidates

    @staticmethod
    def pending_path_choice(state: QueryState, chosen: set[tuple], path_id: str | None) -> tuple[str, list[dict]] | None:
        selections = AnalyticsGraph.selected_paths(state)
        return next(((group, paths) for group, paths in AnalyticsGraph.applicable_path_groups(state, chosen, path_id)
                     if group not in selections), None)

    @staticmethod
    def confirmed_edges(state: QueryState, chosen: set[tuple], path_id: str | None) -> bool:
        selections = AnalyticsGraph.selected_paths(state)
        if not selections:
            return True
        observed = {path["path_id"]: path for path in state["evidence"]["join_paths"]}
        for group, candidates in AnalyticsGraph.applicable_path_groups(state, chosen, path_id):
            if group not in selections:
                continue
            selected = observed[selections[group]]
            keys = candidate_keys(selected)
            alternatives = set.union(*(candidate_keys(path) for path in candidates)) - keys
            if not keys <= chosen or chosen & alternatives:
                return False
            if path_id in observed and not candidate_roles(selected).keys() <= candidate_roles(observed[path_id]).keys():
                return False
        return True

    async def execute(self, arguments: Any, identity: Identity, state: QueryState, updates: dict) -> dict:
        evidence = updates["evidence"]
        main = state.get("execution")
        if evidence["committed_contract"] is None:
            if arguments.intent == "main":
                updates["pending_main"] = {"sql": arguments.sql}
            raise AgentError("CONTRACT_REQUIRED", "Commit the business contract. The proposed main SQL is held until the contract is confirmed.", 422)
        if arguments.intent == "diagnostic":
            if main is None or main["row_count"] != 0 or len(state.get("diagnostics", [])) >= 4:
                raise AgentError("DIAGNOSTIC_NOT_AVAILABLE", "仅可对主查询空结果进行有界诊断。", 422)
            result = await self.executor.execute(identity, {**evidence, "empty_main_sql": main["sql"]},
                                                 arguments.sql, "diagnostic")
            diagnostic = {"matched": bool(result["matched"]), "sql_hash": hashlib.sha256(arguments.sql.encode()).hexdigest(),
                          "explain_total_cost": result.get("explain_total_cost"),
                          "removed_condition": result.get("removed_condition")}
            updates["diagnostics"] = [*state.get("diagnostics", []), diagnostic]
            return {"matched": diagnostic["matched"], "explain_total_cost": diagnostic["explain_total_cost"]}
        if main is not None:
            raise AgentError("QUERY_ALREADY_EXECUTED", "主查询已执行，保留原有结果与统计口径。", 422)
        if error := self.committed_metric_error(state["request"]["question"], evidence):
            updates["evidence"] = {**evidence, "committed_contract": None}
            updates["pending_main"] = None
            raise error
        if state.get("repair_pending"):
            updates["repair_attempts"] = state.get("repair_attempts", 0) + 1
            updates["repair_pending"] = False
        result = await self.executor.execute(identity, evidence, arguments.sql, "main")
        sql = result.get("sql", arguments.sql)
        columns, column_types = result["columns"], result.get("column_types")
        payload = {"columns": columns, "rows": result["rows"], "is_truncated": result["is_truncated"]}
        if column_types is not None and len(column_types) == len(columns):
            payload["numeric_columns"] = [column for column, kind in zip(columns, column_types) if kind in NUMERIC_TYPES]
        result_id = await self.results.remember(state["trace_id"], identity, state["catalog_generation"], payload)
        execution = {
            "result_id": result_id, "sql_hash": hashlib.sha256(sql.encode()).hexdigest(), "sql": sql,
            "columns": result["columns"], "row_count": len(result["rows"]), "is_truncated": result["is_truncated"],
            "explain_total_cost": result["explain_total_cost"],
        }
        if timezone := result.get("business_timezone"):
            execution["business_timezone"] = timezone
        contract = evidence["committed_contract"]
        if measure := summary_measure_column(result, contract):
            execution["summary_measure_column"] = measure
        chart = chart_for(result, contract["ratio_column"])
        if chart is not None:
            execution["chart_spec"] = chart
        updates["execution"] = execution
        observation = model_result_summary(result, strict=self.strict_model_results)
        return {**observation, "result_id": result_id}

    async def execute_draft(self, state: QueryState) -> dict:
        updates: dict[str, Any] = {"evidence": state["evidence"], "pending_main": None, "draft_feedback": None}
        if self.generation is not None and await self.generation() != state["catalog_generation"]:
            updates["terminal_error"] = error_record(self.catalog_changed())
            return updates
        get_stream_writer()({"event": "stage_progress", "stage": "execution"})
        identity = Identity.model_validate(state["principal"])
        try:
            observation = await self.execute(ExecuteInput(**state["pending_main"]), identity, state, updates)
        except AgentError as error:
            feedback = tool_error_record(error)
            observation = {"error": feedback}
            if error.code in TERMINAL_TOOL_ERRORS:
                updates["terminal_error"] = error_record(error)
            else:
                updates["draft_feedback"] = feedback
                updates["repair_pending"] = error.code == "SYNTAX_OR_TYPE_ERROR"
        if self.on_tool_validation is not None:
            self.on_tool_validation(self.tool_validation(state.get("steps", 0), "execute_postgresql", updates, observation))
        return updates

    async def diagnose(self, state: QueryState) -> dict:
        get_stream_writer()({"event": "stage_progress", "stage": "diagnostics"})
        identity = Identity.model_validate(state["principal"])
        evidence = {**state["evidence"], "empty_main_sql": state["execution"]["sql"]}
        try:
            outcomes, failed_count = await self.executor.diagnose(identity, evidence)
        except AgentError:
            return {"diagnostics_incomplete": True}
        updates: dict[str, Any] = {"diagnostics": [{
            "matched": result["matched"], "sql_hash": hashlib.sha256(result["sql"].encode()).hexdigest(),
            "removed_condition": result["removed_condition"], "explain_total_cost": result["explain_total_cost"],
        } for result in outcomes]}
        if failed_count:
            updates.update(diagnostics_incomplete=True, diagnostics_failed_count=failed_count)
        return updates

    async def clarify(self, state: QueryState) -> dict:
        questions = state["pending_questions"]
        answers = interrupt({"questions": questions})
        selections = verify_clarification(questions, answers)
        evidence = deepcopy(state["evidence"])
        evidence["committed_contract"] = None
        evidence["clarifications"] = unique_by_id(evidence["clarifications"], selections, "id")
        selected_paths = {record["option_ids"][0] for record in selections
                          if record["id"] in state.get("ambiguous_groups", {})}
        columns_to_disclose: dict[str, set[str]] = {}
        for path in evidence["join_paths"]:
            if path["path_id"] in selected_paths:
                for table, column in relationship_fields(path["edges"]):
                    if column not in evidence["unlocked_columns"].get(table, {}):
                        columns_to_disclose.setdefault(table, set()).add(column)
        if 0 < len(columns_to_disclose) <= 10:
            get_stream_writer()({"event": "stage_progress", "stage": "schema"})
            identity = Identity.model_validate(state["principal"])
            for table, columns in columns_to_disclose.items():
                schema = await self.schema.inspect_table_schema(identity, table_name=table, column_keywords=sorted(columns))
                if schema.get("status", "ok") == "ok" and schema.get("columns"):
                    unlock_schema(evidence, json_value(schema))
        updates = {"pending_call": None, "pending_questions": [], "evidence": evidence, "pending_main": None}
        if reference := state.get("pending_metric_confirmation"):
            confirmed = next((record for record in selections if record["id"] == METRIC_CONFIRMATION_QUESTION_ID), None)
            if not confirmed or len(confirmed["option_ids"]) != 1:
                raise AgentError("INVALID_CLARIFICATION", "Choose an option from the metric confirmation card.", 422)
            [choice] = confirmed["option_ids"]
            updates["pending_metric_confirmation"] = None
            if choice == RESTATE_METRIC_OPTION_ID:
                message = ("请说明本次要查询的指标或计算方式，再重新发起查询。"
                           if state["principal"]["locale"].lower().startswith("zh")
                           else "Start a new query with the intended measure or calculation.")
                updates["terminal_error"] = {"code": "NO_VERIFIED_RESULT", "message": message}
            elif choice == metric_option_id((reference["asset_id"], reference["version"])):
                evidence["metric_confirmation"] = reference
            else:
                raise AgentError("INVALID_CLARIFICATION", "Choose an option from the metric confirmation card.", 422)
        if turn := state.get("pending_call"):
            observations = [*turn.get("prior_observations", []), {"user_clarifications": selections}]
            updates["trajectory"] = remember_tools(state, turn, observations)
        return updates
