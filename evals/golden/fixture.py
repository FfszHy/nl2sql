"""Create the deterministic golden dataset in an empty dedicated PostgreSQL database."""

import argparse
import asyncio
import json
import os
import re
from collections import Counter
from datetime import date
from decimal import Decimal

import asyncpg


def day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


REGIONS = (
    ("north", "east", "East"), ("north", "west", "West"), ("north", "central", "Central"),
    ("south", "east", "Hidden East"), ("south", "west", "Hidden West"),
)
CUSTOMERS = (
    ("north", "c1", "west", "alpha@example.invalid"),
    ("north", "c2", "east", "beta@example.invalid"),
    ("north", "c3", "west", "gamma@example.invalid"),
    ("north", "c4", "central", "delta@example.invalid"),
    ("south", "c1", "east", "other-tenant@example.invalid"),
)

# The catalog declares order date as the partition key and payment date as the paid metric anchor.
_ORDER_ROWS = (
    ("north", "o01", "c1", "east", "2025-12-31", "2026-01-02", "web", "120.00", "paid"),
    ("north", "o02", "c1", "east", "2026-01-11", "2026-01-12", "web", "60.00", "paid"),
    ("north", "o03", "c2", "west", "2026-01-14", "2026-01-14", "store", "130.00", "paid"),
    ("north", "o04", "c3", "east", "2026-01-16", "2026-01-17", "web", "40.00", "paid"),
    ("north", "o05", "c2", "west", "2026-01-30", "2026-02-01", "store", "200.00", "paid"),
    ("north", "o06", "c2", "west", "2026-02-04", "2026-02-05", "web", "55.00", "paid"),
    ("north", "o07", "c3", "east", "2026-02-09", "2026-02-12", "web", "90.00", "paid"),
    ("north", "o08", "c4", "central", "2026-02-20", "2026-02-20", "store", "100.00", "paid"),
    ("north", "o09", "c1", "west", "2026-03-02", "2026-03-05", "web", "110.00", "paid"),
    ("north", "o10", "c2", "east", "2026-03-09", "2026-03-11", "store", "70.00", "paid"),
    ("north", "o11", "c3", "east", "2026-03-20", "2026-03-21", "web", "150.00", "paid"),
    ("north", "o12", "c4", "central", "2026-03-30", "2026-04-02", "store", "210.00", "paid"),
    ("north", "o13", "c4", "central", "2026-03-18", None, "web", "500.00", "canceled"),
    ("north", "o14", "c3", "east", "2026-02-25", None, "store", "80.00", "pending"),
    ("south", "o01", "c1", "east", "2026-01-03", "2026-01-05", "web", "9999.00", "paid"),
)
ORDERS = tuple(
    (org, oid, customer, region, day(created), day(paid), channel, Decimal(amount), status)
    for org, oid, customer, region, created, paid, channel, amount, status in _ORDER_ROWS
)

_REFUND_ROWS = (
    ("north", "r01", "o01", "2026-01-05", "20.00", "approved"),
    ("north", "r02", "o01", "2026-01-08", "10.00", "approved"),
    ("north", "r03", "o03", "2026-01-30", "25.00", "pending"),
    ("north", "r04", "o05", "2026-02-15", "30.00", "approved"),
    ("north", "r05", "o08", "2026-03-06", "100.00", "approved"),
    ("north", "r06", "o11", "2026-04-01", "19.00", "approved"),
    ("south", "r01", "o01", "2026-01-06", "555.00", "approved"),
)
REFUNDS = tuple(
    (org, rid, order, day(recorded), Decimal(amount), status)
    for org, rid, order, recorded, amount, status in _REFUND_ROWS
)

_TIER_ROWS = (
    ("north", "c1", "2025-12-01", None, "premium"),
    ("north", "c2", "2025-12-01", "2026-02-03", "standard"),
    ("north", "c2", "2026-02-03", None, "premium"),
    ("north", "c3", "2025-12-01", "2026-03-10", "premium"),
    ("north", "c3", "2026-03-10", None, "standard"),
    ("north", "c4", "2025-12-01", None, "standard"),
    ("south", "c1", "2025-12-01", None, "premium"),
)
TIERS = tuple(
    (org, customer, day(start), day(end), tier)
    for org, customer, start, end, tier in _TIER_ROWS
)

