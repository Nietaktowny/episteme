DELETE FROM tasks WHERE note_path = ANY(CAST($paths AS text[])) RETURNING task_id
