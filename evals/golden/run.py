"""Run the selected bilingual golden cases through a configured Agent API."""

import argparse
import asyncio
import json
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.core.grounding import METRIC_CHOICE_QUESTION_ID, METRIC_CONFIRMATION_QUESTION_ID
from app.core.model import ChatAttempt
from app.core.state import ToolValidation
from app.core.temporal import SNAPSHOT_QUESTION_ID
from app.db.pg_pool import canonical_table_name
from evals.golden.cases import CASES, RATIO_COLUMNS, Case


_OBSERVED_STAGES = frozenset({
    "start", "discovery", "relationships", "schema", "probing",
    "clarification", "contract", "execution", "diagnostics",
})
_WORKFLOW_FAILURES = {
    "STEP_LIMIT": ("step_limit", "The query reached the exploration step limit"),
    "NO_VERIFIED_RESULT": ("no_verified_result", "The query ended without a verified result"),
}


class EvaluationError(Exception):
    def __init__(self, message, category, kind, **metadata):
        super().__init__(message)
        self.failure_detail = {"category": category, "type": kind, **metadata}


@dataclass
class Outcome:
    case_id: str
    pair_id: str
    language: str
    category: str
    passed: bool
    trace_id: str | None
    result_id: str | None
    clarification_rounds: int
    error_code: str | None
    detail: str
    elapsed_ms: int
    failure_detail: dict | None = None
    chat_attempts: list[ChatAttempt] | None = None
    observed_stages: list[str] = field(default_factory=list)
    tool_validation: list[ToolValidation] | None = None


def _json(content):
    return json.loads(content, parse_float=Decimal)


async def _events(client, path, payload, headers):
    async with client.stream("POST", path, json=payload, headers=headers) as response:
        if response.status_code != 200:
            raise EvaluationError(f"Expected SSE, got HTTP {response.status_code}", "protocol", "sse_http_status",
                                  http_status=response.status_code)
        if not response.headers.get("Content-Type", "").lower().startswith("text/event-stream"):
            raise EvaluationError("The response is missing the SSE media type", "protocol", "sse_media_type")
        event = ""
        data = []
        frames = []
        async for line in response.aiter_lines():
            if not line:
                if data:
                    frames.append(_event(event, data))
                event, data = "", []
            else:
                field, _, value = line.partition(":")
                value = value.removeprefix(" ")
                if field == "event":
                    event = value
                elif field == "data":
                    data.append(value)
        if data:
            raise EvaluationError("The SSE response ended in an incomplete frame", "protocol", "sse_incomplete")
        return frames


def _event(event, lines):
    try:
        value = _json("\n".join(lines))
        value["trace_id"] = str(UUID(value["trace_id"]))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise EvaluationError("Invalid SSE data or trace ID", "protocol", "sse_data") from None
    return event, value


def _question_source(question):
    identifier = question.get("id") if isinstance(question, dict) else None
    if not isinstance(identifier, str) or not identifier:
        return "unknown"
    if identifier == SNAPSHOT_QUESTION_ID:
        return "server_snapshot"
    if identifier in (METRIC_CHOICE_QUESTION_ID, METRIC_CONFIRMATION_QUESTION_ID):
        return "server_metric"
    return "server_join" if identifier.startswith("join-") else "model"


def _clarification_counts(questions):
    items = questions if isinstance(questions, list) else []
    counts = Counter(_question_source(question) for question in items)
    sources = {source: counts[source] for source in ("server_join", "server_snapshot", "model", "unknown")}
    if counts["server_metric"]:
        sources["server_metric"] = counts["server_metric"]
    return {"question_count": len(items), "source_counts": sources}


def _answers(questions, case):
    if case.clarification is None:
        raise EvaluationError("Unexpected clarification", "clarification", "unexpected", **_clarification_counts(questions))
    if not questions:
        raise EvaluationError("Clarification contained no questions", "clarification", "empty", **_clarification_counts(questions))
    answers = {}
    for question in questions:
        options = [
            option["id"] for option in question["options"]
            if any(re.search(pattern, option["label"], re.IGNORECASE)
                   for pattern in case.clarification.option_patterns)
        ]
        if len(options) != 1:
            raise EvaluationError("No unique option matched the independently prescribed clarification", "clarification",
                                  "option_match", question_source=_question_source(question),
                                  option_count=len(question["options"]), matching_option_count=len(options),
                                  **_clarification_counts(questions))
        answers[question["id"]] = options
    return answers


def _numeric(value):
    if not isinstance(value, (int, float, str, Decimal)) or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except InvalidOperation:
        return None


def _value_matches(actual, expected, ratio):
    if expected is None:
        return actual is None
    if type(expected) is int or isinstance(expected, Decimal):
        actual_value = _numeric(actual)
        if actual_value is None:
            return False
        try:
            target = Decimal(expected)
            if ratio:
                return 0 <= actual_value <= 1 and abs(actual_value - target) <= Decimal("0.000001")
            return actual_value == target
        except InvalidOperation:
            return False
    return actual == expected


