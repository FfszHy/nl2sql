"""Optional RLS checks on the golden fixture using an isolated PostgreSQL database."""

import json
import os
import unittest
import uuid
from decimal import Decimal
from pathlib import Path

import asyncpg
import httpx
from cryptography.fernet import Fernet
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy.engine import make_url

from app.admin import migrate
from app.api.runtime import Runtime
from app.audit.store import AuditStore, ResultStore
from app.core.config import Settings
from app.core.errors import AgentError
from app.core.graph import AnalyticsGraph
from app.core.grounding import metric_intent_match
from app.core.state import Identity, JoinEdge, SemanticContract, initial_evidence
from app.db.onboarding import CatalogManifest, refresh_catalog
from app.db.pg_pool import create_metadata_engine
from app.middleware.tool_guard import authorize_contract, unlock_schema
from app.tools.discovery import Catalog
from app.tools.pg_executor import PostgresExecutor
from app.tools.probing import ProbeTools
from app.tools.schema import SchemaTools
from evals.golden.cases import CASES, FEB, JAN, JUN, MAR, Q1
from evals.golden.fixture import seed
from evals.golden.run import _answers, verify_result
from evals.test_runtime import Script, events, scripted_call


_DSN = os.environ.get("EDA_TEST_POSTGRES_DSN")
_SNAPSHOT_BY_CASE = {
    "tier.at_month_end": "2026-02-28", "tier.at_quarter_end": "2026-03-31",
    "tier.q1_paying_at_quarter_end": "2026-03-31", "tier.snapshot_boundary": "2026-02-03",
}
_RATIO_PERIODS = {
    "repeat.january": JAN, "repeat.premium_january": JAN, "repeat.february": FEB,
    "repeat.march_zero": MAR, "or.repeat_march": MAR, "repeat.june_null": JUN,
}


def ratio_statement(base, *, monthly=False):
    keys = "o.org_id, o.customer_id"
    bucket = "TO_CHAR(o.payment_date, 'YYYY-MM')"
    inner_dim = f", {bucket} AS payment_month" if monthly else ""
    inner_group = f", {bucket}" if monthly else ""
    outer_dim = "payment_month, " if monthly else ""
    outer_group = " GROUP BY payment_month ORDER BY payment_month" if monthly else ""
    numerator, denominator = "COUNT(customer_id) FILTER (WHERE orders >= 2)", "COUNT(customer_id)"
    return (
        f"WITH frequency AS (SELECT {keys}{inner_dim}, COUNT(o.order_id) AS orders {base} GROUP BY {keys}{inner_group}) "
        f"SELECT {outer_dim}{numerator} AS repeat_customers, {denominator} AS paying_customers, "
        f"({numerator})::numeric / NULLIF({denominator}, 0) AS repeat_rate FROM frequency{outer_group}"
    )


def ratio_measure_bindings(numerator, denominator):
    return {
        "calculation_type": "ratio", "ratio_column": "repeat_rate",
        "numerator": {"expression": numerator, "output_column": "repeat_customers"},
        "denominator": {"expression": denominator, "output_column": "paying_customers"},
    }


