-- Each record's text, one item per line, with ASCII letters lowered, in a
-- contentless FTS5 trigram index: `RecordQuery::text` searches it with MATCH.
-- Triggers keep it current, and the INSERT fills it for the rows already
-- there. `lower()` folds only ASCII letters, so the index matches case that
-- way on its own.
CREATE VIRTUAL TABLE record_text USING fts5(
  body, content='', contentless_delete=1, tokenize='trigram case_sensitive 1');

-- The text: the record's key, its object keys that are data rather than
-- field names (with a character outside [A-Za-z0-9_]: URLs, paths, qualified
-- type names), outside its own `type`, then its string values. `json_tree`
-- gives an object key as text and an array index as an integer; it has a
-- hidden `json` column, so `record.json` is spelled out.
CREATE VIEW record_body(id, body) AS
SELECT record.id, lower(concat_ws(char(10), record.key,
  (SELECT group_concat(t.key, char(10))
   FROM json_tree(jsonb_remove(record.json, '$.type')) t
   WHERE typeof(t.key) = 'text' AND t.key GLOB '*[^A-Za-z0-9_]*'),
  (SELECT group_concat(t.value, char(10))
   FROM json_tree(record.json) t WHERE t.type = 'text')))
FROM record;

CREATE TRIGGER record_text_insert AFTER INSERT ON record BEGIN
  INSERT INTO record_text(rowid, body) SELECT id, body FROM record_body WHERE id = new.id;
END;

-- `rebase_edit` sets a rebased tombstone's json to its base; its UPDATE lists
-- `json` for every edit, so the WHEN skips the ones it leaves as they were.
-- `relocate` can give an edit a new key and leave its json.
CREATE TRIGGER record_text_update AFTER UPDATE OF json, key ON record
WHEN old.json IS NOT new.json OR old.key IS NOT new.key BEGIN
  DELETE FROM record_text WHERE rowid = old.id;
  INSERT INTO record_text(rowid, body) SELECT id, body FROM record_body WHERE id = new.id;
END;

CREATE TRIGGER record_text_delete AFTER DELETE ON record BEGIN
  DELETE FROM record_text WHERE rowid = old.id;
END;

INSERT INTO record_text(rowid, body) SELECT id, body FROM record_body;
