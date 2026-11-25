-- Each record's text, one item per line, with ASCII letters lowered, in
-- `record_text` under a trigram GIN index: `RecordQuery::text` searches it
-- with LIKE. `translate` folds A-Z alone, whatever the database's
-- locale, as SQLite's `lower()` does. A table rather than an index on an
-- expression over `record.json`: updates of a record's other columns
-- (`key_id`, `segment_id`, `version`) would re-index the text each time.

-- The pool's 30s statement timeout would cancel the backfill or the index
-- build on a large table, and every start after would try again.
SET LOCAL statement_timeout = 0;

-- The text: the record's key, its object keys that are data rather than
-- field names (with a character outside [A-Za-z0-9_]: URLs, paths, qualified
-- type names), outside its own `type`, then its string values. `-` on a
-- scalar is an error, and a record's json can be one.
CREATE FUNCTION record_body(key text, j jsonb) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT translate(concat_ws(E'\n', key,
      (SELECT string_agg(k #>> '{}', E'\n')
       FROM jsonb_path_query(CASE jsonb_typeof(j) WHEN 'object' THEN j - 'type' ELSE j END,
                             'strict $.** ? (@.type() == "object")'
                             '.keyvalue() ? (@.key like_regex "[^A-Za-z0-9_]").key') k),
      (SELECT string_agg(v #>> '{}', E'\n')
       FROM jsonb_path_query(j, 'strict $.** ? (@.type() == "string")') v)),
    'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
$$;

CREATE TABLE record_text (
  id   BIGINT PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
  body TEXT
);

-- The trigger functions find `record_text` and `record_body` in this
-- schema, whatever the writing session's search_path.
CREATE FUNCTION record_text_inserted() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  INSERT INTO record_text (id, body) VALUES (NEW.id, record_body(NEW.key, NEW.json));
  RETURN NULL;
END
$$;

CREATE TRIGGER record_text_insert AFTER INSERT ON record
  FOR EACH ROW EXECUTE FUNCTION record_text_inserted();

-- `rebase_edit` sets a rebased tombstone's json to its base; its UPDATE lists
-- `json` for every edit, so the WHEN skips the ones it leaves as they were.
-- `relocate` can give an edit a new key and leave its json.
CREATE FUNCTION record_text_rewritten() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
  UPDATE record_text SET body = record_body(NEW.key, NEW.json) WHERE id = NEW.id;
  RETURN NULL;
END
$$;

CREATE TRIGGER record_text_update AFTER UPDATE OF json, key ON record
  FOR EACH ROW WHEN (OLD.json IS DISTINCT FROM NEW.json OR OLD.key IS DISTINCT FROM NEW.key)
  EXECUTE FUNCTION record_text_rewritten();

INSERT INTO record_text (id, body) SELECT id, record_body(key, json) FROM record;

-- pg_trgm where it already is (`db::provision` installs it), else in
-- `public`: each test's schema is its own search_path, and an extension
-- created in one would be dropped with it.
DO $$
DECLARE
  trgm text;
BEGIN
  SELECT n.nspname INTO trgm
  FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
  WHERE e.extname = 'pg_trgm';
  IF trgm IS NULL THEN
    CREATE EXTENSION pg_trgm WITH SCHEMA public;
    trgm := 'public';
  END IF;
  EXECUTE format(
    'CREATE INDEX idx_record_text_trgm ON record_text USING gin (body %I.gin_trgm_ops)',
    trgm);
END
$$;
