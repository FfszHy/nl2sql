ALTER TABLE public.meta_relations
    ADD COLUMN requires_target_terminal boolean NOT NULL DEFAULT FALSE,
    ADD COLUMN exclusive_group text CHECK (char_length(btrim(exclusive_group)) BETWEEN 1 AND 128);