_CREATE = """
CREATE SCHEMA eda_gold;
CREATE TABLE eda_gold.regions (
    org_id text NOT NULL,
    region_id text NOT NULL,
    region_name text NOT NULL,
    PRIMARY KEY (org_id, region_id)
);
CREATE TABLE eda_gold.customers (
    org_id text NOT NULL,
    customer_id text NOT NULL,
    home_region_id text NOT NULL,
    email text NOT NULL,
    PRIMARY KEY (org_id, customer_id),
    FOREIGN KEY (org_id, home_region_id) REFERENCES eda_gold.regions
);
CREATE TABLE eda_gold.orders (
    org_id text NOT NULL,
    order_id text NOT NULL,
    customer_id text NOT NULL,
    ship_region_id text NOT NULL,
    order_date date NOT NULL,
    payment_date date,
    channel text NOT NULL,
    gross_amount numeric(12,2) NOT NULL,
    order_status text NOT NULL,
    PRIMARY KEY (org_id, order_id),
    FOREIGN KEY (org_id, customer_id) REFERENCES eda_gold.customers,
    FOREIGN KEY (org_id, ship_region_id) REFERENCES eda_gold.regions
);
CREATE TABLE eda_gold.refunds (
    org_id text NOT NULL,
    refund_id text NOT NULL,
    order_id text NOT NULL,
    refund_date date NOT NULL,
    refund_amount numeric(12,2) NOT NULL,
    refund_status text NOT NULL,
    PRIMARY KEY (org_id, refund_id),
    FOREIGN KEY (org_id, order_id) REFERENCES eda_gold.orders
);
CREATE TABLE eda_gold.customer_tiers (
    org_id text NOT NULL,
    customer_id text NOT NULL,
    effective_from date NOT NULL,
    effective_until date,
    tier text NOT NULL,
    PRIMARY KEY (org_id, customer_id, effective_from),
    FOREIGN KEY (org_id, customer_id) REFERENCES eda_gold.customers
);
"""

_TABLES = (
    ("regions", REGIONS), ("customers", CUSTOMERS), ("orders", ORDERS),
    ("refunds", REFUNDS), ("customer_tiers", TIERS),
)


def _quoted_executor_role(executor_role: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", executor_role):
        raise ValueError("Invalid PostgreSQL executor role name")
    return f'"{executor_role}"'


async def seed(dsn: str, executor_role: str) -> None:
    quoted_role = _quoted_executor_role(executor_role)
    connection = await asyncpg.connect(dsn)
    try:
        executor = await connection.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = $1", executor_role,
        )
        if executor is None or executor["rolsuper"] or executor["rolbypassrls"]:
            raise ValueError("Provision a non-superuser executor role without BYPASSRLS")
        async with connection.transaction():
            await connection.execute(_CREATE)
            for table, rows in _TABLES:
                placeholders = ", ".join(f"${i}" for i in range(1, len(rows[0]) + 1))
                await connection.executemany(f"INSERT INTO eda_gold.{table} VALUES ({placeholders})", rows)
                await connection.execute(f"""
                    ALTER TABLE eda_gold.{table} ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE eda_gold.{table} FORCE ROW LEVEL SECURITY;
                    CREATE POLICY golden_scope ON eda_gold.{table} FOR SELECT TO {quoted_role} USING (
                        org_id IN (
                            SELECT jsonb_array_elements_text(
                                COALESCE(NULLIF(current_setting('app.allowed_org_ids', true), '')::jsonb, '[]'::jsonb)
                            )
                        )
                    );
                """)
            await connection.execute(f"""
                GRANT USAGE ON SCHEMA eda_gold TO {quoted_role};
                GRANT SELECT ON ALL TABLES IN SCHEMA eda_gold TO {quoted_role};
                ANALYZE eda_gold.regions;
                ANALYZE eda_gold.customers;
                ANALYZE eda_gold.orders;
                ANALYZE eda_gold.refunds;
                ANALYZE eda_gold.customer_tiers;
            """)
    finally:
        await connection.close()


async def verify_seeded_visibility(dsn: str, executor_role: str) -> dict[str, dict[str, int]]:
    """Verify exactly which synthetic rows the query role can see in each scope."""
    quoted_role = _quoted_executor_role(executor_role)
    counts: dict[str, dict[str, int]] = {}
    connection = await asyncpg.connect(dsn)
    try:
        for label, organizations in (("north", ["north"]), ("south", ["south"]), ("none", [])):
            async with connection.transaction(readonly=True):
                await connection.execute(f"SET LOCAL ROLE {quoted_role}")
                await connection.execute("""
                    SELECT pg_catalog.set_config('app.allowed_org_ids', $1, true),
                           pg_catalog.set_config('row_security', 'on', true)
                """, json.dumps(organizations))
                visible = {}
                for table, expected_rows in _TABLES:
                    rows = await connection.fetch(f"SELECT * FROM eda_gold.{table}")
                    expected = Counter(row for row in expected_rows if row[0] in organizations)
                    if Counter(map(tuple, rows)) != expected:
                        raise RuntimeError(f"Synthetic visibility mismatch for {label} in {table}.")
                    visible[table] = len(rows)
                counts[label] = visible
    finally:
        await connection.close()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executor-role", default="agent_ro_executor")
    options = parser.parse_args()
    asyncio.run(seed(os.environ["EDA_EVAL_PG_ADMIN_DSN"], options.executor_role))


if __name__ == "__main__":
    main()
