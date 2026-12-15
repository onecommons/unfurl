# unfurl-git-sync

Sync JSON/YAML files tracked in a git repository into SQLite (default) or
Postgres via gitoxide and sqlx.

## Features

- **Scan:** indexes a git working tree's YAML, JSON, JSON5/JSONC and
  Markdown (with embedded YAML) files into SQL, re-parsing only files
  whose bytes changed. A file that fails to parse is reported, not
  fatal. YAML is read as YAML 1.2: only `true` and `false` are
  booleans, so `yes`, `on` and `y` are strings.
- **Record oriented:** documents are split into records by
  application-level schemas.
- **Pluggable formats:** a `DataFormat` trait describes an application
  schema; the cloudmap format ships built in.
- **Query:** find records by path and json filter, facets, and follow
  aliases and cross-references between them, in one worktree or across
  several: by origin and branch, or a list of worktree ids
  (`WorktreeFilter`). A read across leaves out a version unchanged since
  its merge base with another worktree that has changed it since, as
  git's three-dot diff would.
- **Text search:** `RecordQuery::text` finds records with a string value
  that contains some text, ignoring the case of ASCII letters, through a
  trigram index on each backend. The text needs 3 letters or digits in a
  row, and no line break. A write queues its records' text rather than
  indexing it; a search matches a queued record by its text as it is now.
  `Db::index_pending_text` indexes the queue, and with
  `Db::index_text_in_background` on, every write starts a task on the
  Tokio runtime it runs on that indexes it.
- **CRUD:** create, update, upsert and delete records, singly or in
  batches, with git commits as optimistic-concurrency tokens.
- **Write back:** saves edits to the files in place, keeping untouched
  keys' order, comments and prose, and commits them with a message that
  records who made each change and why. What it writes is YAML as ruamel
  writes it, with a few deliberate differences: a string a YAML 1.1 reader
  would take for a boolean, such as `yes`, is written quoted, a multi-line
  string is a literal block, and a long double-quoted string isn't
  wrapped (the full list is in
  [docs/cloudmapdb-on-git-sync.md](docs/cloudmapdb-on-git-sync.md)).
- **Conflicts:** when the file and an unsaved edit both change a record,
  neither is overwritten; the file's value is kept as a conflict to
  resolve.
- **Worktrees and branches:** each git worktree keeps its own view,
  sharing unchanged history with the others in its family (branches
  and forks) through segments ([design](docs/branch-segments.md)).
  A rewritten HEAD (rebase, reset) is rebuilt from the new history; a
  worktree whose branch changed is refused. Record ids stay stable
  across commits and forks. Deleting a worktree compacts its family's
  shared history.
- **Change feed:** a version watermark lets clients read only what
  changed since their last read, and tells them when to re-read.
- **Repositories:** facts about a repository rather than one of its
  branches are kept per origin in the `repository` table, which every
  worktree of it reads: whether it's public or private
  (`Db::set_visibility`), and its default branch, which opening a
  checkout records from its `origin/HEAD` (`Worktree::default_branch()`,
  `main` until one is recorded).
- **Untrusted checkouts:** `SyncedRepo::open_with(.., Trust::Reduced)`
  opens a checkout someone else can write without acting on its own git
  config: gix ignores it but for the user's name and email, and git-sync
  reads only its remotes' urls from it, as data (`git::Opener`).
  `SyncedRepo::open` trusts it fully, as before.

## Conflicts

A conflict is a record that changed both in the database, as an edit not
yet saved to its file, and in the file. Neither value is overwritten:
the edit stays pending, and the file's value is kept beside it as a
conflict row.

How each operation treats one:

- **Scan** (`update_from_working_dir`): takes in the file's changes.
  Where a pending edit and the file disagree about a record, it records
  the file's value as a conflict instead of taking it in, and reports it
  in `SyncOutcome::conflicts`. A commit made outside git-sync that
  changes such a record is found the same way.
- **Reads:** return the pending edit. `list_conflicts`, or a query with
  `include_conflicts`, also returns the file's value, marked as a
  conflict.
- **Save** (`write_file`, `save_changes`): writes every other pending
  edit, but leaves a conflicted record's value in the file as it is. The
  conflict is reported in the outcome; it isn't an error.
- **Commit** (`commit_repository(message, CommitOptions)`): scans first, so a hand edit is taken
  in (and may become a conflict) before anything is written. The commit
  carries what is on disk, so the file's value: the conflict row is
  stamped with the commit, and the pending edit stays pending. When the
  file already matches `HEAD`, nothing is committed and it returns
  `None`; a standing conflict never produces empty commits.
- **A plain write** to a conflicted record changes the pending edit and
  leaves the conflict standing.

A conflict lasts until `resolve_conflict` settles it:

- `Resolution::Ours` keeps the pending edit. The next save writes it to
  the file, unless the file has changed again since, which reopens the
  conflict.
- `Resolution::Theirs` takes the file's value and drops the pending edit.
- `Resolution::Merged` takes a value supplied with the resolution.
- `Resolution::Delete` deletes the record; the next save removes it
  from the file.

To resolve them in git instead, `export_conflicts(branch)` moves the
edits under unresolved conflicts to a new branch, with no checkout,
forked where they were made and committed there; the worktree resolves
each for the file. Merging that branch back conflicts in git where the
records did. `commit_repository` does the same with
`CommitOptions::conflicts_to_branch`, exporting what its scan finds
before it commits.

Two ways to let the file win without resolving each record:

