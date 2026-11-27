ALTER TABLE public.meta_knowledge_assets
    ADD COLUMN source_policies jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD CONSTRAINT meta_knowledge_source_policies CHECK (
        CASE WHEN jsonb_typeof(source_policies) = 'array' THEN
            jsonb_array_length(source_policies) <= 12
            AND (asset_type = 'METRIC' OR source_policies = '[]'::jsonb)
        ELSE false END
    );