def temporal_golden_plan(case, gross_metric):
    orders, versions = "eda_gold.orders", "eda_gold.customer_tiers"
    tier = "standard" if case.pair_id == "tier.standard_at_payment" else "premium"
    period = (FEB if case.pair_id in {"tier.february_payment", "tier.at_month_end"}
              else JAN if case.ratio else Q1)
    start, end = (day.isoformat() for day in period)
    date = _SNAPSHOT_BY_CASE.get(case.pair_id)
    anchor = f"DATE '{date}'" if date else "o.payment_date"
    start_bound = f"v.effective_from <= {anchor}" if date else f"{anchor} >= v.effective_from"
    base = (f"FROM {orders} o JOIN {versions} v ON o.org_id = v.org_id AND o.customer_id = v.customer_id "
            f"AND {start_bound} AND (v.effective_until IS NULL OR {anchor} < v.effective_until) "
            f"WHERE o.order_status = 'paid' AND o.payment_date >= DATE '{start}' AND o.payment_date < DATE '{end}' "
            f"AND v.tier = '{tier}'")
    bindings = {"metric_ref": None, "calculation_type": "sum", "numerator": None, "denominator": None}
    read = []
    if "gross_amount" in case.columns:
        monthly = case.columns[0] == "payment_month"
        period_column = "TO_CHAR(o.payment_date, 'YYYY-MM')"
        dimension = f"{period_column} AS payment_month, " if monthly else ""
        sql = f"SELECT {dimension}SUM(o.gross_amount) AS gross_amount {base}"
        if monthly:
            sql += f" GROUP BY {period_column} ORDER BY payment_month"
            bindings.update(
                numerator={"expression": f"SUM({orders}.gross_amount)", "output_column": "gross_amount"},
                group_by=[{"expression": f"TO_CHAR({orders}.payment_date, 'YYYY-MM')",
                           "output_column": "payment_month"}],
            )
        if metric_intent_match(case.question, gross_metric.model_dump()) is True:
            bindings.update(metric_ref={"asset_id": gross_metric.asset_id, "version": gross_metric.version},
                            numerator={"expression": gross_metric.calculation.numerator, "output_column": "gross_amount"})
            read = [scripted_call("read_knowledge_doc", asset_ids=[gross_metric.asset_id])]
    elif case.ratio:
        sql = ratio_statement(base)
        bindings.update(ratio_measure_bindings(
            f"COUNT({orders}.customer_id) FILTER (WHERE COUNT({orders}.order_id) >= 2)", f"COUNT({orders}.customer_id)",
        ))
    else:
        bindings["calculation_type"] = "count"
        sql = f"SELECT COUNT(DISTINCT o.customer_id) AS paying_customers {base}"
    contract = {
        **bindings, "grain": "payment month" if "payment_month" in case.columns else "period",
        "time_anchor": {"table_name": orders, "column_name": "payment_date", "start_date": start, "end_date_exclusive": end},
        "point_in_time_rule": "fixed report date" if date else "payment date per event",
        "join_path": [{"src_table": orders, "src_col": key, "dst_table": versions, "dst_col": key}
                      for key in ("org_id", "customer_id")],
        "cohort_filters": [f"{orders}.order_status = 'paid'", f"{versions}.tier = '{tier}'"],
    }
    discovery = [*read, scripted_call("find_join_paths", tables=[orders, versions]),
                 *(scripted_call("inspect_table_schema", table_name=table) for table in (orders, versions))]
    return discovery, contract, sql


def temporal_golden_turns(case, gross_metric):
    discovery, contract, sql = temporal_golden_plan(case, gross_metric)
    return [*discovery, scripted_call("commit_query_contract", **contract), scripted_call("execute_postgresql", sql=sql)]


def published_ratio_turns(case, metric):
    if case.pair_id == "repeat.premium_january":
        filters, contract, sql = temporal_golden_plan(case, None)
    else:
        orders = "eda_gold.orders"
        start, end = (day.isoformat() for day in _RATIO_PERIODS.get(case.pair_id, Q1))
        filters = [scripted_call("inspect_table_schema", table_name=orders)]
        base = (f"FROM {orders} o WHERE o.order_status = 'paid' "
                f"AND o.payment_date >= DATE '{start}' AND o.payment_date < DATE '{end}'")
        cohort = [f"{orders}.order_status = 'paid'"]
        if case.pair_id == "or.repeat_march":
            base += " AND ((o.channel = 'web' AND o.ship_region_id = 'east') OR (o.channel = 'store' AND o.gross_amount >= 100))"
            cohort.append(f"(({orders}.channel = 'web' AND {orders}.ship_region_id = 'east') "
                          f"OR ({orders}.channel = 'store' AND {orders}.gross_amount >= 100))")
        elif case.pair_id == "repeat.ship_west":
            base += " AND o.ship_region_id = 'west'"
            cohort.append(f"{orders}.ship_region_id = 'west'")
        monthly = "payment_month" in case.columns
        sql = ratio_statement(base, monthly=monthly)
        contract = {
            "grain": "payment month" if monthly else "period", "point_in_time_rule": None,
            "time_anchor": {"table_name": orders, "column_name": "payment_date", "start_date": start, "end_date_exclusive": end},
            "join_path": [], "cohort_filters": cohort,
        }
        if monthly:
            contract["group_by"] = [{"expression": f"TO_CHAR({orders}.payment_date, 'YYYY-MM')", "output_column": "payment_month"}]
    contract.update(ratio_measure_bindings(metric.calculation.numerator, metric.calculation.denominator),
                    metric_ref={"asset_id": metric.asset_id, "version": metric.version})
    attempts = []
    if case.case_id == "repeat.q1.en":
        wrong_grain = sql.replace("GROUP BY o.org_id, o.customer_id", "GROUP BY o.org_id, o.customer_id, o.order_id")
        attempts = [scripted_call("execute_postgresql", sql=wrong_grain)]
    return [scripted_call("read_knowledge_doc", asset_ids=[metric.asset_id]), *filters,
            scripted_call("commit_query_contract", **contract), *attempts, scripted_call("execute_postgresql", sql=sql)]