- When the commit that last changed a file has a
  `Git-Sync-Resolves-Version: N` trailer, the next scan lets the file
  win over its diverging edits made at version `N` or earlier, unless
  they were already resolved.
- `ScanOptions::force` makes the file win over every pending edit, and
  drops every conflict.

When git itself moves:

- **New commits on top of `HEAD`** (a pull, a commit made outside
  git-sync) are taken in by the next scan, and conflict with pending
  edits as a hand edit would.
- **A rewritten `HEAD`** (rebase, reset): the next scan first rebuilds
  the database's committed view from the new history. Pending edits are
  kept. One to a record the rewrite left alone stays pending as it was;
  one to a record whose value the rewrite changed becomes a conflict
  with the new value, as a hand edit would. When the edit's base commit
  can't be found any more, it counts as changed, so a rewrite can report
  a conflict that isn't one but never drops an edit.
- **`HEAD` moving during a commit** fails it with `Error::HeadMoved`,
  and nothing is committed. A retry scans the new `HEAD` first; the
  server retries once on its own.

The internals are in the design doc: [the commit
fold](docs/branch-segments.md#44-commit) and [conflict
rows](docs/branch-segments.md#411-conflicts).

## User branches

A user branch holds one project's submissions to a shared cloud map. It
owns a path prefix, such as `submitted/<project>/`
(`set_owned_prefix`). The branch can't write outside its prefix
(`Error::OutOfScope`), and main's writes under it go to the branch's
draft.

- **Reads:** `layers(&[worktree_id])` reads main with the branch over
  it: the branch's records under its prefix, and main's elsewhere
  (`find_records`, `facet_records`, `list_changes`). These reads fail
  with `Error::Stale` while main has changes under the prefix that the
  branch hasn't taken in. A query's `worktrees`, by id, adds worktrees of
  other families, one of each, read whole beside the two.
- **Without a checkout:** `fork_branch` makes a branch that exists only
  in the database. `apply_batch_on` writes to it, `commit_branch`
  commits its draft and points its ref at the commit, and
  `rebase_branch` brings it up to a commit that merged it, keeping its
  pending edits. `reset_branch` brings it to a commit that holds a copy
  of its changes instead, as after a squash merge: its commits drop out,
  with any records only they held.
- **After a merge:** when a scan of main takes in a merge that brought
  in a user branch's commit, directly or under a reviewer's commits, it
  rebases that branch onto main. When it changes the files under a
  branch's prefix to exactly those of the branch's commit, as a squash
  or rebase merge does, it resets the branch onto main. When it changes
  them otherwise, as a reviewer's later fix on main does, it rebases the
  branch, if main holds the branch's commits. It lists them in
  `SyncOutcome::caught_up`, and leaves alone a branch with a checkout,
  and one that committed again after the commit merged.

### Merging submissions on GitLab

Set the cloud map project's merge method to **Merge commit** and its
squash option to **Do not allow**. A squash merge puts a copy of the
branch's changes on main, not the branch's commits. So do the
fast-forward and semi-linear methods once main has moved, since they
need the branch rebased onto main first, which copies its commits.

Main's scan still catches the branch up when the copy matches the
branch's files. When it doesn't, as after a reviewer's change, the
branch stays stale: its layered reads fail, and `rebase_branch` refuses
it, until something that knows the merge happened, such as the merge
request's state, calls `reset_branch`. A squash message template such as
`%{all_commits}` doesn't help: it copies the commits' messages, not the
commits.

## Cargo features

- `default = []` — SQLite is always compiled in.
- `sqlite` — (no-op; SQLite is always available).
- `postgres` — opt in to a Postgres backend.
  With it, `db::provision(app_url, app_password, &admin)` creates the
  role and database `app_url` names, connected as the admin, before
  `Db::connect` migrates as the role: a role that exists has its
  password set, sent as a SCRAM-SHA-256 verifier, unless it is
  privileged, and a database that exists is left as it is. It also
  installs the `pg_trgm` extension in the database.

  A database `provision` creates is UTF-8, with collation `C` and a
  UTF-8 `LC_CTYPE`: the first of `C.UTF-8`, `C.utf8`, `en_US.UTF-8` and
  `en_US.utf8` the server has, else it refuses. Collation `C` sorts
  byte-wise and lets B-tree indexes serve prefix matches. A UTF-8
  `LC_CTYPE` lets `pg_trgm` index letters outside ASCII: under ctype `C`
  it ignores them, and a text search for them reads every record. A
  database that exists keeps its locale, which can't change in place, so
  `provision` and `Db::connect` warn when its ctype isn't UTF-8. To fix
  one, recreate it, for example with `CREATE DATABASE ... TEMPLATE
  template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C.UTF-8'`, and
  restore into it.

  Migration 15, which adds text search, needs `pg_trgm`. Without
  `provision`, install it as an admin first, or the role needs `CREATE`
  on the database; otherwise the migration fails and `Db::connect` with
  it. The migration copies every record's text and builds its index in
  one transaction, and writes to records wait until it commits: about
  20 seconds for 38,000 records.

## Status

Cloudmap support, SQLite and Postgres backends, per-worktree views with
shared segments, and user branches. The server's endpoints for user
branches are next.

## Notes

- SQLite ≥ 3.45 is required for JSONB (`jsonb()`/`json()` builtins);
  startup verifies the bundled version.

## Tests

```bash
cargo test -p unfurl-git-sync # SQLite only
UNFURL_TEST_PG_URL="postgres://localhost/unfurl_test" \
  cargo test -p unfurl-git-sync --features postgres
```
