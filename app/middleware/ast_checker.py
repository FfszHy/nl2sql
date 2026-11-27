"""Bind model-authored SELECTs to disclosed tables, relationships and metrics."""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from itertools import islice
from math import ceil, floor

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.schema import MappingSchema

from app.core.errors import AgentError


_POSTGRES = "postgres"
_MAX_SQL_LENGTH = 32_768
_MAX_AST_NODES = 2_000
_SAFE_CASTS = {
    "BIGINT", "BOOLEAN", "CHAR", "DATE", "DECIMAL", "DOUBLE", "FLOAT",
    "INT", "INTERVAL", "SMALLINT", "TEXT", "TIME", "TIMESTAMP",
    "TIMESTAMPTZ", "TIMETZ", "UUID", "VARCHAR",
}
_SAFE_NODES = set("""
    Select With CTE Subquery From Table TableAlias Column Identifier Alias
    Distinct Where Group Having Order Ordered Limit Offset Join Paren
    Window WindowSpec Filter
    Literal Null Boolean Star Var DataType DataTypeParam Interval
    Case If And Or Not EQ NEQ GT GTE LT LTE NullSafeEQ NullSafeNEQ Is
    Between In Like ILike Escape Exists
    Add Sub Mul Div Mod Neg DPipe
    Abs Avg Cast Ceil Coalesce Concat Count CurrentDate CurrentTimestamp
    DateAdd DateDiff DateTrunc DenseRank Extract Floor Greatest Lag LastValue
    Lead Least Length Lower LTrim Max Min Nullif NthValue Ntile
    PercentRank Rank Round RowNumber RTrim Stddev StddevPop StddevSamp
    Substring Sum TimeToStr TimestampTrunc Trim Trunc TryCast Upper Variance
    VariancePop VarianceSamp FirstValue
""".split())
_UNITS = {
    "CENTURY", "DAY", "DECADE", "DOW", "DOY", "EPOCH", "HOUR", "ISODOW",
    "ISOYEAR", "MICROSECOND", "MILLENNIUM", "MILLISECOND", "MINUTE", "MONTH",
    "QUARTER", "SECOND", "WEEK", "YEAR",
}
_CONDITION_NODES = (
    exp.And, exp.Or, exp.Not, exp.EQ, exp.NEQ, exp.GT, exp.GTE,
    exp.LT, exp.LTE, exp.Is, exp.Between, exp.In, exp.Like, exp.ILike,
    exp.NullSafeEQ, exp.NullSafeNEQ,
)


@dataclass(frozen=True)
class CheckedQuery:
    sql: str
    tables: tuple[tuple[str, str], ...]
    columns: tuple[str, ...]
    removed_condition: str | None = None


@dataclass(frozen=True)
class _ConditionalJoin:
    source: tuple[str, str]
    target: tuple[str, str]
    kind: str
    keys: frozenset
    predicates: frozenset
    snapshot_fields: frozenset


def _scope_error(message, *, rule=None):
    return AgentError("SEMANTIC_OR_SCOPE_DRIFT", message, 422,
                      details={"validation_rule": rule} if rule else None)


def _syntax_error(message):
    return AgentError("SYNTAX_OR_TYPE_ERROR", message, 422)


def _parse_one(sql):
    if not isinstance(sql, str) or not sql.strip() or len(sql) > _MAX_SQL_LENGTH:
        raise _syntax_error("Provide one bounded PostgreSQL query.")
    try:
        parsed = parse(sql, read=_POSTGRES, error_level=ErrorLevel.IMMEDIATE)
    except (SqlglotError, RecursionError):
        raise _syntax_error("The SQL could not be parsed.") from None
    if len(parsed) != 1 or parsed[0] is None:
        raise _syntax_error("Exactly one SELECT statement is required.")
    return parsed[0]


def _contract_column(expression, tables, unlocked):
    name = _identifier_value(expression.this)
    table = _identifier_value(expression.args["table"]) if expression.table else None
    schema = _identifier_value(expression.args["db"]) if expression.db else None
    candidates = [parts for parts in tables if name in unlocked[parts]
                  and (table is None or parts[1] == table) and (schema is None or parts[0] == schema)]
    if expression.catalog or len(candidates) != 1:
        raise _scope_error(
            "Use an unambiguous disclosed physical column in the contract. Replace SQL aliases and CTE-derived "
            "columns with the expressions defining them. The contract formula may describe nested aggregates."
        )
    return (*candidates[0], name)


def _condition_expression(value, *, rule="cohort_filter"):
    condition = _unparen(_parse_one(value))
    _validate_nodes(condition)
    if not isinstance(condition, _CONDITION_NODES) or condition.find(exp.Select):
        raise _scope_error("Each filter must be a bounded Boolean SQL condition.", rule=rule)
    return condition


def snapshot_predicates(table_name, window, snapshot_date):
    """Render a catalog's half-open validity window for one grounded calendar date."""
    try:
        parsed = date.fromisoformat(snapshot_date)
    except (TypeError, ValueError):
        raise _scope_error("Use a grounded ISO calendar date for the snapshot.") from None
    if parsed.isoformat() != snapshot_date:
        raise _scope_error("Use a grounded ISO calendar date for the snapshot.")

    namespace, relation = qualified_parts(table_name)
    first, last = (
        exp.column(window[field], table=relation, db=namespace, quoted=True).sql(dialect=_POSTGRES)
        for field in ("valid_from", "valid_until")
    )
    boundary = f"DATE '{parsed.isoformat()}'"
    return [f"{first} <= {boundary}", f"({last} IS NULL OR {boundary} < {last})"]


def _measure_expression(value, *, published=False):
    expression = _unparen(_parse_one(value))
    _validate_nodes(expression)
    if isinstance(expression, (exp.Select, exp.Alias)) or expression.find(exp.Select):
        raise _scope_error("Measure definitions need scalar SQL expressions.")
    if published and (
        isinstance(expression, (*_CONDITION_NODES, exp.Boolean, exp.Exists, exp.Null))
        or isinstance(expression, exp.Literal) and expression.is_string
    ):
        raise _scope_error("A published measure needs a numeric value expression.")
    return expression


def _is_unwindowed_aggregate(expression):
    return expression.find(exp.AggFunc) is not None and expression.find(exp.Window) is None


def metric_expression_signature(evidence, expression, *, require_qualified=False):
    """Canonicalize a published measure or its declaration over disclosed public fields."""
    unlocked = _unlocked_schema(evidence)
    formula = _measure_expression(expression, published=True)
    return _expression_signature(
        formula, lambda column: _public_column_signature(column, unlocked, require_qualified=require_qualified),
    )


def _public_column_signature(column, unlocked, *, require_qualified=False):
    if require_qualified and (not column.db or not column.table):
        raise _scope_error("Use schema-qualified physical columns for this expression.")
    source = _contract_column(column, unlocked, unlocked)
    if unlocked[source[:2]][source[2]] != "PUBLIC":
        raise _scope_error("Result measures and dimensions require disclosed public fields.")
    return ("column", *source)


def _population_shape(contract, unlocked):
    definition = contract.get("metric_calculation") or {}
    published_keys = definition.get("population_keys") or []
    bindings = contract.get("group_by") or []
    if not published_keys:
        if bindings and contract["calculation_type"] == "ratio":
            raise _scope_error("Result dimensions need a published ratio population.", rule="ratio_population")
        return None
    if contract["calculation_type"] != "ratio":
        raise _scope_error("Only ratios can declare a published population.")

    keys = set()
    tables = set()
    for item in published_keys:
        table = qualified_parts(item["table_name"])
        column = item["column_name"]
        key = ("column", *table, column)
        if key in keys or unlocked.get(table, {}).get(column) != "PUBLIC":
            raise _scope_error("Population keys must be distinct disclosed public physical fields.")
        keys.add(key)
        tables.add(table)

    dimensions, dimension_tables = _dimension_shape(contract, unlocked)
    return keys, dimensions, tables | dimension_tables


def _dimension_shape(contract, unlocked):
    ratio = contract["calculation_type"] == "ratio"
    measures = {contract.get("ratio_column") or "ratio"} if ratio else set()
    for field in ("numerator", "denominator"):
        if binding := contract.get(field):
            measures.add(binding["output_column"])
    dimensions = {}
    signatures = set()
    tables = set()

    def resolve(column):
        signature = _public_column_signature(column, unlocked, require_qualified=not ratio)
        tables.add(signature[1:3])
        return signature

    for binding in contract.get("group_by") or ():
        formula = _measure_expression(binding["expression"])
        if not formula.find(exp.Column) or formula.find(exp.AggFunc, exp.Window):
            raise _scope_error("Group dimensions need nonaggregate expressions of disclosed physical fields.", rule="group_dimensions")
        signature = _expression_signature(formula, resolve)
        name = binding["output_column"]
        if name in measures or name in dimensions or signature in signatures:
            raise _scope_error("Each result dimension needs a distinct expression and output name.", rule="group_dimensions")
        dimensions[name] = signature
        signatures.add(signature)
    return dimensions, tables


def validate_metric_filters(evidence, filters):
    unlocked = _unlocked_schema(evidence)
    for value in filters:
        columns = list(_condition_expression(value).find_all(exp.Column))
        if not columns or any(not column.db or not column.table for column in columns):
            raise _scope_error("Metric predicates must reference schema-qualified anchor fields.")
        for column in columns:
            table = _contract_column(column, unlocked, unlocked)
            if unlocked[table[:2]][table[2]] != "PUBLIC":
                raise _scope_error("Metric filters require public columns on their catalog anchors.")


