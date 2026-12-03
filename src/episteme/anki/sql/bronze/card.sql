-- A card's scheduling columns as they are, never its content (that is in its note's fields).
SELECT id, nid, did, odid, ord, mod, type, queue, due, odue, ivl, factor, reps, lapses, left, flags, data FROM cards ORDER BY id