@unittest.skipUnless(_DSN, "set EDA_TEST_POSTGRES_DSN for the PostgreSQL fixture check")
class GoldenFixtureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        admin = await asyncpg.connect(_DSN)
        self.addAsyncCleanup(admin.close)
        suffix = uuid.uuid4().hex
        database, role = f"eda_golden_{suffix}", f"golden_exec_{suffix}"
        await admin.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        self.addAsyncCleanup(admin.execute, f'DROP ROLE "{role}"')
        await admin.execute(f'CREATE DATABASE "{database}"')
        self.addAsyncCleanup(admin.execute, f'DROP DATABASE "{database}" WITH (FORCE)')
        self.dsn = make_url(_DSN).set(database=database).render_as_string(hide_password=False)
        await seed(self.dsn, role)
        self.reader = await asyncpg.connect(self.dsn)
        self.addAsyncCleanup(self.reader.close)
        self.role = role

    async def rows(self, query, organizations):
        async with self.reader.transaction(readonly=True):
            await self.reader.execute(f'SET LOCAL ROLE "{self.role}"')
            await self.reader.execute(
                "SELECT set_config('app.allowed_org_ids', $1, true)",
                json.dumps(organizations),
            )
            return tuple(tuple(row) for row in await self.reader.fetch(query))

    async def test_seeded_orders_are_isolated_by_rls(self):
        query = """
            SELECT count(*), coalesce(sum(gross_amount), 0)
            FROM eda_gold.orders
            WHERE payment_date >= DATE '2026-01-01' AND payment_date < DATE '2026-04-01'
              AND order_status = 'paid'
        """
        self.assertEqual(await self.rows(query, ["north"]), ((11, Decimal("1125.00")),))
        self.assertEqual(await self.rows(query, ["south"]), ((1, Decimal("9999.00")),))
        self.assertEqual(await self.rows(query, []), ((0, Decimal("0")),))

    async def test_independent_oracle_matches_postgresql_business_queries(self):
        paid = """
            WITH paid AS (
                SELECT * FROM eda_gold.orders
                WHERE payment_date >= DATE '2026-01-01'
                  AND payment_date < DATE '2026-04-01' AND order_status = 'paid'
            )
        """
        expect = {item.case_id: item.rows for item in CASES}
        queries = {
            "or.gross.en": paid + """
                SELECT sum(gross_amount) FROM paid
                WHERE (channel = 'web' AND ship_region_id = 'east')
                   OR (channel = 'store' AND gross_amount >= 100)
            """,
            "refund.net_q1.en": paid + """
                SELECT sum(p.gross_amount - coalesce((
                    SELECT sum(r.refund_amount) FROM eda_gold.refunds AS r
                    WHERE r.org_id = p.org_id AND r.order_id = p.order_id
                      AND r.refund_status = 'approved' AND r.refund_date <= DATE '2026-03-31'
                ), 0))
                FROM paid AS p
            """,
            "tier.at_payment.en": paid + """
                SELECT sum(gross_amount) FROM paid AS p
                WHERE EXISTS (
                    SELECT 1 FROM eda_gold.customer_tiers AS t
                    WHERE t.org_id = p.org_id AND t.customer_id = p.customer_id AND t.tier = 'premium'
                      AND p.payment_date >= t.effective_from
                      AND (p.payment_date < t.effective_until OR t.effective_until IS NULL)
                )
            """,
            "geo.explicit_home.en": paid + """
                SELECT r.region_name, sum(p.gross_amount)
                FROM paid AS p
                JOIN eda_gold.customers AS c USING (org_id, customer_id)
                JOIN eda_gold.regions AS r ON r.org_id = c.org_id AND r.region_id = c.home_region_id
                GROUP BY r.region_name ORDER BY r.region_name
            """,
        }
        for case_id, start, end in (
            ("repeat.march_zero.en", "2026-03-01", "2026-04-01"),
            ("repeat.june_null.en", "2026-06-01", "2026-07-01"),
        ):
            queries[case_id] = f"""
                WITH frequency AS (
                    SELECT org_id, customer_id, count(*) AS orders
                    FROM eda_gold.orders WHERE order_status = 'paid'
                      AND payment_date >= DATE '{start}' AND payment_date < DATE '{end}'
                    GROUP BY org_id, customer_id
                )
                SELECT count(*) FILTER (WHERE orders >= 2), count(*),
                       count(*) FILTER (WHERE orders >= 2)::numeric / NULLIF(count(*), 0)
                FROM frequency
            """
        for case_id, sql in queries.items():
            with self.subTest(case=case_id):
                self.assertEqual(await self.rows(sql, ["north"]), expect[case_id])

    async def publish_catalog(self):
        await migrate(Settings(
            _env_file=None, metadata_dsn=self.dsn, checkpoint_dsn=self.dsn, business_dsn=self.dsn,
            oidc_issuer="https://sso.example.test", oidc_jwks_url="https://sso.example.test/jwks",
            oidc_audience="analytics-api", chat_base_url="https://model.example.test/v1", chat_model="example-model",
            chat_api_key="fixture", data_key="fixture",
        ))
        engine = create_metadata_engine(self.dsn)
        self.addAsyncCleanup(engine.dispose)
        manifest = CatalogManifest.model_validate_json(Path(__file__).with_name("catalog.json").read_text())
        await refresh_catalog(engine, engine, manifest, None)
        return engine, manifest

    async def test_declared_partition_buffer_preserves_cross_year_payments(self):
        engine, _ = await self.publish_catalog()
        actor = Identity(user_id="golden", roles=["golden_analyst"], allowed_org_ids=["north"], locale="en-US")
        schema = SchemaTools(engine, None)
        evidence = initial_evidence()
        metric_id, table = "golden.gross_amount", "eda_gold.orders"
        evidence["knowledge_refs"] = (await schema.read_knowledge_doc(actor, [metric_id]))["assets"]
        metric, = evidence["knowledge_refs"]
        unlock_schema(evidence, await schema.inspect_table_schema(actor, table))
        contract = SemanticContract.model_validate({
            "metric_ref": {"asset_id": metric_id, "version": metric["version"]}, "calculation_type": "sum",
            "grain": "quarter", "numerator": {"expression": metric["calculation"]["numerator"], "output_column": "total"},
            "denominator": None, "point_in_time_rule": None, "join_path": [], "cohort_filters": [],
            "time_anchor": {"table_name": table, "column_name": "payment_date",
                            "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"},
        })
        case = next(case for case in CASES if case.case_id == "gross.q1.en")
        evidence["committed_contract"] = authorize_contract(evidence, contract, question=case.question)
        self.assertEqual(evidence["committed_contract"]["metric_partition_offsets"], {"min_days": -31, "max_days": 0})
        base = """
            SELECT SUM(o.gross_amount) AS total FROM eda_gold.orders AS o
            WHERE o.order_status = 'paid'
              AND o.payment_date >= DATE '2026-01-01' AND o.payment_date < DATE '2026-04-01'
        """
        narrow = base + " AND o.order_date >= DATE '2026-01-01'"
        self.assertEqual(await self.rows(narrow, ["north"]), ((Decimal("1005.00"),),))
        async with asyncpg.create_pool(self.dsn, min_size=1, max_size=1, statement_cache_size=0) as pool:
            executor = PostgresExecutor(pool, self.role)
            for statement in (base, base + " AND o.order_date >= DATE '2025-12-01' AND o.order_date < DATE '2026-04-01'"):
                actual = await executor.execute(actor, evidence, statement)
                self.assertEqual(tuple(tuple(Decimal(value) for value in row) for row in actual["rows"]), case.rows)
            with self.assertRaises(AgentError) as rejected:
                await executor.execute(actor, evidence, narrow)
            self.assertEqual(rejected.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
            self.assertIn("partition", rejected.exception.message)

            june_contract = SemanticContract.model_validate({
                **contract.model_dump(), "grain": "payment day",
                "group_by": [{"expression": f"{table}.payment_date", "output_column": "payment_day"}],
                "time_anchor": {"table_name": table, "column_name": "payment_date",
                                "start_date": "2026-06-01", "end_date_exclusive": "2026-07-01"},
            })
            june = {**evidence, "committed_contract": None}
            june["committed_contract"] = authorize_contract(
                june, june_contract, question="Sum gross paid amount by payment day in June.",
            )
            empty_statement = """
                SELECT o.payment_date AS payment_day, SUM(o.gross_amount) AS total FROM eda_gold.orders AS o
                WHERE o.order_status = 'paid'
                  AND o.order_date >= DATE '2026-05-01' AND o.order_date < DATE '2026-07-01'
                  AND o.payment_date >= DATE '2026-06-01' AND o.payment_date < DATE '2026-07-01'
                GROUP BY o.payment_date
            """
            main = await executor.execute(actor, june, empty_statement)
            self.assertEqual(main["rows"], [])
            orphaned = empty_statement.replace("AND o.payment_date >= DATE '2026-06-01'", "")
            self.assertEqual(await self.rows(orphaned, ["north"]), ())

            probes, failed = await executor.diagnose(actor, {**june, "empty_main_sql": main["sql"]})
            self.assertEqual(failed, 0)
            self.assertEqual(len(probes), 2)
            self.assertTrue(all('"payment_date"' in probe["removed_condition"] for probe in probes))
            [removed_lower] = [probe for probe in probes if "2026-06-01" in probe["removed_condition"]]
            self.assertTrue(removed_lower["matched"])
            self.assertNotIn("2026-05-01", removed_lower["sql"])
            self.assertIn('"order_date" <', removed_lower["sql"])
            self.assertIn('"payment_date" <', removed_lower["sql"])

    async def test_published_net_calculation_and_grain_match_the_golden_oracle(self):
        engine, _ = await self.publish_catalog()

        metric_id = "golden.net_amount"
        orders, refunds = "eda_gold.orders", "eda_gold.refunds"
        actor = Identity(user_id="golden", roles=["golden_analyst"], allowed_org_ids=["north"], locale="en-US")
        schema = SchemaTools(engine, None)
        evidence = initial_evidence()
        evidence["knowledge_refs"] = (await schema.read_knowledge_doc(actor, [metric_id]))["assets"]
        metric = evidence["knowledge_refs"][0]
        for table in (orders, refunds):
            unlock_schema(evidence, await schema.inspect_table_schema(actor, table))
        paths = (await Catalog(engine, None).find_join_paths(actor, [orders, refunds]))["paths"]
        self.assertEqual(len(paths), 1)
        evidence["join_paths"] = paths
        cutoff = "eda_gold.refunds.refund_date < DATE '2026-04-01'"
        contract = SemanticContract.model_validate({
            "metric_ref": {"asset_id": metric_id, "version": metric["version"]}, "calculation_type": "sum",
            "grain": "quarter", "numerator": {"expression": metric["calculation"]["numerator"], "output_column": "net_amount"},
            "denominator": None, "point_in_time_rule": None,
            "time_anchor": {"table_name": orders, "column_name": "payment_date",
                            "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"},
            "join_path_id": paths[0]["path_id"],
            "join_path": [{key: edge[key] for key in JoinEdge.model_fields} for edge in paths[0]["edges"]],
            "cohort_filters": [], "source_filters": [{"table_name": refunds, "predicate": cutoff}],
        })
        case = next(case for case in CASES if case.case_id == "refund.net_q1.en")
        evidence["committed_contract"] = authorize_contract(evidence, contract, question=case.question)
        sql = """
            WITH credits AS (
                SELECT org_id, order_id, SUM(refund_amount) AS total
                FROM eda_gold.refunds WHERE refund_status = 'approved' AND refund_date < DATE '2026-04-01'
                GROUP BY org_id, order_id
            )
            SELECT SUM(o.gross_amount - COALESCE(c.total, 0)) AS net_amount
            FROM eda_gold.orders AS o LEFT JOIN credits AS c ON o.org_id = c.org_id AND o.order_id = c.order_id
            WHERE o.order_status = 'paid' AND o.payment_date >= DATE '2026-01-01' AND o.payment_date < DATE '2026-04-01'
        """
        async with asyncpg.create_pool(self.dsn, min_size=1, max_size=1, statement_cache_size=0) as pool:
            executor = PostgresExecutor(pool, self.role)
            with self.assertRaises(AgentError) as mismatch:
                await executor.execute(actor, evidence, sql.replace("o.gross_amount - COALESCE(c.total, 0)", "o.gross_amount"))
            self.assertEqual(mismatch.exception.code, "SEMANTIC_OR_SCOPE_DRIFT")
            actual = await executor.execute(actor, evidence, sql)
        self.assertEqual(tuple(tuple(Decimal(value) for value in row) for row in actual["rows"]), case.rows)

    async def run_scripted_cases(self, published, cases, metric_id, turns_for, check_contract, *, choose_clarification=None):
        engine, manifest = published
        metric = next(metric for metric in manifest.knowledge if metric.asset_id == metric_id)
        schema, catalog = SchemaTools(engine, None), Catalog(engine, None)
        audit = AuditStore(engine)
        results = ResultStore(engine, Fernet.generate_key().decode(), 900)
        async with asyncpg.create_pool(self.dsn, min_size=1, max_size=1, statement_cache_size=0) as pool:
            executor = PostgresExecutor(pool, self.role)
            for case in cases:
                with self.subTest(case=case.case_id):
                    locale = "zh-CN" if case.language == "zh" else "en-US"
                    actor = Identity(user_id="golden", roles=["golden_analyst"], allowed_org_ids=["north"], locale=locale)
                    model = Script(turns_for(case, metric))
                    graph = AnalyticsGraph(model, catalog, schema, ProbeTools(executor, engine), executor, results,
                                           audit.catalog_generation).compile(InMemorySaver())
                    runtime = Runtime(graph, results, audit, None, 20)
                    trace = uuid.uuid4()
                    await runtime.create_state(trace, actor, case.question)
                    body = "".join([event async for event in runtime.stream(trace, actor, None)])
                    decoded = dict(events(httpx.Response(200, text=body)))
                    if choose_clarification is not None and case.category == "clarification":
                        self.assertIn("clarification_required", decoded, body)
                        self.assertNotIn("data_ready", decoded, body)
                        pending = decoded["clarification_required"]
                        self.assertEqual(pending["trace_id"], str(trace))
                        answers = choose_clarification(case, pending["questions"])
                        await runtime.ensure_resume(trace, actor, answers)
                        body = "".join([event async for event in runtime.stream(trace, actor, Command(resume=answers))])
                        decoded = dict(events(httpx.Response(200, text=body)))
                        self.assertIn("audit_summary", decoded, body)
                        self.assertEqual(decoded["audit_summary"]["trace_id"], str(trace))
                        recorded = {item["id"]: item["option_ids"] for item in decoded["audit_summary"]["clarifications"]}
                        self.assertEqual(recorded, answers)
                    self.assertNotIn("clarification_required", decoded, body)
                    self.assertIn("data_ready", decoded, f"{body}\nLast model inputs: {model.requests[-1][-1:]}")
                    execution = decoded["data_ready"]
                    value = await results.read(uuid.UUID(execution["result_id"]), actor)
                    verify_result(value, execution, case)
                    if case.ratio:
                        if len(case.columns) == 3 and len(case.rows) == 1:
                            self.assertEqual(execution["summary_measure_column"], execution["ratio_column"])
                        else:
                            self.assertNotIn("summary_measure_column", execution)
                        self.assertNotIn("rows", execution)
                    check_contract(case, model, decoded["audit_summary"]["semantic_contract"])

    async def test_published_geography_roles_and_clarification_match_golden_oracles(self):
        published = await self.publish_catalog()
        orders, customers, regions = "eda_gold.orders", "eda_gold.customers", "eda_gold.regions"
        tables = (orders, customers, regions)
        actor = Identity(user_id="golden", roles=["golden_analyst"], allowed_org_ids=["north"], locale="en-US")
        catalog = Catalog(published[0], None)
        found = await catalog.find_join_paths(actor, list(tables))
        self.assertTrue(found["ambiguous"])
        self.assertFalse(found["alternatives_truncated"])
        candidates = {frozenset(edge["relation_key"] for edge in path["edges"]): path for path in found["paths"]}
        order_customer = "logical:order_customer"
        roles = {"home": "logical:home_geography", "ship": "logical:shipping_geography"}
        self.assertCountEqual(candidates.keys(), [frozenset({order_customer, name}) for name in roles.values()])
        self.assertEqual(len(found["paths"]), 2)
        paths = {role: candidates[frozenset({order_customer, name})] for role, name in roles.items()}

        def role_for(case):
            return "home" if case.pair_id.endswith("_home") else "ship"

        def turns_for(case, metric):
            role = role_for(case)
            base = {
                "metric_ref": {"asset_id": metric.asset_id, "version": metric.version}, "calculation_type": "sum",
                "grain": "region", "numerator": {"expression": metric.calculation.numerator, "output_column": "gross_amount"},
                "denominator": None, "point_in_time_rule": None,
                "time_anchor": {"table_name": orders, "column_name": "payment_date",
                                "start_date": "2026-01-01", "end_date_exclusive": "2026-04-01"},
                "group_by": [{"expression": f"{regions}.region_name", "output_column": "region_name"}],
                "cohort_filters": [],
            }

            def commit(name):
                return scripted_call("commit_query_contract", **base, join_path=[
                    {key: edge[key] for key in JoinEdge.model_fields} for edge in paths[name]["edges"]
                ])

            other = "ship" if role == "home" else "home"
            attempts = [commit(other) for _ in range(2 if case.category == "clarification" else 1)]
            source, region_key = ("c", "home_region_id") if role == "home" else ("o", "ship_region_id")
            sql = f"""
                SELECT r.region_name, SUM(o.gross_amount) AS gross_amount
                FROM {orders} AS o JOIN {customers} AS c ON o.org_id = c.org_id AND o.customer_id = c.customer_id
                JOIN {regions} AS r ON {source}.org_id = r.org_id AND {source}.{region_key} = r.region_id
                WHERE o.order_status = 'paid'
                  AND o.payment_date >= DATE '2026-01-01' AND o.payment_date < DATE '2026-04-01'
                GROUP BY r.region_name
            """
            return [scripted_call("read_knowledge_doc", asset_ids=[metric.asset_id]),
                    scripted_call("find_join_paths", tables=list(tables)),
                    *(scripted_call("inspect_table_schema", table_name=table) for table in tables),
                    *attempts, commit(role), scripted_call("execute_postgresql", sql=sql)]

        def choose_clarification(case, questions):
            [question] = questions
            self.assertTrue(question["id"].startswith("join-"))
            self.assertCountEqual([option["id"] for option in question["options"]], [path["path_id"] for path in paths.values()])
            answers = _answers(questions, case)
            self.assertEqual(answers, {question["id"]: [paths[role_for(case)]["path_id"]]})
            return answers

        def check_contract(case, model, committed):
            self.assertEqual(committed["join_path_id"], paths[role_for(case)]["path_id"])
            self.assertTrue(any("SEMANTIC_OR_SCOPE_DRIFT" in message["content"]
                                for message in model.requests[-1] if message["role"] == "tool"))

        cases = [case for case in CASES if case.pair_id.startswith(("geo.explicit_", "geo.clarify_"))]
        self.assertEqual(len(cases), 8)
        await self.run_scripted_cases(published, cases, "golden.gross_amount", turns_for, check_contract,
                                      choose_clarification=choose_clarification)

    async def test_temporal_golden_oracles_with_scripted_model_and_real_gateway(self):
        published = await self.publish_catalog()
        repeat_metric = next(metric for metric in published[1].knowledge if metric.asset_id == "golden.repeat_rate")

        def check_contract(case, _, committed):
            date = _SNAPSHOT_BY_CASE.get(case.pair_id)
            self.assertEqual(committed.get("snapshot_date"), date)
            role = "order_tier_at_snapshot" if date else "order_tier_at_payment"
            self.assertEqual(committed["join_rules"][0]["relation_key"], f"logical:{role}")
            if case.ratio:
                self.assertEqual(committed["metric_ref"], {"asset_id": repeat_metric.asset_id, "version": repeat_metric.version})
            if case.columns[0] == "payment_month":
                self.assertEqual([dimension["output_column"] for dimension in committed["group_by"]], ["payment_month"])

        cases = [case for case in CASES if case.category == "point_in_time"]
        self.assertEqual(len(cases), 18)
        await self.run_scripted_cases(published, [case for case in cases if not case.ratio], "golden.gross_amount",
                                      temporal_golden_turns, check_contract)
        await self.run_scripted_cases(published, [case for case in cases if case.ratio], "golden.repeat_rate",
                                      published_ratio_turns, check_contract)

    async def test_published_aggregate_intents_use_the_payment_period_and_correct_measure(self):
        table = "eda_gold.orders"
        published = await self.publish_catalog()

        def turns(case, metric):
            [output] = case.columns
            expression = metric.calculation.numerator
            start, end = (day.isoformat() for day in Q1)
            contract = {
                "metric_ref": {"asset_id": metric.asset_id, "version": metric.version},
                "calculation_type": metric.calculation.calculation_type, "grain": "period",
                "numerator": {"expression": expression, "output_column": output},
                "time_anchor": {"table_name": table, "column_name": "payment_date",
                                "start_date": start, "end_date_exclusive": end},
                "point_in_time_rule": None, "join_path": [], "cohort_filters": [],
            }
            sql = (f"SELECT {expression} AS {output} FROM {table} WHERE {table}.order_status = 'paid' "
                   f"AND {table}.payment_date >= DATE '{start}' AND {table}.payment_date < DATE '{end}'")
            return [scripted_call("search_assets", query="delivery options", limit=1),
                    scripted_call("read_knowledge_doc", asset_ids=[metric.asset_id]),
                    scripted_call("inspect_table_schema", table_name=table),
                    scripted_call("commit_query_contract", **contract), scripted_call("execute_postgresql", sql=sql)]

        def check_contract(case, model, committed):
            [found] = json.loads(model.requests[1][-1]["content"])["assets"]
            self.assertTrue(found["matches_original_question"])
            self.assertEqual(committed["metric_ref"], {key: found[key] for key in ("asset_id", "version")})
            self.assertEqual(committed["time_anchor"]["column_name"], "payment_date")
            self.assertIn(f"{table}.order_status = 'paid'", committed["cohort_filters"])

        for pair, metric_id in (("paid.q1", "golden.paid_orders"), ("gross.q1", "golden.gross_amount")):
            cases = [case for case in CASES if case.pair_id == pair]
            self.assertEqual(len(cases), 2)
            await self.run_scripted_cases(published, cases, metric_id, turns, check_contract)

    async def test_published_population_ratios_match_all_golden_oracles(self):
        def check_contract(case, model, committed):
            self.assertEqual(committed["metric_ref"]["asset_id"], "golden.repeat_rate")
            keys = committed["metric_calculation"]["population_keys"]
            self.assertEqual([key["column_name"] for key in keys], ["org_id", "customer_id"])
            expected = ["payment_month"] if "payment_month" in case.columns else []
            self.assertEqual([dimension["output_column"] for dimension in committed["group_by"]], expected)
            if case.case_id == "repeat.q1.en":
                self.assertIn("SEMANTIC_OR_SCOPE_DRIFT", model.requests[-1][-1]["content"])

        cases = [case for case in CASES if case.ratio]
        self.assertEqual(len(cases), 18)
        engine, manifest = await self.publish_catalog()
        metric = next(metric for metric in manifest.knowledge if metric.asset_id == "golden.repeat_rate")
        example = next(case for case in cases if case.case_id == "repeat.q1.en")
        attempts = published_ratio_turns(example, metric)
        wrong_sql = json.loads(attempts[-2]["arguments"])["sql"]
        wrong_rows = await self.rows(wrong_sql, ["north"])
        self.assertEqual(wrong_rows, ((0, 11, Decimal("0")),))
        self.assertNotEqual(wrong_rows, example.rows)
        await self.run_scripted_cases((engine, manifest), cases, "golden.repeat_rate", published_ratio_turns, check_contract)
