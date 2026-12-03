-- The sync counter (usn) is left out.
SELECT ntid, ord, name, mtime_secs, config FROM templates ORDER BY ntid, ord
