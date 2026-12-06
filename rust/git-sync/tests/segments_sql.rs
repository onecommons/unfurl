//! The segment design's SQL implementation against the in-memory one
//! (docs/segments-implementation.md §2).
//!
//! Runs the model test's histories with the model's git mirrored into a
//! real repository, which is what the SQL implementation reads. Until
//! that implementation exists, it checks the mirror itself: every commit
//! reads back as the model's tree, and every checkout is at its
//! worktree's head with the model's working tree on disk.

use std::cell::Cell;
use std::collections::{BTreeMap, BTreeSet};
use std::io::Write;
use std::path::{Path, PathBuf};

use proptest::prelude::*;
use unfurl_git_sync::{
    ConflictState, Cursor, DataFormat, DbConfig, Exported, FacetPath, FacetSpec, FormatRegistry,
    Record, RecordQuery, Resolution, ScanOptions, SyncedRepo, WorktreeFilter,
};

include!("segments/common.rs");
include!("segments/imp.rs");
include!("segments/model.rs");
include!("segments/world.rs");
include!("segments/git_mirror.rs");
include!("segments/sql_world.rs");

thread_local! {
    /// Histories run against SQL, and those skipped for an operation it
    /// doesn't run yet.
    static SQL_RUNS: Cell<(u64, u64)> = const { Cell::new((0, 0)) };
}

fn run(ops: &[Op]) {
    let mut world = World::new();
    world.check(0, &Op::NewUser);
    let mut mirror = GitMirror::new();
    mirror.sync(&world);
    mirror.check(&world, 0);
    let supported = ops.iter().all(sql_supports);
    SQL_RUNS.with(|n| {
        let (ran, skipped) = n.get();
        n.set(if supported {
            (ran + 1, skipped)
        } else {
            (ran, skipped + 1)
        });
    });
    let mut sql = supported.then(|| SqlWorld::new(&mirror));
    if let Some(sql) = &mut sql {
        sql.check(&world, 0);
        sql.check_merge_bases(&world, &mirror, 0);
    }
    for (i, op) in ops.iter().enumerate() {
        let before = Before::of(&world, op);
        world.apply(op);
        world.check(i + 1, op);
        if let Some(sql) = &mut sql {
            sql.apply(op, &world, &mut mirror, &before);
        }
        mirror.sync(&world);
        mirror.check(&world, i + 1);
        if let Some(sql) = &mut sql {
            if !matches!(
                op,
                Op::External(..)
                    | Op::Move(..)
                    | Op::DiskEdit(..)
                    | Op::DiskRevert(..)
                    | Op::Rebuild(..)
                    | Op::Rebase(..)
                    | Op::Merge(..)
                    | Op::Integrate(..)
                    | Op::MergeUpstream(..)
                    | Op::Revert(..)
            ) {
                // a step that changed nothing on disk or in git is taken in
                // by the next scan anyway: check it's a no-op
                sql.scan(before.w, false);
            }
            sql.check(&world, i + 1);
            sql.check_merge_bases(&world, &mirror, i + 1);
        }
    }
    case_done();
}

/// Exports, and only what the SQL side runs around them.
fn sql_export_op() -> impl Strategy<Value = Op> {
    export_op().prop_filter("the SQL side runs it", ran_before_merges)
}

/// Rebases onto upstream, and only what the SQL side runs around them.
fn sql_integrate_op() -> impl Strategy<Value = Op> {
    integrate_op().prop_filter("the SQL side runs it", sql_supports)
}

/// Record-by-record merges of upstream, and only what the SQL side runs
/// around them.
fn sql_merge_upstream_op() -> impl Strategy<Value = Op> {
    merge_upstream_op().prop_filter("the SQL side runs it", sql_supports)
}

/// Saves of an unchanged value and reverts, and only what the SQL side
/// runs around them.
fn sql_same_content_op() -> impl Strategy<Value = Op> {
    same_content_op().prop_filter("the SQL side runs it", sql_supports)
}

/// Saves without a commit, and only what the SQL side runs around them.
fn sql_save_op() -> impl Strategy<Value = Op> {
    save_op().prop_filter("the SQL side runs it", sql_supports)
}

