# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Find the user docs that ship with Unfurl, and copy them into a build.

setup.py loads this module by its file path, so it imports only the standard library.
"""

import os
import shutil
from typing import List, Optional

# pages generated from code or Sphinx directives, and notes for agents that edit the docs
EXCLUDED_PAGES = frozenset(
    {
        "api.rst",
        "cli.rst",
        "jsonschema.rst",
        "toscadef.rst",
        "toscaref.rst",
        "AGENTS.md",
        "CLAUDE.md",
    }
)
PAGE_EXTENSIONS = (".rst", ".md")
# folders shipped whole: the examples pages include, and the TOSCA syntax reference
SUBDIRS = ("examples", "toscaref")


def is_page(name: str) -> bool:
    """Whether a file name in the docs folder is a page that ships with Unfurl."""
    return name.endswith(PAGE_EXTENSIONS) and name not in EXCLUDED_PAGES


def list_pages(docs_dir: str) -> List[str]:
    """The sorted file names of the pages in ``docs_dir``."""
    return sorted(
        name
        for name in os.listdir(docs_dir)
        if is_page(name) and os.path.isfile(os.path.join(docs_dir, name))
    )


def doc_files(docs_dir: str) -> List[str]:
    """The paths, relative to ``docs_dir``, of the pages and the files in :data:`SUBDIRS`."""
    files = list_pages(docs_dir)
    for subdir in SUBDIRS:
        for root, dirs, names in os.walk(os.path.join(docs_dir, subdir)):
            dirs.sort()
            for name in sorted(names):
                path = os.path.join(root, name)
                if os.path.isfile(path):
                    files.append(os.path.relpath(path, docs_dir))
    return files


def copy_docs(docs_dir: str, dest: str) -> List[str]:
    """Replace ``dest`` with copies of ``doc_files(docs_dir)``, following symlinks.

    Returns the relative paths it copied."""
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    files = doc_files(docs_dir)
    for rel in files:
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(os.path.join(docs_dir, rel), target)
    return files


def find_docs_dir(package_dir: str) -> Optional[str]:
    """The packaged ``docs`` folder in ``package_dir``, or else a development checkout's ``docs``."""
    packaged = os.path.join(package_dir, "docs")
    if os.path.isdir(packaged):
        return packaged
    repo_docs = os.path.join(os.path.dirname(package_dir), "docs")
    if os.path.isfile(os.path.join(repo_docs, "conf.py")):
        return repo_docs
    return None


def find_page(docs_dir: str, page: str) -> Optional[str]:
    """The path of ``page`` in ``docs_dir``; ``page`` may leave out its extension."""
    pages = list_pages(docs_dir)
    for name in (page, *(page + ext for ext in PAGE_EXTENSIONS)):
        if name in pages:
            return os.path.join(docs_dir, name)
    return None
