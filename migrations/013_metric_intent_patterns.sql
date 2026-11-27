ALTER TABLE public.meta_knowledge_assets
    ADD COLUMN intent_patterns jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD CONSTRAINT meta_knowledge_intent_patterns CHECK (
        CASE WHEN jsonb_typeof(intent_patterns) = 'array' THEN
            jsonb_array_length(intent_patterns) <= 16
            AND (asset_type = 'METRIC' OR intent_patterns = '[]'::jsonb)
            AND jsonb_array_length(jsonb_path_query_array(intent_patterns,
                'strict $[*] ? (@.type() == "object").keyvalue() ? (@.key == "all_of")
                 .value ? (@.type() == "array") ? (@.size() > 0)'
            )) = jsonb_array_length(intent_patterns)
            AND NOT jsonb_path_exists(intent_patterns,
                'strict $[*] ? (@.type() == "object").keyvalue() ? (
                    (@.key != "all_of" && @.key != "none_of") || @.value.type() != "array"
                )')
            AND NOT jsonb_path_exists(intent_patterns,
                'strict $[*] ? (@.type() == "object").keyvalue().value
                 ? (@.type() == "array") ? (@.size() > 16)')
            AND NOT jsonb_path_exists(intent_patterns,
                'strict $[*] ? (@.type() == "object").keyvalue().value
                 ? (@.type() == "array")[*] ? (@.type() != "string" || @ == "")')
        ELSE false END
    );
