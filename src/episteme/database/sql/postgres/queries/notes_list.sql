-- The notes whose path contains $search (any case) and whose type is $type; NULL leaves a filter out. Newest first.
SELECT path, type, status, modified_at FROM vault_notes
WHERE (CAST($search AS TEXT) IS NULL OR path COLLATE "und-x-icu" ILIKE '%' || CAST($search AS TEXT) || '%') AND (CAST($type AS TEXT) IS NULL OR type = CAST($type AS TEXT))
ORDER BY modified_at DESC NULLS LAST, path
