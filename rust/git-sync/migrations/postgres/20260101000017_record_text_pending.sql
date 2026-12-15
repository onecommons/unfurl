-- A write no longer indexes a record's text: its triggers queue the record
-- in `record_text_pending`, and `Db::index_pending_text` indexes the queue
-- later. `RecordQuery::text` matches a queued record by its current text
-- and not by the index. A delete still removes the record's index entry at
-- once, and its place in the queue, both by cascade.
--
-- Downgrades aren't supported: an older binary ignores the queue, so its
-- searches miss the queued records.
CREATE TABLE record_text_pending (
  id BIGINT PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE
);

-- The trigger functions find `record_text_pending` in this schema, whatever
-- the writing session's search_path.
CREATE OR REPLACE FUNCTION record_text_inserted() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  INSERT INTO record_text_pending (id) VALUES (NEW.id) ON CONFLICT DO NOTHING;
  RETURN NULL;
END
$$;

CREATE OR REPLACE FUNCTION record_text_rewritten() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  INSERT INTO record_text_pending (id) VALUES (NEW.id) ON CONFLICT DO NOTHING;
  RETURN NULL;
END
$$;
