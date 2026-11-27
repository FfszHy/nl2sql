ALTER TABLE public.meta_catalog_revision
    ADD COLUMN embedding_fingerprint text,
    ADD CONSTRAINT meta_catalog_embedding_fingerprint CHECK (
        embedding_fingerprint IS NULL
        OR (embedding_model IS NOT NULL AND embedding_fingerprint ~ '^[0-9a-f]{64}$')
    );
