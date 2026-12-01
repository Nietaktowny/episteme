-- The paths of the notes whose path or type contains $search (any case); every path when $search is NULL.
SELECT path FROM vault_notes
WHERE CAST($search AS TEXT) IS NULL OR path COLLATE "und-x-icu" ILIKE '%' || CAST($search AS TEXT) || '%' OR type COLLATE "und-x-icu" ILIKE '%' || CAST($search AS TEXT) || '%'
ORDER BY path
