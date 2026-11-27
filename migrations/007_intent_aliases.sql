ALTER TABLE public.meta_relations
    ADD COLUMN role_aliases text[] NOT NULL DEFAULT '{}',
    ADD CONSTRAINT meta_relations_role_aliases CHECK (
        cardinality(role_aliases) <= 16 AND array_position(role_aliases, NULL) IS NULL
    );

ALTER TABLE public.meta_knowledge_assets
    ADD COLUMN intent_aliases text[] NOT NULL DEFAULT '{}',
    ADD CONSTRAINT meta_knowledge_intent_aliases CHECK (
        cardinality(intent_aliases) <= 16
        AND array_position(intent_aliases, NULL) IS NULL
        AND (asset_type = 'METRIC' OR cardinality(intent_aliases) = 0)
    );
