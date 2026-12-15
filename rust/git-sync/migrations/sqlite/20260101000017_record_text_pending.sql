-- A write no longer indexes a record's text: its triggers queue the record
-- in `record_text_pending`, and `Db::index_pending_text` indexes the queue
-- later. `RecordQuery::text` matches a queued record by its current text
-- and not by the index. A delete still removes the record's index entry at
-- once, and its place in the queue.
--
-- Downgrades aren't supported: an older binary ignores the queue, so its
-- searches miss the queued records.
CREATE TABLE record_text_pending (id INTEGER PRIMARY KEY);

DROP TRIGGER record_text_insert;
CREATE TRIGGER record_text_insert AFTER INSERT ON record BEGIN
  INSERT OR IGNORE INTO record_text_pending(id) VALUES (new.id);
END;

-- `rebase_edit` sets a rebased tombstone's json to its base; its UPDATE lists
-- `json` for every edit, so the WHEN skips the ones it leaves as they were.
-- `relocate` can give an edit a new key and leave its json.
DROP TRIGGER record_text_update;
CREATE TRIGGER record_text_update AFTER UPDATE OF json, key ON record
WHEN old.json IS NOT new.json OR old.key IS NOT new.key BEGIN
  INSERT OR IGNORE INTO record_text_pending(id) VALUES (new.id);
END;

DROP TRIGGER record_text_delete;
CREATE TRIGGER record_text_delete AFTER DELETE ON record BEGIN
  DELETE FROM record_text WHERE rowid = old.id;
  DELETE FROM record_text_pending WHERE id = old.id;
END;