def _value_failure(case, row, unmatched):
    message = "Returned business values differ from the independent oracle"
    # The fixture defines column roles. Never report returned field names or values.
    dimensions = [index for index in range(len(case.columns))
                  if any(isinstance(expected[index], str) for expected in case.rows)]
    numeric = [index for index, column in enumerate(case.columns) if (case.ratio and column in RATIO_COLUMNS)
               or any(type(expected[index]) is int or isinstance(expected[index], Decimal) for expected in case.rows)]
    invalid = [case.columns[index] for index in range(len(case.columns)) if row[index] is not None and (
        (index in dimensions and not isinstance(row[index], str)) or (index in numeric and _numeric(row[index]) is None)
    )]
    if invalid:
        return EvaluationError(message, "result_format", "value_type", columns=invalid)

    candidates = [expected for expected in unmatched if all(row[index] == expected[index] for index in dimensions)]
    if not candidates:
        return EvaluationError(message, "business_values", "group_mismatch",
                               group_columns=[case.columns[index] for index in dimensions])

    def differing_columns(expected):
        return [index for index, column in enumerate(case.columns)
                if not _value_matches(row[index], expected[index], case.ratio and column == RATIO_COLUMNS[-1])]

    expected = min(candidates, key=lambda item: len(differing_columns(item)))
    different = differing_columns(expected)
    kind = "numeric_mismatch" if any(index in numeric for index in different) else "value_mismatch"
    return EvaluationError(message, "business_values", kind, columns=[case.columns[index] for index in different],
                           null_mismatch_columns=[case.columns[index] for index in different
                                                  if row[index] is None or expected[index] is None])


def verify_result(result, data_event, case):
    if not isinstance(result, dict):
        raise EvaluationError("Expected a JSON object for the query result", "result_format", "result_container")
    if result.get("is_truncated") is not False or data_event.get("is_truncated") is not False:
        raise EvaluationError("The result is incomplete or lacks a truncation status", "result_format", "truncation_status",
                              result_truncated=result.get("is_truncated") is True,
                              event_truncated=data_event.get("is_truncated") is True)
    columns = result.get("columns")
    if columns != list(case.columns):
        actual = columns if isinstance(columns, list) else []
        raise EvaluationError("Returned fields do not match the requested projection", "result_format", "projection",
                              expected_column_count=len(case.columns),
                              actual_column_count=len(actual) if isinstance(columns, list) else None,
                              missing_columns=[column for column in case.columns if column not in actual],
                              unexpected_column_count=sum(column not in case.columns for column in actual))
    if case.ratio:
        slots = ("numerator_column", "denominator_column", "ratio_column")
        bindings = tuple(data_event.get(key) for key in slots)
        if bindings != RATIO_COLUMNS:
            incorrect = [slot for slot, actual, expected in zip(slots, bindings, RATIO_COLUMNS) if actual != expected]
            raise EvaluationError("Ratio bindings omit or reorder the numerator, denominator, or ratio", "result_format",
                                  "ratio_bindings", incorrect_slots=incorrect)
    rows = result.get("rows")
    if not isinstance(rows, list):
        raise EvaluationError("Returned row count differs from the independent oracle", "result_format", "rows_container",
                              expected_row_count=len(case.rows))
    if len(rows) != len(case.rows):
        raise EvaluationError("Returned row count differs from the independent oracle", "row_count",
                              "missing_rows" if len(rows) < len(case.rows) else "extra_rows",
                              expected_row_count=len(case.rows), actual_row_count=len(rows))
    unmatched = list(case.rows)
    for row in rows:
        if not isinstance(row, list) or len(row) != len(case.columns):
            raise EvaluationError("Unexpected row shape", "result_format", "row_shape", expected_column_count=len(case.columns),
                                  actual_column_count=len(row) if isinstance(row, list) else None)
        for index, expected_row in enumerate(unmatched):
            if all(
                _value_matches(value, expected, case.ratio and column == RATIO_COLUMNS[-1])
                for column, value, expected in zip(case.columns, row, expected_row)
            ):
                unmatched.pop(index)
                break
        else:
            raise _value_failure(case, row, unmatched)


def _verify_time_scope(contract, expected):
    if expected is None:
        return
    anchor = contract.get("time_anchor") if isinstance(contract, dict) else None
    anchor = anchor if isinstance(anchor, dict) else {}
    try:
        table = canonical_table_name(anchor.get("table_name", ""))
    except (TypeError, ValueError):
        table = None
    fields = {
        "table_name": (table, expected.table_name),
        "column_name": (anchor.get("column_name"), expected.column_name),
        "start_date": (anchor.get("start_date"), expected.start_date.isoformat()),
        "end_date_exclusive": (anchor.get("end_date_exclusive"), expected.end_date_exclusive.isoformat()),
    }
    differing = [name for name, (actual, target) in fields.items() if actual != target]
    if differing:
        raise EvaluationError("The audited business time scope differs from the independent oracle", "audit",
                              "time_scope_mismatch", fields=differing)


