ALTER TABLE public.meta_relations
    ADD COLUMN on_predicates text[] NOT NULL DEFAULT '{}',
    ADD COLUMN on_src_columns text[] NOT NULL DEFAULT '{}',
    ADD COLUMN on_dst_columns text[] NOT NULL DEFAULT '{}',
    ADD CONSTRAINT meta_relations_on_fields_present CHECK (
        cardinality(on_predicates) <= 8
        AND array_position(on_predicates, NULL) IS NULL
        AND array_position(on_src_columns, NULL) IS NULL
        AND array_position(on_dst_columns, NULL) IS NULL
        AND (cardinality(on_predicates) = 0)
            = (cardinality(on_src_columns) + cardinality(on_dst_columns) = 0)
    );
