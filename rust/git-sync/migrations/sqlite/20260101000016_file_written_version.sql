-- The highest version of an edit a save put in the file since a commit last
-- took the file's rows: a scan drops an edit at or below it whose value the
-- file no longer holds, as the file has the last word on what a save wrote.
-- NULL when no save has written the file since.
ALTER TABLE file ADD COLUMN written_version INTEGER;
