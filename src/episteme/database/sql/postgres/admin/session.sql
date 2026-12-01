-- The schema of Episteme comes first, so the SQL names its tables without it; today is this machine's today.
SELECT set_config('search_path', $schema, false), set_config('TimeZone', $timezone, false)
