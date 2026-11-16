-- The path prefix a branch owns, ending in `/`: the files under it are its
-- to write, and the rest of its family's worktrees write them only by
-- merging it. NULL for a worktree that owns none.
ALTER TABLE worktree ADD COLUMN owned_prefix TEXT;
