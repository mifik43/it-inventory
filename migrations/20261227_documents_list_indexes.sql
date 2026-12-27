-- Stable paging for document lists; no changes to document data.
DO $$
BEGIN
    IF to_regclass('documents') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS ix_documents_org_updated_id ON documents (organization_id, updated_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS ix_documents_updated_id ON documents (updated_at DESC, id DESC);
    END IF;
END $$;
