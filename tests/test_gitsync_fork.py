"""A forked child and the git-sync handles its parent opened: freeing,
using or closing one doesn't crash the child, which can open its own."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_rust = pytest.importorskip("unfurl._rust")
if not hasattr(_rust, "GitSyncDB"):
    pytest.skip("built without the cloudmap-sync feature", allow_module_level=True)
if not hasattr(os, "fork"):
    pytest.skip("no os.fork on this platform", allow_module_level=True)

# Forks in a subprocess, so a child that crashes or hangs fails the test
# rather than pytest; each child's alarm bounds a hang.
SCRIPT = r"""
import gc, json, os, signal, sys
from unfurl._rust import GitSyncDB, GitSyncError

gc.disable()  # leave the cycle for the child's collector, as a busy parent does
root = sys.argv[1]


def open_db(name):
    d = os.path.join(root, name)
    os.makedirs(d)
    with open(os.path.join(d, "cloudmap.yaml"), "w") as f:
        f.write("apiVersion: unfurl/v1alpha1\nkind: CloudMap\nrepositories: {}\n")
    db = GitSyncDB.open(d, "sqlite://" + d + "/db.sqlite?mode=rwc", "cloudmap.yaml")
    db.scan()
    return db


class Holder:
    pass


live = open_db("live")
garbage = Holder()
garbage.db = open_db("garbage")
garbage.me = garbage
del garbage


def child(case):
    signal.alarm(20)
    try:
        if case == "free":
            gc.collect()
        elif case == "use":
            live.has_file()
        elif case == "close":
            live.close()
        elif case == "new":
            db = open_db("new")
            held = db.has_file()
            del db  # its own handle, dropped in the child
            if not held:
                return "lost"
        return "ok"
    except GitSyncError:
        return "refused"
    except BaseException as e:
        return type(e).__name__


results = {}
for case in ("free", "use", "close", "new"):
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        os.write(w, child(case).encode())
        os._exit(0)
    os.close(w)
    out = os.read(r, 100).decode()
    os.close(r)
    _, status = os.waitpid(pid, 0)
    if os.WIFSIGNALED(status):
        out = signal.Signals(os.WTERMSIG(status)).name
    results[case] = out
results["parent"] = "ok" if live.has_file() else "lost"
print(json.dumps(results))
"""


def test_a_forked_child_leaves_its_parents_handles_alone(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-W", "ignore::DeprecationWarning", "-c", SCRIPT, str(tmp_path)],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    results = json.loads(proc.stdout.strip().splitlines()[-1])
    assert results == {
        "free": "ok",
        "use": "refused",
        "close": "ok",
        "new": "ok",
        "parent": "ok",
    }, proc.stderr