def _source_filter_expression(item, unlocked):
    table = qualified_parts(item["table_name"])
    predicate = _condition_expression(item["predicate"], rule="source_filter")
    columns = list(predicate.find_all(exp.Column))
    if not columns or any(not column.db or not column.table for column in columns):
        raise _scope_error("Source filters require schema-qualified fields of their declared input.", rule="source_filter")
    fields = {table: unlocked.get(table, {})}
    for column in columns:
        qualified = tuple(map(_identifier_value, column.parts))
        if (len(qualified) == 3 and qualified[:2] != table
                and unlocked.get(qualified[:2], {}).get(qualified[2]) == "PUBLIC"):
            raise _scope_error("Source filters may reference only their declared input. Move cross-input comparisons "
                               "to cohort_filters. Use schema-qualified physical fields and inline derived aggregates.",
                               rule="source_filter")
        source = _contract_column(column, fields, fields)
        if fields[table][source[2]] != "PUBLIC":
            raise _scope_error("Source filters require public fields of their declared input.", rule="source_filter")
    return table, predicate


def catalog_source_filters(contract):
    return [
        {"table_name": policy["table_name"], "predicate": predicate}
        for policy in contract.get("source_policies", [])
        for predicate in policy["required_filters"]
    ]


def _effective_source_filters(contract):
    unique = {
        (item["table_name"], item["predicate"]): item
        for item in [*contract.get("source_filters", []), *catalog_source_filters(contract)]
    }
    return list(unique.values())


def _reduction_keys(policy, unlocked):
    table = qualified_parts(policy["table_name"])
    keys = policy["aggregate_by"]
    if not keys or len(set(keys)) != len(keys) or any(
        unlocked.get(table, {}).get(column) != "PUBLIC" for column in keys
    ):
        raise _scope_error("A catalog source reduction needs distinct, disclosed public grain keys.")
    return table, {(*table, key) for key in keys}


def validate_result_measures(evidence, numerator, denominator, *, grouped=False):
    unlocked = _unlocked_schema(evidence)
    for field, formula in (("numerator", numerator), ("denominator", denominator)):
        if formula is None:
            continue
        expression = _measure_expression(formula)
        if grouped and field == "numerator" and not _is_unwindowed_aggregate(expression):
            raise _scope_error("The measure for grouped results needs an aggregate expression without a window.")
        for column in expression.find_all(exp.Column):
            _public_column_signature(column, unlocked)


def contracted_output_columns(contract):
    if contract["calculation_type"] == "ratio":
        if "group_by" not in contract:
            return None
        return [
            *(binding["output_column"] for binding in contract["group_by"]),
            contract["numerator"]["output_column"], contract["denominator"]["output_column"], contract["ratio_column"],
        ]
    if contract["calculation_type"] == "rank" or contract.get("group_by") or not contract.get("numerator"):
        return None
    binding = contract["numerator"]
    formula = _measure_expression(binding["expression"])
    if _is_unwindowed_aggregate(formula):
        return [binding["output_column"]]
    return None


def check_contract_expressions(evidence, contract, *, check_measures=True):
    unlocked = _unlocked_schema(evidence)
    _population_shape(contract, unlocked)
    grouped = bool(contract.get("group_by")) and contract["calculation_type"] != "ratio"
    if grouped:
        _dimension_shape(contract, unlocked)
    anchor = contract.get("time_anchor")
    if anchor and unlocked.get(qualified_parts(anchor["table_name"]), {}).get(anchor["column_name"]) != "PUBLIC":
        raise _scope_error("Inspect the public business-date field required by the time anchor.")
    if anchor and (schema := evidence.get("disclosed_schemas", {}).get(anchor["table_name"])):
        if not any(column["column_name"] == anchor["column_name"]
                   and column.get("data_type", "").startswith(("date", "timestamp")) for column in schema["columns"]):
            raise _scope_error("The business time anchor must be a disclosed date or timestamp field.")
    for value in contract["cohort_filters"]:
        for column in _condition_expression(value).find_all(exp.Column):
            _contract_column(column, unlocked, unlocked)
    for item in _effective_source_filters(contract):
        _source_filter_expression(item, unlocked)
    for policy in contract.get("source_policies", []):
        _reduction_keys(policy, unlocked)
    if check_measures:
        numerator = (contract.get("numerator") or {}).get("expression")
        denominator = (contract.get("denominator") or {}).get("expression")
        validate_result_measures(evidence, numerator, denominator, grouped=grouped)


def _enum_comparisons(node):
    if isinstance(node, exp.In):
        return [(node.this, value, True) for value in node.expressions]
    if isinstance(node, (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)):
        return [(node.this, node.expression, True), (node.expression, node.this, True)]
    if isinstance(node, (exp.Like, exp.ILike, exp.GTE, exp.LTE, exp.GT, exp.LT)):
        return [(node.this, node.expression, False), (node.expression, node.this, False)]
    if isinstance(node, exp.Between):
        return [(node.this, node.args[field], False) for field in ("low", "high")]
    if isinstance(node, exp.Case) and node.this is not None:
        return [(node.this, branch.this, True) for branch in node.args.get("ifs", ())]
    return ()


def _enum_literal(value):
    value = _unparen(value)
    while isinstance(value, (exp.Cast, exp.TryCast)):
        value = _unparen(value.this)
    if isinstance(value, exp.Boolean):
        return str(value.this).lower()
    if isinstance(value, exp.Literal):
        return str(value.this)
    return None


def observed_enum_values(values):
    return {str(value).lower() if isinstance(value, bool) else str(value) for value in values}


def contract_enum_requirements(evidence, contract):
    unlocked = _unlocked_schema(evidence)
    enum_fields = {
        (*qualified_parts(table), item["column_name"]): (table, item["column_name"])
        for table, schema in evidence.get("disclosed_schemas", {}).items()
        for item in schema["columns"] if item.get("is_enum_like") and item.get("security_level") == "PUBLIC"
    }
    if not enum_fields:
        return {}
    expressions = [
        *contract["cohort_filters"],
        *(item["predicate"] for item in _effective_source_filters(contract)),
        *(contract[field]["expression"] for field in ("numerator", "denominator") if contract.get(field)),
        *(binding["expression"] for binding in (contract.get("group_by") or [])),
    ]
    requirements = {}
    for expression in expressions:
        for node in _parse_one(expression).walk():
            for term, value, plain_comparison in _enum_comparisons(node):
                literal = _enum_literal(value)
                column = _unparen(term)
                if literal is None:
                    continue
                fields = [enum_fields[origin] for item in column.find_all(exp.Column)
                          if (origin := _contract_column(item, unlocked, unlocked)) in enum_fields]
                if not fields:
                    continue
                if not isinstance(column, exp.Column) or not plain_comparison:
                    raise _scope_error("Compare enumerated fields directly with verified values using equality, inequality or IN.")
                requirements.setdefault(fields[0], set()).add(literal)
    return requirements


def _validate_nodes(root):
    for count, node in enumerate(root.walk(), start=1):
        if count > _MAX_AST_NODES:
            raise _syntax_error("The SQL expression is too complex.")
        if type(node).__name__ not in _SAFE_NODES:
            raise _scope_error("The SQL contains an unsupported operation or function.")
        if isinstance(node, exp.Identifier):
            if not node.name or "\0" in node.name or len(node.name.encode("utf-8")) > 63:
                raise _scope_error("The SQL contains an invalid PostgreSQL identifier.")
        if isinstance(node, exp.Star) and not (
            isinstance(node.parent, exp.Count) and node.parent.this is node
        ):
            raise _scope_error("Select fields explicitly. Only COUNT(*) may use a wildcard.")
        if isinstance(node, exp.DataType) and node.this.name not in _SAFE_CASTS:
            raise _scope_error("The requested data type is outside the built-in allowlist.")
        if isinstance(node, exp.TimeToStr):
            pattern = node.args.get("format")
            if (not isinstance(pattern, exp.Literal) or not pattern.is_string or not pattern.this
                    or len(pattern.this.encode("utf-8")) > 128 or any(ord(char) < 32 for char in pattern.this)):
                raise _scope_error("Date formatting requires a short constant format string.")
        if isinstance(node, exp.Var) and (
            not isinstance(node.parent, (exp.Extract, exp.Interval, exp.TimestampTrunc, exp.DateTrunc, exp.DateAdd, exp.DateDiff))
            or node.name.upper().rstrip("S") not in _UNITS
        ):
            raise _scope_error("The SQL contains an unsupported expression argument.")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise _scope_error("Recursive CTEs are not supported.")
        if isinstance(node, exp.Table) and (
            not isinstance(node.this, exp.Identifier) or node.catalog
        ):
            raise _scope_error("Use disclosed PostgreSQL relations as query sources.")


def check_view_definition(sql):
    """Apply the structural allowlist to an already resolved PostgreSQL view."""
    root = _parse_one(sql)
    if not isinstance(root, exp.Select):
        raise _scope_error("Only SELECT view definitions are supported.")
    _validate_nodes(root)


def _identifier_value(identifier):
    return identifier.name if identifier.quoted else identifier.name.lower()


def qualified_parts(table_name):
    """Decode the catalog's canonical two-part PostgreSQL table name."""
    table = _parse_one(table_name)
    # Parser chooses Column for a bare schema-qualified identifier.
    if not isinstance(table, (exp.Column, exp.Table)) or len(table.parts) != 2:
        raise _scope_error("A schema-qualified disclosed relation is required.")
    _validate_nodes(table)
    schema, relation = map(_identifier_value, table.parts)
    if schema.lower().startswith("pg_") or schema.lower() == "information_schema":
        raise _scope_error("System relations are outside the business catalog.")
    return schema, relation