/// Exports, some failing partway, and only what the SQL side runs.
fn sql_failed_export_op() -> impl Strategy<Value = Op> {
    failed_export_op().prop_filter("the SQL side runs it", ran_before_merges)
}

proptest! {
    // one_worktree's filter rejects ops, more of them than the default
    // allows at a nightly's cases
    #![proptest_config(ProptestConfig {
        max_local_rejects: u32::MAX,
        ..ProptestConfig::with_cases(20)
    })]

    #[test]
    #[ignore]
    fn one_worktree_agrees_with_the_implementation(ops in prop::collection::vec(phase1_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn segments_agree_with_the_implementation(ops in prop::collection::vec(op(), 1..60)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn rebases_agree_with_the_implementation(ops in prop::collection::vec(rebase_op(), 1..60)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn publishing_agrees_with_the_implementation(ops in prop::collection::vec(publish_op(), 1..16)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn exports_agree_with_the_implementation(ops in prop::collection::vec(sql_export_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn integrates_agree_with_the_implementation(ops in prop::collection::vec(sql_integrate_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn upstream_merges_agree_with_the_implementation(ops in prop::collection::vec(sql_merge_upstream_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn failed_exports_agree_with_the_implementation(ops in prop::collection::vec(sql_failed_export_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn same_content_agrees_with_the_implementation(ops in prop::collection::vec(sql_same_content_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    #[ignore]
    fn saves_agree_with_the_implementation(ops in prop::collection::vec(sql_save_op(), 1..40)) {
        run(&ops);
    }
}

// The random tests above are ignored, so these replay the seeds they saved
// in segments_sql.proptest-regressions on every run. A seed regenerates
// its history only under the strategy that saved it, so each copies one.
proptest! {
    #![proptest_config(ProptestConfig::with_cases(0))]

    #[test]
    fn one_worktree_regressions(ops in prop::collection::vec(phase1_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    fn segments_regressions(ops in prop::collection::vec(op(), 1..60)) {
        run(&ops);
    }

    #[test]
    fn rebases_regressions(ops in prop::collection::vec(rebase_op(), 1..60)) {
        run(&ops);
    }

    #[test]
    fn publishing_regressions(ops in prop::collection::vec(publish_op(), 1..16)) {
        run(&ops);
    }

    #[test]
    fn exports_regressions(ops in prop::collection::vec(sql_export_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    fn integrates_regressions(ops in prop::collection::vec(sql_integrate_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    fn upstream_merges_regressions(ops in prop::collection::vec(sql_merge_upstream_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    fn failed_exports_regressions(ops in prop::collection::vec(sql_failed_export_op(), 1..40)) {
        run(&ops);
    }

    #[test]
    fn saves_regressions(ops in prop::collection::vec(sql_save_op(), 1..40)) {
        run(&ops);
    }
}

/// The mirrored repository scans as the model's first commit, through
/// the test format.
#[tokio::test]
async fn mirror_scans_through_the_test_format() {
    let world = World::new();
    let mut mirror = GitMirror::new();
    mirror.sync(&world);
    let mut formats = FormatRegistry::new();
    formats.register(SegTest);
    let sync = SyncedRepo::open(
        &mirror.root,
        DbConfig::Sqlite {
            url: "sqlite::memory:".into(),
        },
        formats,
    )
    .await
    .unwrap();
    sync.update_from_working_dir(ScanOptions::default())
        .await
        .unwrap();
    let records = sync.find_records(&RecordQuery::default()).await.unwrap();
    let got: BTreeMap<Key, Ver> = records
        .iter()
        .map(|r| {
            let file: Key = r.file_path[1..2].parse().unwrap();
            let index: Key = r.key[1..].parse().unwrap();
            let key = file * KEYS_PER_FILE + index;
            (key, r.json["v"].as_u64().unwrap())
        })
        .collect();
    assert_eq!(got, world.git.commits[0]);
    assert!(records.iter().all(|r| r.path == "/r"));
}

include!("segments/histories.rs");
