-- $note_path may be NULL to select the tasks of every note.
SELECT task_id, note_path, line_number, content, state, status_symbol, priority,
       created, start_date, scheduled_date, due_date, done_date, cancelled_date,
       recurring, on_completion, depends_on, source
FROM tasks
WHERE CAST($note_path AS TEXT) IS NULL OR note_path = CAST($note_path AS TEXT)
ORDER BY note_path, line_number
