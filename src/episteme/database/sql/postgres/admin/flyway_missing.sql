-- Whether Flyway keeps no history in Episteme's schema.
SELECT to_regclass($name) IS NULL AS missing