def _unlocked_schema(evidence):
    unlocked = {}
    for table, fields in evidence.get("unlocked_columns", {}).items():
        parts = qualified_parts(table)
        if parts in unlocked:
            raise _scope_error("Disclosed relation identifiers are ambiguous.")
        unlocked[parts] = {
            field: label for field, label in fields.items() if label in {"PUBLIC", "PII"}
        }
    return unlocked


def _projection(scope):
    return {selected.alias_or_name: selected.unalias() for selected in scope.expression.selects}


def _unparen(expression):
    while isinstance(expression, exp.Paren):
        expression = expression.this
    return expression


def _iso_date_literal(expression):
    expression = _unparen(expression)
    if (type(expression) is exp.Cast and expression.to.this.name == "DATE"
            and not any(value for key, value in expression.args.items() if key not in {"this", "to"})):
        expression = _unparen(expression.this)
    if not isinstance(expression, exp.Literal) or not expression.is_string:
        return None
    try:
        canonical = date.fromisoformat(expression.this).isoformat()
    except ValueError:
        return None
    return canonical if expression.this == canonical else None


def _conjuncts(expression):
    if expression is None:
        return []
    expression = _unparen(expression)
    if isinstance(expression, exp.And):
        return _conjuncts(expression.this) + _conjuncts(expression.expression)
    return [expression]


def _disjuncts(expression):
    expression = _unparen(expression)
    if isinstance(expression, exp.Or):
        yield from _disjuncts(expression.this)
        yield from _disjuncts(expression.expression)
    else:
        yield expression


def _ordered_numeric_bound(expression, resolve_column):
    if type(expression) not in (exp.GT, exp.GTE, exp.LT, exp.LTE):
        return None
    column, literal = map(_unparen, (expression.this, expression.expression))
    lower = isinstance(expression, (exp.GT, exp.GTE))
    if not isinstance(column, exp.Column):
        column, literal = literal, column
        lower = not lower
    if not isinstance(column, exp.Column) or (field := resolve_column(column)) is None:
        return None
    negative = isinstance(literal, exp.Neg)
    if negative:
        literal = _unparen(literal.this)
    if not isinstance(literal, exp.Literal) or literal.is_string or len(literal.this) > 64:
        return None
    try:
        value = Decimal(literal.this)
    except InvalidOperation:
        return None
    if not value.is_finite() or max(abs(value.adjusted()), abs(value.as_tuple().exponent)) > 1000:
        return None
    return field, (lower, value.copy_negate() if negative else value, isinstance(expression, (exp.GTE, exp.LTE)))


def _numeric_bounds_overlap(bounds, data_type):
    integer_bits = {"smallint": 16, "integer": 32, "bigint": 64}
    if bits := integer_bits.get(data_type):
        minimum, maximum = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
        scale = 0
    elif data_type == "numeric":
        minimum = maximum = None
        scale = max(0, *(-value.as_tuple().exponent for _, value, _ in bounds)) + 1
    elif digits := re.fullmatch(r"numeric\((\d{1,4}),(-?\d{1,4})\)", data_type):
        precision, scale = map(int, digits.groups())
        if not 1 <= precision <= 1000 or abs(scale) > 1000:
            return False
        maximum = 10**precision - 1
        minimum = -maximum
    else:
        return False

    # Compare in exact units of the type's least step, including strict endpoints.
    factor = Fraction(10)**scale
    for lower, value, inclusive in bounds:
        count = Fraction(value) * factor
        if lower:
            bound = ceil(count) if inclusive else floor(count) + 1
            minimum = bound if minimum is None else max(minimum, bound)
        else:
            bound = floor(count) if inclusive else ceil(count) - 1
            maximum = bound if maximum is None else min(maximum, bound)
    return minimum is None or maximum is None or minimum <= maximum


def _equality_selector(term, resolve_column, column_types):
    if not isinstance(term, exp.EQ):
        return None
    column, literal = map(_unparen, (term.this, term.expression))
    if isinstance(literal, exp.Column):
        column, literal = literal, column
    if not isinstance(column, exp.Column) or (field := resolve_column(column)) is None:
        return None
    kind = column_types.get(field, "")
    if isinstance(literal, exp.Boolean) and kind == "boolean":
        return field
    if isinstance(literal, exp.Literal) and literal.is_string and "\x00" not in literal.this:
        if kind in {"text", "character varying"}:
            return field
        if length := re.fullmatch(r"character varying\((\d{1,8})\)", kind):
            if len(literal.this) <= int(length[1]):
                return field
    return None


def _null_extended_column(expression, alias, columns):
    column = _unparen(expression)
    return (isinstance(column, exp.Column) and column.table == alias
            and (columns is None or column.name in columns))


def _rejects_null_extension(expression, alias, columns):
    expression = _unparen(expression)
    if isinstance(expression, exp.And):
        return any(_rejects_null_extension(item, alias, columns) for item in (expression.this, expression.expression))
    if isinstance(expression, exp.Or):
        return all(_rejects_null_extension(item, alias, columns) for item in (expression.this, expression.expression))

    # A plain comparison of a NULL operand cannot be TRUE in a WHERE clause.
    if type(expression) in (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE):
        return (_null_extended_column(expression.this, alias, columns)
                or _null_extended_column(expression.expression, alias, columns))

    # An outer-joined column is NULL on an unmatched row regardless of its source expression or type.
    negated = isinstance(expression, exp.Not)
    test = _unparen(expression.this) if negated else expression
    if not isinstance(test, exp.Is) or not isinstance(_unparen(test.expression), exp.Null):
        return False
    return _null_extended_column(test.this, alias, columns) and negated != bool(test.args.get("negate"))


def _local_columns(expression):
    # Expression.find_all has no prune argument. Avoid descending into nested queries.
    return (
        node for node in expression.walk(
            bfs=False, prune=lambda item: item is not expression and isinstance(item, exp.Select)
        )
        if isinstance(node, exp.Column)
    )


def _expression_signature(expression, resolve_column, *, flatten_booleans=False):
    expression = _unparen(expression)
    if isinstance(expression, exp.Column):
        return resolve_column(expression)
    if isinstance(expression, exp.Identifier):
        return ("identifier", _identifier_value(expression))

    def child_signature(item):
        return _expression_signature(item, resolve_column, flatten_booleans=flatten_booleans)

    if isinstance(expression, (exp.And, exp.Or, exp.EQ)):
        operator = type(expression).__name__
        operands = (child_signature(expression.this), child_signature(expression.expression))
        if flatten_booleans and isinstance(expression, (exp.And, exp.Or)):
            operands = tuple(
                term for operand in operands
                for term in (operand[1] if operand[0] == operator else (operand,))
            )
        return operator, tuple(sorted(operands, key=repr))

    def signature_item(item):
        if isinstance(item, exp.Expression):
            return child_signature(item)
        if isinstance(item, list):
            return tuple(map(signature_item, item))
        return item

    return (
        type(expression).__name__,
        tuple(
            (key, signature_item(value))
            for key, value in sorted(expression.args.items())
            if value is not None
        ),
    )


