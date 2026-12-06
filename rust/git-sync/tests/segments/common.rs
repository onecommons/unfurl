// Shared by the segment tests: the model's ids, keys and files, and
// git as the model has it.

type Key = u8;
type Ver = u64;
type RowId = u64;
type SegId = usize;
type Wt = usize;
type CommitId = usize;
/// Another draft's entry, carried to a new row: the content of the row it
/// was on, the draft's segment, and the `key_id` of the edit that made it.
type Entry = (Option<Ver>, SegId, Ver);

/// Where a scanned row's `key_id` can come from, besides the record at
/// its key or a new one.
#[derive(Default)]
struct KeyIds {
    /// The rollup of the commit that set its value.
    named: Option<Ver>,
    /// A record that left the other file in this scan, and its entries.
    moved: Option<(Ver, Vec<Entry>)>,
    /// Ids other keys of the new tree have: no fallback takes one.
    elsewhere: BTreeSet<Ver>,
}

/// A version written, or a tombstone.
#[derive(Clone, Copy)]
struct Value {
    ver: Ver,
    deleted: bool,
}

const MAIN: Wt = 0;
/// The tag on an entry a committed segment holds: no edit made it.
const CHAIN_TAG: Ver = 0;
const KEYS: Key = 6;
const KEYS_PER_FILE: Key = 3;
/// Versions for tombstones the implementation writes on its own (scans,
/// splits) — never compared, kept out of the shared range.
const PRIVATE_VERSIONS: Ver = 1 << 40;

/// Git: each commit's whole tree and parents, first parent first, and for
/// a commit git-sync made, the `key_id` of each record its rollup lists.
#[derive(Default)]
struct Git {
    commits: Vec<BTreeMap<Key, Ver>>,
    parents: Vec<Vec<CommitId>>,
    rollups: Vec<Option<BTreeMap<Key, Ver>>>,
    /// A rebase's replayed commits, each with the commit it copies: its
    /// message, and so its rollup.
    replayed_from: BTreeMap<CommitId, CommitId>,
}

impl Git {
    /// `c` and every commit it descends from.
    fn ancestors(&self, c: CommitId) -> BTreeSet<CommitId> {
        let mut out = BTreeSet::from([c]);
        let mut todo = vec![c];
        while let Some(x) = todo.pop() {
            for &p in &self.parents[x] {
                if out.insert(p) {
                    todo.push(p);
                }
            }
        }
        out
    }

    /// `git merge-base --all a b`: the common ancestors no other one
    /// descends from; none for unrelated histories.
    fn merge_bases(&self, a: CommitId, b: CommitId) -> Vec<CommitId> {
        let common: BTreeSet<CommitId> = self
            .ancestors(a)
            .intersection(&self.ancestors(b))
            .copied()
            .collect();
        common
            .iter()
            .copied()
            .filter(|&c| {
                !common
                    .iter()
                    .any(|&x| x != c && self.ancestors(x).contains(&c))
            })
            .collect()
    }

    /// A commit made outside git-sync: no rollup.
    fn commit(&mut self, tree: BTreeMap<Key, Ver>, parents: Vec<CommitId>) -> CommitId {
        self.commits.push(tree);
        self.parents.push(parents);
        self.rollups.push(None);
        self.commits.len() - 1
    }

    fn commit_with_rollup(
        &mut self,
        tree: BTreeMap<Key, Ver>,
        ids: BTreeMap<Key, Ver>,
        parents: Vec<CommitId>,
    ) -> CommitId {
        self.commits.push(tree);
        self.parents.push(parents);
        self.rollups.push(Some(ids));
        self.commits.len() - 1
    }
}

/// The `key_id` `key` had at `c`, from the rollup of a commit that set
/// its value there: walking back through parents with the same value, the
/// first parent before the others, to the first such commit git-sync made.
/// `None` when it made none of them.
fn rollup_id(git: &Git, key: Key, c: CommitId) -> Option<Ver> {
    let v = git.commits[c].get(&key);
    let mut seen = BTreeSet::from([c]);
    let mut todo = vec![c];
    while let Some(at) = todo.pop() {
        let same: Vec<CommitId> = git.parents[at]
            .iter()
            .copied()
            .filter(|&p| git.commits[p].get(&key) == v)
            .collect();
        if same.is_empty() {
            if let Some(id) = git.rollups[at].as_ref().and_then(|r| r.get(&key)) {
                return Some(*id);
            }
        }
        todo.extend(same.into_iter().rev().filter(|&p| seen.insert(p)));
    }
    None
}

/// Whether `key` holds a record in every commit of `history` from `c` to
/// `h`: if not, the record at `h` needn't be the one at `c`.
fn continuous(git: &Git, history: &[CommitId], key: Key, c: CommitId, h: CommitId) -> bool {
    let (Some(a), Some(b)) = (
        history.iter().position(|&x| x == c),
        history.iter().position(|&x| x == h),
    ) else {
        return false;
    };
    history[a..=b]
        .iter()
        .all(|&x| git.commits[x].contains_key(&key))
}

