"""Offline HTTP regressions with captured model requests and an executed SQL fixture."""
import asyncio
import json
import random
import sqlite3
import tempfile
import unittest
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app.main import app
from app.core.config import settings
from app.services import datasource_registry, llm_service, query_service, schema_cache_service
from scripts import create_nl2sql_postgres_mock_db as seed
from tests.test_recorded_business_candidates import demo_metadata
from tests.test_sql_security import CITY_CINEMA_REVENUE_SQL


QUESTION = "扣掉退款后，收入最高的5个城市是哪些？每个城市收入最高的3家影院分别贡献了多少，占所在城市收入的多少？"
DATASOURCE = {"host": "fixture.invalid", "user": "fixture", "password": "fixture", "database": "fixture"}
REQUIRED_COLUMNS = {
    "ticket_orders": {"order_id", "screening_id", "total_amount", "refund_amount"},
    "screenings": {"screening_id", "cinema_id"},
    "cinemas": {"cinema_id", "city_id", "cinema_name"},
    "cities": {"city_id", "city_name"},
}
# Resolve the ranked CTE's projections explicitly for the business lineage checks.
CITY_SQL = CITY_CINEMA_REVENUE_SQL.replace(
    "SELECT * FROM city_revenue", "SELECT city_id, city_name, city_net_revenue FROM city_revenue",
).replace("cr.*", "cr.city_id, cr.city_name, cr.cinema_id, cr.cinema_name, cr.net_revenue")


async def post_json(path, payload):
    """Exercise the ASGI app and its actual route without an HTTP client dependency."""
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "scheme": "http", "method": "POST", "path": path,
        "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"content-type", b"application/json")],
        "server": ("fixture.invalid", 80), "client": ("127.0.0.1", 1234),
    }
    body = json.dumps(payload).encode()
    sent = False
    response = []

    async def receive():
        nonlocal sent
        if sent:
            await asyncio.Event().wait()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        response.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in response if m["type"] == "http.response.start")
    content = b"".join(m.get("body", b"") for m in response if m["type"] == "http.response.body")
    return status, json.loads(content)


def seed_city_fixture(db):
    # Match the default generator's data and RNG order. All amounts use integer
    # cents, so independent totals do not depend on SQLite floating-point SUM.
    rng = random.Random(20260424)
    cities = seed.seed_cities(rng, 30)
    cinemas = seed.seed_cinemas(rng, 120, 30)
    seed.seed_movies(rng, 240)
    screenings = seed.seed_screenings(rng, 12000, 120, 240)
    seed.seed_customers(rng, 9000, 30)
    orders, _ = seed.seed_orders_and_items(rng, 45000, 9000, screenings)
    db.executescript("""
        CREATE TABLE cities(city_id INTEGER PRIMARY KEY, city_name TEXT);
        CREATE TABLE cinemas(cinema_id INTEGER PRIMARY KEY, city_id INTEGER REFERENCES cities, cinema_name TEXT);
        CREATE TABLE screenings(screening_id INTEGER PRIMARY KEY, cinema_id INTEGER REFERENCES cinemas);
        CREATE TABLE ticket_orders(order_id INTEGER PRIMARY KEY, screening_id INTEGER REFERENCES screenings,
                                   total_amount INTEGER, refund_amount INTEGER);
    """)
    db.executemany("INSERT INTO cities VALUES (?,?)", [(i, r[0]) for i, r in enumerate(cities, 1)])
    db.executemany("INSERT INTO cinemas VALUES (?,?,?)", [(i, r[0], r[1]) for i, r in enumerate(cinemas, 1)])
    db.executemany("INSERT INTO screenings VALUES (?,?)", [(i, r[0]) for i, r in enumerate(screenings, 1)])
    order_rows = [(i, r[1], int(Decimal(str(r[4])) * 100), int(Decimal(str(r[8])) * 100))
                  for i, r in enumerate(orders, 1)]
    db.executemany("INSERT INTO ticket_orders VALUES (?,?,?,?)", order_rows)

    # Independently attribute each original order to its cinema and city. Rank
    # only after summing every cinema, including the ones outside the top three.
    by_cinema, by_city = defaultdict(int), defaultdict(int)
    for _, screening, amount, refund in order_rows:
        cinema = screenings[screening - 1][0]
        by_cinema[cinema] += amount - refund
        by_city[cinemas[cinema - 1][0]] += amount - refund
    result = []
    for city in sorted(by_city, key=lambda key: (-by_city[key], key))[:5]:
        local = [key for key in by_cinema if cinemas[key - 1][0] == city]
        for cinema in sorted(local, key=lambda key: (-by_cinema[key], key))[:3]:
            result.append([cities[city - 1][0], cinemas[cinema - 1][1], by_cinema[cinema], by_city[city],
                           100.0 * by_cinema[cinema] / by_city[city]])
    return result


class ProgressiveQueryTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = sqlite3.connect(":memory:")
        cls.addClassCleanup(cls.db.close)
        cls.gold = seed_city_fixture(cls.db)
        cls.schema = demo_metadata()
        # Add a wide fact table and an unrelated data domain to the visible
        # catalog so that passing the whole schema/prompt cannot pass the test.
        orders = next(table for table in cls.schema if table["table_name"] == "ticket_orders")
        orders["columns"].extend({"name": f"unrelated_audit_detail_{i}"} for i in range(20))
        cls.schema.append({
            "table_name": "warehouse_machine_diagnostics", "columns": [{"name": "diagnostic_payload"}],
            "primary_key": [], "unique_keys": [], "foreign_keys": [], "schema_metadata_version": 2,
        })

    def execute_fixture(self, datasource, sql):
        cursor = self.db.execute(sql)
        rows = [list(row) for row in cursor]
        return [field[0] for field in cursor.description], rows, len(rows)

    async def city_request(self, path):
        with (
            patch.object(query_service, "fetch_schema", return_value=self.schema),
            patch.object(llm_service, "_call_generation", return_value=CITY_SQL) as model,
            patch.object(query_service, "execute_select_sql", side_effect=self.execute_fixture) as database,
        ):
            status, envelope = await post_json(path, {"datasource": DATASOURCE, "question": QUESTION})
        self.assertEqual(status, 200, envelope)
        self.assertEqual(envelope["code"], 0, envelope)
        data = envelope["data"]
        model.assert_called_once()
        prompt = "\n".join(message["content"] for message in model.call_args.kwargs["messages"])
        self.assertNotIn("warehouse_machine_diagnostics", prompt)
        self.assertNotIn("diagnostic_payload", prompt)
        self.assertNotIn("unrelated_audit_detail_", prompt)
        disclosure = data["schema_disclosure"]
        self.assertEqual(disclosure["strategy"], "configured")
        self.assertEqual(disclosure["catalog_calls"], 0)
        self.assertEqual(set(disclosure["selected_tables"]), set(REQUIRED_COLUMNS))
        for table, columns in REQUIRED_COLUMNS.items():
            self.assertTrue(columns.issubset(disclosure["selected_columns"][table]))
            for column in columns:
                self.assertIn(column, prompt)
        self.assertEqual(set(data["used_tables"]), set(REQUIRED_COLUMNS))
        if path == "/query":
            database.assert_called_once()
        else:
            database.assert_not_called()
        return data

    async def test_query_returns_all_fifteen_rows_with_full_city_denominators(self):
        data = await self.city_request("/query")
        self.assertEqual(data["row_count"], 15)
        self.assertEqual(data["rows"], self.gold)
        self.assertEqual(self.gold[0][:4], ["City_020", "Cinema_0003", 5887465, 52695597])

    async def test_explain_uses_the_same_bounded_schema_without_execution(self):
        data = await self.city_request("/query/explain")
        self.assertIn("ROW_NUMBER()", data["candidate_sql"])

    async def test_opaque_tables_are_routed_using_descriptions_before_sql_generation(self):
        schema = [
            {"table_name": "op_17", "table_comment": "Completed work orders",
             "columns": [{"name": "v_done", "comment": "Completed units"}]},
            {"table_name": "op_93", "table_comment": "Machine diagnostics",
             "columns": [{"name": "diagnostic_payload"}]},
        ]
        with (
            patch.object(query_service, "fetch_schema", return_value=schema),
            patch.object(llm_service, "_call_generation", side_effect=[
                '{"ids":["op_17"]}', "SELECT SUM(v_done) AS units FROM op_17",
            ]) as model,
            patch.object(query_service, "execute_select_sql") as database,
        ):
            status, envelope = await post_json("/query/explain", {
                "datasource": DATASOURCE, "question": "已完工件数总计是多少？",
            })
        self.assertEqual(status, 200, envelope)
        database.assert_not_called()
        self.assertEqual(model.call_count, 2)
        route_call, sql_call = model.call_args_list
        directory = json.loads(route_call.args[0][1]["content"])["catalog"]
        self.assertEqual({entry["id"] for entry in directory}, {"op_17", "op_93"})
        self.assertNotIn("diagnostic_payload", str(directory))
        self.assertNotIn("v_done", str(directory))
        sql_prompt = sql_call.kwargs["messages"][1]["content"]
        self.assertIn("v_done", sql_prompt)
        self.assertNotIn("op_93", sql_prompt)
        self.assertNotIn("diagnostic_payload", sql_prompt)
        disclosure = envelope["data"]["schema_disclosure"]
        self.assertEqual(disclosure["strategy"], "catalog_navigation")
        self.assertEqual(disclosure["catalog_calls"], 1)
        self.assertEqual(disclosure["selected_tables"], ["op_17"])

    async def test_registration_and_saved_field_alias_work_without_vector_storage(self):
        schema = [table for table in self.schema if table["table_name"] in {
            "ticket_orders", "warehouse_machine_diagnostics",
        }]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(settings, "datasource_sqlite_path", str(Path(folder) / "app.sqlite")),
            patch.object(datasource_registry, "_SECRET", "offline-registration-fixture"),
            patch.object(schema_cache_service, "fetch_schema", return_value=schema) as metadata,
            patch("socket.socket.connect", side_effect=AssertionError("unexpected outbound connection")) as network,
            patch.object(llm_service, "_call_generation", side_effect=[
                "SELECT total_amount FROM ticket_orders ORDER BY order_id LIMIT 1", "已返回首笔金额。",
            ]) as model,
            patch.object(query_service, "execute_select_sql", side_effect=self.execute_fixture) as database,
        ):
            status, registered = await post_json("/datasources", {"name": "offline", "datasource": DATASOURCE})
            self.assertEqual(status, 200, registered)
            bootstrap = registered["data"]["semantic_bootstrap"]
            self.assertTrue(bootstrap["auto_configured"], bootstrap)
            self.assertIsNone(bootstrap["warning"])
            source = registered["data"]["data_source_id"]
            status, saved = await post_json(f"/datasources/{source}/semantic-config", {
                "fields": [{"table_name": "ticket_orders", "column_name": "total_amount",
                            "field_aliases": ["柜台对账额"]}],
            })
            self.assertEqual(status, 200, saved)
            self.assertTrue(saved["data"]["saved"])
            model.assert_not_called()
            with sqlite3.connect(settings.datasource_sqlite_path) as state:
                self.assertIsNone(state.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='datasource_semantic_index'"
                ).fetchone())

            status, query = await post_json("/query", {"data_source_id": source, "question": "首笔柜台对账额是多少？"})
            self.assertEqual(status, 200, query)
            disclosure = query["data"]["schema_disclosure"]
            self.assertEqual(disclosure["selected_tables"], ["ticket_orders"])
            self.assertEqual(disclosure["catalog_calls"], 0)
            self.assertEqual(set(disclosure["selected_columns"]["ticket_orders"]), {"order_id", "total_amount"})
            self.assertEqual(model.call_count, 2)
            prompt = model.call_args_list[0].kwargs["messages"][1]["content"]
            self.assertIn("柜台对账额", prompt)
            self.assertNotIn("warehouse_machine_diagnostics", prompt)
            self.assertEqual(query["data"]["rows"], [list(self.db.execute(
                "SELECT total_amount FROM ticket_orders WHERE order_id = 1"
            ).fetchone())])
            database.assert_called_once()
            metadata.assert_called_once()
            network.assert_not_called()


if __name__ == "__main__":
    unittest.main()