class _Query:
    def __init__(self, sql, unlocked):
        self.unlocked = unlocked
        root = _parse_one(sql)
        if not isinstance(root, exp.Select):
            raise _scope_error("Only SELECT and WITH … SELECT queries are allowed.", rule="sql_structure")
        _validate_nodes(root)
        self._validate_sources(list(traverse_scope(root)), normalized=False)
        schema = {}
        for (namespace, relation), columns in unlocked.items():
            schema.setdefault(namespace, {})[relation] = dict.fromkeys(columns, "UNKNOWN")
        try:
            self.root = qualify(
                root,
                schema=MappingSchema(schema, dialect=_POSTGRES, normalize=False),
                dialect=_POSTGRES,
                expand_stars=False,
            )
            self.scopes = list(traverse_scope(self.root))
            self.main = self.scopes[-1]
            _validate_nodes(self.root)
            self.tables = self._validate_sources(self.scopes, normalized=True)
            for scope in self.scopes:
                if len(_projection(scope)) != len(scope.expression.selects):
                    raise _scope_error("Every output in each SELECT needs a unique name.")
        except (SqlglotError, RecursionError, IndexError):
            raise _scope_error("A table, column or alias is outside the disclosed scope.", rule="column_scope") from None
        if not self.tables:
            raise _scope_error("The query must use at least one disclosed relation.")

    def _validate_sources(self, scopes, *, normalized):
        tables = set()
        if not scopes:
            raise _scope_error("The SELECT source could not be resolved.")
        for scope in scopes:
            try:
                sources = scope.selected_sources
            except SqlglotError:
                raise _scope_error("Duplicate or ambiguous relation aliases are not allowed.") from None
            for relation, source in sources.values():
                if isinstance(source, Scope):
                    if isinstance(relation, exp.Table) and relation.db:
                        raise _scope_error("A qualified physical table cannot resolve to a CTE.")
                    continue
                if not isinstance(source, exp.Table) or not source.db:
                    raise _scope_error("Qualify each physical relation with its disclosed schema.")
                if source.alias_column_names:
                    raise _scope_error("Keep the disclosed field names on physical relations.")
                parts = (source.db, source.name)
                if not normalized:
                    parts = tuple(map(_identifier_value, source.parts))
                if parts not in self.unlocked:
                    raise _scope_error("A relation is outside the disclosed scope.", rule="relation_scope")
                tables.add(parts)
        return tuple(sorted(tables))

    def _resolve(self, scope, column):
        if not column.table:
            projection = _projection(scope).get(column.name)
            order = column.find_ancestor(exp.Order)
            if projection is None or order is None or order.parent is not scope.expression:
                raise _scope_error("A field lacks a unique disclosed source.")
            return scope, projection

        source = self._alias_source(scope, column.table)
        if isinstance(source, exp.Table):
            parts = (source.db, source.name)
            if column.name not in self.unlocked[parts]:
                raise _scope_error("A field is outside the disclosed scope.", rule="column_scope")
            return (*parts, column.name)
        projection = _projection(source).get(column.name)
        if projection is None:
            raise _scope_error("A derived relation does not expose the requested field.")
        return source, projection

    @staticmethod
    def _alias_source(scope, alias):
        owner = scope
        while owner is not None:
            binding = owner.selected_sources.get(alias)
            if binding is not None:
                return binding[1]
            owner = owner.parent if owner.can_be_correlated else None
        raise _scope_error("A field has no matching relation alias.")

    def origin(self, scope, expression):
        expression = _unparen(expression)
        if not isinstance(expression, exp.Column):
            return None
        found = self._resolve(scope, expression)
        return found if len(found) == 3 else self.origin(*found)

    def expand(self, scope, expression):
        expression = _unparen(expression)
        if isinstance(expression, exp.Column):
            resolved = self._resolve(scope, expression)
            if len(resolved) == 2:
                return self.expand(*resolved)
        return scope, expression

    def signature(self, expression, scope=None, *, expected=False, flatten_booleans=False):
        def resolve(column):
            if expected:
                return ("column", *_contract_column(column, self.tables, self.unlocked))
            resolved = self._resolve(scope, column)
            if len(resolved) == 3:
                return ("column", *resolved)
            return self.signature(resolved[1], resolved[0], flatten_booleans=flatten_booleans)

        return _expression_signature(expression, resolve, flatten_booleans=flatten_booleans)

    def validate_columns_and_joins(self, contract):
        required_edges = set()
        for edge in contract["join_path"]:
            try:
                left = (*qualified_parts(edge["src_table"]), edge["src_col"])
                right = (*qualified_parts(edge["dst_table"]), edge["dst_col"])
            except (KeyError, TypeError):
                raise _scope_error("The join path needs explicit qualified field pairs.") from None
            required_edges.add(frozenset((left, right)))
        rules, conditional_keys = self._conditional_rules(contract, required_edges)
        reachable = self._reachable_scopes() if rules else set()
        used_rules = set()
        used_edges = set()
        for scope in self.scopes:
            approved = set()
            selected = scope.selected_sources
            left = set()
            initial_from = scope.expression.args.get("from_")
            if initial_from is not None:
                left.add(initial_from.this.alias_or_name)
            for join in scope.expression.args.get("joins", ()):
                right = join.this.alias_or_name
                on = join.args.get("on")
                if right not in selected or on is None or join.args.get("method") or join.args.get("using"):
                    raise _scope_error("Joins require explicit committed equality keys.")
                keys = {}
                cross_terms = set()
                for condition in _conjuncts(on):
                    aliases = {column.table for column in _local_columns(condition)}
                    if not (right in aliases and aliases & left):
                        continue
                    cross_terms.add(id(condition))
                    equality = self._approved_equality(scope, condition, required_edges)
                    if equality is not None:
                        keys[id(condition)] = equality
                        approved.update(id(column) for column in _local_columns(condition))
                if not keys:
                    raise _scope_error("Every join must use a committed relationship.", rule="join_path")
                names = {conditional_keys[edge] for edge in keys.values() if edge in conditional_keys}
                if names:
                    if len(names) != 1 or names & used_rules or id(scope) not in reachable:
                        raise _scope_error("Use one unambiguous, contributing occurrence of each conditional relationship.")
                    name = names.pop()
                    self._validate_conditional_join(scope, join, rules[name], keys)
                    used_rules.add(name)
                elif cross_terms != keys.keys():
                    raise _scope_error("A join condition differs from the committed join path.", rule="join_predicate")
                used_edges.update(keys.values())
                left.add(right)
            where = scope.expression.args.get("where")
            outer_keys = set()
            if where is not None and scope.can_be_correlated:
                for condition in _conjuncts(where.this):
                    columns = list(_local_columns(condition))
                    aliens = [column for column in columns if column.table not in selected]
                    local = [column for column in columns if column.table in selected]
                    if not aliens or not local:
                        continue
                    equality = self._approved_equality(scope, condition, required_edges)
                    if equality is None or equality in conditional_keys:
                        raise _scope_error("A correlated predicate differs from the committed join path.")
                    used_edges.add(equality)
                    outer_keys.update(map(id, aliens))
                    approved.update(map(id, columns))
            for column in _local_columns(scope.expression):
                if column.table and column.table not in selected and id(column) not in outer_keys:
                    raise _scope_error("Only committed equality keys may correlate a subquery.")
                source = self.origin(scope, column)
                if source is None:
                    self._resolve(scope, column)
                elif self.unlocked[source[:2]][source[2]] == "PII" and id(column) not in approved:
                    raise _scope_error("PII may only be used as an approved relationship key.", rule="pii_scope")
        if used_edges != required_edges or used_rules != rules.keys():
            raise _scope_error("The query does not use the complete committed join path.", rule="join_path")

    def _conditional_rules(self, contract, required_edges):
        rules, owners = {}, {}
        for value in contract.get("join_rules", []):
            source, target = qualified_parts(value["src_table"]), qualified_parts(value["dst_table"])
            name, kind = value["relation_key"], value["join_type"]
            keys = frozenset(
                frozenset(((*source, pair["src_col"]), (*target, pair["dst_col"])))
                for pair in value["key_pairs"]
            )
            if (
                not name or name in rules or source == target or kind not in {"INNER", "LEFT"}
                or not keys or not keys <= required_edges or keys & owners.keys()
                or not value["on_predicates"]
            ):
                raise _scope_error("Conditional joins require one complete, unambiguous catalog relationship.")
            fields = {table: self.unlocked.get(table, {}) for table in (source, target)}
            predicates = set()
            for condition in value["on_predicates"]:
                expression = _condition_expression(condition)
                columns = list(expression.find_all(exp.Column))
                if not columns or any(not column.db or not column.table for column in columns):
                    raise _scope_error("Conditional joins require schema-qualified endpoint fields.")
                for column in columns:
                    table = _contract_column(column, fields, fields)
                    if fields[table[:2]][table[2]] != "PUBLIC":
                        raise _scope_error("Conditional join predicates require public endpoint fields.")
                predicates.update(self.signature(term, expected=True) for term in _conjuncts(expression))
            window = value.get("snapshot_window")
            snapshot_fields = frozenset()
            if window:
                required = {
                    self.signature(_condition_expression(predicate), expected=True)
                    for predicate in snapshot_predicates(value["dst_table"], window, contract.get("snapshot_date"))
                }
                if not required <= predicates:
                    raise _scope_error("The conditional relationship must retain the grounded snapshot window.")
                snapshot_fields = frozenset((*target, column) for column in window.values())
            rules[name] = _ConditionalJoin(source, target, kind, keys, frozenset(predicates), snapshot_fields)
            owners.update(dict.fromkeys(keys, name))
        if contract.get("snapshot_date") and not any(rule.snapshot_fields for rule in rules.values()):
            raise _scope_error("A snapshot date requires a selected catalog snapshot relationship.")
        return rules, owners

    def _reachable_scopes(self, *, include_subqueries=True):
        pending = [self.main]
        reachable = set()
        while pending:
            scope = pending.pop()
            if id(scope) in reachable:
                continue
            reachable.add(id(scope))
            if include_subqueries:
                pending.extend(scope.subquery_scopes)
            pending.extend(source for _, source in scope.selected_sources.values() if isinstance(source, Scope))
        return reachable

    def _column_bindings(self, scope, column):
        scope, expression = self.expand(scope, column)
        if isinstance(expression, exp.Column):
            source = self._alias_source(scope, expression.table)
            return {((source.db, source.name), id(source))}
        return set().union(*(self._column_bindings(scope, item) for item in _local_columns(expression)))

    def _validate_conditional_join(self, scope, join, rule, keys):
        if set(keys.values()) != rule.keys:
            raise _scope_error("Use all conditional relationship keys in the same ON clause.")
        terms = _conjuncts(join.args["on"])
        bindings = {}
        for term in terms:
            if id(term) not in keys:
                continue
            for column in _local_columns(term):
                (table, occurrence), = self._column_bindings(scope, column)
                binding = (column.table, occurrence)
                if bindings.setdefault(table, binding) != binding:
                    raise _scope_error("Conditional keys must bind the same pair of query aliases.")
        right = join.this.alias_or_name
        if rule.kind == "LEFT":
            correct_type = join.side == "LEFT" and join.kind in {"", "OUTER"}
            correct_direction = bindings[rule.target][0] == right and bindings[rule.source][0] != right
        else:
            correct_type = not join.side and join.kind in {"", "INNER"}
            correct_direction = True
        if not correct_type or not correct_direction:
            raise _scope_error("Keep the catalog's conditional join type and preserved side.", rule="join_type")

        matched = set()
        for term in terms:
            columns = list(_local_columns(term))
            if term.find(exp.Select):
                raise _scope_error("Conditional ON clauses do not support nested query predicates.")
            signature = self.signature(term, scope)
            if id(term) in keys:
                if signature in rule.predicates:
                    matched.add(signature)
            elif signature in rule.predicates:
                for column in columns:
                    origins = self._column_bindings(scope, column)
                    if not origins or any(
                        bindings.get(table) != (column.table, occurrence) for table, occurrence in origins
                    ):
                        raise _scope_error("Conditional predicates must bind the same sources as the relationship keys.")
                matched.add(signature)
            elif len({column.table for column in columns}) > 1:
                raise _scope_error("A cross-source ON predicate is outside the catalog relationship.")
            elif rule.snapshot_fields and any(self.origin(scope, column) in rule.snapshot_fields for column in columns):
                raise _scope_error("Keep snapshot validity predicates exactly as grounded by the catalog.", rule="snapshot_predicate")
        if matched != rule.predicates:
            raise _scope_error("Keep every catalog relationship predicate in its matching ON clause.", rule="join_predicate")

    def _approved_equality(self, scope, condition, allowed):
        if not isinstance(condition, exp.EQ):
            return None
        left, right = (self.origin(scope, node) for node in (condition.this, condition.expression))
        if left is None or right is None:
            return None
        pair = frozenset((left, right))
        return pair if pair in allowed else None

    def mandatory_scopes(self):
        pending = [self.main]
        seen = set()
        while pending:
            scope = pending.pop()
            if id(scope) in seen:
                continue
            seen.add(id(scope))
            yield scope
            from_clause = scope.expression.args.get("from_")
            if from_clause is None:
                continue
            required = [from_clause.this.alias_or_name]
            for join in scope.expression.args.get("joins", ()):
                side = join.side
                if side == "RIGHT":
                    required = [join.this.alias_or_name]
                elif side == "FULL":
                    required = []
                elif side != "LEFT":
                    required.append(join.this.alias_or_name)
            pending.extend(
                scope.selected_sources[name][1] for name in required
                if isinstance(scope.selected_sources[name][1], Scope)
            )

    def validate_cohort(self, contract, evidence):
        cohort = [term for value in contract["cohort_filters"] for term in _conjuncts(_condition_expression(value))]
        metrics = [term for value in contract.get("metric_filters", []) for term in _conjuncts(_condition_expression(value))]
        self._validate_filters(cohort, flatten_booleans=True)
        self._validate_filters(metrics)
        if any(isinstance(term, exp.Or) for term in cohort):
            self._validate_disjunction_bounds(cohort, metrics, contract, evidence)

    def _validate_filters(self, filters, *, flatten_booleans=False):
        if not filters:
            return
        guaranteed = set()
        for scope in self.mandatory_scopes():
            where = scope.expression.args.get("where")
            if where:
                guaranteed.update(
                    self.signature(condition, scope, flatten_booleans=flatten_booleans)
                    for condition in _conjuncts(where.this)
                    if not any(condition.find_all(exp.Select))
                )
        for term in filters:
            if self.signature(term, expected=True, flatten_booleans=flatten_booleans) not in guaranteed:
                raise _scope_error("The query does not enforce the complete cohort filter.", rule="cohort_filter")

    def _validate_disjunction_bounds(self, cohort, metrics, contract, evidence):
        def declared_column(column):
            return _contract_column(column, self.tables, self.unlocked)

        disjunctions = {self.signature(term, expected=True, flatten_booleans=True)
                        for term in cohort if isinstance(term, exp.Or)}
        approved = [(self.signature(term, expected=True, flatten_booleans=True),
                     _ordered_numeric_bound(term, declared_column),
                     {declared_column(column) for column in _local_columns(term)}) for term in (*cohort, *metrics)]
        if any(not fields for _, _, fields in approved):
            return
        approved_bounds = {bound for _, bound, _ in approved if bound is not None}
        # Source-local or join filters may make a branch infeasible. They do not authorize a new global filter.
        contextual = [item["predicate"] for item in _effective_source_filters(contract)]
        contextual.extend(condition for rule in contract.get("join_rules", []) for condition in rule["on_predicates"])
        opaque_fields = {declared_column(column) for condition in contextual
                         for column in _local_columns(_condition_expression(condition))}
        if anchor := contract.get("time_anchor"):
            opaque_fields.add((*qualified_parts(anchor["table_name"]), anchor["column_name"]))
        column_types = {(*qualified_parts(table), item["column_name"]): item.get("data_type") or ""
                        for table, schema in evidence.get("disclosed_schemas", {}).items() for item in schema["columns"]
                        if item.get("security_level") == "PUBLIC"}
        occurrences = self._source_occurrences(self._reachable_scopes())

        for scope in self.mandatory_scopes():
            where = scope.expression.args.get("where")
            if where is None:
                continue

            def direct_column(column):
                _, source = scope.selected_sources.get(column.table, (None, None))
                if isinstance(source, exp.Table) and len(occurrences.get((source.db, source.name), ())) == 1:
                    return source.db, source.name, column.name
                return None

            terms = _conjuncts(where.this)
            proposed = {_ordered_numeric_bound(term, direct_column) for term in terms} - approved_bounds - {None}
            for term in terms:
                if not proposed or not isinstance(term, exp.Or) or term.find(exp.Select):
                    continue
                signature = self.signature(term, scope, flatten_booleans=True)
                if signature not in disjunctions:
                    continue
                branches = [[(part, _ordered_numeric_bound(part, direct_column)) for part in _conjuncts(branch)]
                            for branch in _disjuncts(term)]
                self._reject_promoted_bounds(branches, signature, proposed, approved, opaque_fields, column_types, direct_column)

    @staticmethod
    def _reject_promoted_bounds(branches, signature, proposed, approved, opaque_fields, column_types, direct_column):
        # A branch can witness narrowing only when its other predicates are independent direct equalities.
        branch_fields = {bound[0] for branch in branches for _, bound in branch if bound is not None}
        for field, bound in proposed:
            if field not in branch_fields:
                continue
            global_bounds = [item[1] for _, item, _ in approved if item is not None and item[0] == field]
            other_fields = opaque_fields.union(*(fields for key, item, fields in approved
                                                 if key != signature and (item is None or item[0] != field)))
            if field in other_fields:
                continue
            lower, value, inclusive = bound
            excluded = (not lower, value, not inclusive)
            for branch in branches:
                bounds, selectors = [*global_bounds, excluded], set()
                for term, numeric in branch:
                    if numeric is not None and numeric[0] == field:
                        bounds.append(numeric[1])
                        continue
                    selector = _equality_selector(term, direct_column, column_types)
                    if selector is None or selector == field or selector in other_fields or selector in selectors:
                        break
                    selectors.add(selector)
                else:
                    if _numeric_bounds_overlap(bounds, column_types.get(field, "")):
                        raise _scope_error("A separate numeric WHERE filter would discard rows allowed by a committed OR branch. "
                                           "Keep branch-specific thresholds within their OR branches.", rule="cohort_threshold")

    def _source_occurrences(self, selected_scopes):
        occurrences = {}
        for scope in self.scopes:
            if id(scope) not in selected_scopes:
                continue
            for alias, (_, source) in scope.selected_sources.items():
                if isinstance(source, exp.Table):
                    occurrences.setdefault((source.db, source.name), []).append((scope, alias))
        return occurrences

    @staticmethod
    def _primary_source_scope(table, occurrences):
        sources = occurrences.get(table, [])
        if len(sources) != 1:
            raise _scope_error("A source policy needs one unambiguous input contributing to the final query.")
        (scope, alias), = sources
        from_clause = scope.expression.args.get("from_")
        if (
            from_clause is None or from_clause.this.alias_or_name != alias
            or any(join.side in {"RIGHT", "FULL"} for join in scope.expression.args.get("joins", ()))
        ):
            raise _scope_error("Apply source policies to a dedicated query with the declared physical FROM input.")
        return scope

    def _source_filter_signature(self, term, date_columns, scope=None, *, expected=False):
        if isinstance(term, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
            column_side, literal_side = "this", "expression"
            if isinstance(term, exp.EQ) and isinstance(_unparen(term.expression), exp.Column):
                column_side, literal_side = literal_side, column_side
            column = _unparen(term.args[column_side])
            if isinstance(column, exp.Column):
                field = (_contract_column(column, self.tables, self.unlocked) if expected else self.origin(scope, column))
                if field in date_columns and (literal := _iso_date_literal(term.args[literal_side])) is not None:
                    term = term.copy()
                    term.set(literal_side, exp.Literal.string(literal))
        return self.signature(term, scope, expected=expected)

    def validate_source_filters(self, filters, evidence):
        if not filters:
            return set()
        date_columns = {(*qualified_parts(table), column["column_name"])
                        for table, schema in evidence.get("disclosed_schemas", {}).items()
                        for column in schema.get("columns", ())
                        if column.get("security_level") == "PUBLIC" and column.get("data_type") == "date"}
        occurrences = self._source_occurrences(self._reachable_scopes(include_subqueries=False))
        protected = set()
        for item in filters:
            table, predicate = _source_filter_expression(item, self.unlocked)
            scope = self._primary_source_scope(table, occurrences)
            where = scope.expression.args.get("where")
            actual = {}
            for term in _conjuncts(where.this if where else None):
                if not term.find(exp.Select):
                    key = self._source_filter_signature(term, date_columns, scope)
                    actual.setdefault(key, set()).add(self.signature(term, scope))
            required = {self._source_filter_signature(term, date_columns, expected=True)
                        for term in _conjuncts(predicate)}
            if not required <= actual.keys():
                raise _scope_error("Keep each declared source filter in its input query before joining.", rule="source_filter")
            for key in required:
                protected.update(actual[key])
        return protected

    def validate_source_reductions(self, policies):
        if not policies:
            return
        reachable = self._reachable_scopes()
        selected = self._reachable_scopes(include_subqueries=False)
        occurrences = self._source_occurrences(reachable)
        consumers = {}
        for scope in self.scopes:
            if id(scope) in reachable:
                for alias, (_, source) in scope.selected_sources.items():
                    if isinstance(source, Scope):
                        consumers.setdefault(id(source), []).append((scope, alias))

        for policy in policies:
            table, keys = _reduction_keys(policy, self.unlocked)
            reduction = self._primary_source_scope(table, occurrences)
            group = reduction.expression.args.get("group")
            if (
                id(reduction) not in selected or reduction is self.main or group is None
                or any(value for key, value in group.args.items() if key != "expressions")
                or any(reduction.expression.args.get(name) for name in ("joins", "having", "limit", "offset"))
                or len(group.expressions) != len(keys)
                or {self.origin(reduction, item) for item in group.expressions} != keys
            ):
                raise _scope_error("Group the catalog input directly by exactly its declared grain before joining.", rule="source_grain")

            uses = consumers.get(id(reduction), [])
            if len(uses) != 1:
                raise _scope_error("Use the reduced catalog input once as a direct joined relation.")
            scope, alias = uses[0]
            self._validate_reduction_join(scope, alias, keys, policy.get("join_type"), consumers)

    def _validate_reduction_join(self, scope, alias, keys, required_join, consumers):
        from_clause = scope.expression.args.get("from_")
        left = {from_clause.this.alias_or_name} if from_clause else set()
        for join in scope.expression.args.get("joins", ()):
            right = join.this.alias_or_name
            if right != alias:
                left.add(right)
                continue
            if (join.side, join.kind) not in {("", ""), ("", "INNER"), ("LEFT", ""), ("LEFT", "OUTER")}:
                break
            actual_join = join.side or "INNER"
            if required_join is not None and actual_join != required_join:
                raise _scope_error("Use the declared join type for the pre-aggregated catalog source.", rule="source_join_type")
            joined_keys = set()
            for term in _conjuncts(join.args.get("on")):
                if not isinstance(term, exp.EQ):
                    continue
                first, second = _unparen(term.this), _unparen(term.expression)
                if not isinstance(first, exp.Column) or not isinstance(second, exp.Column):
                    continue
                if second.table == alias:
                    first, second = second, first
                if first.table == alias and second.table in left:
                    joined_keys.add(self.origin(scope, first))
            if joined_keys != keys:
                raise _scope_error("Join the reduced catalog input using all and only its declared grain keys.", rule="source_grain")
            if required_join == "LEFT":
                self._validate_left_source_where(scope, alias, consumers)
            return
        raise _scope_error("Use the reduced catalog input directly on the joined side of an INNER or LEFT JOIN.")

    @staticmethod
    def _validate_left_source_where(scope, alias, consumers):
        columns = None
        seen = set()
        while id(scope) not in seen:
            seen.add(id(scope))
            expression = scope.expression
            where = expression.args.get("where")
            if where and _rejects_null_extension(where.this, alias, columns):
                raise _scope_error("Keep unmatched main rows when applying WHERE after the declared LEFT JOIN.",
                                   rule="source_left_preservation")

            # Only forward direct columns through a single, unambiguous projection chain.
            uses = consumers.get(id(scope), ())
            if (len(uses) != 1 or scope.subquery_scopes
                    or any(expression.args.get(name) for name in ("group", "having", "distinct", "limit", "offset"))
                    or any(item.find(exp.AggFunc, exp.Window) for item in expression.selects)):
                return
            columns = {name for name, value in _projection(scope).items()
                       if _null_extended_column(value, alias, columns)}
            parent, alias = uses[0]
            if not columns or len(parent.selected_sources) != 1 or parent.expression.args.get("joins"):
                return
            scope = parent

    def protect_metric_filters(self, filters):
        if not filters:
            return set()
        scopes = [(source.db, source.name) for scope in self.scopes
                  for _, source in scope.selected_sources.values() if isinstance(source, exp.Table)]
        predicates = [_condition_expression(value) for value in filters]
        for predicate in predicates:
            for column in predicate.find_all(exp.Column):
                table = _contract_column(column, self.tables, self.unlocked)[:2]
                if scopes.count(table) != 1:
                    raise _scope_error("A metric filter needs a single unambiguous occurrence of its physical relation.")
        return {self.signature(term, expected=True) for predicate in predicates for term in _conjuncts(predicate)}

    def validate_time_window(self, anchor):
        if not anchor:
            return
        identity = (*qualified_parts(anchor["table_name"]), anchor["column_name"])
        if identity[:2] not in self.tables or self.unlocked.get(identity[:2], {}).get(identity[2]) != "PUBLIC":
            raise _scope_error("The business time anchor is outside the disclosed query scope.")
        required = {field: anchor[field] for field in ("start_date", "end_date_exclusive") if anchor.get(field)}
        operators = {exp.GTE: "start_date", exp.LT: "end_date_exclusive"}
        reverse = {exp.LTE: "start_date", exp.GT: "end_date_exclusive"}
        seen = set()
        for scope in self.mandatory_scopes():
            where = scope.expression.args.get("where")
            if where is None:
                continue
            for term in _conjuncts(where.this):
                if not isinstance(term, (exp.GTE, exp.LTE, exp.GT, exp.LT, exp.EQ, exp.NEQ)):
                    continue
                field = operators.get(type(term))
                left, right = term.this, term.expression
                if self.origin(scope, left) != identity and self.origin(scope, right) == identity:
                    field = reverse.get(type(term))
                    left, right = right, left
                if self.origin(scope, left) != identity:
                    continue
                bound = _unparen(right)
                if isinstance(bound, exp.Cast) and bound.to.this.name == "DATE":
                    bound = _unparen(bound.this)
                if isinstance(bound, exp.Literal) and bound.is_string:
                    if field not in required or bound.this != required[field]:
                        raise _scope_error("The query added a date bound outside the business time anchor.", rule="time_anchor")
                    seen.add(field)
        if seen != required.keys():
            raise _scope_error("Keep the confirmed inclusive start and exclusive end on the physical business-date field using >= and < in mandatory WHERE filters.",
                               rule="time_anchor")

    def _date_bound(self, scope, term, identity):
        # Normalize comparisons over a physical DATE to a half-open interval.
        operator = type(term)
        if operator not in (exp.GTE, exp.GT, exp.LTE, exp.LT):
            return None
        column, literal = _unparen(term.this), _unparen(term.expression)
        if self.origin(scope, column) != identity:
            column, literal = literal, column
            operator = {exp.GTE: exp.LTE, exp.GT: exp.LT, exp.LTE: exp.GTE, exp.LT: exp.GT}[operator]
        if self.origin(scope, column) != identity or (iso := _iso_date_literal(literal)) is None:
            return None
        side = "start_date" if operator in (exp.GTE, exp.GT) else "end_date_exclusive"
        return column.table, side, date.fromisoformat(iso).toordinal() + int(operator in (exp.GT, exp.LTE))

    def validate_partition_window(self, evidence, contract) -> dict[int, set[int]]:
        """Validate partition predicates and identify each optional bound's event-date support."""
        anchor = contract.get("time_anchor")
        if not anchor:
            return {}
        table = anchor["table_name"]
        schema = evidence.get("disclosed_schemas", {}).get(table, {})
        partition = schema.get("time_partition_col")
        if not partition or partition == anchor["column_name"]:
            return {}
        parts = qualified_parts(table)
        partition_field = (*parts, partition)
        event_field = (*parts, anchor["column_name"])

        def uses_partition(scope, term):
            for column in _local_columns(term):
                resolved = self._resolve(scope, column)
                if resolved == partition_field or (len(resolved) == 2 and uses_partition(*resolved)):
                    return True
            return False

        approved_cohort = {
            self.signature(term, expected=True, flatten_booleans=True)
            for condition in contract["cohort_filters"] for term in _conjuncts(_condition_expression(condition))
        }
        date_columns = {(*parts, item["column_name"]) for item in schema.get("columns", [])
                        if item.get("data_type") == "date"}
        approved_source = {
            self._source_filter_signature(term, date_columns, expected=True)
            for item in _effective_source_filters(contract) if item["table_name"] == table
            for term in _conjuncts(_condition_expression(item["predicate"]))
        }
        approved_on = {
            self.signature(term, expected=True, flatten_booleans=True)
            for rule in contract.get("join_rules", []) for condition in rule["on_predicates"]
            for term in _conjuncts(_condition_expression(condition))
        }
        join_keys = {
            frozenset((*qualified_parts(edge[f"{side}_table"]), edge[f"{side}_col"]) for side in ("src", "dst"))
            for edge in contract["join_path"]
        }
        offsets = contract.get("metric_partition_offsets")
        safe_optimization = (
            offsets is not None and {partition_field, event_field} <= date_columns
            and len(self._source_occurrences(self._reachable_scopes()).get(parts, [])) == 1
        )
        optional_bounds: dict[int, set[int]] = {}
        for scope in self.scopes:
            where = scope.expression.args.get("where")
            where_terms = _conjuncts(where.this if where else None)
            local_event_bounds: dict[tuple[str, str, int], set[int]] = {}
            if safe_optimization:
                for term in where_terms:
                    if event_bound := self._date_bound(scope, term, event_field):
                        local_event_bounds.setdefault(event_bound, set()).add(id(term))
            on_terms = [term for join in scope.expression.args.get("joins", [])
                        for term in _conjuncts(join.args.get("on"))]
            conditions = [(term, True) for term in where_terms] + [(term, False) for term in on_terms]
            for term, in_where in conditions:
                if not uses_partition(scope, term):
                    continue
                if not term.find(exp.Select):
                    signature = self.signature(term, scope, flatten_booleans=True)
                    if signature in approved_cohort or self._source_filter_signature(term, date_columns, scope) in approved_source:
                        continue
                    if not in_where:
                        if signature in approved_on:
                            continue
                        if type(term) is exp.EQ and frozenset(
                            self.origin(scope, item) for item in (term.this, term.expression)
                        ) in join_keys:
                            continue
                bound = self._date_bound(scope, term, partition_field) if safe_optimization and in_where else None
                if bound is not None:
                    alias, side, day = bound
                    if anchor.get(side):
                        event_day = date.fromisoformat(anchor[side]).toordinal()
                        support = local_event_bounds.get((alias, side, event_day))
                        safe_bound = (day <= event_day + offsets["min_days"] if side == "start_date"
                                      else day >= event_day + offsets["max_days"])
                        if support and safe_bound:
                            optional_bounds[id(term)] = support
                            continue
                raise _scope_error("Omit the optional partition filter or widen it using the published date offsets. Keep the confirmed business-date window.",
                                   rule="partition_window")
        return optional_bounds

    def validate_enum_literals(self, evidence, contract):
        enum_values = {}
        probed = evidence.get("probed_values", {})
        catalog_predicates = [
            *contract.get("metric_filters", []),
            *(predicate for rule in contract.get("join_rules", []) for predicate in rule["on_predicates"]),
        ]
        certified = contract_enum_requirements(evidence, {
            "cohort_filters": catalog_predicates,
            "source_filters": catalog_source_filters(contract),
        })
        for table, schema in evidence.get("disclosed_schemas", {}).items():
            parts = qualified_parts(table)
            by_name = probed.get(table, {})
            for item in schema.get("columns", []):
                if item.get("is_enum_like"):
                    name = item["column_name"]
                    enum_values[(*parts, name)] = observed_enum_values(by_name.get(name, {}).get("values", []))
                    enum_values[(*parts, name)].update(certified.get((table, name), set()))

        for scope in self.scopes:
            for node in scope.expression.walk(
                prune=lambda item: item is not scope.expression and isinstance(item, exp.Select)
            ):
                for term, value, plain_comparison in _enum_comparisons(node):
                    literal = _enum_literal(value)
                    if literal is None:
                        continue
                    column = _unparen(term)
                    fields = [origin for item in _local_columns(column)
                              if (origin := self.origin(scope, item)) in enum_values]
                    if not fields:
                        continue
                    if not isinstance(column, exp.Column) or not plain_comparison:
                        raise _scope_error("Compare enumerated fields directly with verified values using equality, inequality or IN.")
                    source = fields[0]
                    if literal not in enum_values[source]:
                        raise _scope_error(f"Probe and verify the enum values for {'.'.join(source)} before comparing them in SQL.",
                                           rule="enum_literal")

    def validate_metric_calculation(self, contract):
        definition = contract.get("metric_calculation")
        if not definition:
            return
        calculation_type = contract["calculation_type"]
        ratio = calculation_type == "ratio"
        if definition["calculation_type"] != calculation_type or bool(definition.get("denominator")) != ratio:
            raise _scope_error("Use the calculation type and components defined by the catalog metric.", rule="metric_calculation")
        fields = ("numerator", "denominator") if ratio else ("numerator",)
        occurrences = self._source_occurrences(self._reachable_scopes())
        outputs = _projection(self.main)
        for field in fields:
            binding = contract.get(field)
            if not binding or binding["output_column"] not in outputs:
                raise _scope_error("Project each published metric component under its declared output name.", rule="metric_calculation")
            formula = _measure_expression(definition[field], published=True)
            for column in formula.find_all(exp.Column):
                source = _contract_column(column, self.tables, self.unlocked)
                if (
                    not column.db or not column.table
                    or self.unlocked[source[:2]][source[2]] != "PUBLIC"
                    or len(occurrences.get(source[:2], [])) != 1
                ):
                    raise _scope_error("A published measure needs one unambiguous public occurrence of each physical field.")
            expected = self.signature(formula, expected=True)
            declaration = _measure_expression(binding["expression"], published=True)
            if self.signature(declaration, expected=True) != expected:
                raise _scope_error("The committed expression differs from the published metric calculation.", rule="metric_calculation")
            if not ratio and self.signature(outputs[binding["output_column"]], self.main) != expected:
                raise _scope_error("The output expression differs from the published metric calculation.", rule="metric_calculation")

    def validate_ratio(self, contract):
        if contract["calculation_type"] != "ratio":
            return
        outputs = _projection(self.main)
        bindings = [contract.get(field) for field in ("numerator", "denominator")]
        ratio_column = contract.get("ratio_column") or "ratio"
        try:
            names = [binding["output_column"] for binding in bindings]
            if len(set((*names, ratio_column))) != 3:
                raise KeyError("ratio output columns must be distinct")
            projected = [self.signature(outputs[name], self.main) for name in names]
            expected = [
                self.signature(_measure_expression(binding["expression"]), expected=True)
                for binding in bindings
            ]
            ratio_scope, ratio = self.expand(self.main, outputs[ratio_column])
        except (KeyError, TypeError):
            raise _scope_error("The ratio query must return its named numerator, denominator and ratio.", rule="result_projection") from None
        if projected != expected:
            raise _scope_error("The ratio components do not match the committed formula.", rule="ratio_formula")
        ratio_scope, ratio, _ = self._numeric_expression(ratio_scope, ratio)
        if not isinstance(ratio, exp.Div):
            raise _scope_error("The ratio must divide the two committed components.", rule="ratio_formula")
        num_scope, numerator, num_cast = self._numeric_expression(ratio_scope, ratio.this)
        den_scope, guard, den_cast = self._numeric_expression(ratio_scope, ratio.expression)
        if not isinstance(guard, exp.Nullif):
            raise _scope_error("Guard the denominator with NULLIF(denominator, 0).", rule="ratio_formula")
        den_scope, denominator, inner_cast = self._numeric_expression(den_scope, guard.this)
        zero = _unparen(guard.expression)
        if not (
            isinstance(zero, exp.Literal) and zero.is_int and int(zero.this) == 0
            and self.signature(numerator, num_scope) == projected[0]
            and self.signature(denominator, den_scope) == projected[1]
            and (num_cast or den_cast or inner_cast)
        ):
            raise _scope_error("Use the original components, a numeric cast and a zero denominator guard.", rule="ratio_formula")
        self._validate_ratio_population(contract, outputs, names, num_scope, den_scope)

    def validate_measure_projection(self, contract):
        if contract["calculation_type"] == "ratio":
            return
        binding = contract.get("numerator")
        grouped = bool(contract.get("group_by"))
        if not grouped and (not binding or contract.get("metric_calculation")):
            return
        outputs = _projection(self.main)
        if not binding or binding["output_column"] not in outputs:
            raise _scope_error("Project the committed measure under its declared output name.", rule="measure_projection")
        measure = outputs[binding["output_column"]]
        formula = _measure_expression(binding["expression"])
        if self.signature(measure, self.main) != self.signature(formula, expected=True):
            raise _scope_error("The output expression differs from the committed measure.", rule="measure_projection")
        if not grouped:
            return

        dimensions, tables = _dimension_shape(contract, self.unlocked)
        if outputs.keys() != dimensions.keys() | {binding["output_column"]}:
            raise _scope_error("Project the declared grouped measure and all result dimensions under their declared names.",
                               rule="result_projection")
        tables.update(_contract_column(column, self.tables, self.unlocked)[:2] for column in formula.find_all(exp.Column))
        reachable = self._reachable_scopes()
        occurrences = self._source_occurrences(reachable)
        derived = [id(source) for scope in self.scopes if id(scope) in reachable
                   for _, source in scope.selected_sources.values() if isinstance(source, Scope)]
        if len(derived) != len(set(derived)) or any(len(occurrences.get(table, [])) != 1 for table in tables):
            raise _scope_error("A grouped measure and its dimensions need unambiguous physical sources.")

        measurement, aggregate = self.expand(self.main, measure)
        if not aggregate.find(exp.AggFunc) or aggregate.find(exp.Select, exp.Window):
            raise _scope_error("The grouped measure must aggregate its declared inputs at the measurement level.")
        outer = self.main
        while outer is not measurement:
            outer = self._aggregate_derived_input(outer, preserve_rows=True)
        if any(measurement.expression.args.get(clause) for clause in ("having", "limit", "offset")):
            raise _scope_error("Return the complete set of groups for this grouped measure contract.")
        if self._group_signatures(measurement) != set(dimensions.values()):
            raise _scope_error("Group the measure by exactly the declared result dimensions. Reuse each committed expression in "
                               "SELECT and GROUP BY, changing only table qualifiers to SQL aliases. Keep its casts and functions.",
                               rule="group_dimensions")
        if any(self.signature(outputs[name], self.main) != expression for name, expression in dimensions.items()):
            raise _scope_error("Project each contracted result dimension under its declared name and expression. "
                               "Keep its casts and functions as committed.", rule="group_dimensions")

    def validate_output_columns(self, contract):
        if (columns := contract.get("output_columns")) is not None and _projection(self.main).keys() != set(columns):
            raise _scope_error("Return only the declared measures and result dimensions in the final SELECT. "
                               "Keep auxiliary columns inside the input query.", rule="result_projection")

    def validate_aggregate_inputs(self, contract):
        if contract["calculation_type"] == "rank":
            return
        inputs = self._reachable_scopes(include_subqueries=False) - {id(self.main)}
        if not any(id(scope) in inputs and (scope.expression.args.get("limit") or scope.expression.args.get("offset"))
                   for scope in self.scopes):
            return
        for field in ("numerator", "denominator"):
            binding = contract.get(field)
            if binding and _is_unwindowed_aggregate(_measure_expression(binding["expression"])):
                raise _scope_error("Aggregate over the complete input. Declare any requested rank cutoff as a cohort filter.",
                                   rule="aggregate_input")

    def _validate_ratio_population(self, contract, outputs, names, num_scope, den_scope):
        shape = _population_shape(contract, self.unlocked)
        if shape is None:
            if "group_by" in contract and "output_columns" in contract and any(
                scope.expression.args.get("group") for scope in (self.main, num_scope, den_scope)
            ):
                raise _scope_error("Return a total across the confirmed scope. Remove grouping from the final ratio components.",
                                   rule="group_dimensions")
            return
        keys, dimensions, tables = shape
        occurrences = self._source_occurrences(self._reachable_scopes())
        if any(len(occurrences.get(table, [])) != 1 for table in tables):
            raise _scope_error("Each population key and dimension needs one unambiguous physical source.")

        measurement, numerator = self.expand(self.main, outputs[names[0]])
        denominator_scope, denominator = self.expand(self.main, outputs[names[1]])
        if measurement is not denominator_scope or measurement is not num_scope or measurement is not den_scope:
            raise _scope_error("Both ratio components must aggregate the same reduced population.", rule="ratio_population")
        if any(
            not component.find(exp.AggFunc) or component.find(exp.Window, exp.Select)
            for component in (numerator, denominator)
        ):
            raise _scope_error("Both ratio components must directly aggregate the reduced population.", rule="ratio_population")

        outer = self.main
        while outer is not measurement:
            outer = self._aggregate_derived_input(outer, preserve_rows=True)
        population = self._aggregate_derived_input(measurement)
        while not population.expression.args.get("group"):
            population = self._aggregate_derived_input(population, preserve_rows=True)
        if any(population.expression.args.get(name) for name in ("having", "distinct", "limit", "offset")):
            raise _scope_error("Filter the physical inputs before reducing the published ratio population.")

        groups = set(dimensions.values())
        if self._group_signatures(population) != keys | groups:
            raise _scope_error("Reduce the ratio population by exactly its declared entity keys and result dimensions.",
                               rule="ratio_population")
        if self._group_signatures(measurement) != groups:
            raise _scope_error("Aggregate the reduced population by exactly the declared result dimensions. "
                               "Reuse the committed expressions without adding casts or functions.", rule="group_dimensions")
        if any(name not in outputs or self.signature(outputs[name], self.main) != expression
               for name, expression in dimensions.items()):
            raise _scope_error("Project each contracted result dimension under its declared name and expression.")

    @staticmethod
    def _aggregate_derived_input(scope, *, preserve_rows=False):
        expression = scope.expression
        blocked = ("joins", "where", "having", "distinct", "limit", "offset")
        if (
            len(scope.selected_sources) != 1
            or any(expression.args.get(argument) for argument in blocked)
            or scope.subquery_scopes
        ):
            raise _scope_error("Use a single reduced input without joins or post-reduction filters or limits.")
        if preserve_rows and (
            expression.args.get("group") or any(item.find(exp.AggFunc, exp.Window) for item in expression.selects)
        ):
            raise _scope_error("Only row-preserving projections may wrap this grouped input.")
        (_, source), = scope.selected_sources.values()
        if not isinstance(source, Scope):
            raise _scope_error("Use the required grouped derived input for this aggregate.")
        return source

    def _group_signatures(self, scope):
        group = scope.expression.args.get("group")
        if group is None:
            return set()
        signatures = {self.signature(item, scope) for item in group.expressions}
        if len(signatures) != len(group.expressions) or any(
            value for key, value in group.args.items() if key != "expressions"
        ):
            raise _scope_error("Result groups require distinct expressions in a plain GROUP BY.")
        return signatures

    def _numeric_expression(self, scope, expression):
        scope, value = self.expand(scope, expression)
        casted = False
        while (
            isinstance(value, exp.Cast) and value.to.this.name == "DECIMAL"
            and not value.to.expressions
        ):
            casted = True
            scope, value = self.expand(scope, value.this)
        return scope, value, casted


def _canonical_ast(value):
    if isinstance(value, exp.Paren):
        return _canonical_ast(value.this)
    if isinstance(value, list):
        return tuple(map(_canonical_ast, value))
    if isinstance(value, exp.Expression):
        return (
            type(value).__name__,
            tuple((key, _canonical_ast(item)) for key, item in sorted(value.args.items()) if item is not None),
        )
    return value


def _diagnostic_baseline(evidence, contract, unlocked):
    baseline_sql = evidence.get("empty_main_sql")
    if not baseline_sql:
        raise _scope_error("Diagnostics require a preceding empty main result.")
    baseline = _Query(baseline_sql, unlocked)
    baseline.validate_columns_and_joins(contract)
    baseline.validate_source_reductions(contract.get("source_policies", []))
    baseline.validate_enum_literals(evidence, contract)
    baseline.validate_cohort(contract, evidence)
    baseline.validate_time_window(contract.get("time_anchor"))
    optional_bounds = baseline.validate_partition_window(evidence, contract)
    baseline.validate_metric_calculation(contract)
    baseline.validate_measure_projection(contract)
    baseline.validate_ratio(contract)
    baseline.validate_output_columns(contract)
    baseline.validate_aggregate_inputs(contract)
    return baseline, optional_bounds


def _diagnostic_variants(baseline, protected, optional_bounds):
    needs_output_shape = any(baseline.root.args.get(name) for name in ("distinct", "group", "having", "limit", "offset"))
    for scope in baseline.mandatory_scopes():
        where = scope.expression.args.get("where")
        if where is None:
            continue
        terms = _conjuncts(where.this)
        if len(terms) > 30:
            continue
        for term in terms:
            term_id = id(term)
            if term_id in optional_bounds or (protected and baseline.signature(term, scope) in protected):
                continue
            # Dropping a business date may invalidate a pruning bound supported only by that date.
            removed = {term_id}
            removed.update(bound for bound, support in optional_bounds.items() if len(support) == 1 and term_id in support)
            remainder = [other.copy() for other in terms if id(other) not in removed]
            scope.expression.set("where", exp.Where(this=exp.and_(*remainder)) if remainder else None)
            variant = baseline.root.copy()
            scope.expression.set("where", where)
            projection = exp.Literal.number(1).as_("1", quoted=True)
            if needs_output_shape:
                alias = exp.TableAlias(this=exp.to_identifier("_diagnostic", quoted=True))
                variant = exp.select(projection).from_(exp.Subquery(this=variant, alias=alias)).limit(1)
            else:
                variant.set("expressions", [projection])
                variant.set("order", None)
                variant.set("limit", exp.Limit(expression=exp.Literal.number(1)))
            yield variant, term.sql(dialect=_POSTGRES, identify=True, comments=False)


def _validate_diagnostic(query, evidence, contract, unlocked):
    baseline, optional_bounds = _diagnostic_baseline(evidence, contract, unlocked)
    protected = baseline.protect_metric_filters(contract.get("metric_filters", []))
    protected.update(baseline.validate_source_filters(_effective_source_filters(contract), evidence))
    shape = _canonical_ast(query.root)
    for variant, removed in _diagnostic_variants(baseline, protected, optional_bounds):
        if _canonical_ast(variant) == shape:
            return removed
    raise _scope_error("Diagnostics must relax exactly one business WHERE condition and return only LIMIT 1 existence.",
                       rule="diagnostic_shape")


def diagnostic_candidates(evidence):
    contract = evidence["committed_contract"]
    baseline, optional_bounds = _diagnostic_baseline(evidence, contract, _unlocked_schema(evidence))
    protected = baseline.protect_metric_filters(contract.get("metric_filters", []))
    protected.update(baseline.validate_source_filters(_effective_source_filters(contract), evidence))
    return [variant.sql(dialect=_POSTGRES, identify=True, comments=False)
            for variant, _ in islice(_diagnostic_variants(baseline, protected, optional_bounds), 4)]


def check_query(sql, evidence, intent="main"):
    contract = evidence.get("committed_contract")
    if not contract:
        raise _scope_error("Commit a business semantic contract before SQL execution.")
    if intent not in {"main", "diagnostic"}:
        raise _scope_error("Unsupported SQL execution intent.")
    unlocked = _unlocked_schema(evidence)
    query = _Query(sql, unlocked)
    query.validate_columns_and_joins(contract)
    removed_condition = None
    if intent == "main":
        query.protect_metric_filters(contract.get("metric_filters", []))
        query.validate_source_reductions(contract.get("source_policies", []))
        query.validate_enum_literals(evidence, contract)
        query.validate_cohort(contract, evidence)
        query.validate_source_filters(_effective_source_filters(contract), evidence)
        query.validate_time_window(contract.get("time_anchor"))
        query.validate_partition_window(evidence, contract)
        query.validate_metric_calculation(contract)
        query.validate_measure_projection(contract)
        query.validate_ratio(contract)
        query.validate_output_columns(contract)
        query.validate_aggregate_inputs(contract)
    else:
        removed_condition = _validate_diagnostic(query, evidence, contract, unlocked)
    return CheckedQuery(
        sql=query.root.sql(dialect=_POSTGRES, identify=True, comments=False),
        tables=query.tables,
        columns=tuple(_projection(query.main)),
        removed_condition=removed_condition,
    )
