ALTER TABLE public.meta_relations
    ADD COLUMN cardinality text NOT NULL DEFAULT 'unknown',
    ADD CONSTRAINT meta_relations_cardinality
        CHECK (cardinality IN ('unknown', 'one_to_one', 'many_to_one', 'one_to_many', 'many_to_many'));
