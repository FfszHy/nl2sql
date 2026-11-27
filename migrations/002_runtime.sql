CREATE TABLE IF NOT EXISTS public.query_results (
    result_id uuid PRIMARY KEY,
    trace_id uuid UNIQUE NOT NULL,
    user_id text NOT NULL,
    scope_fingerprint text NOT NULL,
    catalog_generation bigint NOT NULL,
    ciphertext bytea NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS query_results_expiry_idx ON public.query_results (expires_at);

CREATE TABLE IF NOT EXISTS public.audit_query_logs (
    trace_id uuid PRIMARY KEY,
    user_id text NOT NULL,
    user_roles text[] NOT NULL,
    rls_scope jsonb NOT NULL,
    user_query text NOT NULL,
    audit_payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION public.reject_query_audit_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Query audit records are append-only';
END;
$$;

DROP TRIGGER IF EXISTS query_audit_append_only ON public.audit_query_logs;
CREATE TRIGGER query_audit_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON public.audit_query_logs
    FOR EACH STATEMENT EXECUTE FUNCTION public.reject_query_audit_mutation();

REVOKE ALL ON public.query_results, public.audit_query_logs FROM PUBLIC;
