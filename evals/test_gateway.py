import asyncio
import os
import sqlite3
import unittest
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import asyncpg

from app.core.errors import AgentError
from app.core.state import SemanticContract, initial_evidence
from app.middleware.ast_checker import (
    check_contract_expressions, check_query, check_view_definition, contract_enum_requirements,
    diagnostic_candidates, metric_expression_signature,
)
from app.middleware.pii_masker import mask_pii, model_result_summary
from app.middleware.tool_guard import authorize_contract
from app.tools.pg_executor import PostgresExecutor
from app.tools.probing import ProbeTools, scope_key
from evals.golden.cases import pairs
from evals.golden.fixture import ORDERS, REFUNDS


READERS = SimpleNamespace(user_id="reader-001", roles=("sales",), allowed_org_ids=("tenant-b", "tenant-a"),
                          locale="en-US")
JOIN_KEY = {"src_table": "sales.orders", "src_col": "customer_id", "dst_table": "crm.customers", "dst_col": "id"}


def evidence(**contract):
    return {
        "unlocked_columns": {
            "sales.orders": {"id": "PUBLIC", "customer_id": "PII", "amount": "PUBLIC",
                             "status": "PUBLIC", "ordered_at": "PUBLIC"},
            "crm.customers": {"id": "PII", "region": "PUBLIC", "email": "PII", "name": "FORBIDDEN"},
            '"Sales Operations"."Order Items"': {"Item Key": "PUBLIC"},
        },
        "committed_contract": {
            "calculation_type": "sum", "cohort_filters": [], "join_path": [],
            **contract,
        },
    }


def conditional_query_fixture():
    source, target = "telemetry.observations", "registry.attribute_history"
    key_pairs = [{"src_col": name, "dst_col": name} for name in ("component_key", "location_key")]
    edges = [{"src_table": source, "dst_table": target, **pair} for pair in key_pairs]
    rule = {
        "relation_key": "observed_attributes",
        "src_table": source, "dst_table": target, "join_type": "LEFT",
        "key_pairs": key_pairs,
        "on_predicates": [
            f"{source}.observed_on >= {target}.effective_from",
            f"{source}.observed_on < {target}.effective_until OR {target}.effective_until IS NULL",
        ],
    }
    disclosed = evidence(join_path=edges, join_rules=[rule])
    disclosed["unlocked_columns"].update({
        source: dict.fromkeys(("id", "component_key", "location_key", "observed_on", "value"), "PUBLIC"),
        target: dict.fromkeys(("component_key", "location_key", "effective_from", "effective_until",
                              "threshold", "label", "enabled", "status"), "PUBLIC"),
    })
    sql = f"""
        SELECT fact.value, attr.label
        FROM {source} AS fact
        LEFT JOIN {target} AS attr
          ON fact.component_key = attr.component_key AND fact.location_key = attr.location_key
         AND fact.observed_on >= attr.effective_from
         AND (fact.observed_on < attr.effective_until OR attr.effective_until IS NULL)
    """
    return disclosed, sql


def ratio_population_fixture(*, monthly=False):
    numerator = "COUNT(*) FILTER (WHERE COUNT(sales.orders.id) >= 2)"
    denominator = "COUNT(*)"
    dimensions = (
        [{"expression": "TO_CHAR(sales.orders.ordered_at, 'YYYY-MM')", "output_column": "month"}]
        if monthly else []
    )
    disclosed = evidence(
        calculation_type="ratio", ratio_column="rate", group_by=dimensions,
        time_anchor={"table_name": "sales.orders", "column_name": "ordered_at",
                     "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"},
        numerator={"expression": numerator, "output_column": "num"},
        denominator={"expression": denominator, "output_column": "den"},
        metric_calculation={
            "calculation_type": "ratio", "numerator": numerator, "denominator": denominator,
            "population_keys": [
                {"table_name": "sales.orders", "column_name": name} for name in ("org_id", "customer_id")
            ],
        },
    )
    disclosed["unlocked_columns"]["sales.orders"].update(org_id="PUBLIC", customer_id="PUBLIC")
    project_month = "TO_CHAR(ordered_at, 'YYYY-MM') AS period, " if monthly else ""
    month_group = ", TO_CHAR(ordered_at, 'YYYY-MM')" if monthly else ""
    month_input = "period, " if monthly else ""
    month_projection = "period AS month, " if monthly else ""
    result_group = "GROUP BY period" if monthly else ""
    sql = f"""
        WITH population AS (
            SELECT {project_month}COUNT(id) AS order_count
            FROM sales.orders WHERE ordered_at >= '2026-01-01' AND ordered_at < '2026-04-01'
            GROUP BY org_id, customer_id{month_group}
        ), shaped AS (
            SELECT {month_input}order_count FROM population
        ), measures AS (
            SELECT {month_input}COUNT(*) FILTER (WHERE order_count >= 2) AS repeat_count, COUNT(*) AS total_count
            FROM shaped {result_group}
        )
        SELECT {month_projection}repeat_count AS num, total_count AS den,
               repeat_count::numeric / NULLIF(total_count, 0) AS rate
        FROM measures
    """
    return disclosed, sql


