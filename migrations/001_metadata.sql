CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS public.meta_catalog_revision (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    generation bigint NOT NULL DEFAULT 0,
    refreshed_at timestamptz,
    embedding_model text
);
INSERT INTO public.meta_catalog_revision (singleton) VALUES (true)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS public.meta_domains (
    domain_id text PRIMARY KEY,
    domain_name_zh text NOT NULL,
    domain_name_en text NOT NULL,
    description text NOT NULL,
    acl_roles text[] NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS public.meta_subject_clusters (
    cluster_id text PRIMARY KEY,
    domain_id text NOT NULL REFERENCES public.meta_domains,
    cluster_name text NOT NULL,
    description text NOT NULL,
    core_tables text[] NOT NULL DEFAULT '{}',
    acl_roles text[] NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS public.meta_tables (
    table_name text PRIMARY KEY,
    schema_name text NOT NULL,
    relation_name text NOT NULL,
    domain_id text NOT NULL REFERENCES public.meta_domains,
    aliases text NOT NULL DEFAULT '',
    summary text NOT NULL,
    grain text NOT NULL,
    time_partition_col text,
    estimated_rows bigint NOT NULL DEFAULT 0 CHECK (estimated_rows >= 0),
    acl_roles text[] NOT NULL DEFAULT '{}',
    search_tokens text NOT NULL DEFAULT '',
    search_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', search_tokens)) STORED,
    search_text text GENERATED ALWAYS AS (schema_name || ' ' || relation_name || ' ' || aliases || ' ' || summary) STORED,
    summary_vec vector(1024),
    UNIQUE (schema_name, relation_name)
);
CREATE INDEX IF NOT EXISTS idx_meta_tables_tsv ON public.meta_tables USING gin (search_tsv);
CREATE INDEX IF NOT EXISTS idx_meta_tables_trgm ON public.meta_tables USING gin (search_text gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_meta_tables_vec ON public.meta_tables USING hnsw (summary_vec vector_cosine_ops);

CREATE TABLE IF NOT EXISTS public.meta_columns (
    table_name text NOT NULL REFERENCES public.meta_tables,
    column_name text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal > 0),
    data_type text NOT NULL,
    column_comment text NOT NULL DEFAULT '',
    aliases text NOT NULL DEFAULT '',
    is_pk boolean NOT NULL DEFAULT false,
    is_fk boolean NOT NULL DEFAULT false,
    is_time_key boolean NOT NULL DEFAULT false,
    security_level text NOT NULL DEFAULT 'FORBIDDEN' CHECK (security_level IN ('PUBLIC', 'PII', 'FORBIDDEN')),
    is_enum_like boolean NOT NULL DEFAULT false,
    col_tokens text NOT NULL DEFAULT '',
    col_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', col_tokens)) STORED,
    col_vec vector(1024),
    PRIMARY KEY (table_name, column_name),
    UNIQUE (table_name, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_meta_cols_tsv ON public.meta_columns USING gin (col_tsv);
CREATE INDEX IF NOT EXISTS idx_meta_cols_vec ON public.meta_columns USING hnsw (col_vec vector_cosine_ops);

CREATE TABLE IF NOT EXISTS public.meta_relations (
    rel_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    relation_key text NOT NULL,
    position integer NOT NULL CHECK (position > 0),
    src_table text NOT NULL,
    src_col text NOT NULL,
    dst_table text NOT NULL,
    dst_col text NOT NULL,
    join_type text NOT NULL DEFAULT 'INNER' CHECK (join_type IN ('INNER', 'LEFT')),
    weight integer NOT NULL DEFAULT 1 CHECK (weight BETWEEN 1 AND 100),
    semantic_desc text NOT NULL,
    acl_roles text[] NOT NULL DEFAULT '{}',
    UNIQUE (relation_key, position),
    FOREIGN KEY (src_table, src_col) REFERENCES public.meta_columns,
    FOREIGN KEY (dst_table, dst_col) REFERENCES public.meta_columns
);
CREATE INDEX IF NOT EXISTS idx_meta_relations_src ON public.meta_relations (src_table);
CREATE INDEX IF NOT EXISTS idx_meta_relations_dst ON public.meta_relations (dst_table);

CREATE TABLE IF NOT EXISTS public.meta_knowledge_assets (
    asset_id text PRIMARY KEY,
    asset_type text NOT NULL CHECK (asset_type IN ('METRIC', 'DOC', 'DIALECT_RULE')),
    version text NOT NULL DEFAULT 'v1.0',
    title text NOT NULL,
    summary text NOT NULL DEFAULT '',
    content text NOT NULL,
    anchor_tables text[] NOT NULL DEFAULT '{}',
    time_field jsonb,
    acl_roles text[] NOT NULL DEFAULT '{}',
    asset_tokens text NOT NULL DEFAULT '',
    asset_tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', asset_tokens)) STORED,
    search_text text GENERATED ALWAYS AS (title || ' ' || summary) STORED,
    asset_vec vector(1024)
);
CREATE INDEX IF NOT EXISTS idx_meta_know_tsv ON public.meta_knowledge_assets USING gin (asset_tsv);
CREATE INDEX IF NOT EXISTS idx_meta_know_trgm ON public.meta_knowledge_assets USING gin (search_text gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_meta_know_vec ON public.meta_knowledge_assets USING hnsw (asset_vec vector_cosine_ops);

CREATE TABLE IF NOT EXISTS public.meta_enum_dict (
    table_name text NOT NULL,
    column_name text NOT NULL,
    -- Empty scope denotes an explicitly certified scope-invariant enum.
    scope_key text NOT NULL,
    enum_values jsonb NOT NULL CHECK (jsonb_typeof(enum_values) = 'array'),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (table_name, column_name, scope_key),
    FOREIGN KEY (table_name, column_name) REFERENCES public.meta_columns
);

CREATE OR REPLACE VIEW public.v_searchable_assets WITH (security_invoker = true) AS
SELECT 'table:' || t.table_name AS id, 'TABLE'::text AS kind, t.table_name AS asset_id,
       t.relation_name AS title, t.summary, t.domain_id, t.grain,
       ARRAY[t.table_name] AS anchor_tables, t.acl_roles, d.acl_roles AS domain_roles,
       t.search_text AS raw_text, t.search_tsv AS tsv, t.summary_vec AS vec
FROM public.meta_tables AS t
JOIN public.meta_domains AS d USING (domain_id)
UNION ALL
SELECT 'knowledge:' || k.asset_id, k.asset_type, k.asset_id, k.title, k.summary,
       NULL::text, NULL::text, k.anchor_tables, k.acl_roles, NULL::text[],
       k.search_text, k.asset_tsv, k.asset_vec
FROM public.meta_knowledge_assets AS k;