async def evaluate(client, token, case):
    started = perf_counter()
    trace = result_id = error_code = None
    rounds = 0
    responses = {}
    observed_stages = []
    failure_detail = None
    headers = {"Authorization": f"Bearer {token}", "Accept-Language": "zh-CN" if case.language == "zh" else "en-US"}
    path, payload = "/api/query", {"question": case.question}
    try:
        while True:
            frames = await _events(client, path, payload, headers)
            traces = {data["trace_id"] for _, data in frames}
            if len(traces) != 1 or (trace is not None and trace not in traces):
                raise EvaluationError("The response did not preserve a single trace ID", "protocol", "trace_mismatch",
                                      trace_count=len(traces))
            trace = next(iter(traces))
            for event, data in frames:
                stage = data.get("stage")
                if event == "stage_progress" and isinstance(stage, str) and stage in _OBSERVED_STAGES:
                    observed_stages.append(stage)
            data_events = [data for event, data in frames if event == "data_ready"]
            errors = [data for event, data in frames if event == "error"]
            questions = [data for event, data in frames if event == "clarification_required"]
            if len(data_events) > 1 or len(errors) > 1 or len(questions) > 1:
                raise EvaluationError("The SSE response repeated a terminal event", "protocol", "repeated_event",
                                      data_event_count=len(data_events), error_event_count=len(errors),
                                      clarification_event_count=len(questions))
            if questions:
                if data_events or errors:
                    raise EvaluationError("Clarification conflicted with a terminal result", "protocol", "conflicting_events",
                                          **_clarification_counts(questions[0].get("questions")))
                if rounds >= 3:
                    raise EvaluationError("Clarification exceeded the evaluation budget", "clarification", "round_budget",
                                          **_clarification_counts(questions[0].get("questions")))
                answers = _answers(questions[0]["questions"], case)
                responses.update(answers)
                path, payload = f"/api/query/{trace}/resume", {"answers": answers}
                rounds += 1
                continue

            error_code = errors[0].get("code") if errors else None
            audits = [data for event, data in frames if event == "audit_summary"]
            if len(audits) != 1 or frames[-1][0] != "done":
                raise EvaluationError("The query did not finish with an audit summary", "audit", "missing_terminal_audit",
                                      audit_event_count=len(audits), ended_with_done=frames[-1][0] == "done")
            audit = audits[0]
            if responses:
                recorded = {item["id"]: item["option_ids"] for item in audit.get("clarifications", [])}
                if any(recorded.get(question) != options for question, options in responses.items()):
                    raise EvaluationError("The audit does not record the submitted clarification", "audit",
                                          "clarification_mismatch", submitted_question_count=len(responses),
                                          recorded_question_count=len(recorded))
            if case.clarification and case.clarification.required and rounds == 0:
                raise EvaluationError("An ambiguous question received no clarification", "clarification", "missing_required")
            if case.expected_error:
                if (data_events or error_code != case.expected_error or audit.get("status") != "failed"
                        or audit.get("error_code") != error_code):
                    raise EvaluationError("The result did not match the expected refusal", "refusal", "unexpected_outcome",
                                          has_result=bool(data_events), has_error=bool(errors),
                                          has_failed_audit=audit.get("status") == "failed")
            else:
                if (not data_events and isinstance(error_code, str) and error_code in _WORKFLOW_FAILURES
                        and audit.get("status") == "failed" and audit.get("error_code") == error_code):
                    kind, message = _WORKFLOW_FAILURES[error_code]
                    raise EvaluationError(message, "workflow", kind)
                if not data_events or errors:
                    raise EvaluationError("A verified business result was expected", "protocol", "missing_verified_result",
                                          has_result=bool(data_events), has_error=bool(errors))
                result_id = str(UUID(data_events[0]["result_id"]))
                response = await client.get(f"/api/results/{result_id}", headers=headers)
                if response.status_code != 200:
                    raise EvaluationError(f"Result retrieval returned HTTP {response.status_code}", "protocol",
                                          "result_http_status", http_status=response.status_code)
                verify_result(_json(response.content), data_events[0], case)
                if (audit.get("status") != "completed" or not audit.get("semantic_contract")
                        or audit.get("execution", {}).get("returned_rows") != len(case.rows)):
                    execution = audit.get("execution")
                    raise EvaluationError("The audit does not match the completed business result", "audit", "result_mismatch",
                                          has_completed_status=audit.get("status") == "completed",
                                          has_semantic_contract=bool(audit.get("semantic_contract")),
                                          has_expected_row_count=isinstance(execution, dict)
                                          and execution.get("returned_rows") == len(case.rows))
                _verify_time_scope(audit["semantic_contract"], case.expected_time_scope)
            passed, detail = True, "Matched independent oracle"
            break
    except EvaluationError as error:
        passed, detail = False, str(error)
        failure_detail = error.failure_detail
    except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as error:
        passed, detail = False, f"Evaluation transport or protocol error ({type(error).__name__})"
        failure_detail = {"category": "transport" if isinstance(error, httpx.HTTPError) else "protocol",
                          "type": "exception", "exception_type": type(error).__name__}
    if not isinstance(error_code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", error_code):
        error_code = None
    return Outcome(
        case.case_id, case.pair_id, case.language, case.category, passed, trace,
        result_id, rounds, error_code, detail, round(1000 * (perf_counter() - started)), failure_detail,
        observed_stages=observed_stages,
    )


def summarize(outcomes):
    def score(results):
        passed = sum(item.passed for item in results)
        return {"passed": passed, "total": len(results), "accuracy": passed / len(results)}

    groups = defaultdict(list)
    languages = defaultdict(list)
    failure_counts = Counter()
    for item in outcomes:
        groups[item.category].append(item)
        languages[item.language].append(item)
        if item.failure_detail:
            failure_counts[item.failure_detail["category"], item.failure_detail["type"]] += 1
    return {
        "full_corpus": {outcome.case_id for outcome in outcomes} == {case.case_id for case in CASES},
        "corpus_size": len(CASES), "underlying_pairs": len({case.pair_id for case in CASES}),
        "overall": score(outcomes),
        "by_category": {key: score(value) for key, value in sorted(groups.items())},
        "by_language": {key: score(value) for key, value in sorted(languages.items())},
        "failure_counts": [{"category": category, "type": kind, "count": count}
                           for (category, kind), count in sorted(failure_counts.items())],
        "cases": [asdict(outcome) for outcome in outcomes],
    }


async def run(base_url, cases, tokens, timeout, concurrency):
    gate = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        async def attempt(case):
            async with gate:
                return await evaluate(client, tokens[case.language], case)
        return summarize(await asyncio.gather(*(attempt(case) for case in cases)))


def _validate_base_url(value):
    url = urlsplit(value)
    if (not url.hostname or url.username or url.password or url.query or url.fragment
            or (url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
            ))):
        raise ValueError("Use an HTTPS API or a loopback HTTP development server")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--case", action="append")
    parser.add_argument("--category", choices=sorted({case.category for case in CASES}))
    parser.add_argument("--language", choices=("zh", "en"))
    parser.add_argument("--list", action="store_true", help="List selected cases without calling the API")
    parser.add_argument("--timeout", type=float, default=240)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--min-accuracy", type=float, help="Optional pass threshold as a fraction from 0 through 1")
    args = parser.parse_args()
    requested = set(args.case or [])
    if requested - {case.case_id for case in CASES}:
        parser.error("Unknown case ID; use --list")
    cases = [
        case for case in CASES
        if (not requested or case.case_id in requested) and (not args.category or case.category == args.category)
        and (not args.language or case.language == args.language)
    ]
    if not cases:
        parser.error("No cases match the current filters")
    if args.list:
        for case in cases:
            print(f"{case.case_id}\t{case.category}\t{case.question}")
        return
    if not math.isfinite(args.timeout) or args.timeout <= 0 or not 1 <= args.concurrency <= 8:
        parser.error("Use a positive timeout and a concurrency of 1–8")
    if args.min_accuracy is not None and not 0 <= args.min_accuracy <= 1:
        parser.error("Use a minimum accuracy between 0 and 1")
    try:
        base_url = _validate_base_url(args.base_url)
    except ValueError as error:
        parser.error(str(error))
    tokens = {
        lang: os.getenv(f"EDA_EVAL_TOKEN_{lang.upper()}") or os.getenv("EDA_EVAL_API_TOKEN")
        for lang in {case.language for case in cases}
    }
    if not all(tokens.values()):
        parser.error("Set EDA_EVAL_TOKEN_ZH / EDA_EVAL_TOKEN_EN, or EDA_EVAL_API_TOKEN")
    report = asyncio.run(run(base_url, cases, tokens, args.timeout, args.concurrency))
    if args.min_accuracy is not None:
        report["min_accuracy"] = args.min_accuracy
        report["threshold_met"] = report["overall"]["accuracy"] >= args.min_accuracy
    serialized = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.report:
        args.report.write_text(serialized, encoding="utf-8")
    else:
        print(serialized, end="")
    raise SystemExit(int(report.get("threshold_met") is False))


if __name__ == "__main__":
    main()
