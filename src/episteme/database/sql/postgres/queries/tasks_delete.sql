DELETE FROM tasks WHERE task_id = ANY(CAST($task_ids AS text[])) RETURNING task_id
