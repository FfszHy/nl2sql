ALTER TABLE public.meta_relations
    ADD COLUMN snapshot_window jsonb,
    ADD CONSTRAINT meta_relations_snapshot_window CHECK (
        snapshot_window IS NULL OR COALESCE(
            jsonb_typeof(snapshot_window) = 'object'
            AND jsonb_typeof(snapshot_window->'valid_from') = 'string'
            AND jsonb_typeof(snapshot_window->'valid_until') = 'string'
            AND char_length(snapshot_window->>'valid_from') BETWEEN 1 AND 63
            AND char_length(snapshot_window->>'valid_until') BETWEEN 1 AND 63
            AND snapshot_window->>'valid_from' <> snapshot_window->>'valid_until',
            false
        )
    );
