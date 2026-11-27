ALTER TABLE public.meta_knowledge_assets
    ADD COLUMN required_filters text[] NOT NULL DEFAULT '{}';