class SqlBoundaryTests(unittest.TestCase):
    def test_invoker_view_uses_structural_allowlist_without_model_contract(self):
        check_view_definition("WITH v AS (SELECT id, lower(status) AS status FROM sales.orders) SELECT id FROM v;")
        with self.assertRaises(AgentError):
            check_view_definition("SELECT md5(status) FROM sales.orders;")

    def test_date_formatting_uses_a_bounded_constant_pattern(self):
        statement = """SELECT TO_CHAR(ordered_at, 'YYYY-MM') AS month_key, COUNT(*) AS total
            FROM sales.orders GROUP BY TO_CHAR(ordered_at, 'YYYY-MM')"""
        checked = check_query(statement, evidence())
        self.assertEqual(checked.columns, ("month_key", "total"))
        self.assertIn("'YYYY-MM'", checked.sql)
        self.assert_scope_rejected(statement.replace("'YYYY-MM'", "status"))
        self.assert_scope_rejected(statement.replace("'YYYY-MM'", "'" + "X" * 129 + "'"))

    def assert_scope_rejected(self, sql, disclosed=None, intent="main"):
        with self.assertRaises(AgentError) as raised:
            check_query(sql, evidence() if disclosed is None else disclosed, intent)
        self.assertEqual(raised.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")

    def test_known_schema_names_and_case_sensitive_identifiers(self):
        result = check_query('SELECT "Item Key" FROM "Sales Operations"."Order Items"', evidence())
        self.assertEqual(result.tables, (("Sales Operations", "Order Items"),))
        self.assertEqual(result.columns, ("Item Key",))
        self.assert_scope_rejected('SELECT "item key" FROM "Sales Operations"."Order Items"')
        self.assert_scope_rejected("SELECT id FROM orders")
        self.assert_scope_rejected("SELECT id FROM crm.orders")

    def test_rejects_write_commands_unused_write_ctes_and_batch_statements_offline(self):
        with self.assertRaises(AgentError):
            check_query("SELECT 1; SELECT 2", evidence())
        for sql in (
            "UPDATE sales.orders SET amount = 0",
            "WITH changed AS (DELETE FROM sales.orders RETURNING id) SELECT id FROM changed",
            "SELECT id FROM sales.orders FOR UPDATE",
            "SELECT id INTO archive FROM sales.orders",
            "SELECT * FROM sales.orders",
            "SELECT CAST(amount AS unregistered_type) FROM sales.orders",
            "SELECT external_supplier(amount) FROM sales.orders",
        ):
            with self.subTest(sql=sql):
                self.assert_scope_rejected(sql)

    def test_cte_columns_resolve_and_cannot_project_pii_or_forbidden_fields(self):
        rows = check_query(
            "WITH data AS (SELECT amount FROM sales.orders) SELECT SUM(data.amount) AS total FROM data",
            evidence(),
        )
        self.assertEqual(rows.columns, ("total",))
        for sql in (
            "WITH data AS (SELECT email AS contact FROM crm.customers) SELECT COUNT(contact) FROM data",
            "SELECT LOWER(email) FROM crm.customers",
            "SELECT COUNT(*) FROM crm.customers WHERE email IS NOT NULL",
            "SELECT name FROM crm.customers",
        ):
            self.assert_scope_rejected(sql)

    def test_approved_join_keys_may_be_pii_without_entering_result(self):
        disclosed = evidence(join_path=[JOIN_KEY])
        sql = """
            SELECT c.region, SUM(o.amount) AS amount
            FROM sales.orders o JOIN crm.customers c ON c.id = o.customer_id
            GROUP BY c.region ORDER BY amount DESC
        """
        self.assertEqual(check_query(sql, disclosed).columns, ("region", "amount"))
        self.assert_scope_rejected(sql, evidence())
        self.assert_scope_rejected(sql.replace("c.id = o.customer_id", "c.id = o.id"), disclosed)
        self.assert_scope_rejected(sql.replace("c.id = o.customer_id", "c.id = o.customer_id OR o.id > 0"), disclosed)

    def test_correlated_existence_query_uses_a_committed_relationship(self):
        sql = """
            SELECT c.region FROM crm.customers c
            WHERE EXISTS(SELECT 1 FROM sales.orders o WHERE o.customer_id = c.id)
        """
        self.assertEqual(check_query(sql, evidence(join_path=[JOIN_KEY])).columns, ("region",))
        self.assert_scope_rejected(sql, evidence())
        self.assert_scope_rejected(sql.replace("o.customer_id = c.id", "o.customer_id = c.id OR o.id > 0"),
                                   evidence(join_path=[JOIN_KEY]))

    def test_point_in_time_join_keeps_composite_keys_and_open_period_in_on(self):
        disclosed, sql = conditional_query_fixture()
        self.assertEqual(check_query(sql, disclosed).columns, ("value", "label"))
        check_query(sql.replace("LEFT JOIN", "LEFT OUTER JOIN") + " AND attr.enabled", disclosed)
        check_query(sql.replace("fact.observed_on < attr.effective_until OR attr.effective_until IS NULL",
                                "attr.effective_until IS NULL OR fact.observed_on < attr.effective_until"), disclosed)
        for invalid in (
            sql.replace(" AND fact.location_key = attr.location_key", ""),
            sql.replace(" OR attr.effective_until IS NULL", ""),
            sql.replace("fact.observed_on >=", "fact.observed_on >"),
            sql.replace("AND (fact.observed_on <", "WHERE (fact.observed_on <"),
            sql + " AND fact.value >= attr.threshold",
            sql.replace("LEFT JOIN", "INNER JOIN"),
            f"WITH unused AS ({sql}) SELECT COUNT(*) FROM telemetry.observations",
        ):
            self.assert_scope_rejected(invalid, disclosed)

    def test_conditional_join_left_direction_is_not_interchangeable(self):
        disclosed, sql = conditional_query_fixture()
        reversed_join = sql.replace(
            "FROM telemetry.observations AS fact\n        LEFT JOIN registry.attribute_history AS attr",
            "FROM registry.attribute_history AS attr\n        LEFT JOIN telemetry.observations AS fact",
        )
        self.assertNotEqual(sql, reversed_join)
        self.assert_scope_rejected(reversed_join, disclosed)
        disclosed["committed_contract"]["join_rules"][0]["join_type"] = "INNER"
        check_query(reversed_join.replace("LEFT JOIN", "JOIN"), disclosed)
        self.assert_scope_rejected(sql, disclosed)

    def test_conditional_rule_tracks_source_occurrences_through_cte_projections(self):
        disclosed, sql = conditional_query_fixture()
        projected = sql.replace("FROM telemetry.observations AS fact", "FROM selected AS fact")
        cte = """WITH selected AS (
            SELECT component_key, location_key, observed_on, value FROM telemetry.observations
        ) """
        check_query(cte + projected, disclosed)

        rule = disclosed["committed_contract"]["join_rules"][0]
        self_edge = {"src_table": rule["src_table"], "dst_table": rule["src_table"],
                     "src_col": "id", "dst_col": "id"}
        disclosed["committed_contract"]["join_path"].append(self_edge)
        mismatched = """WITH selected AS (
            SELECT a.component_key, a.location_key, other.observed_on, a.value
            FROM telemetry.observations a
            JOIN telemetry.observations other ON a.id = other.id
        ) """
        self.assert_scope_rejected(mismatched + projected, disclosed)

    def test_catalog_certifies_conditional_enums_without_authorizing_other_literals(self):
        disclosed, sql = conditional_query_fixture()
        target = "registry.attribute_history"
        disclosed["disclosed_schemas"] = {
            target: {"columns": [{"column_name": "status", "is_enum_like": True, "security_level": "PUBLIC"}]}
        }
        disclosed["committed_contract"]["join_rules"][0]["on_predicates"].append(f"{target}.status = 'ready'")
        required = sql + " AND attr.status = 'ready'"
        check_query(required, disclosed)
        self.assert_scope_rejected(required + " AND attr.status = 'unknown'", disclosed)
        self.assert_scope_rejected(required.replace("'ready'", "'unknown'"), disclosed)

    def test_compound_cohort_applies_to_required_input_not_an_unused_cte(self):
        disclosed = evidence(cohort_filters=["sales.orders.status = 'paid' OR sales.orders.status = 'shipped'"])
        sql = """WITH data AS (
            SELECT amount FROM sales.orders WHERE id > 0 AND (status = 'paid' OR status = 'shipped')
        ) SELECT SUM(amount) AS amount FROM data"""
        self.assertEqual(check_query(sql, disclosed).columns, ("amount",))
        self.assert_scope_rejected(sql.replace(" OR status = 'shipped'", ""), disclosed)
        self.assert_scope_rejected(sql.replace("AND (status", "OR (status"), disclosed)
        self.assert_scope_rejected(sql.replace("SUM(amount) AS amount FROM data",
                                               "SUM(amount) AS amount FROM sales.orders"), disclosed)

    def test_cohort_disjunction_reassociates_with_nulls_and_preserves_scope(self):
        paid = "sales.orders.status = 'paid'"
        positive = "sales.orders.amount > 0"
        missing = "sales.orders.amount IS NULL"
        cohort = f"({paid} OR {positive}) OR {missing}"
        disclosed = evidence(cohort_filters=[cohort])
        select = "SELECT id FROM sales.orders"
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("ATTACH DATABASE ':memory:' AS sales")
        database.execute("CREATE TABLE sales.orders (id INTEGER, amount INTEGER, status TEXT)")
        database.executemany("INSERT INTO sales.orders VALUES (?, ?, ?)", [
            (1, 0, "paid"), (2, 5, None), (3, None, "shipped"),
            (4, 0, None), (5, 0, "void"), (6, None, None),
        ])

        regrouped = f"{positive} OR ({missing} OR ({paid}))"
        for predicate in (cohort, regrouped, f"{paid} OR ({positive} OR {missing})"):
            with self.subTest(accepted=predicate):
                checked = check_query(f"{select} WHERE ({predicate}) ORDER BY id", disclosed)
                self.assertEqual(database.execute(checked.sql).fetchall(), [(1,), (2,), (3,), (6,)])

        for sql in (
            f"{select} WHERE {paid} OR {positive}",
            f"{select} WHERE {missing} OR ({positive} AND {paid})",
            f"{select} WHERE ({regrouped}) OR sales.orders.id > 0",
            f"WITH unused AS ({select} WHERE {regrouped}) {select}",
        ):
            with self.subTest(rejected=sql):
                self.assert_scope_rejected(sql, disclosed)

    def test_cohort_reassociates_and_inside_or_without_changing_metric_filters(self):
        paid = "sales.orders.status = 'paid'"
        positive = "sales.orders.amount > 0"
        valid_id = "sales.orders.id > 0"
        missing = "sales.orders.amount IS NULL"
        predicate = f"(({paid} AND {positive}) AND {valid_id}) OR {missing}"
        exact = f"SELECT id FROM sales.orders WHERE {predicate}"
        regrouped = f"SELECT id FROM sales.orders WHERE {missing} OR ({positive} AND ({valid_id} AND {paid}))"

        check_query(regrouped, evidence(cohort_filters=[predicate]))
        metric = evidence(metric_filters=[predicate])
        check_query(exact, metric)
        self.assert_scope_rejected(regrouped, metric)

    def test_cohort_branch_threshold_is_not_an_unconfirmed_global_filter(self):
        table = "sales.orders"
        amount = f"{table}.amount"
        store_floor = f"{amount} >= 150"
        web_floor = f"{amount} >= 80"
        cohort = f"({table}.status = 'store' AND {store_floor}) OR ({table}.status = 'web' AND {web_floor})"
        disclosed = evidence(cohort_filters=[cohort])
        disclosed["disclosed_schemas"] = {table: {"columns": [
            {"column_name": "amount", "security_level": "PUBLIC", "data_type": "numeric"},
            {"column_name": "status", "security_level": "PUBLIC", "data_type": "text"},
        ]}}
        select = f"SELECT SUM(amount) AS total FROM {table} WHERE ({cohort})"

        for redundant in (web_floor, f"80 <= {amount}"):
            with self.subTest(redundant=redundant):
                check_query(f"{select} AND {redundant}", disclosed)
        for stricter in (store_floor, f"150 <= {amount}", f"{amount} >= 100"):
            with self.subTest(stricter=stricter):
                self.assert_scope_rejected(f"{select} AND {stricter}", disclosed)

        disclosed["committed_contract"]["cohort_filters"].append(store_floor)
        check_query(f"{select} AND {store_floor}", disclosed)

        store_only = f"{table}.status = 'store'"
        disclosed["committed_contract"]["cohort_filters"] = [cohort, store_only]
        check_query(f"{select} AND {store_only} AND {store_floor}", disclosed)

    def test_cohort_branch_threshold_respects_the_declared_numeric_scale(self):
        table = "sales.orders"
        amount = f"{table}.amount"
        store_floor = f"{amount} >= 81"
        cohort = f"({table}.status = 'store' AND {store_floor}) OR ({table}.status = 'web' AND {amount} > 80)"
        disclosed = evidence(cohort_filters=[cohort])
        numeric = {"column_name": "amount", "security_level": "PUBLIC"}
        disclosed["disclosed_schemas"] = {table: {"columns": [
            numeric, {"column_name": "status", "security_level": "PUBLIC", "data_type": "text"},
        ]}}
        select = f"SELECT SUM(amount) AS total FROM {table} WHERE ({cohort}) AND {store_floor}"
        for data_type in ("integer", "numeric(12,0)"):
            with self.subTest(data_type=data_type):
                numeric["data_type"] = data_type
                check_query(select, disclosed)
        numeric["data_type"] = "numeric(12,2)"
        self.assert_scope_rejected(select, disclosed)

    def test_cohort_guard_preserves_legitimate_boolean_and_function_conditions(self):
        table = "sales.orders"
        amount = f"{table}.amount"
        flag = f"{table}.eligible"
        disclosed = evidence()
        disclosed["unlocked_columns"][table]["eligible"] = "PUBLIC"
        disclosed["disclosed_schemas"] = {table: {"columns": [
            {"column_name": "amount", "security_level": "PUBLIC", "data_type": "numeric"},
            {"column_name": "eligible", "security_level": "PUBLIC", "data_type": "boolean"},
            {"column_name": "status", "security_level": "PUBLIC", "data_type": "text"},
        ]}}
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("ATTACH DATABASE ':memory:' AS sales")
        database.execute("CREATE TABLE sales.orders (id INTEGER, status TEXT, amount NUMERIC, eligible BOOLEAN)")
        database.executemany("INSERT INTO sales.orders VALUES (?, ?, ?, ?)", [
            (1, "store", 200, True), (2, "web", 90, True), (3, "web", 12, None), (4, "store", None, False),
        ])
        for cohort, redundant in (
            (f"({table}.status = 'store' AND {flag} = TRUE) OR ({table}.status = 'web' AND {flag} IS TRUE)",
             f"{flag} IS TRUE"),
            (f"({table}.status = 'store' AND {amount} >= 80) OR "
             f"({table}.status = 'web' AND ABS({amount} - 100) <= 10)", f"{amount} >= 80"),
        ):
            with self.subTest(redundant=redundant):
                disclosed["committed_contract"]["cohort_filters"] = [cohort]
                statement = f"SELECT id FROM {table} WHERE ({cohort})"
                baseline = check_query(f"{statement} ORDER BY id", disclosed)
                equivalent = check_query(f"{statement} AND {redundant} ORDER BY id", disclosed)
                self.assertEqual(database.execute(baseline.sql).fetchall(), [(1,), (2,)])
                self.assertEqual(database.execute(equivalent.sql).fetchall(), [(1,), (2,)])

    def test_auxiliary_source_filters_stay_inside_the_contributing_left_join_input(self):
        source = "billing.adjustments"
        key = {"src_table": source, "src_col": "order_id", "dst_table": "sales.orders", "dst_col": "id"}
        filters = [
            {"table_name": source, "predicate": f"{source}.status = 'approved'"},
            {"table_name": source, "predicate": f"{source}.recorded_on < DATE '2026-04-01'"},
        ]
        disclosed = evidence(join_path=[key], source_filters=filters)
        disclosed["unlocked_columns"][source] = dict.fromkeys(("order_id", "status", "recorded_on", "amount"), "PUBLIC")
        disclosed["disclosed_schemas"] = {
            source: {"columns": [{"column_name": "status", "is_enum_like": True, "security_level": "PUBLIC"}]},
        }
        requirements = contract_enum_requirements(disclosed, disclosed["committed_contract"])
        self.assertEqual(requirements, {(source, "status"): {"approved"}})
        disclosed["probed_values"] = {source: {"status": {"values": ["approved"]}}}
        cte = """
            SELECT order_id, SUM(amount) AS adjustment
            FROM billing.adjustments
            WHERE status = 'approved' AND recorded_on < DATE '2026-04-01'
            GROUP BY order_id
        """
        outer = """
            SELECT SUM(o.amount - COALESCE(a.adjustment, 0)) AS net_amount
            FROM sales.orders o LEFT JOIN aggregated a ON a.order_id = o.id
        """
        check_contract_expressions(disclosed, disclosed["committed_contract"])
        self.assertEqual(check_query(f"WITH aggregated AS ({cte}) {outer}", disclosed).columns, ("net_amount",))

        unfiltered = cte.replace("WHERE status = 'approved' AND recorded_on < DATE '2026-04-01'", "")
        wrong_scope = unfiltered.replace("SELECT order_id,", "SELECT order_id, status, recorded_on,").replace(
            "GROUP BY order_id", "GROUP BY order_id, status, recorded_on"
        )
        outside = "WHERE a.status = 'approved' AND a.recorded_on < DATE '2026-04-01'"
        for invalid in (
            f"WITH unused AS ({cte}), aggregated AS ({unfiltered}) {outer}",
            f"WITH aggregated AS ({wrong_scope}) {outer} {outside}",
            f"WITH aggregated AS ({cte}), other AS ({unfiltered}) {outer} LEFT JOIN other b ON b.order_id = o.id",
        ):
            self.assert_scope_rejected(invalid, disclosed)

        disclosed["committed_contract"]["source_filters"] = [
            {"table_name": source, "predicate": "sales.orders.status = 'approved'"}
        ]
        with self.assertRaises(AgentError):
            check_contract_expressions(disclosed, disclosed["committed_contract"])

    def test_source_filter_feedback_distinguishes_cross_input_and_undisclosed_fields(self):
        orders, credits = "sales.orders", "sales.credits"
        key = {"src_table": credits, "src_col": "order_id", "dst_table": orders, "dst_col": "id"}
        disclosed = initial_evidence()
        disclosed["unlocked_columns"] = {
            orders: {"id": "PUBLIC", "amount": "PUBLIC", "private_note": "PII"},
            credits: dict.fromkeys(("order_id", "amount", "status", "recorded_on"), "PUBLIC"),
        }
        disclosed["join_paths"] = [{"path_id": "credits", "edges": [key]}]
        cutoff = f"{credits}.recorded_on < '2026-04-01'"
        total = f"COALESCE(SUM({credits}.amount), 0) = {orders}.amount"
        source = {"table_name": credits, "predicate": f"{credits}.status = 'posted' AND {cutoff}"}
        declaration = {
            "metric_ref": None, "calculation_type": "count", "grain": "order", "time_anchor": None,
            "point_in_time_rule": None, "join_path": [key], "cohort_filters": [total],
            "numerator": {"expression": f"COUNT({orders}.id)", "output_column": "matched_orders"},
            "source_filters": [source],
        }

        for predicate, hint in (
            (total, "Move cross-input comparisons to cohort_filters"),
            (f"{credits}.derived_total = 100", "Use an unambiguous disclosed physical column"),
            (f"{orders}.private_note IS NOT NULL", "Use an unambiguous disclosed physical column"),
        ):
            with self.subTest(predicate=predicate):
                proposed = SemanticContract.model_validate({
                    **declaration, "cohort_filters": [], "source_filters": [source, {**source, "predicate": predicate}],
                })
                with self.assertRaisesRegex(AgentError, hint) as rejected:
                    authorize_contract(disclosed, proposed)
                self.assertEqual(rejected.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")

        disclosed["committed_contract"] = authorize_contract(disclosed, SemanticContract.model_validate(declaration))
        sql = f"""
            WITH applied AS (
                SELECT order_id, SUM(amount) AS adjustment FROM {credits}
                WHERE status = 'posted' AND recorded_on < '2026-04-01' GROUP BY order_id
            )
            SELECT COUNT(o.id) AS matched_orders FROM {orders} AS o
            LEFT JOIN applied AS c ON c.order_id = o.id WHERE COALESCE(c.adjustment, 0) = o.amount
        """
        checked = check_query(sql, disclosed)
        self.assertEqual(checked.columns, ("matched_orders",))
        with sqlite3.connect(":memory:") as database:
            database.executescript("""
                ATTACH DATABASE ':memory:' AS sales;
                CREATE TABLE sales.orders (id integer, amount integer);
                CREATE TABLE sales.credits (order_id integer, amount integer, status text, recorded_on text);
                INSERT INTO sales.orders VALUES (1, 100), (2, 90), (3, 20);
                INSERT INTO sales.credits VALUES
                    (1, 60, 'posted', '2026-03-01'), (1, 40, 'posted', '2026-03-15'),
                    (2, 80, 'posted', '2026-03-01'), (2, 10, 'pending', '2026-03-15'),
                    (3, 20, 'posted', '2026-04-01');
            """)
            self.assertEqual(database.execute(checked.sql).fetchall(), [(1,)])

    def test_source_filter_normalizes_iso_literals_only_for_disclosed_date_columns(self):
        cutoff = "sales.orders.ordered_at < '2026-04-01'"
        typed = "sales.orders.ordered_at < DATE '2026-04-01'"
        policy = {"table_name": "sales.orders", "predicate": cutoff}
        disclosed = evidence(cohort_filters=["sales.orders.id > 50"], source_filters=[policy])
        column = {"column_name": "ordered_at", "data_type": "date", "security_level": "PUBLIC"}
        disclosed["disclosed_schemas"] = {"sales.orders": {"columns": [column]}}
        query = "SELECT id FROM sales.orders WHERE {} AND id > 50"
        for accepted in (cutoff, typed, typed.replace("DATE '2026-04-01'", "CAST('2026-04-01' AS DATE)")):
            self.assertEqual(check_query(query.format(accepted), disclosed).columns, ("id",))
        for rejected in (
            typed.replace("04-01", "04-02"),
            typed.replace("< DATE '2026-04-01'", "<= DATE '2026-03-31'"),
            typed.replace("DATE '2026-04-01'", "TIMESTAMP '2026-04-01'"),
            cutoff.replace("sales.orders.ordered_at", "CAST(sales.orders.ordered_at AS DATE)"),
        ):
            with self.subTest(rejected=rejected):
                self.assert_scope_rejected(query.format(rejected), disclosed)

        disclosed["empty_main_sql"] = check_query(query.format(typed), disclosed).sql
        [probe] = diagnostic_candidates(disclosed)
        self.assertIn("2026-04-01", probe)
        self.assertNotIn("50", probe)
        check_query(probe, disclosed, "diagnostic")
        self.assert_scope_rejected("SELECT 1 FROM sales.orders WHERE id > 50 LIMIT 1", disclosed, "diagnostic")

        policy["predicate"] = typed
        self.assertEqual(check_query(query.format(cutoff), disclosed).columns, ("id",))
        for column_type in ("timestamp without time zone", "timestamp with time zone", None):
            column["data_type"] = column_type
            self.assert_scope_rejected(query.format(cutoff), disclosed)
            check_query(query.format(typed), disclosed)

        column["data_type"] = "date"
        field = "sales.orders.ordered_at"
        bound = "DATE '2026-04-01'"
        for declared in (f"{field} = {bound}", f"{bound} = {field}"):
            policy["predicate"] = declared
            for actual in (f"{field} = {bound}", f"{bound} = {field}", f"'2026-04-01' = {field}"):
                with self.subTest(declared=declared, actual=actual):
                    disclosed["empty_main_sql"] = check_query(query.format(actual), disclosed).sql
                    [safe_probe] = diagnostic_candidates(disclosed)
                    self.assertIn("2026-04-01", safe_probe)
                    check_query(safe_probe, disclosed, "diagnostic")

    def test_diagnostics_preserve_source_filters_in_the_primary_scope(self):
        disclosed = evidence(source_filters=[
            {"table_name": "sales.orders", "predicate": "sales.orders.status = 'paid'"},
        ])
        sql = "SELECT id FROM sales.orders WHERE status = 'paid' AND amount > 10"
        disclosed["empty_main_sql"] = check_query(sql, disclosed).sql
        check_query("SELECT 1 FROM sales.orders WHERE status = 'paid' LIMIT 1", disclosed, "diagnostic")
        self.assert_scope_rejected("SELECT 1 FROM sales.orders WHERE amount > 10 LIMIT 1", disclosed, "diagnostic")

    def test_reduced_source_join_type_is_enforced_when_declared(self):
        events, adjustments = "analytics.events", "analytics.adjustments"
        join = {"src_table": events, "src_col": "id", "dst_table": adjustments, "dst_col": "event_id"}
        policy = {"table_name": adjustments, "aggregate_by": ["event_id"], "required_filters": []}
        disclosed = evidence(join_path=[join], source_policies=[policy])
        disclosed["unlocked_columns"].update({events: {"id": "PUBLIC"},
                                               adjustments: {"event_id": "PUBLIC", "amount": "PUBLIC"}})
        sql = f"""WITH reduced AS (
            SELECT event_id, SUM(amount) AS total FROM {adjustments} GROUP BY event_id
        ) SELECT e.id, COALESCE(r.total, 0) AS amount FROM {events} e
          LEFT JOIN reduced r ON r.event_id = e.id"""
        inner = sql.replace("LEFT JOIN", "JOIN")
        filtered = sql + " WHERE r.total IS NOT NULL"
        direct_projection = sql.replace("COALESCE(r.total, 0)", "r.total")
        wrapped = f"""WITH joined AS ({direct_projection}),
            projected AS (SELECT id, amount AS subtotal FROM joined)
            SELECT id, subtotal FROM projected"""
        check_query(sql, disclosed)
        check_query(inner, disclosed)
        check_query(filtered, disclosed)
        check_query(sql + " WHERE r.total > 0", disclosed)
        check_query(wrapped + " WHERE subtotal IS NOT NULL", disclosed)

        policy["join_type"] = "INNER"
        check_query(inner, disclosed)
        check_query(inner.replace("JOIN", "INNER JOIN"), disclosed)
        self.assert_scope_rejected(sql, disclosed)

        policy["join_type"] = "LEFT"
        self.assert_scope_rejected(inner, disclosed)
        self.assert_scope_rejected(filtered, disclosed)
        self.assert_scope_rejected(sql + " WHERE NOT (r.total IS NULL)", disclosed)
        self.assert_scope_rejected(sql + " WHERE e.id > 0 AND (r.total IS NOT NULL OR r.event_id IS NOT NULL)",
                                   disclosed)
        for predicate in ("r.total > 0", "0 < r.total", "r.total >= 0 OR r.event_id < 100"):
            with self.subTest(predicate=predicate):
                self.assert_scope_rejected(sql + f" WHERE {predicate}", disclosed)
        for predicate in ("subtotal > 0", "subtotal IS NOT NULL"):
            with self.subTest(outer=predicate):
                self.assert_scope_rejected(wrapped + f" WHERE {predicate}", disclosed)
        check_query(wrapped + " WHERE subtotal IS NULL OR subtotal > 0", disclosed)
        check_query(wrapped + " WHERE subtotal IS DISTINCT FROM 0", disclosed)

        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("ATTACH DATABASE ':memory:' AS analytics")
        database.execute(f"CREATE TABLE {events} (id INTEGER)")
        database.execute(f"CREATE TABLE {adjustments} (event_id INTEGER, amount INTEGER)")
        database.execute(f"INSERT INTO {events} VALUES (1), (2)")
        database.execute(f"INSERT INTO {adjustments} VALUES (1, 4), (1, 6)")
        for predicate, expected in (
            ("", [(1, 10), (2, 0)]),
            (" WHERE r.total IS NOT NULL OR e.id > 0", [(1, 10), (2, 0)]),
            (" WHERE r.total > 0 OR e.id > 0", [(1, 10), (2, 0)]),
            (" WHERE r.total IS NULL", [(2, 0)]),
            (" WHERE NOT (r.total IS NOT NULL)", [(2, 0)]),
            (" WHERE COALESCE(r.total, 0) = 0", [(2, 0)]),
        ):
            with self.subTest(predicate=predicate):
                checked = check_query(sql + predicate + " ORDER BY e.id", disclosed)
                self.assertEqual(database.execute(checked.sql).fetchall(), expected)

        policy["join_type"] = "INNER"
        checked = check_query(inner + " ORDER BY e.id", disclosed)
        self.assertEqual(database.execute(checked.sql).fetchall(), [(1, 10)])

    def test_catalog_reduction_blocks_golden_fanout_before_joining(self):
        orders, refunds = "eda_gold.orders", "eda_gold.refunds"
        keys = ["org_id", "order_id"]
        edges = [{"src_table": refunds, "src_col": name, "dst_table": orders, "dst_col": name} for name in keys]
        approved = f"{refunds}.refund_status = 'approved'"
        paid = f"{orders}.order_status = 'paid'"
        cutoff = {"table_name": refunds, "predicate": f"{refunds}.refund_date < '2026-04-01'"}
        disclosed = evidence(
            join_path=edges, source_filters=[cutoff],
            source_policies=[{"table_name": refunds, "required_filters": [approved], "aggregate_by": keys}],
            cohort_filters=[paid], metric_filters=[paid],
        )
        disclosed["unlocked_columns"] = {
            orders: dict.fromkeys((*keys, "gross_amount", "payment_date", "order_status"), "PUBLIC"),
            refunds: dict.fromkeys((*keys, "refund_amount", "refund_date", "refund_status"), "PUBLIC"),
        }
        disclosed["disclosed_schemas"] = {
            refunds: {"columns": [{"column_name": "refund_status", "is_enum_like": True, "security_level": "PUBLIC"}]},
        }
        declaration = disclosed["committed_contract"]
        check_contract_expressions(disclosed, declaration)
        self.assertEqual(contract_enum_requirements(disclosed, declaration), {(refunds, "refund_status"): {"approved"}})
        source = """
            SELECT org_id, order_id, SUM(refund_amount) AS refund_amount
            FROM eda_gold.refunds
            WHERE refund_status = 'approved' AND refund_date < '2026-04-01'
            GROUP BY org_id, order_id
        """
        main = """
            SELECT SUM(o.gross_amount - COALESCE(r.refund_amount, 0)) AS net_amount
            FROM eda_gold.orders AS o LEFT JOIN reduced AS r
            ON r.org_id = o.org_id AND r.order_id = o.order_id
            WHERE o.order_status = 'paid' AND o.payment_date >= '2026-01-01' AND o.payment_date < '2026-04-01'
        """
        grouped = f"WITH reduced AS ({source}) {main}"
        raw = main.replace("JOIN reduced AS r", "JOIN eda_gold.refunds AS r").replace(
            "WHERE o.order_status", "AND r.refund_status = 'approved' AND r.refund_date < '2026-04-01' WHERE o.order_status"
        )
        unguarded = {**disclosed, "committed_contract": {**declaration, "source_policies": [], "source_filters": []}}
        unguarded["probed_values"] = {refunds: {"refund_status": {"values": ["approved"]}}}
        checked_raw = check_query(raw, unguarded)
        checked_grouped = check_query(grouped, disclosed)
        inline = main.replace("JOIN reduced AS r", f"JOIN ({source}) AS r")
        self.assertEqual(check_query(inline, disclosed).columns, ("net_amount",))

        with sqlite3.connect(":memory:") as database:
            database.execute("ATTACH DATABASE ':memory:' AS eda_gold")
            database.execute("CREATE TABLE eda_gold.orders (org_id TEXT, order_id TEXT, gross_amount NUMERIC, "
                             "payment_date TEXT, order_status TEXT)")
            database.execute("CREATE TABLE eda_gold.refunds (org_id TEXT, order_id TEXT, refund_amount NUMERIC, "
                             "refund_date TEXT, refund_status TEXT)")
            database.executemany(
                "INSERT INTO eda_gold.orders VALUES (?, ?, ?, ?, ?)",
                [(row[0], row[1], str(row[7]), row[5].isoformat() if row[5] else None, row[8])
                 for row in ORDERS if row[0] == "north"],
            )
            database.executemany(
                "INSERT INTO eda_gold.refunds VALUES (?, ?, ?, ?, ?)",
                [(row[0], row[2], str(row[4]), row[3].isoformat(), row[5]) for row in REFUNDS if row[0] == "north"],
            )
            oracle = next(case.rows[0][0] for case in pairs() if case.case_id == "refund.net_q1.en")
            self.assertEqual(database.execute(checked_grouped.sql).fetchone(), (oracle,))
            self.assertEqual(database.execute(checked_raw.sql).fetchone(), (1085,))

        for invalid in (
            raw,
            f"WITH unused AS ({source}) {raw}",
            grouped.replace("GROUP BY org_id, order_id", "GROUP BY org_id, order_id, refund_status"),
            grouped.replace("refund_status = 'approved' AND ", ""),
            f"WITH base AS ({source}), reduced AS (SELECT org_id, order_id, refund_amount FROM base) {main}",
        ):
            self.assert_scope_rejected(invalid, disclosed)

        incomplete = {**disclosed, "committed_contract": {**declaration, "join_path": edges[1:]}}
        self.assert_scope_rejected(grouped.replace("r.org_id = o.org_id AND ", ""), incomplete)

    def test_unobserved_enum_literals_are_rejected_in_projection_and_filters(self):
        disclosed = evidence()
        disclosed["disclosed_schemas"] = {
            "sales.orders": {"columns": [{"column_name": "status", "is_enum_like": True, "security_level": "PUBLIC"}]}
        }
        sql = "SELECT COUNT(*) FROM sales.orders WHERE status IN ('paid', 'shipped')"
        self.assert_scope_rejected(sql, disclosed)
        disclosed["probed_values"] = {"sales.orders": {"status": {"values": ["paid", "shipped"]}}}
        check_query(sql, disclosed)
        self.assert_scope_rejected(sql.replace("shipped", "unknown"), disclosed)
        self.assert_scope_rejected("SELECT CASE WHEN status = 'unknown' THEN id END FROM sales.orders", disclosed)
        self.assert_scope_rejected("SELECT CASE status WHEN 'unknown' THEN id END FROM sales.orders", disclosed)
        self.assert_scope_rejected("SELECT id FROM sales.orders WHERE status = 'unknown'::text", disclosed)
        self.assert_scope_rejected("SELECT id FROM sales.orders WHERE LOWER(status) = 'paid'", disclosed)
        self.assertEqual(contract_enum_requirements(disclosed, {
            "cohort_filters": ["status = 'paid'::text OR status IN ('shipped')"],
        }), {("sales.orders", "status"): {"paid", "shipped"}})

    def test_ratio_requires_both_bound_projections_and_fractional_safe_division(self):
        disclosed = evidence(
            calculation_type="ratio", ratio_column="rate",
            numerator={"expression": "SUM(sales.orders.amount)", "output_column": "num"},
            denominator={"expression": "COUNT(*)", "output_column": "den"},
        )
        sql = """WITH metric AS (
            SELECT SUM(amount) AS num, COUNT(*) AS den FROM sales.orders
        ) SELECT num, den, num::numeric / NULLIF(den, 0) AS rate FROM metric"""
        self.assertEqual(check_query(sql, disclosed).columns, ("num", "den", "rate"))
        for broken in (
            sql.replace("num::numeric", "num"),
            sql.replace("NULLIF(den, 0)", "NULLIF(den, 1)"),
            sql.replace("NULLIF(den, 0)", "NULLIF(num, 0)"),
            sql.replace("SUM(amount) AS num", "AVG(amount) AS num"),
            sql.replace("SELECT num, den, num::numeric", "SELECT den, num::numeric"),
        ):
            self.assert_scope_rejected(broken, disclosed)

    def test_nested_measure_contract_compares_original_field_lineage(self):
        disclosed = evidence(calculation_type="ratio", ratio_column="rate",
            numerator={"expression": "COUNT(*) FILTER (WHERE COUNT(sales.orders.id) >= 2)", "output_column": "num"},
            denominator={"expression": "COUNT(*)", "output_column": "den"})
        statement = """WITH per_region AS (
            SELECT ordered_at, COUNT(id) AS group_count FROM sales.orders GROUP BY ordered_at
        ), measure AS (
            SELECT COUNT(*) FILTER (WHERE group_count >= 2) AS num, COUNT(*) AS den FROM per_region
        ) SELECT num, den, num::numeric / NULLIF(den, 0) AS rate FROM measure"""
        check_contract_expressions(disclosed, disclosed["committed_contract"])
        self.assertEqual(check_query(statement, disclosed).columns, ("num", "den", "rate"))
        self.assert_scope_rejected(statement.replace("COUNT(id)", "COUNT(*)"), disclosed)
        disclosed["committed_contract"]["numerator"]["expression"] = "COUNT(*) FILTER (WHERE group_count >= 2)"
        with self.assertRaisesRegex(AgentError, "CTE-derived"):
            check_contract_expressions(disclosed, disclosed["committed_contract"])

    def test_ratio_projection_exposes_only_components_and_declared_dimensions(self):
        for monthly in (False, True):
            disclosed, sql = ratio_population_fixture(monthly=monthly)
            expected = ("month", "num", "den", "rate") if monthly else ("num", "den", "rate")
            disclosed["committed_contract"]["output_columns"] = list(expected)
            with self.subTest(monthly=monthly):
                self.assertEqual(check_query(sql, disclosed).columns, expected)
                self.assert_scope_rejected(sql.replace("AS rate", "AS rate, total_count AS auxiliary"), disclosed)

    def test_published_measure_signature_resolves_physical_fields_and_restricts_catalog_expressions(self):
        disclosed = evidence()
        self.assertEqual(
            metric_expression_signature(disclosed, 'SUM("sales"."orders"."amount")', require_qualified=True),
            metric_expression_signature(disclosed, "sum(amount)"),
        )
        for invalid in ("sum(amount)", "COUNT(crm.customers.email)", "1 = 1", "TRUE",
                        "'fixed text'", "SUM((SELECT 1))"):
            with self.subTest(expression=invalid), self.assertRaises(AgentError):
                metric_expression_signature(disclosed, invalid, require_qualified=True)

    def test_published_scalar_is_verified_against_its_output_through_ctes(self):
        disclosed = evidence(
            numerator={"expression": "SUM(amount)", "output_column": "total"},
            metric_calculation={"calculation_type": "sum", "numerator": "SUM(sales.orders.amount)", "denominator": None},
        )
        sql = """WITH items AS (SELECT amount FROM sales.orders),
          measure AS (SELECT SUM(amount) AS subtotal FROM items)
          SELECT subtotal AS total FROM measure"""
        self.assertEqual(check_query(sql, disclosed).columns, ("total",))
        self.assert_scope_rejected(sql.replace("SUM(amount)", "COUNT(amount)"), disclosed)
        self.assert_scope_rejected(sql.replace("subtotal AS total", "subtotal AS another_value"), disclosed)
        declaration = disclosed["committed_contract"]
        declaration["numerator"]["expression"] = "COUNT(amount)"
        self.assert_scope_rejected(sql.replace("SUM(amount)", "COUNT(amount)"), disclosed)

    def test_aggregates_reject_row_limits_in_their_inputs(self):
        source = "WITH input AS (SELECT id, amount, ordered_at FROM sales.orders {cutoff})"
        bounds = "ordered_at >= DATE '2026-01-01' AND ordered_at < DATE '2026-04-01'"
        for kind, aggregate in (("sum", "SUM"), ("average", "AVG"), ("count", "COUNT")):
            formula = f"{aggregate}(sales.orders.amount)"
            disclosed = evidence(
                calculation_type=kind,
                numerator={"expression": formula, "output_column": "value"},
                metric_calculation={"calculation_type": kind, "numerator": formula},
                time_anchor={"table_name": "sales.orders", "column_name": "ordered_at",
                             "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"},
            )
            select = f" SELECT {aggregate}(amount) AS value FROM input WHERE {bounds}"
            self.assertEqual(check_query(source.format(cutoff="") + select, disclosed).columns, ("value",))
            for cutoff in ("LIMIT 2", "OFFSET 1", "FETCH FIRST 2 ROWS ONLY"):
                with self.subTest(kind=kind, cutoff=cutoff):
                    ordered = source.format(cutoff=f"ORDER BY ordered_at DESC {cutoff}")
                    self.assert_scope_rejected(ordered + select, disclosed)
            dropped = source.format(cutoff=f"WHERE {bounds} ORDER BY ordered_at DESC LIMIT 2")
            with self.subTest(kind=kind, cutoff="within dates"):
                self.assert_scope_rejected(dropped + select, disclosed)

        for monthly in (False, True):
            disclosed, sql = ratio_population_fixture(monthly=monthly)
            limited = sql.replace("FROM sales.orders", "FROM recent").replace(
                "WITH population", "WITH recent AS (SELECT id, org_id, customer_id, ordered_at FROM sales.orders "
                                   "ORDER BY ordered_at DESC LIMIT 2), population",
            )
            with self.subTest(monthly=monthly):
                check_query(sql, disclosed)
                self.assert_scope_rejected(limited, disclosed)

    def test_aggregate_accepts_an_explicit_ranked_cohort(self):
        expression = "ROW_NUMBER() OVER (ORDER BY sales.orders.amount DESC, sales.orders.id)"
        disclosed = evidence(
            numerator={"expression": "SUM(sales.orders.amount)", "output_column": "total"},
            cohort_filters=[f"{expression} <= 2"],
        )
        query = """WITH ranked AS (
            SELECT amount, ROW_NUMBER() OVER (ORDER BY amount DESC, id) AS position FROM sales.orders
        ) SELECT SUM(amount) AS total FROM ranked WHERE position <= 2"""
        self.assertEqual(check_query(query, disclosed).columns, ("total",))
        self.assert_scope_rejected(query.replace("position <= 2", "position <= 3"), disclosed)
        with_detail_limit = "WITH recent AS (SELECT id FROM sales.orders ORDER BY id LIMIT 2) SELECT id FROM recent"
        self.assertEqual(check_query(with_detail_limit, evidence()).columns, ("id",))

    def test_ad_hoc_measure_must_match_the_committed_projection(self):
        disclosed = evidence(
            calculation_type="average",
            numerator={"expression": "AVG(sales.orders.amount)", "output_column": "average_amount"},
            cohort_filters=["sales.orders.amount > 10"],
        )
        sql = """WITH measures AS (
            SELECT AVG(o.amount) AS measured FROM sales.orders o WHERE o.amount > 10
        ) SELECT measured AS average_amount FROM measures"""
        self.assertEqual(check_query(sql, disclosed).columns, ("average_amount",))
        for invalid in (
            sql.replace("AVG(", "SUM("),
            sql.replace("AVG(o.amount)", "AVG(o.id)"),
            sql.replace("AS average_amount", "AS other_amount"),
        ):
            with self.subTest(sql=invalid):
                self.assert_scope_rejected(invalid, disclosed)

        disclosed["empty_main_sql"] = check_query(sql, disclosed).sql
        diagnostic, = diagnostic_candidates(disclosed)
        self.assertEqual(check_query(diagnostic, disclosed, "diagnostic").columns, ("1",))
        disclosed["empty_main_sql"] = disclosed["empty_main_sql"].replace("AVG(", "SUM(")
        self.assert_scope_rejected(diagnostic, disclosed, "diagnostic")

    def test_aggregate_projection_refuses_undeclared_outputs(self):
        for published in (False, True):
            disclosed = evidence(
                numerator={"expression": "SUM(sales.orders.amount)", "output_column": "total"},
                output_columns=["total"],
            )
            if published:
                disclosed["committed_contract"]["metric_calculation"] = {
                    "calculation_type": "sum", "numerator": "SUM(sales.orders.amount)",
                }
            sql = "WITH m AS (SELECT SUM(amount) AS total, COUNT(id) AS ct FROM sales.orders) SELECT total FROM m"
            with self.subTest(published=published):
                self.assertEqual(check_query(sql, disclosed).columns, ("total",))
                self.assert_scope_rejected(sql.replace("SELECT total FROM m", "SELECT total, ct FROM m"), disclosed)

        detail = "SELECT id, amount FROM sales.orders"
        self.assertEqual(check_query(detail, evidence()).columns, ("id", "amount"))

    def test_projection_contract_is_pinned_for_new_queries_and_preserves_older_checkpoints(self):
        disclosed = initial_evidence()
        disclosed["unlocked_columns"]["sales.orders"] = {"amount": "PUBLIC"}
        request = {
            "metric_ref": None, "grain": "scope", "calculation_type": "sum",
            "numerator": {"expression": "SUM(sales.orders.amount)", "output_column": "total"},
            "time_anchor": None, "point_in_time_rule": None, "join_path": [], "cohort_filters": [],
        }
        model = SemanticContract.model_validate(request)
        secured = authorize_contract(disclosed, model)
        self.assertEqual(secured["output_columns"], ["total"])
        locked = {**disclosed, "committed_contract": secured}
        self.assertEqual(authorize_contract(locked, model), secured)

        old = {key: value for key, value in secured.items() if key != "output_columns"}
        locked["committed_contract"] = old
        self.assertEqual(authorize_contract(locked, model), old)
        sql = "SELECT SUM(amount) AS total, COUNT(*) AS incidental FROM sales.orders"
        self.assertEqual(check_query(sql, locked).columns, ("total", "incidental"))
        self.assert_scope_rejected(sql, {**locked, "committed_contract": secured})

        ratio = SemanticContract.model_validate({
            **request, "calculation_type": "ratio", "ratio_column": "rate",
            "denominator": {"expression": "COUNT(*)", "output_column": "count"},
        })
        self.assertNotIn("output_columns", authorize_contract(disclosed, ratio))

    def test_explicit_ratio_total_rejects_auxiliary_columns_and_hidden_grouping(self):
        disclosed = initial_evidence()
        disclosed["unlocked_columns"]["sales.orders"] = {"amount": "PUBLIC", "status": "PUBLIC"}
        request = {
            "metric_ref": None, "grain": "whole requested scope", "calculation_type": "ratio",
            "numerator": {"expression": "SUM(sales.orders.amount)", "output_column": "num"},
            "denominator": {"expression": "COUNT(*)", "output_column": "den"}, "ratio_column": "rate",
            "time_anchor": None, "point_in_time_rule": None, "join_path": [], "cohort_filters": [],
        }
        explicit = SemanticContract.model_validate({**request, "group_by": []})
        secured = authorize_contract(disclosed, explicit)
        self.assertEqual(secured["output_columns"], ["num", "den", "rate"])
        total_evidence = {**disclosed, "committed_contract": secured}
        self.assertEqual(authorize_contract(total_evidence, explicit), secured)

        base = ("WITH measures AS (SELECT SUM(amount) AS num, COUNT(*) AS den, MAX(amount) AS hint "
                "FROM sales.orders) SELECT num, den, num::numeric / NULLIF(den, 0) AS rate FROM measures")
        self.assertEqual(check_query(base, total_evidence).columns, ("num", "den", "rate"))
        extra = base.replace("AS rate FROM", "AS rate, hint FROM")
        by_status = base.replace("FROM sales.orders)", "FROM sales.orders GROUP BY status)")
        for sql, rule in ((extra, "result_projection"), (by_status, "group_dimensions")):
            with self.subTest(rule=rule), self.assertRaises(AgentError) as rejected:
                check_query(sql, total_evidence)
            self.assertEqual(rejected.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
            self.assertEqual(rejected.exception.details["validation_rule"], rule)

        previous = authorize_contract(disclosed, SemanticContract.model_validate(request))
        legacy_evidence = {**disclosed, "committed_contract": previous}
        self.assertEqual(authorize_contract(legacy_evidence, explicit), previous)
        self.assertEqual(check_query(extra, legacy_evidence).columns, ("num", "den", "rate", "hint"))
        self.assertEqual(check_query(by_status, legacy_evidence).columns, ("num", "den", "rate"))

    def test_catalog_ratio_cannot_change_a_component_even_when_the_ratio_is_well_formed(self):
        disclosed = evidence(
            calculation_type="ratio", ratio_column="rate",
            numerator={"expression": "SUM(amount)", "output_column": "num"},
            denominator={"expression": "COUNT(*)", "output_column": "den"},
            metric_calculation={"calculation_type": "ratio", "numerator": "SUM(sales.orders.amount)",
                                "denominator": "COUNT(*)"},
        )
        sql = """WITH measure AS (
            SELECT SUM(amount) AS num, COUNT(*) AS den FROM sales.orders
        ) SELECT num, den, num::numeric / NULLIF(den, 0) AS rate FROM measure"""
        check_query(sql, disclosed)
        self.assert_scope_rejected(sql.replace("NULLIF(den, 0)", "NULLIF(den, 1)"), disclosed)
        disclosed["committed_contract"]["numerator"]["expression"] = "COUNT(amount)"
        self.assert_scope_rejected(sql.replace("SUM(amount)", "COUNT(amount)"), disclosed)

    def test_published_population_accepts_exact_monthly_and_scalar_groups_including_zero_and_empty(self):
        grouped, grouped_sql = ratio_population_fixture(monthly=True)
        scalar, scalar_sql = ratio_population_fixture()
        check_contract_expressions(grouped, grouped["committed_contract"])
        check_contract_expressions(scalar, scalar["committed_contract"])
        checked_grouped = check_query(grouped_sql, grouped)
        checked_scalar = check_query(scalar_sql, scalar)
        self.assertEqual(checked_grouped.columns, ("month", "num", "den", "rate"))
        self.assertEqual(checked_scalar.columns, ("num", "den", "rate"))

        with sqlite3.connect(":memory:") as database:
            database.execute("ATTACH DATABASE ':memory:' AS sales")
            database.execute("CREATE TABLE sales.orders (id INTEGER, org_id TEXT, customer_id TEXT, ordered_at TEXT)")
            database.create_function("TO_CHAR", 2, lambda value, pattern: value[:7])
            self.assertEqual(database.execute(checked_scalar.sql).fetchall(), [(0, 0, None)])
            self.assertEqual(database.execute(checked_grouped.sql).fetchall(), [])
            database.executemany("INSERT INTO sales.orders VALUES (?, ?, ?, ?)", [
                (1, "one", "a", "2026-02-10"), (2, "two", "a", "2026-02-12"),
            ])
            self.assertEqual(database.execute(checked_grouped.sql).fetchall(), [("2026-02", 0, 2, 0)])

    def test_published_population_rejects_changed_keys_and_dimensions_or_post_reduction_filters(self):
        disclosed, sql = ratio_population_fixture(monthly=True)
        for invalid in (
            sql.replace("GROUP BY org_id, customer_id", "GROUP BY org_id"),
            sql.replace("GROUP BY org_id, customer_id", "GROUP BY org_id, customer_id, id"),
            sql.replace("GROUP BY period", "GROUP BY period, order_count"),
            sql.replace("period AS month", "period AS report_period"),
            sql.replace("FROM shaped GROUP BY period", "FROM shaped WHERE order_count >= 2 GROUP BY period"),
            sql.replace("FROM population", "FROM population WHERE order_count >= 2"),
            sql.replace(
                "GROUP BY org_id, customer_id, TO_CHAR(ordered_at, 'YYYY-MM')",
                "GROUP BY org_id, customer_id, TO_CHAR(ordered_at, 'YYYY-MM') HAVING COUNT(id) >= 2",
            ),
            sql + " WHERE total_count > 0",
        ):
            self.assert_scope_rejected(invalid, disclosed)

    def test_published_population_rejects_detail_aggregation_even_with_matching_measure_formulas(self):
        disclosed, _ = ratio_population_fixture()
        expression = "COUNT(*) FILTER (WHERE sales.orders.amount > 0)"
        contract = disclosed["committed_contract"]
        contract["numerator"]["expression"] = expression
        contract["metric_calculation"]["numerator"] = expression
        sql = """
            SELECT COUNT(*) FILTER (WHERE amount > 0) AS num, COUNT(*) AS den,
                   (COUNT(*) FILTER (WHERE amount > 0))::numeric / NULLIF(COUNT(*), 0) AS rate
            FROM sales.orders WHERE ordered_at >= '2026-01-01' AND ordered_at < '2026-04-01'
        """
        previous = {**contract, "metric_calculation": {**contract["metric_calculation"], "population_keys": []}}
        check_query(sql, {**disclosed, "committed_contract": previous})
        self.assert_scope_rejected(sql, disclosed)

    def test_published_population_rejects_separate_measure_scopes_and_outer_fanout(self):
        disclosed, _ = ratio_population_fixture()
        contract = disclosed["committed_contract"]
        contract["group_by"] = [{"expression": "sales.orders.org_id", "output_column": "unit"}]
        contract["join_path"] = [{
            "src_table": "sales.orders", "src_col": "org_id", "dst_table": "sales.orders", "dst_col": "org_id",
        }]
        population = """WITH population AS (
            SELECT org_id, COUNT(id) AS order_count FROM sales.orders
            WHERE ordered_at >= '2026-01-01' AND ordered_at < '2026-04-01'
            GROUP BY org_id, customer_id
        ) """
        separate = population + """, a AS (
            SELECT org_id, COUNT(*) FILTER (WHERE order_count >= 2) AS num FROM population GROUP BY org_id
        ), b AS (
            SELECT org_id, COUNT(*) AS den FROM population GROUP BY org_id
        )
        SELECT a.org_id AS unit, a.num, b.den, a.num::numeric / NULLIF(b.den, 0) AS rate
        FROM a JOIN b ON a.org_id = b.org_id
        """
        fanout = population + """, a AS (
            SELECT org_id, COUNT(*) FILTER (WHERE order_count >= 2) AS num, COUNT(*) AS den
            FROM population GROUP BY org_id
        )
        SELECT a.org_id AS unit, a.num, a.den, a.num::numeric / NULLIF(a.den, 0) AS rate
        FROM a JOIN population b ON a.org_id = b.org_id
        """
        for invalid in (separate, fanout):
            previous_contract = {**contract, "group_by": [], "metric_calculation": {
                **contract["metric_calculation"], "population_keys": [],
            }}
            check_query(invalid, {**disclosed, "committed_contract": previous_contract})
            self.assert_scope_rejected(invalid, disclosed)

    def test_published_population_contract_accepts_only_public_keys_and_unique_nonaggregate_dimensions(self):
        disclosed, _ = ratio_population_fixture(monthly=True)
        contract = disclosed["committed_contract"]
        valid_dimensions = contract["group_by"]
        for dimensional_filter in (
            [{"expression": "SUM(sales.orders.amount)", "output_column": "d"}],
            [{"expression": "ROW_NUMBER() OVER (ORDER BY sales.orders.amount)", "output_column": "d"}],
            [{"expression": "sales.orders.buyer_id", "output_column": "d"}],
            [*valid_dimensions, {**valid_dimensions[0], "output_column": "same_month"}],
            [{**valid_dimensions[0], "output_column": "num"}],
        ):
            with self.subTest(dimensional_filter=dimensional_filter), self.assertRaises(AgentError):
                check_contract_expressions(disclosed, {**contract, "group_by": dimensional_filter})
        definition = contract["metric_calculation"]
        invalid_key = {"table_name": "sales.orders", "column_name": "buyer_id"}
        with self.assertRaises(AgentError):
            check_contract_expressions(disclosed, {
                **contract, "metric_calculation": {**definition, "population_keys": [invalid_key]},
            })

    def test_grouped_measure_binds_final_projection_and_measurement_scope(self):
        month = "TO_CHAR(sales.orders.ordered_at, 'YYYY-MM')"
        status = "sales.orders.status"
        amount = "sales.orders.amount"
        measure = f"SUM({amount})"
        disclosed = evidence(
            group_by=[{"expression": month, "output_column": "month"},
                      {"expression": status, "output_column": "status"}],
            numerator={"expression": measure, "output_column": "total"},
            cohort_filters=[f"{amount} > 10"],
            metric_filters=[f"{status} <> 'void'"],
        )
        prefix = f"SELECT {month} AS month, {status}, {measure} AS total FROM sales.orders "
        where = f"WHERE {amount} > 10 AND {status} <> 'void' "
        for group in (f"{month}, {status}", "month, status", "1, 2"):
            sql = f"{prefix}{where} GROUP BY {group}"
            self.assertEqual(check_query(sql, disclosed).columns, ("month", "status", "total"))
        wrapped = f"WITH sums AS ({sql}) SELECT month, status, total FROM sums"
        self.assertEqual(check_query(wrapped, disclosed).columns, ("month", "status", "total"))

        recast = f"TO_CHAR(CAST(sales.orders.ordered_at AS timestamp), 'YYYY-MM')"
        with self.assertRaises(AgentError) as rejected:
            check_query(f"{prefix}{where} GROUP BY {recast}, {status}", disclosed)
        self.assertEqual(rejected.exception.details["validation_rule"], "group_dimensions")
        self.assertIn("Keep its casts and functions", rejected.exception.message)

        for invalid in (
            f"{prefix}{where} GROUP BY month, status, id",
            f"{prefix}{where} GROUP BY month",
            f"{prefix}{where} GROUP BY ROLLUP (month, status)",
            sql.replace("'YYYY-MM'", "'YYYY'"),
            sql.replace(" AS month", " AS day"),
            sql.replace("SUM(", "AVG("),
            sql + " HAVING COUNT(*) < 0",
            sql + " LIMIT 0",
            sql + " OFFSET 30",
            wrapped.replace(f"({sql})", f"({sql} HAVING COUNT(*) < 0)"),
            wrapped + " WHERE total > 0",
            wrapped.replace("SELECT month, status, total FROM sums", "SELECT month, total FROM sums"),
        ):
            with self.subTest(sql=invalid):
                self.assert_scope_rejected(invalid, disclosed)

        disclosed["empty_main_sql"] = check_query(sql, disclosed).sql
        variants = diagnostic_candidates(disclosed)
        self.assertEqual(len(variants), 1)
        self.assertTrue(variants[0].endswith("LIMIT 1"))
        self.assertIn("'void'", variants[0])
        check_query(variants[0], disclosed, "diagnostic")
        for invalid_baseline in (sql.replace("'YYYY-MM'", "'YYYY'"), sql + " LIMIT 0"):
            disclosed["empty_main_sql"] = invalid_baseline
            self.assert_scope_rejected(variants[0], disclosed, "diagnostic")
        del disclosed["committed_contract"]["group_by"]
        self.assertEqual(check_query(sql + " ORDER BY total DESC LIMIT 1", disclosed).columns,
                         ("month", "status", "total"))

    def test_grouped_measure_dimensions_require_distinct_public_expressions(self):
        total = {"expression": "SUM(sales.orders.amount)", "output_column": "total"}
        for expression in ("sales.orders.customer_id", "sales.orders.unknown", "status",
                           "SUM(sales.orders.amount)", "2026"):
            disclosed = evidence(numerator=total, group_by=[{"expression": expression, "output_column": "bucket"}])
            with self.subTest(expression=expression), self.assertRaises(AgentError):
                check_contract_expressions(disclosed, disclosed["committed_contract"])

    def test_published_metric_diagnostic_requires_valid_original_measure_but_no_measure_projection(self):
        disclosed = evidence(
            numerator={"expression": "SUM(amount)", "output_column": "total"},
            metric_calculation={"calculation_type": "sum", "numerator": "SUM(sales.orders.amount)", "denominator": None},
        )
        main = "SELECT SUM(amount) AS total FROM sales.orders WHERE amount > 10 AND status = 'paid'"
        disclosed["empty_main_sql"] = check_query(main, disclosed).sql
        diagnostic = "SELECT 1 FROM sales.orders WHERE status = 'paid' LIMIT 1"
        check_query(diagnostic, disclosed, "diagnostic")
        disclosed["empty_main_sql"] = main.replace("SUM(amount)", "COUNT(amount)")
        self.assert_scope_rejected(diagnostic, disclosed, "diagnostic")

    def test_business_date_bounds_cannot_move_to_a_partition_field(self):
        disclosed = evidence(time_anchor={"table_name": "sales.orders", "column_name": "ordered_at",
                                          "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"})
        disclosed["unlocked_columns"]["sales.orders"]["created_at"] = "PUBLIC"
        sql = """WITH selected AS (
            SELECT amount FROM sales.orders
            WHERE ordered_at >= DATE '2026-01-01' AND ordered_at < '2026-04-01'
        ) SELECT SUM(amount) AS total FROM selected"""
        check_contract_expressions(disclosed, disclosed["committed_contract"])
        self.assertEqual(check_query(sql, disclosed).columns, ("total",))
        self.assert_scope_rejected(sql.replace("ordered_at", "created_at"), disclosed)
        self.assert_scope_rejected(sql.replace("< '2026-04-01'", "<= '2026-04-01'"), disclosed)
        self.assert_scope_rejected(sql.replace("AND ordered_at <", "AND ordered_at >= '2026-03-01' AND ordered_at <"), disclosed)

    def test_partition_pruning_uses_the_published_window_on_the_same_input(self):
        time_anchor = {"table_name": "sales.orders", "column_name": "ordered_at",
                       "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"}
        disclosed = evidence(time_anchor=time_anchor, metric_partition_offsets={"min_days": -7, "max_days": 2})
        disclosed["unlocked_columns"]["sales.orders"]["created_at"] = "PUBLIC"
        disclosed["disclosed_schemas"] = {"sales.orders": {"time_partition_col": "created_at", "columns": [
            {"column_name": name, "data_type": "date"} for name in ("ordered_at", "created_at")
        ]}}
        main = """
            WITH source AS (
                SELECT amount, ordered_at AS event_date, created_at AS partition_date, created_at + 0 AS shifted
                FROM sales.orders
            )
            SELECT SUM(amount) AS total FROM source
            WHERE event_date >= DATE '2026-01-01' AND event_date < '2026-04-01'
        """
        lower = " AND DATE '2025-12-24' < partition_date"
        upper = " AND partition_date <= '2026-04-02'"
        self.assertEqual(check_query(main + lower + upper, disclosed).columns, ("total",))
        for restriction in (
            "partition_date >= '2025-12-26'", "partition_date < '2026-04-02'", "partition_date IS NOT NULL",
            "shifted >= '2025-12-25'", "(partition_date >= '2025-12-25' OR partition_date IS NULL)",
        ):
            with self.subTest(restriction=restriction):
                self.assert_scope_rejected(f"{main} AND {restriction}", disclosed)
        self.assert_scope_rejected(main.replace("FROM sales.orders", "FROM sales.orders WHERE created_at >= '2025-12-25'"),
                                   disclosed)
        del disclosed["committed_contract"]["metric_partition_offsets"]
        check_query(main, disclosed)
        self.assert_scope_rejected(main + lower, disclosed)
        disclosed["committed_contract"]["cohort_filters"] = ["sales.orders.created_at >= '2026-01-01'"]
        check_query(main + " AND partition_date >= '2026-01-01'", disclosed)
        disclosed["committed_contract"].update(cohort_filters=[], join_path=[JOIN_KEY])
        joined = """
            SELECT SUM(o.amount) AS total FROM sales.orders AS o
            JOIN crm.customers AS c ON o.customer_id = c.id
            WHERE o.ordered_at >= DATE '2026-01-01' AND o.ordered_at < '2026-04-01'
        """
        check_query(joined, disclosed)
        self.assert_scope_rejected(joined.replace("c.id", "c.id AND o.created_at >= DATE '2026-01-01'"), disclosed)

    def test_diagnostic_relaxes_event_bounds_without_spending_probes_on_partition_pruning(self):
        table = "sales.orders"
        disclosed = evidence(
            time_anchor={"table_name": table, "column_name": "ordered_at",
                         "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"},
            metric_partition_offsets={"min_days": -7, "max_days": 2},
            cohort_filters=[f"{table}.amount > 10", f"{table}.id < 100"],
        )
        disclosed["unlocked_columns"][table]["created_at"] = "PUBLIC"
        disclosed["disclosed_schemas"] = {table: {"time_partition_col": "created_at", "columns": [
            {"column_name": name, "data_type": "date", "security_level": "PUBLIC"}
            for name in ("ordered_at", "created_at")
        ]}}
        inputs = f"""WITH dated AS (
            SELECT id, amount, ordered_at AS event_date, created_at AS partition_date FROM {table}
        )"""
        conditions = {
            "partition_start": "DATE '2025-12-24' < partition_date",
            "partition_end": "partition_date <= '2026-04-02'",
            "event_start": "event_date >= DATE '2026-01-01'",
            "event_end": "event_date < '2026-04-01'",
            "amount": "amount > 10",
            "id": "id < 100",
        }

        def where_without(*omitted):
            return " AND ".join(condition for key, condition in conditions.items() if key not in omitted)

        def probe_without(*omitted):
            return f"{inputs} SELECT 1 FROM dated WHERE {where_without(*omitted)} LIMIT 1"

        main = f"{inputs} SELECT id FROM dated WHERE {where_without()}"
        disclosed["empty_main_sql"] = check_query(main, disclosed).sql
        generated = [check_query(sql, disclosed, "diagnostic") for sql in diagnostic_candidates(disclosed)]
        self.assertEqual(len(generated), 4)
        with self.subTest(generated=True):
            self.assertTrue(all('"partition_date"' not in probe.removed_condition for probe in generated))
        for marker, omitted in (
            ("2026-01-01", ("event_start", "partition_start")),
            ("2026-04-01", ("event_end", "partition_end")),
            ('"amount"', ("amount",)),
            ('"id"', ("id",)),
        ):
            with self.subTest(omitted=omitted):
                probe = check_query(probe_without(*omitted), disclosed, "diagnostic")
                self.assertEqual(probe.columns, ("1",))
                self.assertIn(marker, probe.removed_condition)
                self.assertIn(probe, generated)
        for omitted in (
            ("partition_start",),
            ("event_start",),
            ("event_start", "partition_start", "partition_end"),
            ("event_start", "partition_start", "amount"),
        ):
            with self.subTest(rejected=omitted):
                self.assert_scope_rejected(probe_without(*omitted), disclosed, "diagnostic")

        conditions["duplicate_start"] = "DATE '2026-01-01' <= event_date"
        duplicate_main = f"{inputs} SELECT id FROM dated WHERE {where_without()}"
        disclosed["empty_main_sql"] = check_query(duplicate_main, disclosed).sql
        retained = check_query(probe_without("event_start"), disclosed, "diagnostic")
        self.assertIn("2025-12-24", retained.sql)
        self.assert_scope_rejected(probe_without("event_start", "partition_start"), disclosed, "diagnostic")

    def test_diagnostic_keeps_a_declared_partition_condition_when_relaxing_an_event_bound(self):
        table = "sales.orders"
        start = "ordered_at >= '2026-01-01'"
        end = "ordered_at < '2026-04-01'"
        partition_start = "created_at >= '2025-12-25'"
        partition_end = "created_at < '2026-04-03'"
        main = f"SELECT id FROM {table} WHERE {partition_start} AND {partition_end} AND {start} AND {end}"

        def probe(*conditions):
            return f"SELECT 1 FROM {table} WHERE {' AND '.join(conditions)} LIMIT 1"

        for policy in ("cohort_filters", "source_filters"):
            with self.subTest(policy=policy):
                declared = f"{table}.{partition_start}"
                filters = {policy: [declared] if policy == "cohort_filters" else [
                    {"table_name": table, "predicate": declared},
                ]}
                disclosed = evidence(
                    time_anchor={"table_name": table, "column_name": "ordered_at",
                                 "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"},
                    metric_partition_offsets={"min_days": -7, "max_days": 2}, **filters,
                )
                disclosed["unlocked_columns"][table]["created_at"] = "PUBLIC"
                disclosed["disclosed_schemas"] = {table: {"time_partition_col": "created_at", "columns": [
                    {"column_name": name, "data_type": "date", "security_level": "PUBLIC"}
                    for name in ("ordered_at", "created_at")
                ]}}
                disclosed["empty_main_sql"] = check_query(main, disclosed).sql
                relax_start = check_query(probe(partition_start, partition_end, end), disclosed, "diagnostic")
                self.assertIn('"ordered_at"', relax_start.removed_condition)
                self.assertIn(relax_start.sql, diagnostic_candidates(disclosed))
                self.assert_scope_rejected(probe(partition_end, end), disclosed, "diagnostic")
                relax_partition = probe(partition_end, start, end)
                if policy == "cohort_filters":
                    checked = check_query(relax_partition, disclosed, "diagnostic")
                    self.assertIn('"created_at"', checked.removed_condition)
                else:
                    self.assert_scope_rejected(relax_partition, disclosed, "diagnostic")

    def test_diagnostic_can_relax_exactly_one_predicate_and_reveals_only_existence(self):
        disclosed = evidence(cohort_filters=["amount > 10", "status = 'paid'"])
        main = "SELECT id FROM sales.orders WHERE amount > 10 AND status = 'paid' ORDER BY id"
        probe = "SELECT 1 FROM sales.orders WHERE amount > 10 LIMIT 1"
        self.assert_scope_rejected(probe, disclosed, "diagnostic")
        disclosed["empty_main_sql"] = check_query(main, disclosed).sql
        result = check_query(probe, disclosed, "diagnostic")
        self.assertEqual(result.removed_condition, '"orders"."status" = \'paid\'')
        for invalid in (
            probe.replace("SELECT 1", "SELECT id"),
            probe.replace("LIMIT 1", "LIMIT 3"),
            probe.replace(" WHERE amount > 10", ""),
            probe.replace("amount > 10", "amount > 2"),
        ):
            self.assert_scope_rejected(invalid, disclosed, "diagnostic")

    def test_diagnostics_use_the_same_cohort_validation_for_empty_main_results(self):
        source = "sales.orders.id > 0"
        metric = "sales.orders.status <> 'void'"
        queued = "sales.orders.status = 'queued'"
        positive = "sales.orders.amount > 5"
        missing = "sales.orders.amount IS NULL"
        upper_bound = "sales.orders.amount < 100"
        declared = f"({queued} OR {positive}) OR {missing}"
        regrouped = f"{positive} OR ({missing} OR {queued})"
        disclosed = evidence(
            cohort_filters=[declared, upper_bound], metric_filters=[metric],
            source_filters=[{"table_name": "sales.orders", "predicate": source}],
        )
        filters = f"{source} AND {metric} AND ({regrouped}) AND {upper_bound}"
        main = check_query(f"SELECT id FROM sales.orders WHERE {filters}", disclosed)
        disclosed["empty_main_sql"] = main.sql

        probes = [check_query(sql, disclosed, "diagnostic") for sql in diagnostic_candidates(disclosed)]
        self.assertEqual([probe.columns for probe in probes], [("1",), ("1",)])
        self.assertIn(" OR ", probes[0].removed_condition)
        self.assertEqual(probes[1].removed_condition, '"orders"."amount" < 100')

        for conditions in (
            f"{metric} AND ({regrouped}) AND {upper_bound}",
            f"{source} AND ({regrouped}) AND {upper_bound}",
            f"{source} AND {metric}",
            f"{source} AND {metric} AND ({queued} OR {positive}) AND {upper_bound}",
            f"{source} AND {metric} AND ({declared})",
        ):
            sql = f"SELECT 1 FROM sales.orders WHERE {conditions} LIMIT 1"
            with self.subTest(sql=sql):
                self.assert_scope_rejected(sql, disclosed, "diagnostic")


class MockConnection:
    def __init__(self, *, plan=None, rls=True, owner=False):
        self.commands = []
        self.plan = plan or {"Node Type": "Seq Scan", "Total Cost": 50, "Plan Rows": 30,
                             "Schema": "sales", "Relation Name": "orders"}
        self.rls = rls
        self.owner = owner

    @asynccontextmanager
    async def transaction(self, *, readonly):
        self.commands.append(("transaction", readonly))
        yield

    async def execute(self, text, *args):
        self.commands.append((text.strip(), args))

    async def fetchval(self, text):
        self.commands.append((text.strip(), ()))
        if text.startswith("EXPLAIN"):
            return [{"Plan": self.plan}]
        return True

    async def fetch(self, text, *args):
        self.commands.append((text.strip(), args))
        if "WITH RECURSIVE" in text:
            return [{"schema_name": "sales", "relation_name": "orders", "relkind": "r",
                     "rls_configured": self.rls, "rls_active": self.rls, "options": [],
                     "is_owner": self.owner, "estimated_rows": 500}]
        return [("2026-11-26", "13812341234")]

    async def prepare(self, sql, *, name):
        self.commands.append((sql, name))
        return self

    def get_attributes(self):
        return [SimpleNamespace(name="id", type=SimpleNamespace(name="int4"))]

    async def cursor(self, *, prefetch):
        for index in range(10):
            yield (index,)


class MockPool:
    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def acquire(self):
        yield self.connection


class MockCatalog:
    def __init__(self, value):
        self.value = value
        self.query = None
        self.bindings = None

    @asynccontextmanager
    async def connect(self):
        yield self

    async def execute(self, query, bindings):
        self.query, self.bindings = str(query), bindings
        return self

    def scalar_one_or_none(self):
        return self.value


class PostgresBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_unexpected_diagnostic_failure_stops_parallel_probe(self):
        executor = PostgresExecutor(MockPool(MockConnection()), "agent_reader")
        sibling_started = asyncio.Event()
        sibling_stopped = asyncio.Event()
        release = asyncio.Event()

        async def execute(identity, current_evidence, candidate, intent):
            if candidate == "failing probe":
                await sibling_started.wait()
                raise RuntimeError("fixture diagnostic failure")
            sibling_started.set()
            try:
                await release.wait()
            finally:
                sibling_stopped.set()

        try:
            with (patch("app.tools.pg_executor.diagnostic_candidates", return_value=["failing probe", "other probe"]),
                  patch.object(executor, "execute", execute)):
                with self.assertRaises(ExceptionGroup) as raised:
                    await asyncio.wait_for(executor.diagnose(READERS, evidence()), timeout=1)
            self.assertIsInstance(raised.exception.exceptions[0], RuntimeError)
            self.assertTrue(sibling_stopped.is_set())
        finally:
            release.set()

    async def test_read_scope_is_bound_before_explain_and_extra_row_is_discarded(self):
        db = MockConnection()
        executor = PostgresExecutor(MockPool(db), "agent_reader", max_rows=2)
        result = await executor.execute(READERS, evidence(), "SELECT id FROM sales.orders")
        self.assertEqual(result["rows"], [[0], [1]])
        self.assertEqual(result["row_count"], 2)
        self.assertTrue(result["is_truncated"])
        self.assertEqual(db.commands[0], ("transaction", True))
        self.assertIn("'app.allowed_org_ids'", db.commands[1][0])
        self.assertIn("set_config('TimeZone', $5, true)", db.commands[1][0])
        self.assertEqual(db.commands[1][1][-3:], ("reader-001", '["tenant-a","tenant-b"]', "UTC"))
        self.assertEqual(result["business_timezone"], "UTC")
        self.assertEqual(db.commands[2][0], 'SET LOCAL ROLE "agent_reader"')
        self.assertTrue(any(command[0].endswith("IN ACCESS SHARE MODE") for command in db.commands))
        self.assertTrue(db.commands[-1][0].endswith("LIMIT 3"))
        self.assertNotIn("preview", model_result_summary(result))
        self.assertEqual(model_result_summary(result, strict=False)["preview"], [[0], [1]])

    async def test_database_rejected_reporting_timezone_stops_before_role_switch(self):
        db = MockConnection()

        async def reject_context(sql, *args):
            self.assertIn("set_config('TimeZone', $5, true)", sql)
            self.assertEqual(args[-1], "Asia/Shanghai")
            raise asyncpg.InvalidParameterValueError("fixture time zone disagreement")

        db.execute = reject_context
        executor = PostgresExecutor(MockPool(db), "agent_reader")
        actor = SimpleNamespace(**vars(READERS), timezone="Asia/Shanghai")
        with self.assertRaises(AgentError) as raised:
            await executor.execute(actor, evidence(), "SELECT id FROM sales.orders")
        self.assertEqual(raised.exception.code, "TIMEZONE_UNAVAILABLE")
        self.assertEqual(db.commands, [("transaction", True)])

    async def test_rls_is_fail_closed_for_missing_policy_or_owner(self):
        for db in (MockConnection(rls=False), MockConnection(owner=True)):
            executor = PostgresExecutor(MockPool(db), "agent_reader")
            with self.assertRaises(AgentError) as raised:
                await executor.execute(READERS, evidence(), "SELECT id FROM sales.orders")
            self.assertEqual(raised.exception.code, "RLS_UNAVAILABLE")
            self.assertFalse(any(command[0].startswith("EXPLAIN") for command in db.commands))

    async def test_opaque_view_dependencies_stop_before_definition_and_plan(self):
        db = MockConnection()

        async def fetch(sql, *args):
            self.assertIn("WITH RECURSIVE", sql)
            return [{"schema_name": "sales", "relation_name": "orders", "relkind": "v",
                     "options": ["security_invoker=true"], "is_owner": False, "has_opaque_view_dependencies": True}]

        db.fetch = fetch
        executor = PostgresExecutor(MockPool(db), "agent_reader")
        with self.assertRaises(AgentError) as raised:
            await executor.execute(READERS, evidence(), "SELECT id FROM sales.orders")
        self.assertEqual(raised.exception.code, "RLS_UNAVAILABLE")
        self.assertFalse(any(command[0].startswith("EXPLAIN") for command in db.commands))

    async def test_cost_gate_catches_large_unfiltered_scans_and_loop_product(self):
        plans = [
            {"Node Type": "Seq Scan", "Total Cost": 100, "Plan Rows": 1_000_001,
             "Schema": "sales", "Relation Name": "orders"},
            {"Node Type": "Nested Loop", "Total Cost": 100, "Plan Rows": 9,
             "Plans": [{"Plan Rows": 6000}, {"Plan Rows": 2000}]},
            {"Node Type": "Sort", "Total Cost": 500_001, "Plan Rows": 9},
        ]
        for plan in plans:
            executor = PostgresExecutor(MockPool(MockConnection(plan=plan)), "agent_reader")
            with self.assertRaises(AgentError) as raised:
                await executor.execute(READERS, evidence(), "SELECT id FROM sales.orders")
            self.assertEqual(raised.exception.code, "COST_EXCEEDED")

    async def test_probes_prioritize_scoped_dictionary_and_mask_sample_pii(self):
        db = MockConnection()
        executor = PostgresExecutor(MockPool(db), "agent_reader")
        metadata = MockCatalog(["paid", "buyer@example.test"])
        tools = ProbeTools(executor, metadata)
        probe = await tools.probe_column_values(READERS, evidence(), "sales.orders", "status")
        self.assertEqual(probe, {"source": "enum_dictionary", "values": ["paid"]})
        self.assertEqual(metadata.bindings["scope_key"], scope_key(READERS))
        shanghai = SimpleNamespace(**vars(READERS), timezone="Asia/Shanghai")
        self.assertNotEqual(scope_key(READERS), scope_key(shanghai))
        self.assertEqual(db.commands, [])
        pii = await tools.probe_column_values(READERS, evidence(), "sales.orders", "customer_id")
        self.assertEqual(pii["values"], [])
        preview = await tools.preview_sample_rows(READERS, evidence(), "sales.orders", ["ordered_at", "customer_id"])
        self.assertEqual(preview["rows"], [["2026-11-26", "138****1234"]])
        self.assertEqual(mask_pii("buyer@example.test"), "[redacted]")

    async def test_unavailable_pg_stats_under_rls_falls_back_to_window_before_distinct(self):
        db = MockConnection()
        executor = PostgresExecutor(MockPool(db), "agent_reader")
        tools = ProbeTools(executor, MockCatalog(None))

        async def fetch(sql, *args):
            if "SELECT DISTINCT sampled.value" in sql:
                db.commands.append((sql, args))
                return [{"value": "paid"}]
            return await MockConnection.fetch(db, sql, *args)

        db.fetch = fetch
        observed = await tools.probe_column_values(READERS, evidence(), "sales.orders", "status")
        self.assertEqual(observed, {"source": "bounded_sample", "values": ["paid"]})
        self.assertTrue(any("LIMIT 10000" in command[0] for command in db.commands))
        self.assertFalse(any("pg_catalog.pg_stats" in command[0] for command in db.commands))


@unittest.skipUnless(os.getenv("TEST_PG_GATEWAY_DSN"), "requires a PostgreSQL test database with role creation")
class LivePostgresBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = os.environ["TEST_PG_GATEWAY_DSN"]
        admin = await asyncpg.connect(dsn)
        self.admin = admin
        self.addAsyncCleanup(admin.close)
        suffix = uuid4().hex[:12]
        schema, role = f"gateway_{suffix}", f"reader_{suffix}"
        await admin.execute(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        self.addAsyncCleanup(admin.execute, f"DROP ROLE {role}")
        await admin.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(admin.execute, f"DROP SCHEMA {schema} CASCADE")
        await admin.execute(f"""
            CREATE TABLE {schema}.orders (
                id integer PRIMARY KEY, tenant text NOT NULL, status text NOT NULL,
                placed_at date NOT NULL, phone text
            );
            INSERT INTO {schema}.orders VALUES
                (1, 'tenant-a', 'pending', '2026-01-02', '13812341234'),
                (2, 'tenant-b', 'shipped', '2026-02-03', '13987654321'),
                (3, 'tenant-a', 'pending', '2026-03-04', NULL);
            ALTER TABLE {schema}.orders ENABLE ROW LEVEL SECURITY;
            CREATE POLICY tenant_scope ON {schema}.orders TO {role}
              USING (tenant IN (
                  SELECT pg_catalog.jsonb_array_elements_text(
                      nullif(current_setting('app.allowed_org_ids', true), '')::jsonb
                  )
              ));
            CREATE VIEW {schema}.visible_orders WITH (security_invoker = true) AS
              SELECT id, status FROM {schema}.orders;
            GRANT USAGE ON SCHEMA {schema} TO {role};
            GRANT SELECT ON {schema}.orders, {schema}.visible_orders TO {role};
        """)
        self.business_dsn = os.getenv("TEST_PG_GATEWAY_PROXY_DSN", dsn)
        self.pool = await asyncpg.create_pool(self.business_dsn, min_size=1, max_size=1, statement_cache_size=0)
        self.addAsyncCleanup(self.pool.close)
        self.executor = PostgresExecutor(self.pool, role, max_rows=1)
        self.role = role
        self.schema = schema
        self.table = f"{schema}.orders"
        self.view = f"{schema}.visible_orders"
        self.disclosed = evidence()
        self.disclosed["unlocked_columns"] = {
            self.table: {"id": "PUBLIC", "status": "PUBLIC", "placed_at": "PUBLIC", "phone": "PII"},
            self.view: {"id": "PUBLIC", "status": "PUBLIC"},
        }

    async def test_real_rls_and_role_scope_survive_pool_reuse(self):
        first = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",), locale="en-US")
        second = SimpleNamespace(user_id="reader-b", roles=("sales",), allowed_org_ids=("tenant-b",), locale="en-US")
        a = await self.executor.execute(first, self.disclosed, f"SELECT id FROM {self.table} ORDER BY id")
        b = await self.executor.execute(second, self.disclosed, f"SELECT id FROM {self.view} ORDER BY id")
        self.assertEqual(a["rows"], [[1]])
        self.assertTrue(a["is_truncated"])
        self.assertEqual(b["rows"], [[2]])
        self.assertFalse(b["is_truncated"])
        probes = ProbeTools(self.executor, MockCatalog(None))
        observed = await probes.probe_column_values(second, self.disclosed, self.table, "status")
        self.assertEqual(observed, {"source": "bounded_sample", "values": ["shipped"]})
        preview = await probes.preview_sample_rows(first, self.disclosed, self.table, ["placed_at", "phone"])
        self.assertCountEqual(preview["rows"], [["2026-01-02", "138****1234"], ["2026-03-04", None]])
        async with self.pool.acquire() as connection:
            current_scope = await connection.fetchval("SELECT current_setting('app.allowed_org_ids', true)")
            self.assertIn(current_scope, (None, ""))

    async def test_real_plan_cost_rejects_before_preparing_the_business_select(self):
        identity = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",))
        sql = f"SELECT COUNT(*) AS total FROM {self.table}"
        with patch.object(asyncpg.Connection, "prepare", autospec=True, side_effect=asyncpg.Connection.prepare) as prepare:
            allowed = await self.executor.execute(identity, self.disclosed, sql)
            self.assertEqual(allowed["rows"], [[2]])
            self.assertGreater(allowed["explain_total_cost"], 0)
            prepare.assert_awaited_once()
            prepare.reset_mock()

            blocked = PostgresExecutor(self.pool, self.role, cost_limit=allowed["explain_total_cost"] / 2)
            with self.assertRaises(AgentError) as raised:
                await blocked.execute(identity, self.disclosed, sql)
            self.assertEqual(raised.exception.code, "COST_EXCEEDED")
            self.assertEqual(raised.exception.details["total_cost"], allowed["explain_total_cost"])
            prepare.assert_not_awaited()

    async def test_real_unfiltered_scan_rejects_below_the_total_cost_limit(self):
        table = f"{self.schema}.shared_samples"
        await self.admin.execute(f"""
            CREATE TABLE {table} (reading integer);
            INSERT INTO {table} SELECT generate_series(1, 128);
            ANALYZE {table};
            GRANT SELECT ON {table} TO {self.role};
        """)
        self.disclosed["unlocked_columns"][table] = {"reading": "PUBLIC"}
        identity = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",))
        shared = ((self.schema, "shared_samples"),)
        sql = f"SELECT COUNT(reading) AS total FROM {table}"
        allowed = await PostgresExecutor(self.pool, self.role, shared_tables=shared).execute(
            identity, self.disclosed, sql
        )
        self.assertEqual(allowed["rows"], [[128]])

        limit = allowed["explain_total_cost"] + 1
        blocked = PostgresExecutor(self.pool, self.role, shared_tables=shared,
                                   cost_limit=limit, large_relation_rows=64)
        with patch.object(asyncpg.Connection, "prepare", autospec=True, side_effect=asyncpg.Connection.prepare) as prepare:
            with self.assertRaises(AgentError) as raised:
                await blocked.execute(identity, self.disclosed, sql)
            self.assertEqual(raised.exception.code, "COST_EXCEEDED")
            self.assertEqual(raised.exception.details["node_type"], "Seq Scan")
            self.assertLess(raised.exception.details["total_cost"], limit)
            prepare.assert_not_awaited()

    async def test_nested_invoker_views_attest_dependencies_before_planning(self):
        schema = self.schema
        await self.admin.execute(f"""
            CREATE VIEW {schema}.normalized WITH (security_invoker = true) AS
                SELECT id, lower(status) AS status FROM {self.view};
            CREATE FUNCTION {schema}.display_label(text) RETURNS text
                LANGUAGE sql IMMUTABLE AS 'SELECT $1';
            CREATE VIEW {schema}.labeled WITH (security_invoker = true) AS
                SELECT id, {schema}.display_label(status) AS status FROM {self.view};
            CREATE VIEW {schema}.nested_label WITH (security_invoker = true) AS
                SELECT id, status FROM {schema}.labeled;
            CREATE VIEW {schema}.fingerprinted WITH (security_invoker = true) AS
                SELECT id, pg_catalog.md5(status) AS status FROM {self.view};
            GRANT SELECT ON {schema}.normalized, {schema}.labeled, {schema}.nested_label,
                {schema}.fingerprinted TO {self.role};
        """)
        names = {name: f"{schema}.{name}" for name in ("normalized", "nested_label", "fingerprinted")}
        self.disclosed["unlocked_columns"].update({name: {"id": "PUBLIC", "status": "PUBLIC"}
                                                  for name in names.values()})
        caller = SimpleNamespace(user_id="reader-b", roles=("sales",), allowed_org_ids=("tenant-b",))
        result = await self.executor.execute(caller, self.disclosed, f"SELECT id, status FROM {names['normalized']}")
        self.assertEqual(result["rows"], [[2, "shipped"]])

        with patch.object(self.executor, "preflight", wraps=self.executor.preflight) as preflight:
            for name, reason in (("nested_label", "unsupported dependencies"),
                                 ("fingerprinted", "unsupported definition")):
                with self.subTest(view=name), self.assertRaises(AgentError) as raised:
                    await self.executor.execute(caller, self.disclosed, f"SELECT id FROM {names[name]}")
                self.assertEqual(raised.exception.code, "RLS_UNAVAILABLE")
                self.assertIn(reason, raised.exception.message)
            preflight.assert_not_awaited()

    async def test_declared_left_reduction_checks_outer_where_against_postgresql(self):
        adjustments = f"{self.schema}.adjustments"
        await self.admin.execute(f"""
            CREATE TABLE {adjustments} (order_id integer, tenant text NOT NULL, amount integer);
            INSERT INTO {adjustments} VALUES (1, 'tenant-a', 4), (1, 'tenant-a', 6), (3, 'tenant-b', 99);
            ALTER TABLE {adjustments} ENABLE ROW LEVEL SECURITY;
            CREATE POLICY tenant_scope ON {adjustments} TO {self.role}
              USING (tenant IN (
                  SELECT pg_catalog.jsonb_array_elements_text(
                      nullif(current_setting('app.allowed_org_ids', true), '')::jsonb
                  )
              ));
            GRANT SELECT ON {adjustments} TO {self.role};
        """)
        caller = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",))
        self.executor.max_rows = 10
        self.disclosed["unlocked_columns"][adjustments] = {"order_id": "PUBLIC", "amount": "PUBLIC"}
        source = {"table_name": adjustments, "aggregate_by": ["order_id"], "required_filters": []}
        self.disclosed["committed_contract"].update(
            join_path=[{"src_table": self.table, "src_col": "id", "dst_table": adjustments, "dst_col": "order_id"}],
            source_policies=[source],
        )
        sql = f"""WITH reduced AS (
            SELECT order_id, SUM(amount) AS amount FROM {adjustments} GROUP BY order_id
        ), joined AS (
            SELECT o.id, r.amount AS subtotal FROM {self.table} o
            LEFT JOIN reduced r ON o.id = r.order_id
        ) SELECT id, subtotal FROM joined WHERE """
        legacy = await self.executor.execute(caller, self.disclosed, sql + "subtotal > 0 ORDER BY id")
        self.assertEqual(legacy["rows"], [[1, 10]])

        source["join_type"] = "LEFT"
        result = await self.executor.execute(caller, self.disclosed, sql + "subtotal IS NULL OR subtotal > 0 ORDER BY id")
        self.assertEqual(result["rows"], [[1, 10], [3, None]])
        with patch.object(self.executor, "preflight", wraps=self.executor.preflight) as preflight:
            with self.assertRaises(AgentError) as raised:
                await self.executor.execute(caller, self.disclosed, sql + "subtotal > 0 ORDER BY id")
            self.assertEqual(raised.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
            preflight.assert_not_awaited()

    async def test_cohort_branch_threshold_is_rejected_before_explain_against_postgresql(self):
        await self.admin.execute(f"""
            ALTER TABLE {self.table} ADD COLUMN amount integer;
            UPDATE {self.table}
            SET status = CASE id WHEN 3 THEN 'web' ELSE 'store' END,
                amount = CASE id WHEN 1 THEN 200 WHEN 3 THEN 90 ELSE 999 END;
        """)
        amount = f"{self.table}.amount"
        store_floor = f"{amount} >= 150"
        web_floor = f"{amount} >= 80"
        cohort = f"({self.table}.status = 'store' AND {store_floor}) OR ({self.table}.status = 'web' AND {web_floor})"
        measure = f"SUM({amount})"
        self.disclosed["unlocked_columns"][self.table]["amount"] = "PUBLIC"
        self.disclosed["disclosed_schemas"] = {self.table: {"columns": [
            {"column_name": "amount", "security_level": "PUBLIC", "data_type": "integer"},
            {"column_name": "status", "security_level": "PUBLIC", "data_type": "text"},
        ]}}
        contract = self.disclosed["committed_contract"]
        contract.update(numerator={"expression": measure, "output_column": "total"}, cohort_filters=[cohort])
        statement = f"SELECT {measure} AS total FROM {self.table} WHERE ({cohort})"
        caller = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",))
        for query in (statement, f"{statement} AND {web_floor}"):
            result = await self.executor.execute(caller, self.disclosed, query)
            self.assertEqual(result["rows"], [[290]])

        stricter = f"{statement} AND {store_floor}"
        with patch.object(self.executor, "preflight", wraps=self.executor.preflight) as preflight:
            with self.assertRaises(AgentError) as rejected:
                await self.executor.execute(caller, self.disclosed, stricter)
            self.assertEqual(rejected.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
            preflight.assert_not_awaited()

        contract["cohort_filters"].append(store_floor)
        approved = await self.executor.execute(caller, self.disclosed, stricter)
        self.assertEqual(approved["rows"], [[200]])

        store_only = f"{self.table}.status = 'store'"
        contract["cohort_filters"] = [cohort, store_only]
        redundant = await self.executor.execute(caller, self.disclosed, f"{stricter} AND {store_only}")
        self.assertEqual(redundant["rows"], [[200]])

    async def test_grouped_counts_and_empty_diagnostics_against_postgresql(self):
        caller = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",), locale="en-US")
        self.executor.max_rows = 10
        month = f"TO_CHAR({self.table}.placed_at, 'YYYY-MM')"
        count = f"COUNT({self.table}.id)"
        contract = self.disclosed["committed_contract"]
        contract.update(calculation_type="count", numerator={"expression": count, "output_column": "total"},
                        group_by=[{"expression": month, "output_column": "period"}])
        select = f"SELECT {month} AS period, {count} AS total FROM {self.table} "
        grouped = "GROUP BY 1 ORDER BY period"
        result = await self.executor.execute(caller, self.disclosed, select + grouped)
        self.assertEqual(result["columns"], ["period", "total"])
        self.assertEqual(result["rows"], [["2026-01", 1], ["2026-03", 1]])

        scope = f"{self.table}.status = 'pending'"
        ids = f"{self.table}.id > 10"
        contract.update(cohort_filters=[scope, ids], metric_filters=[scope])
        empty = await self.executor.execute(caller, self.disclosed, select + f"WHERE {scope} AND {ids} " + grouped)
        self.assertEqual(empty["rows"], [])
        probes, failed = await self.executor.diagnose(caller, {**self.disclosed, "empty_main_sql": empty["sql"]})
        self.assertEqual(failed, 0)
        self.assertEqual(len(probes), 1)
        self.assertTrue(probes[0]["matched"])
        self.assertIn("'pending'", probes[0]["sql"])

    async def test_real_empty_main_and_diagnostic_keep_confirmed_scope(self):
        caller = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",), locale="en-US")
        self.disclosed["committed_contract"]["cohort_filters"] = ["status = 'shipped'", "id > 0"]
        main = await self.executor.execute(
            caller, self.disclosed, f"SELECT id FROM {self.table} WHERE status = 'shipped' AND id > 0"
        )
        self.assertEqual(main["rows"], [])
        self.disclosed["empty_main_sql"] = main["sql"]
        diagnostic = await self.executor.execute(
            caller, self.disclosed, f"SELECT 1 FROM {self.table} WHERE id > 0 LIMIT 1", "diagnostic"
        )
        self.assertTrue(diagnostic["matched"])
        self.assertEqual(diagnostic["removed_condition"], '"orders"."status" = \'shipped\'')
        self.assertNotIn("rows", diagnostic)
        variants, failed = await self.executor.diagnose(caller, self.disclosed)
        self.assertEqual(failed, 0)
        self.assertEqual([variant["matched"] for variant in variants], [True, False])
        self.assertEqual(variants[0]["removed_condition"], diagnostic["removed_condition"])

    async def test_real_ratio_distinguishes_zero_from_no_valid_sample(self):
        qualified = f"{self.schema}.orders"
        self.disclosed["committed_contract"].update(
            calculation_type="ratio", ratio_column="ratio",
            numerator={"expression": f"COUNT(*) FILTER (WHERE {qualified}.status = 'shipped')",
                       "output_column": "numerator"},
            denominator={"expression": "COUNT(*)", "output_column": "denominator"},
        )
        sql = f"""
            WITH measure AS (
                SELECT COUNT(*) FILTER (WHERE status = 'shipped') AS numerator,
                       COUNT(*) AS denominator
                FROM {qualified}
            )
            SELECT numerator, denominator, numerator::numeric / NULLIF(denominator, 0) AS ratio
            FROM measure
        """
        active = SimpleNamespace(user_id="reader-a", roles=("sales",), allowed_org_ids=("tenant-a",),
                                 locale="en-US")
        no_data = SimpleNamespace(user_id="reader-empty", roles=("sales",), allowed_org_ids=(),
                                  locale="en-US")
        zero = await self.executor.execute(active, self.disclosed, sql)
        no_sample = await self.executor.execute(no_data, self.disclosed, sql)
        self.assertEqual(zero["rows"][0][:2], [0, 2])
        self.assertEqual(Decimal(zero["rows"][0][2]), Decimal(0))
        self.assertEqual(no_sample["rows"], [[0, 0, None]])


    async def test_concurrent_queries_rebind_the_scope_for_every_transaction(self):
        active = {
            "tenant-a": 2,
            "tenant-b": 1,
            "tenant-empty": 0,
        }
        sql = f"SELECT COUNT(*) AS total FROM {self.table}"
        async with asyncpg.create_pool(self.business_dsn, min_size=2, max_size=4, statement_cache_size=0) as pool:
            executor = PostgresExecutor(pool, self.role)

            async def count(tenant, index):
                identity = SimpleNamespace(user_id=f"reader-{index}", roles=("sales",),
                                           allowed_org_ids=(tenant,), locale="en-US")
                result = await executor.execute(identity, self.disclosed, sql)
                return result["rows"][0][0]

            tenants = list(active) * 10
            observed = await asyncio.gather(*(count(tenant, index) for index, tenant in enumerate(tenants)))
        self.assertEqual(observed, [active[tenant] for tenant in tenants])
