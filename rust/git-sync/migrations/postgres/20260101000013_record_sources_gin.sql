-- GIN expression index over the URLs of each record's discovery sources: the
-- keys of a cloudmap `typedURLs` map, not the type references under them.
-- The default jsonb_ops opclass serves the existence operator `?`, which the
-- existence test on `/metadata/discovery/sources/<url>` uses (see
-- `JsonQuery::indexed_key`); `idx_record_json_gin`'s jsonb_path_ops can't
-- serve an existence test. `strict` keeps an array on the path from being
-- unwrapped, and the last argument makes a `null`, missing or non-object
-- `discovery` or `sources` an empty array rather than an error.
-- The query has to spell this expression the same way for the planner to
-- match it (`SOURCE_URLS` in `src/db/record.rs`).
CREATE INDEX idx_record_sources_gin ON record USING GIN (
  jsonb_path_query_array(json, 'strict $.metadata.discovery.sources.keyvalue().key', '{}', true)
);
