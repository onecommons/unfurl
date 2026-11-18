"""POST /cloudmap/analyze reads only checkouts of the repository a url names,
and the server's private checkout of a project only for a request that can read
the project."""

import base64
import os
from typing import Any, Dict, List, Optional

import requests
from git import Repo

from tests import test_server_paths
from tests.test_server_paths import Setup

hosted = test_server_paths.hosted

CLOUDMAP = "nested/cloudmap.yaml"
# the test server's cloud server is a local path, without a host, so a url
# without one names a project on it
PROJECT_URL = "https:///org/secret.git"
PROJECT_KEY = "git:///org/secret.git"
OTHER_URL = "https://example.com/org/secret.git"
OTHER_KEY = "git://example.com/org/secret.git"
CREDENTIALS = {"X-Git-Credentials": base64.b64encode(b"user:s3cret").decode()}


def _plant(origin: str, path: str = "server/private/org/secret/main") -> None:
    """A checkout at ``path``, by default where the server keeps its private
    clone of org/secret."""
    path = os.path.abspath(path)
    os.makedirs(path)
    with open(os.path.join(path, "Dockerfile"), "w") as f:
        f.write("FROM scratch\n")
    repo = Repo.init(path, initial_branch="main")
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "test")
    repo.index.add(["Dockerfile"])
    repo.index.commit("a private project's file")
    repo.create_remote("origin", origin)


def _analyze(
    setup: Setup, add: List[str], headers: Optional[Dict[str, str]] = None, **body: Any
) -> requests.Response:
    return requests.post(
        f"{setup.base}/cloudmap/analyze?auth_project={setup.auth_project}",
        json=dict(
            body, add=add, analyze=body.get("analyze", "yes"), cloudmap_path=CLOUDMAP
        ),
        headers=headers or {},
    )


def _analyzed(setup: Setup, key: str) -> bool:
    """Whether the cloudmap's record for ``key`` holds the private file's analysis."""
    res = requests.get(
        f"{setup.base}/cloudmap",
        params={
            "auth_project": setup.auth_project,
            "cloudmap_path": CLOUDMAP,
            "kind": "repositories",
        },
    )
    assert res.status_code == 200, res.text
    record = res.json()["result"]["repositories"].get(key) or {}
    return "Dockerfile" in (record.get("contains") or {})


def test_a_private_checkout_needs_read_access(hosted: Setup) -> None:
    _analyzed(hosted, PROJECT_KEY)  # the server clones the request's project
    _plant(PROJECT_URL)
    # the requester's own record says it's private
    res = _analyze(hosted, [PROJECT_URL], analyze="no", private=[PROJECT_URL])
    assert res.status_code == 200, res.text
    file_url = f"{PROJECT_URL}#main:Dockerfile"

    assert _analyze(hosted, [file_url]).status_code == 200
    assert not _analyzed(hosted, PROJECT_KEY), "no credentials"
    assert _analyze(hosted, [file_url], CREDENTIALS).status_code == 200
    assert not _analyzed(hosted, PROJECT_KEY), "credentials that can't read it"

    # where the project's url leads on this test server: now they can
    Repo.init(os.path.abspath("org/secret.git"), bare=True)
    assert _analyze(hosted, [file_url], CREDENTIALS).status_code == 200
    assert _analyzed(hosted, PROJECT_KEY), "credentials that can read it"


def test_a_url_finds_only_its_own_checkout(hosted: Setup) -> None:
    _analyzed(hosted, OTHER_KEY)  # the server clones the request's project
    _plant(OTHER_URL)
    # as an earlier analysis of a repository there leaves it
    os.makedirs("server/github.com")
    for elsewhere in (
        "https://github.com/../private/org/secret/main.git",
        "https://private/org/secret/main.git",
    ):
        res = _analyze(
            hosted, [f"{elsewhere}#main:Dockerfile", f"{OTHER_URL}#main:Dockerfile"]
        )
        assert res.status_code == 400, (elsewhere, res.text)
        assert not _analyzed(hosted, OTHER_KEY), elsewhere
    # the url alone reads nothing: the checkout isn't where it locates
    assert _analyze(hosted, [f"{OTHER_URL}#main:Dockerfile"]).status_code == 200
    assert not _analyzed(hosted, OTHER_KEY)


def test_a_checkout_cloned_with_credentials_is_read_for_no_one(hosted: Setup) -> None:
    """An analysis checkout whose remote url holds someone's credentials, as
    one cloned with them has, isn't read for another request."""
    url, key = "https://github.com/o/private.git", "git://github.com/o/private.git"
    _analyzed(hosted, key)  # the server clones the request's project
    _plant("https://A:t0k@github.com/o/private.git", "server/github.com/o/private")
    assert _analyze(hosted, [f"{url}#main:Dockerfile"]).status_code == 200
    assert not _analyzed(hosted, key)
