#!/usr/bin/env bash
# Workspace-level coverage + CRAP-quality report.
#
# Pipeline:
#   1. cargo llvm-cov --workspace (+ solver --no-default-features) → lcov
#   2. lcov-merge-monomorphizations.awk                  → de-phantom'd lcov
#   3. cargo crap --workspace                            → human-readable report
#
# Generated files land in rust/target/ (gitignored).
#
# Excludes:
#   - server/src/unfurl_types.rs is generated from the OpenAPI spec via
#     build.rs; manual tests would just rot on regeneration. Skip it.
#   - build.rs scripts run at compile time, not from tests — their CRAP
#     score is meaningless.
#   - tests/**: integration-test files never appear in cargo llvm-cov's
#     report at all, so every function in them scores as 0%-covered
#     ("missing" is pessimistic by default) no matter how often it runs.
#     CRAP measures risk of untested production code; test code is exempt.
#   - test_*: unit-test functions inside src files, same reasoning.
#   - dump_*: debug/diagnostic dumpers tend to be branchy and lightly
#     exercised; they're not on a real risk surface.
#
# Modes:
#   default     — build with `-C instrument-coverage`, run the cargo test
#                 suite, then report. Use this locally for a one-shot run.
#   --report-only — assume `.profraw` files already exist under target/
#                 (e.g. produced by an earlier `cargo llvm-cov show-env`
#                 + tox + cargo test sequence in CI), skip the build/run
#                 step, and go straight to lcov export + crap.
#   --lcov-dir DIR — gate the lcov reports in DIR (*.info) together, as
#                 CI does with its tox and cargo test jobs' reports, merged
#                 by lcov-union.awk.
#   --package NAME (repeatable, default mode only) — run only those crates'
#                 tests and score only those crates. A function's score only
#                 moves when its code or the tests reaching it change, so a
#                 change confined to these crates doesn't need the whole
#                 workspace (git-sync's segments harnesses take most of its
#                 time). It reports only functions in files changed since
#                 HEAD, i.e. the change about to be committed, untracked
#                 files included; set COVERAGE_BASE to a ref (e.g. HEAD~3)
#                 to gate commits already made. Another
#                 crate's tests can cover these crates' other code (git-sync's
#                 reach unfurl-merge's markdown.rs), and a scoped run doesn't
#                 run them. CI's full run still gates everything. unfurl-py's
#                 tests can't run under cargo, so it is scored uncovered.
#
# Args: anything after the mode (or all args in default mode) is
# passed through to cargo crap. Defaults to `--top 30` when none are given.
# Examples:
#   ./rust/dev/coverage.sh
#   ./rust/dev/coverage.sh --top 50
#   ./rust/dev/coverage.sh --report-only --fail-above
#   ./rust/dev/coverage.sh --package unfurl-merge --threshold 40 --fail-above --min 20
#
# Env (optional):
#   UNFURL_TEST_REDIS_URL   — set to also exercise Redis-gated server and
#                             git-sync integration tests; otherwise those
#                             tests early-return and the corresponding
#                             functions stay at 0% coverage.
#   UNFURL_TEST_PG_URL      — same for the Postgres backend. The postgres
#                             feature is on by default, so `find_pg` and
#                             `find_many_pg` are compiled either way; without
#                             this they are never run and report 0%.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RAW_LCOV="$WORKSPACE_ROOT/target/lcov.raw.info"
CLEAN_LCOV="$WORKSPACE_ROOT/target/lcov.clean.info"

REPORT_ONLY=0
LCOV_DIR=
PACKAGES=()
if [ "${1:-}" = "--report-only" ]; then
    REPORT_ONLY=1
    shift
elif [ "${1:-}" = "--lcov-dir" ]; then
    LCOV_DIR="$(cd "$2" && pwd)"
    shift 2
fi
while [ "${1:-}" = "--package" ]; do
    PACKAGES+=("$2")
    shift 2
done

cd "$WORKSPACE_ROOT"

