-- Every string value in each record's JSON, one per line, with ASCII letters
-- lowered, in a contentless FTS5 trigram index: `RecordQuery::text` searches
-- it with MATCH. Triggers keep it current, and the INSERT fills it for the
-- rows already there. Object keys and non-string values stay out (`json_tree`
-- gives a key in its `key` column, and a string's type as 'text'). `lower()`
-- folds only ASCII letters, so the index matches case that way on its own.
CREATE VIRTUAL TABLE record_text USING fts5(
  body, content='', contentless_delete=1, tokenize='trigram case_sensitive 1');

CREATE TRIGGER record_text_insert AFTER INSERT ON record BEGIN
  INSERT INTO record_text(rowid, body)
  SELECT new.id, (SELECT lower(group_concat(value, char(10)))
                  FROM json_tree(new.json) WHERE type = 'text');
END;

-- `rebase_edit` sets a rebased tombstone's json to its base; its UPDATE lists
-- `json` for every edit, so the WHEN skips the ones it leaves as they were
CREATE TRIGGER record_text_update AFTER UPDATE OF json ON record
WHEN old.json IS NOT new.json BEGIN
  DELETE FROM record_text WHERE rowid = old.id;
  INSERT INTO record_text(rowid, body)
  SELECT new.id, (SELECT lower(group_concat(value, char(10)))
                  FROM json_tree(new.json) WHERE type = 'text');
END;

CREATE TRIGGER record_text_delete AFTER DELETE ON record BEGIN
  DELETE FROM record_text WHERE rowid = old.id;
END;

INSERT INTO record_text(rowid, body)
SELECT id, (SELECT lower(group_concat(value, char(10)))
            FROM json_tree(record.json) WHERE type = 'text')
FROM record;