/// A new record's id when its version is already another record's id, as
/// a merge that brings an old version back can make it. The model's ids
/// are versions; a real row's id is fresh by construction, so this is the
/// harness's, not the design's.
fn fresh_id(ver: Ver, key: Key) -> Ver {
    2 * PRIVATE_VERSIONS + ver * KEYS as Ver + key as Ver
}

/// The id a rebase's replayed edit of `ver` at `key` in worktree `w` takes
/// should it become a new record: its own, as SQL's is its draft's.
fn replayed_id(ver: Ver, key: Key, w: Wt) -> Ver {
    3 * PRIVATE_VERSIONS + (ver * KEYS as Ver + key as Ver) * 256 + w as Ver
}

/// Whether a scan drops an edit at `ver` for the file's value `theirs`: a
/// save that wrote the file up to `written` wrote it, and the file no
/// longer holds it. Shared by both sides, like [`diverges`].
fn saved_replaced(written: Option<Ver>, ver: Ver, deleted: bool, theirs: Option<Ver>) -> bool {
    let ours = (!deleted).then_some(ver);
    written.is_some_and(|v| ver <= v) && theirs != ours
}

/// The written version a save records for a file whose edits are
/// `versions`, each `(key, version)`, of which it put `held` on disk: the
/// highest it put there below every one it didn't.
fn written_version(versions: &[(Key, Ver)], held: &BTreeSet<Key>) -> Option<Ver> {
    let unwritten = versions
        .iter()
        .filter(|(k, _)| !held.contains(k))
        .map(|&(_, v)| v)
        .min();
    versions
        .iter()
        .filter(|&&(k, v)| held.contains(&k) && unwritten.is_none_or(|u| v < u))
        .map(|&(_, v)| v)
        .max()
}

/// The same record name in the other file.
fn other_file(key: Key) -> Key {
    (key + KEYS_PER_FILE) % KEYS
}

fn file_of(key: Key) -> Key {
    key / KEYS_PER_FILE
}

fn keys_of(file: Key) -> std::ops::Range<Key> {
    file * KEYS_PER_FILE..(file + 1) * KEYS_PER_FILE
}

/// What a client's edit knows beyond its value.
#[derive(Clone, Copy, Debug, PartialEq)]
struct Edit {
    /// The value it was made over: committed (`base_commit_id`), or taken
    /// in from the file at its key; `None` for a create.
    base: Option<Ver>,
    /// For a delete, the value it removes (a tombstone's json).
    gone: Option<Ver>,
    /// The commit of the committed row it was made over
    /// (`base_commit_id`); the model doesn't track it.
    base_commit: Option<CommitId>,
    /// The id it takes should it become a new record, for an edit a rebase
    /// replays: it carries the local commit's version, which another
    /// worktree replaying that commit carries too.
    renewed: Option<Ver>,
}

/// Today's three-way decision (`conflict::classify_conflict`), over
/// versions: does the file's value `theirs` diverge from a client's edit?
/// Shared by both sides: what's under test is what each hands it.
fn diverges(ver: Ver, deleted: bool, edit: Edit, theirs: Option<Ver>) -> bool {
    let ours = if deleted { edit.gone } else { Some(ver) };
    match theirs {
        Some(t) if Some(t) == ours => false,
        Some(_) if deleted => true,
        Some(t) => edit.base != Some(t),
        None => !deleted && edit.base.is_some(),
    }
}

/// `c` and every commit it descends from.
fn ancestors_of(git: &Git, c: CommitId) -> BTreeSet<CommitId> {
    let mut out = BTreeSet::from([c]);
    let mut todo = vec![c];
    while let Some(x) = todo.pop() {
        for &p in &git.parents[x] {
            if out.insert(p) {
                todo.push(p);
            }
        }
    }
    out
}

/// Where an export forks (C.20): the latest commit of `line`, a first-parent
/// history oldest first, that each of `bases` descends from or is; its
/// first commit when none is.
fn export_base(git: &Git, line: &[CommitId], bases: &[CommitId]) -> usize {
    let below: Vec<BTreeSet<CommitId>> = bases.iter().map(|&b| ancestors_of(git, b)).collect();
    line.iter()
        .rposition(|c| below.iter().all(|a| a.contains(c)))
        .unwrap_or(0)
}

/// Where a scan lets the file's value win over a pending edit.
#[derive(Clone, Copy, Debug, PartialEq)]
enum FileWins {
    Never,
    /// `ScanOptions::force`: everywhere, standing resolutions included.
    Always,
    /// A `Git-Sync-Resolves-Version` trailer: where the edit diverges and
    /// no resolution stands.
    Diverged,
    /// Resolving a conflict for the file's side: this key, and no other.
    Only(Key),
}