if [ -n "$LCOV_DIR" ]; then
    echo "==> merging $LCOV_DIR/*.info"
    awk -f "$SCRIPT_DIR/lcov-union.awk" "$LCOV_DIR"/*.info > "$RAW_LCOV"
elif [ "$REPORT_ONLY" -eq 1 ]; then
    echo "==> cargo llvm-cov report (merging existing .profraw files)"
    cargo llvm-cov report --lcov --output-path "$RAW_LCOV"
elif [ "${#PACKAGES[@]}" -gt 0 ]; then
    TEST_ARGS=()
    for package in "${PACKAGES[@]}"; do
        [ "$package" = unfurl-py ] || TEST_ARGS+=(-p "$package")
    done
    echo "==> cargo llvm-cov ${TEST_ARGS[*]:-(no runnable tests)}"
    cargo llvm-cov clean --workspace
    if [ "${#TEST_ARGS[@]}" -gt 0 ]; then
        cargo llvm-cov --no-report "${TEST_ARGS[@]}"
        cargo llvm-cov report --lcov --output-path "$RAW_LCOV"
    else
        : > "$RAW_LCOV"
    fi
else
    # unfurl-py is left out: its default `python` feature is
    # pyo3/extension-module, which doesn't link outside a python extension
    # build. Every other crate is measured with its defaults on -- which is
    # how unfurl-server gets its postgres code covered.
    echo "==> cargo llvm-cov --workspace (but unfurl-py)"
    cargo llvm-cov clean --workspace
    cargo llvm-cov --no-report --workspace --exclude unfurl-py
    cargo llvm-cov report --lcov --output-path "$RAW_LCOV"
fi

echo "==> filtering monomorphization phantoms via awk"
awk -f "$SCRIPT_DIR/lcov-merge-monomorphizations.awk" "$RAW_LCOV" > "$CLEAN_LCOV"

if [ "$#" -eq 0 ]; then
    set -- --top 30
fi

CRAP_EXCLUDES=(
    --exclude '**/unfurl_types.rs'
    --exclude '**/cloudmap_types.rs'
    --exclude '**/build.rs'
    --exclude 'tests/**'
    --allow 'test_*'
    --allow 'dump_*'
)

if [ "${#PACKAGES[@]}" -gt 0 ]; then
    base="${COVERAGE_BASE:-HEAD}"
    status=0
    for package in "${PACKAGES[@]}"; do
        crate_dir="$(cargo metadata --no-deps --format-version 1 | python3 -c '
import json, os, sys
name = sys.argv[1]
for pkg in json.load(sys.stdin)["packages"]:
    if pkg["name"] == name:
        print(os.path.dirname(pkg["manifest_path"]))
' "$package")"
        if [ -z "$crate_dir" ]; then
            echo "no workspace package named $package" >&2
            exit 2
        fi
        # hide every .rs file in the crate this change didn't touch
        UNCHANGED=()
        while IFS= read -r path; do
            UNCHANGED+=(--exclude "$path")
        done < <(
            cd "$crate_dir" && python3 -c '
import subprocess, sys
base = sys.argv[1]
def files(*args):
    out = subprocess.run(["git", *args, "--", "."], capture_output=True, text=True, check=True).stdout
    return {line for line in out.splitlines() if line.endswith(".rs")}
changed = files("diff", "--name-only", "--relative", base) | files("ls-files", "--others", "--exclude-standard")
for path in sorted(files("ls-files") - changed):
    print(path)
' "$base"
        )
        echo "==> cargo crap $package (files changed since $base)"
        cargo crap --path "$crate_dir" --lcov "$CLEAN_LCOV" "${CRAP_EXCLUDES[@]}" "${UNCHANGED[@]}" "$@" || status=$?
    done
    exit "$status"
fi

echo "==> cargo crap (excluding generated code)"
# `--exclude` globs are matched per-crate under `--workspace`, so the
# pattern needs to be `**/` rather than a workspace-rooted path.
cargo crap \
    --workspace \
    --lcov "$CLEAN_LCOV" \
    "${CRAP_EXCLUDES[@]}" \
    "$@"
