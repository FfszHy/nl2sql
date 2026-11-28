-- Run once in a fresh demo database as an administrator with CREATEROLE.
-- Use psql with --single-transaction and --set=ON_ERROR_STOP=1.
CREATE ROLE example_agent_login LOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS
    NOCREATEDB NOCREATEROLE NOREPLICATION;
CREATE ROLE example_agent_ro NOLOGIN NOSUPERUSER NOBYPASSRLS
    NOCREATEDB NOCREATEROLE NOREPLICATION;
GRANT example_agent_ro TO example_agent_login;
\password example_agent_login

SELECT current_database() AS example_database \gset
GRANT CONNECT ON DATABASE :"example_database" TO example_agent_login;

-- All data below is synthetic.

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

INSERT INTO eda_gold.regions (org_id, region_id, region_name) VALUES
    ('north', 'east', 'East'),
    ('north', 'west', 'West'),
    ('north', 'central', 'Central'),
    ('south', 'east', 'Hidden East'),
    ('south', 'west', 'Hidden West');

INSERT INTO eda_gold.customers (org_id, customer_id, home_region_id, email) VALUES
    ('north', 'c1', 'west', 'alpha@example.invalid'),
    ('north', 'c2', 'east', 'beta@example.invalid'),
    ('north', 'c3', 'west', 'gamma@example.invalid'),
    ('north', 'c4', 'central', 'delta@example.invalid'),
    ('south', 'c1', 'east', 'other-tenant@example.invalid');

INSERT INTO eda_gold.orders (org_id, order_id, customer_id, ship_region_id, order_date, payment_date, channel, gross_amount, order_status) VALUES
    ('north', 'o01', 'c1', 'east', DATE '2025-12-31', DATE '2026-01-02', 'web', 120.00, 'paid'),
    ('north', 'o02', 'c1', 'east', DATE '2026-01-11', DATE '2026-01-12', 'web', 60.00, 'paid'),
    ('north', 'o03', 'c2', 'west', DATE '2026-01-14', DATE '2026-01-14', 'store', 130.00, 'paid'),
    ('north', 'o04', 'c3', 'east', DATE '2026-01-16', DATE '2026-01-17', 'web', 40.00, 'paid'),
    ('north', 'o05', 'c2', 'west', DATE '2026-01-30', DATE '2026-02-01', 'store', 200.00, 'paid'),
    ('north', 'o06', 'c2', 'west', DATE '2026-02-04', DATE '2026-02-05', 'web', 55.00, 'paid'),
    ('north', 'o07', 'c3', 'east', DATE '2026-02-09', DATE '2026-02-12', 'web', 90.00, 'paid'),
    ('north', 'o08', 'c4', 'central', DATE '2026-02-20', DATE '2026-02-20', 'store', 100.00, 'paid'),
    ('north', 'o09', 'c1', 'west', DATE '2026-03-02', DATE '2026-03-05', 'web', 110.00, 'paid'),
    ('north', 'o10', 'c2', 'east', DATE '2026-03-09', DATE '2026-03-11', 'store', 70.00, 'paid'),
    ('north', 'o11', 'c3', 'east', DATE '2026-03-20', DATE '2026-03-21', 'web', 150.00, 'paid'),
    ('north', 'o12', 'c4', 'central', DATE '2026-03-30', DATE '2026-04-02', 'store', 210.00, 'paid'),
    ('north', 'o13', 'c4', 'central', DATE '2026-03-18', NULL, 'web', 500.00, 'canceled'),
    ('north', 'o14', 'c3', 'east', DATE '2026-02-25', NULL, 'store', 80.00, 'pending'),
    ('south', 'o01', 'c1', 'east', DATE '2026-01-03', DATE '2026-01-05', 'web', 9999.00, 'paid');

INSERT INTO eda_gold.refunds (org_id, refund_id, order_id, refund_date, refund_amount, refund_status) VALUES
    ('north', 'r01', 'o01', DATE '2026-01-05', 20.00, 'approved'),
    ('north', 'r02', 'o01', DATE '2026-01-08', 10.00, 'approved'),
    ('north', 'r03', 'o03', DATE '2026-01-30', 25.00, 'pending'),
    ('north', 'r04', 'o05', DATE '2026-02-15', 30.00, 'approved'),
    ('north', 'r05', 'o08', DATE '2026-03-06', 100.00, 'approved'),
    ('north', 'r06', 'o11', DATE '2026-04-01', 19.00, 'approved'),
    ('south', 'r01', 'o01', DATE '2026-01-06', 555.00, 'approved');

INSERT INTO eda_gold.customer_tiers (org_id, customer_id, effective_from, effective_until, tier) VALUES
    ('north', 'c1', DATE '2025-12-01', NULL, 'premium'),
    ('north', 'c2', DATE '2025-12-01', DATE '2026-02-03', 'standard'),
    ('north', 'c2', DATE '2026-02-03', NULL, 'premium'),
    ('north', 'c3', DATE '2025-12-01', DATE '2026-03-10', 'premium'),
    ('north', 'c3', DATE '2026-03-10', NULL, 'standard'),
    ('north', 'c4', DATE '2025-12-01', NULL, 'standard'),
    ('south', 'c1', DATE '2025-12-01', NULL, 'premium');

-- The Agent sets app.allowed_org_ids from the verified token on each transaction.
DO $rls$
DECLARE
    relation_name text;
BEGIN
    FOREACH relation_name IN ARRAY ARRAY['regions', 'customers', 'orders', 'refunds', 'customer_tiers']
    LOOP
        EXECUTE format('ALTER TABLE eda_gold.%I ENABLE ROW LEVEL SECURITY', relation_name);
        EXECUTE format('ALTER TABLE eda_gold.%I FORCE ROW LEVEL SECURITY', relation_name);
        EXECUTE format($policy$
            CREATE POLICY example_org_scope ON eda_gold.%I
                FOR SELECT TO example_agent_ro
                USING (
                    org_id IN (
                        SELECT jsonb_array_elements_text(
                            COALESCE(NULLIF(current_setting('app.allowed_org_ids', true), '')::jsonb, '[]'::jsonb)
                        )
                    )
                )
        $policy$, relation_name);
    END LOOP;
END;
$rls$;

GRANT USAGE ON SCHEMA eda_gold TO example_agent_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA eda_gold TO example_agent_ro;

ANALYZE eda_gold.regions, eda_gold.customers, eda_gold.orders,
    eda_gold.refunds, eda_gold.customer_tiers;
