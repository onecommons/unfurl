"""`unfurl ai docs` and the copy of the user docs that ships in the package."""

import os
import re

from click.testing import CliRunner
from click.termui import unstyle

import unfurl
from unfurl.__main__ import cli
from unfurl.ai import user_docs

PACKAGE_DIR = os.path.dirname(os.path.abspath(unfurl.__file__))
REPO_DOCS = os.path.join(os.path.dirname(PACKAGE_DIR), "docs")


def _write(path: str, text: str = "x") -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def _invoke(*args: str):
    return CliRunner(mix_stderr=False).invoke(cli, ["ai", "docs", *args])


def test_docs_in_a_development_checkout():
    assert not os.path.isdir(os.path.join(PACKAGE_DIR, "docs"))
    result = _invoke()
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == REPO_DOCS

    for page, name in [("jobs", "jobs.rst"), ("jobs.rst", "jobs.rst"), ("cloudmap", "cloudmap.md")]:
        result = _invoke(page)
        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == os.path.join(REPO_DOCS, name)


def test_a_missing_page_lists_the_pages():
    result = _invoke("nosuchpage")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert 'no page named "nosuchpage"' in result.stderr
    assert "  jobs.rst\n" in result.stderr
    assert "  cloudmap.md\n" in result.stderr
    # excluded pages aren't pages, even in the repository's docs
    assert "cli.rst" not in result.stderr
    assert _invoke("cli").exit_code == 1
    assert _invoke("examples/job.yaml").exit_code == 1
    assert _invoke("../setup.py").exit_code == 1


def test_docs_from_a_package(tmp_path, monkeypatch):
    package_dir = tmp_path / "site-packages" / "unfurl"
    _write(str(package_dir / "docs" / "jobs.rst"))
    _write(str(package_dir / "docs" / "cloudmap.md"))
    monkeypatch.setattr(user_docs, "find_docs_dir", lambda _: str(package_dir / "docs"))
    result = _invoke()
    assert result.stdout.strip() == str(package_dir / "docs")
    assert _invoke("jobs").stdout.strip() == str(package_dir / "docs" / "jobs.rst")


def test_find_docs_dir(tmp_path):
    checkout = tmp_path / "checkout"
    package_dir = str(checkout / "unfurl")
    os.makedirs(package_dir)
    assert user_docs.find_docs_dir(package_dir) is None

    _write(str(checkout / "docs" / "jobs.rst"))
    # a docs folder beside the package is only a checkout's if it has Sphinx's conf.py
    assert user_docs.find_docs_dir(package_dir) is None
    _write(str(checkout / "docs" / "conf.py"))
    assert user_docs.find_docs_dir(package_dir) == str(checkout / "docs")

    _write(os.path.join(package_dir, "docs", "jobs.rst"))
    assert user_docs.find_docs_dir(package_dir) == os.path.join(package_dir, "docs")


def test_no_docs(monkeypatch):
    monkeypatch.setattr(user_docs, "find_docs_dir", lambda _: None)
    result = _invoke()
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "has no docs" in result.stderr
    assert _invoke("jobs").exit_code == 1


def test_copy_docs(tmp_path):
    docs = tmp_path / "docs"
    for name in [
        "conf.py",
        "Makefile",
        "jobs.rst",
        "cloudmap.md",
        "cli.rst",
        "api.rst",
        "jsonschema.rst",
        "toscadef.rst",
        "toscaref.rst",
        "AGENTS.md",
        "CLAUDE.md",
        "unfurl-schema.json",
        "diagram1.svg",
        "images/logo.png",
        "toscaref/spec-imports.rst",
        "_static/custom.css",
        "examples/job.yaml",
        "examples/nested/a.py",
    ]:
        _write(str(docs / name), name)
    _write(str(tmp_path / "tosca-package" / "README.md"), "dsl")
    os.symlink("../tosca-package/README.md", docs / "dsl.md")
    os.symlink("../missing.md", docs / "broken.md")
    os.symlink("../missing.yaml", docs / "examples" / "broken.yaml")

    dest = tmp_path / "build" / "unfurl" / "docs"
    _write(str(dest / "stale.rst"))
    copied = user_docs.copy_docs(str(docs), str(dest))
    expected = [
        "cloudmap.md",
        "dsl.md",
        "jobs.rst",
        "examples/job.yaml",
        "examples/nested/a.py",
        "toscaref/spec-imports.rst",
    ]
    assert copied == expected
    found = sorted(
        os.path.relpath(os.path.join(root, name), dest)
        for root, dirs, names in os.walk(dest)
        for name in names
    )
    assert found == sorted(expected)
    assert not os.path.islink(dest / "dsl.md")
    assert (dest / "dsl.md").read_text() == "dsl"
    assert (dest / "examples" / "nested" / "a.py").read_text() == "examples/nested/a.py"


def test_the_repository_docs_ship_their_examples():
    files = user_docs.doc_files(REPO_DOCS)
    assert "jobs.rst" in files
    assert "dsl.md" in files
    included = []
    for page in user_docs.list_pages(REPO_DOCS):
        with open(os.path.join(REPO_DOCS, page)) as f:
            included += re.findall(r"(?:include::|include\}) (?:\./)?(examples/\S+)", f.read())
    assert len(included) > 40
    assert set(included) <= set(files)


def test_help():
    result = CliRunner().invoke(cli, ["help", "ai", "docs"])
    assert result.exit_code == 0, result.output
    text = " ".join(unstyle(result.output).split())
    assert "Usage: unfurl ai docs [OPTIONS] [PAGE]" in text
