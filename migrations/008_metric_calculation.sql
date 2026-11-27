ALTER TABLE public.meta_knowledge_assets
    ADD COLUMN calculation jsonb,
    ADD CONSTRAINT meta_knowledge_calculation CHECK (
        calculation IS NULL OR COALESCE(
            asset_type = 'METRIC'
            AND jsonb_typeof(calculation) = 'object'
            AND calculation->>'calculation_type' IN ('ratio', 'sum', 'count', 'average', 'other')
            AND jsonb_typeof(calculation->'numerator') = 'string'
            AND char_length(calculation->>'numerator') BETWEEN 1 AND 2000
            AND CASE WHEN calculation->>'calculation_type' = 'ratio' THEN
                jsonb_typeof(calculation->'denominator') = 'string'
                AND char_length(calculation->>'denominator') BETWEEN 1 AND 2000
            ELSE calculation->>'denominator' IS NULL END,
            false
        )
    );
