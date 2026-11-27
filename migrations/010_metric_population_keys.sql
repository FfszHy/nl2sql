ALTER TABLE public.meta_knowledge_assets
    ADD CONSTRAINT meta_knowledge_population_keys CHECK (
        CASE
            WHEN calculation IS NULL OR NOT (calculation ? 'population_keys') THEN true
            WHEN jsonb_typeof(calculation->'population_keys') IS DISTINCT FROM 'array' THEN false
            ELSE (calculation->>'calculation_type') = 'ratio'
                AND jsonb_array_length(calculation->'population_keys') BETWEEN 1 AND 12
                AND NOT jsonb_path_exists(calculation, '$.population_keys[*] ? (
                    @.type() != "object"
                    || !exists(@.table_name) || @.table_name.type() != "string" || @.table_name == ""
                    || !exists(@.column_name) || @.column_name.type() != "string" || @.column_name == ""
                )')
        END
    );
