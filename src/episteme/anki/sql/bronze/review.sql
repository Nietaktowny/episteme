-- Bronze keeps the history as Anki wrote it; the sync counter (usn) is left out.
SELECT id, cid, ease, ivl, lastIvl, factor, time, type FROM revlog ORDER BY id
