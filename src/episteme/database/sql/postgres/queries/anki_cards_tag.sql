-- A condition: the note has the tag $tag, or a tag below it ('lang' matches 'lang::pl'), in any case.
AND EXISTS (SELECT 1 FROM unnest(tags) AS tagged(tag)
            WHERE lower(tagged.tag COLLATE "und-x-icu") = lower(CAST($tag AS TEXT) COLLATE "und-x-icu")
               OR starts_with(lower(tagged.tag COLLATE "und-x-icu"), lower(CAST($tag AS TEXT) COLLATE "und-x-icu") || '::'))
