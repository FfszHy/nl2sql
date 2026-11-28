ALTER TABLE public.meta_catalog_revision
    ADD COLUMN IF NOT EXISTS catalog_fingerprint text;
