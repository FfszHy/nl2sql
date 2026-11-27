CREATE INDEX IF NOT EXISTS audit_query_logs_created_trace_idx
    ON public.audit_query_logs (created_at DESC, trace_id DESC);

CREATE VIEW public.v_query_audit_review WITH (security_barrier = true) AS
SELECT trace_id, created_at,
    CASE WHEN audit_payload->>'status' IN ('completed', 'failed')
        THEN audit_payload->>'status' ELSE 'unknown' END AS status,
    CASE WHEN jsonb_typeof(audit_payload->'catalog_generation') = 'number'
              AND audit_payload->>'catalog_generation' ~ '^[0-9]{1,18}$'
        THEN (audit_payload->>'catalog_generation')::bigint END AS catalog_generation,
    CASE WHEN error_code IN (
        'NO_VERIFIED_RESULT', 'QUERY_TIMEOUT', 'QUERY_UNAVAILABLE', 'CATALOG_CHANGED',
        'MODEL_UNAVAILABLE', 'MODEL_PROTOCOL', 'MODEL_CONFIGURATION_CHANGED',
        'STEP_LIMIT', 'COST_EXCEEDED', 'RLS_UNAVAILABLE', 'REPAIR_LIMIT'
    ) THEN error_code WHEN error_code IS NOT NULL THEN 'OTHER' END AS error_code,
    CASE WHEN execution->>'sql_hash' ~ '^[0-9a-f]{64}$'
        THEN execution->>'sql_hash' END AS sql_hash,
    CASE WHEN jsonb_typeof(execution->'explain_total_cost') = 'number'
              AND execution->>'explain_total_cost' ~ '^[0-9]{1,18}([.][0-9]{1,6})?$'
        THEN (execution->>'explain_total_cost')::numeric END AS explain_total_cost,
    CASE WHEN jsonb_typeof(execution->'returned_rows') = 'number'
              AND execution->>'returned_rows' ~ '^[0-9]{1,9}$'
        THEN (execution->>'returned_rows')::integer END AS returned_rows,
    CASE WHEN jsonb_typeof(execution->'repair_attempts') = 'number'
              AND execution->>'repair_attempts' ~ '^[0-9]{1,9}$'
        THEN (execution->>'repair_attempts')::integer END AS repair_attempts,
    COALESCE(jsonb_typeof(audit_payload->'semantic_contract') = 'object', false) AS has_contract,
    CASE WHEN jsonb_typeof(audit_payload->'knowledge_refs') = 'array'
        THEN jsonb_array_length(audit_payload->'knowledge_refs') END AS knowledge_ref_count,
    CASE WHEN jsonb_typeof(audit_payload->'clarifications') = 'array'
        THEN jsonb_array_length(audit_payload->'clarifications') END AS clarification_count,
    CASE WHEN jsonb_typeof(execution->'empty_diagnostics') = 'array'
        THEN jsonb_array_length(execution->'empty_diagnostics') END AS diagnostic_count
FROM public.audit_query_logs
CROSS JOIN LATERAL (VALUES (audit_payload->'execution', audit_payload->>'error_code')) AS fields(execution, error_code);

REVOKE ALL ON public.v_query_audit_review FROM PUBLIC;
