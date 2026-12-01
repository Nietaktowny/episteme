-- Applied versions. The rows without a version record other things, such as Flyway creating the schema.
SELECT installed_rank, version, description, script, coalesce(checksum, 0)::text AS checksum, installed_on,
       execution_time AS execution_time_ms
FROM flyway_schema_history
WHERE success AND version IS NOT NULL
ORDER BY installed_rank
