DELETE FROM notes WHERE path = ANY(CAST($paths AS text[])) RETURNING path
