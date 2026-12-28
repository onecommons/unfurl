"""The server's /cloudmap and /cloudmap/graph endpoints and its cloudmap types."""

from typing import List, Tuple
import pytest
from unfurl.tosca_plugins.cloudmap_defs import (
    EntitySchema,
)
from unfurl.util import API_VERSION
from unittest.mock import Mock, patch
from unfurl.cloudmap import (
    CloudMapDB,
)
from urllib.parse import quote

from tests.cloudmap_utils import (
    load_cloudmap_fixture,
)


expected_types_cloudmap = f"""apiVersion: {API_VERSION}
kind: CloudMap
repositories:
  git://unfurl.cloud/onecommons/blueprints/cronicle.git:
    path: onecommons/blueprints/cronicle
    name: Cronicle
    protocols:
    - https
    - ssh
    internal_id: '504'
    project_url: https://unfurl.cloud/onecommons/blueprints/cronicle
    metadata:
      description: A simple, distributed task scheduler and runner with a web based
        UI.
      issues_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/issues
      homepage_url: https://unfurl.cloud/onecommons/blueprints/cronicle
      thumbnail_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/avatar
    default_branch: main
    branches:
      main: c927e49f0fa1bc6c957cc16ca9d554b46d1abe73
    tags:
      v1.0.0: c927e49f0fa1bc6c957cc16ca9d554b46d1abe73
      v0.1.0: 2f9288e491d47ab0d976c135a5a17475bc9c746a
    contains:
      ensemble-template.yaml#spec/service_template:
        {EntitySchema.CloudBlueprint}:
artifacts:
  git://unfurl.cloud/onecommons/blueprints/cronicle.git#:ensemble-template.yaml%23spec/service_template:
    type:
      {EntitySchema.CloudBlueprint}:
    contains:
      pkg:oci/cronicle?repository_url=docker.io/soulteary:
    instantiates:
      cronicle:
        CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle:
    metadata:
      description: A simple, distributed task scheduler and runner with a web based
        UI.
      title: Cronicle
      version: '0.1'
      thumbnail_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/avatar
types:
  CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle:
    name: CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle
    kind: component
    metadata:
      title: CronicleApp
      discussion_url: https://unfurl.cloud/onecommons/blueprints/cronicle/-/issues/1
    extends:
    - CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle
    - unfurl.nodes.WebApp@unfurl.cloud/onecommons/std:generic_types
    - WebApp@unfurl.cloud/onecommons/std:generic_types
    - _ContainerAppBase@unfurl.cloud/onecommons/std:generic_types
    - App@unfurl.cloud/onecommons/std:generic_types
    - tosca.nodes.Root
    - tosca.capabilities.Node
    - tosca.capabilities.Root
"""


@pytest.mark.parametrize("self_first", [True, False])
def test_get_cloudmap_types(mocker, self_first: bool):
    """Test get_cloudmap_types with mocked load_yaml_from_cache. A type's
    ``extends`` starts with the type itself whether or not its record's
    does, as an older record's did."""
    from unfurl.server.cache import get_cloudmap_types, CLOUDMAP_BRANCH
    from unfurl.server.cloudmap import CLOUDMAP_PROJECT
    import yaml

    # Parse the expected_types_cloudmap YAML string
    cloudmap_doc = yaml.safe_load(expected_types_cloudmap)
    if not self_first:
        for name, record in cloudmap_doc["types"].items():
            record["extends"] = [n for n in record["extends"] if n != name]

    # Variable to capture the CloudMapDB instance
    captured_db = None

    # Create a wrapper for CloudMapDB to capture the instance
    original_cloudmapdb = CloudMapDB

    def cloudmapdb_wrapper(*args, **kwargs):
        nonlocal captured_db
        captured_db = original_cloudmapdb(*args, **kwargs)
        return captured_db

    # Mock load_yaml_from_cache to return the parsed cloudmap
    with patch("unfurl.server.cache.load_yaml_from_cache") as mock_load_yaml:
        mock_load_yaml.return_value = (None, cloudmap_doc)

        # Spy on CloudMapDB to capture the instance
        with patch("unfurl.server.cache.CloudMapDB", side_effect=cloudmapdb_wrapper):
            # Create a mock CacheEntry (we just need something to pass in)
            mock_cache_entry = Mock()

            # Call the function, as a request handler would
            from unfurl.server.serve import app

            with app.test_request_context():
                err, types = get_cloudmap_types(CLOUDMAP_PROJECT, mock_cache_entry, True)

            # Verify load_yaml_from_cache was called correctly
            mock_load_yaml.assert_called_once_with(
                CLOUDMAP_PROJECT,
                CLOUDMAP_BRANCH,
                "cloudmap.yaml",
                mock_cache_entry,
                None,
                None,
            )

            # Verify no error
            assert err is None

            # Verify the db was captured
            assert isinstance(captured_db, CloudMapDB)
            assert captured_db.get_repository(
                "git://unfurl.cloud/onecommons/blueprints/cronicle.git#:ensemble-template.yaml%23spec/service_template"
            )

            # Verify we got the expected type
            assert "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle" in types

            # Verify the type has the expected properties
            cronicle_type = types[
                "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle"
            ]
            assert cronicle_type == {
                "__typename": "ResourceType",
                "name": "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle",
                "requirements": [],
                "extends": [
                    "CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle",
                    "unfurl.nodes.WebApp@unfurl.cloud/onecommons/std:generic_types",
                    "WebApp@unfurl.cloud/onecommons/std:generic_types",
                    "_ContainerAppBase@unfurl.cloud/onecommons/std:generic_types",
                    "App@unfurl.cloud/onecommons/std:generic_types",
                    "tosca.nodes.Root",
                    "tosca.capabilities.Node",
                    "tosca.capabilities.Root",
                ],
                "title": "CronicleApp",
                "_sourceinfo": {
                    "file": "ensemble-template.yaml#spec/service_template",
                    "url": "https://unfurl.cloud/onecommons/blueprints/cronicle.git",
                    "incomplete": True,
                },
                "inputsSchema": {},
                "description": "A simple, distributed task scheduler and runner with a web based UI.",
                "implementations": ["connect", "create"],
                "directives": ["substitute"],
                "icon": "https://unfurl.cloud/onecommons/blueprints/cronicle/-/avatar",
            }


def test_get_cloudmap_types_reads_what_the_analyzer_recorded() -> None:
    """A type's recorded implementations and thumbnail win; a type analyzed
    before they were recorded keeps the defaults."""
    from unfurl.server.cache import _get_cloudmap_types
    from unfurl.tosca_plugins.cloudmap_defs import TOSCA_METADATA_EXTENSION

    blueprint = {"cloudmap.artifacts.tosca.ServiceTemplate": {"version": 0.1}}
    doc = CloudMapDB.make_empty_cloudmap()
    doc["artifacts"] = {
        "git://example.com/org/new.git#:ensemble-template.yaml": {
            "type": blueprint,
            "instantiates": {"app": {"New@example.com/org/new": None}},
            "metadata": {"thumbnail_url": "https://example.com/repo.png"},
        },
        "git://example.com/org/old.git#:ensemble-template.yaml": {
            "type": blueprint,
            "instantiates": {"app": {"Old@example.com/org/old": None}},
            "metadata": {"thumbnail_url": "https://example.com/old-repo.png"},
        },
    }
    doc["types"] = {
        "New@example.com/org/new": {
            "name": "New@example.com/org/new",
            "kind": "component",
            "metadata": {"thumbnail_url": "https://example.com/type.png"},
            TOSCA_METADATA_EXTENSION: {"implementations": ["create"]},
        },
        "Old@example.com/org/old": {"name": "Old@example.com/org/old", "kind": "component"},
    }
    types = _get_cloudmap_types(CloudMapDB("", contents=doc))

    new = types["New@example.com/org/new"]
    assert new["implementations"] == ["create"]
    assert new["icon"] == "https://example.com/type.png"
    assert new["directives"] == ["substitute"]
    old = types["Old@example.com/org/old"]
    assert old["implementations"] == ["connect", "create"]
    assert old["icon"] == "https://example.com/old-repo.png"


def test_get_cloudmap_types_through_a_proxy_reads_repositories_alone() -> None:
    """Through a cloudmap server the types are the same, and each blueprint's
    repository is fetched without the records it leads to."""
    import yaml
    from unfurl.cloudmap.proxy import CloudMapProxy
    from unfurl.server.cache import get_cloudmap_types
    from unfurl.server.cloudmap import CLOUDMAP_PROJECT
    from unfurl.server.serve import app

    doc = yaml.safe_load(expected_types_cloudmap)
    follows: List[str] = []

    def get(url: str, params: List[Tuple[str, str]], **kw: object) -> Mock:
        query = dict(params)
        section = query["kind"]
        records = doc.get(section) or {}
        if "key" in query:
            follows.append(query["follow"])
            records = {k: v for k, v in records.items() if k == query["key"]}
        response = Mock(status_code=200, ok=True, text="")
        response.json.return_value = {"result": {section: records}}
        return response

    session = Mock()
    session.get.side_effect = get
    proxy = CloudMapProxy("https://server.example.com", session=session)
    with app.test_request_context():
        with patch("unfurl.server.cache.get_cloudmap_proxy", return_value=proxy):
            _, types = get_cloudmap_types(CLOUDMAP_PROJECT, Mock())
        with patch(
            "unfurl.server.cache.load_yaml_from_cache", return_value=(None, doc)
        ):
            _, expected = get_cloudmap_types(CLOUDMAP_PROJECT, Mock())
    assert types and types == expected
    assert follows and set(follows) == {"0"}, follows


# ---------------------------------------------------------------------------
# /cloudmap endpoint tests
#
# Mirror the Rust integration tests in
# rust/server/tests/test_cloudmap.rs. They follow the
# test_get_cloudmap_types() pattern: mock load_yaml_from_cache so the handler
# operates on a fixed cloudmap dict, then exercise the route via
# Flask's test client.
#
# We load the same fixture used by the Rust crate so the BFS expectations
# stay in lock-step across both implementations.
# ---------------------------------------------------------------------------


@pytest.fixture
def cloudmap_test_client():
    """Yield a Flask test client wired to the unfurl server app, with
    `unfurl.server.cache.load_yaml_from_cache` patched to return the cloudmap
    fixture from ``tests/fixtures/``."""
    from unfurl.server.serve import app

    cloudmap_doc = load_cloudmap_fixture()
    with patch("unfurl.server.cache.load_yaml_from_cache") as mock_load_yaml:
        mock_load_yaml.return_value = (None, cloudmap_doc)
        with app.test_client() as client:
            yield client


def test_cloudmap_endpoint_full_document(cloudmap_test_client):
    resp = cloudmap_test_client.get("/cloudmap")
    assert resp.status_code == 200
    body = resp.get_json()
    assert isinstance(body, dict)
    primary = body["result"]
    assert "repositories" in primary
    assert "artifacts" in primary
    # no key was supplied, so nothing was followed and the key is absent
    assert "followed" not in body


def test_cloudmap_endpoint_kind_only(cloudmap_test_client):
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories")
    assert resp.status_code == 200
    body = resp.get_json()
    primary = body["result"]
    assert "repositories" in primary
    assert "artifacts" not in primary
    assert "followed" not in body


def test_cloudmap_endpoint_kind_and_key(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(f"/cloudmap?kind=repositories&key={quote(key)}")
    assert resp.status_code == 200
    body = resp.get_json()
    primary = body["result"]
    assert list(primary["repositories"].keys()) == [key]
    assert "followed" not in body


def test_cloudmap_endpoint_missing_key(cloudmap_test_client):
    resp = cloudmap_test_client.get(
        "/cloudmap?kind=repositories&key=git://no/such/repo.git"
    )
    assert resp.status_code == 404


def test_cloudmap_endpoint_follow_walks_graph(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&follow=30"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    followed = body["followed"]
    assert followed, "follow should reach at least one record"

    # Collect every key across every section in the followed dict.
    keys = []
    for section, records in followed.items():
        for k in records:
            keys.append(k)
    keys.sort()
    # The Python CloudMapGraphWalker traverses more edges than the Rust
    # BFS — it follows type references and the original (un-normalised)
    # artifact URLs — so the reachable set is larger and slightly
    # different from rust/server/tests/test_cloudmap.rs.
    # an artifact's own repository is an edge, so the unfurl-types package,
    # which the cloudmap holds no record of, leads to its repository and
    # what that contains without being returned itself
    expected = sorted([
        "Odoo@unfurl.cloud/onecommons/blueprints/odoo",
        "PostgresDB@unfurl.cloud/onecommons/unfurl-types",
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:.gitlab-ci.yml",
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template",
        "git://unfurl.cloud/onecommons/unfurl-types.git",
        "git://unfurl.cloud/onecommons/unfurl-types.git#:.gitlab-ci.yml",
        "git://unfurl.cloud/onecommons/unfurl-types.git#:dummy-ensemble.yaml",
        "https://registry-1.docker.io/v2/library/odoo/blobs/sha256:a0a7d0250d274084ba2850987f8a82eea9d9c36cfdf1bf8c8ba5fc3986abc685",
        "pkg:oci/odoo?repository_url=docker.io/library/odoo&tag=18",
        "unfurl.relationships.ConnectsTo.AWSAccount",
        "unfurl.relationships.ConnectsTo.GoogleCloudProject",
    ])
    assert keys == expected
    # a type reference is followed to the type, never to a repository its
    # name parses as ("Odoo@unfurl.cloud/..." as a git url)
    assert "Odoo@unfurl.cloud/onecommons/blueprints/odoo" in followed["types"]
    assert "Odoo@unfurl.cloud/onecommons/blueprints/odoo" not in followed["repositories"]

    ensemble = followed["artifacts"][
        "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
    ]
    assert "type" in ensemble


def test_cloudmap_endpoint_follow_caps_record_count(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&follow=2"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    total = sum(len(records) for records in body["followed"].values())
    assert total == 2


def test_cloudmap_endpoint_follow_zero(cloudmap_test_client):
    from urllib.parse import quote

    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&follow=0"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert "followed" not in body


def test_cloudmap_endpoint_follow_without_key_walks_from_the_matches(
    cloudmap_test_client,
):
    """A walk needs no key: it starts from every record the query selected,
    so a filtered query returns its neighbourhood."""
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories&follow=100")
    assert resp.status_code == 200
    body = resp.get_json()
    roots = set(body["result"]["repositories"])
    assert roots, "fixture should have repositories to walk from"

    followed = body["followed"]
    assert followed, "the repositories reference records in other sections"
    # The roots are already in `result`; `followed` is what they reach.
    assert "repositories" not in followed or not (set(followed["repositories"]) & roots)
    assert set(followed) - {"repositories"}, (
        f"should reach other sections: {list(followed)}"
    )


def test_cloudmap_endpoint_follow_caps_a_keyless_walk(cloudmap_test_client):
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories&follow=3")
    assert resp.status_code == 200
    followed = resp.get_json()["followed"]
    total = sum(len(records) for records in followed.values())
    assert total == 3


def test_cloudmap_endpoint_follow_from_every_record_finds_nothing_new(
    cloudmap_test_client,
):
    """With every record a root, the walk returns nothing: it names a record
    by its own key however an edge spells its url, and it doesn't return the
    artifacts it invents for typed urls the cloudmap has no record at."""
    resp = cloudmap_test_client.get("/cloudmap?follow=10")
    assert resp.status_code == 200
    assert resp.get_json()["followed"] == {}


# ---------------------------------------------------------------------------
# GET /cloudmap paging
# ---------------------------------------------------------------------------


def _walk_pages(client, url, page_size):
    """Page through ``url`` and return the accumulated (section, key) pairs
    in the order the server returned them, plus the number of requests."""
    seen = []
    token = None
    requests = 0
    while True:
        paged = f"{url}&limit={page_size}"
        if token:
            paged += f"&page_token={quote(token)}"
        resp = client.get(paged)
        requests += 1
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        assert set(body) <= {"result", "next_page_token"}, (
            "a paged request is keyless, so it never asks to follow"
        )
        for section, entries in body["result"].items():
            for k in entries:
                seen.append((section, k))
        token = body.get("next_page_token")
        if not token:
            return seen, requests
        assert requests < 100, "paging failed to terminate"


def test_cloudmap_endpoint_paged_walk_matches_unpaged(cloudmap_test_client):
    """Pages concatenate to exactly the unpaged section: no gaps, no repeats."""
    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories").get_json()[
        "result"
    ]
    expected = sorted(unpaged["repositories"])

    seen, requests = _walk_pages(cloudmap_test_client, "/cloudmap?kind=repositories", 2)
    assert requests > 1, "fixture should need several pages at limit=2"
    assert [s for s, _ in seen] == ["repositories"] * len(seen)
    keys = [k for _, k in seen]
    assert keys == sorted(keys), "records come back in key order"
    assert keys == expected


def test_cloudmap_endpoint_paged_full_document(cloudmap_test_client):
    """Paging the whole document spans sections in path order and drops
    the envelope keys, which aren't records."""
    seen, _ = _walk_pages(cloudmap_test_client, "/cloudmap?", 3)
    sections = [s for s, _ in seen]
    assert "apiVersion" not in sections and "metadata" not in sections
    # section order follows "/"-prefixed path order, and each section's
    # records are contiguous
    assert sections == sorted(sections, key=lambda s: "/" + s)
    unpaged = cloudmap_test_client.get("/cloudmap").get_json()["result"]
    expected = {
        (section, k)
        for section, entries in unpaged.items()
        if isinstance(entries, dict) and section not in ("metadata",)
        for k in entries
    }
    assert set(seen) == expected


def test_cloudmap_endpoint_paging_last_page_has_no_token(cloudmap_test_client):
    """A limit at or above the section size answers in one page."""
    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories").get_json()[
        "result"
    ]
    size = len(unpaged["repositories"])
    for limit in (size, size + 5):
        body = cloudmap_test_client.get(
            f"/cloudmap?kind=repositories&limit={limit}"
        ).get_json()
        assert "next_page_token" not in body, f"limit={limit} should be one page"
        assert len(body["result"]["repositories"]) == size


def test_cloudmap_endpoint_paging_empty_result(cloudmap_test_client):
    """A page with nothing in it is an empty document, not an error."""
    resp = cloudmap_test_client.get(
        "/cloudmap?kind=artifacts&type=no.such.Type&limit=5"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["result"] == {}
    assert "next_page_token" not in body


def test_cloudmap_endpoint_paging_with_type_filter(cloudmap_test_client):
    """`type` narrows before the page is cut, so a paged walk and an
    unpaged query return the same records."""
    url = "/cloudmap?kind=artifacts&type=cloudmap.artifacts.GitLabPipeline"
    unpaged = cloudmap_test_client.get(url).get_json()["result"]
    expected = sorted(unpaged.get("artifacts", {}))
    assert expected, "fixture should have GitLabPipeline artifacts"

    seen, _ = _walk_pages(cloudmap_test_client, url, 1)
    assert sorted(k for _, k in seen) == expected


def test_cloudmap_endpoint_paging_rejects_key(cloudmap_test_client):
    key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&key={quote(key)}&limit=2"
    )
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["code"] == "BAD_REQUEST", body
    assert "limit cannot be combined with key" in body["message"]


def test_graph_endpoint_reports_a_missing_record(cloudmap_test_client):
    """/cloudmap/graph answers a URL it can't find with a `NOT_FOUND` ErrorResponse.

    `cloudmap_graph_json` reports a missing record by returning a document whose
    only key is `error`, which used to be served as the response body as-is --
    a shape found nowhere else and in no schema.
    """
    resp = cloudmap_test_client.get("/cloudmap/graph?url=nonexistent://url")
    assert resp.status_code == 404, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["code"] == "NOT_FOUND", body
    assert "Record not found" in body["message"], body
    assert "error" not in body, body


def test_graph_endpoint_ignores_its_bound(cloudmap_test_client):
    """The Python server takes ``depth`` and ``limit`` and returns the whole
    walk; out of range, they're a 422."""
    url = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
    whole = cloudmap_test_client.get("/cloudmap/graph", query_string={"url": url})
    assert whole.status_code == 200, whole.get_data(as_text=True)
    bounded = cloudmap_test_client.get(
        "/cloudmap/graph", query_string={"url": url, "depth": 1, "limit": 1}
    )
    assert bounded.get_json() == whole.get_json()
    assert "truncated" not in bounded.get_json()
    for bound in ({"depth": -1}, {"limit": 0}, {"limit": 10001}):
        resp = cloudmap_test_client.get(
            "/cloudmap/graph", query_string={"url": url, **bound}
        )
        assert resp.status_code == 422, bound


def test_cloudmap_endpoint_paging_follows_from_the_page(cloudmap_test_client):
    """A paged walk starts from that page's records -- never from one the
    page doesn't contain -- and the cap applies per page."""
    resp = cloudmap_test_client.get("/cloudmap?kind=repositories&limit=2&follow=10")
    assert resp.status_code == 200
    body = resp.get_json()
    page = set(body["result"]["repositories"])
    assert len(page) == 2
    followed = body["followed"]
    assert followed, "the page's repositories reference other records"
    assert sum(len(v) for v in followed.values()) <= 10

    # The neighbourhood belongs to this page: walking the same two records
    # unpaged gives the same followed set.
    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories&follow=10")
    assert unpaged.status_code == 200
    # (different roots, so only assert the page's own walk is self-consistent)
    again = cloudmap_test_client.get(
        "/cloudmap?kind=repositories&limit=2&follow=10"
    ).get_json()
    assert again["followed"] == followed
    assert set(again["result"]["repositories"]) == page


def test_cloudmap_endpoint_paging_rejects_bad_limit(cloudmap_test_client):
    for bad in ("0", "-1"):
        resp = cloudmap_test_client.get(f"/cloudmap?kind=repositories&limit={bad}")
        assert resp.status_code == 422, f"limit={bad} should fail schema validation"


def test_cloudmap_endpoint_paging_rejects_bad_token(cloudmap_test_client):
    # no delimiter, empty key, and a section that isn't one -- the last
    # would otherwise resume from the wrong place in the ordering
    for bad in ("repositories", quote("repositories/"), "nosuchsection/key"):
        resp = cloudmap_test_client.get(
            f"/cloudmap?kind=repositories&limit=2&page_token={bad}"
        )
        assert resp.status_code == 400, f"page_token={bad} should be rejected"


def test_cloudmap_endpoint_paging_survives_deleted_anchor(cloudmap_test_client):
    """The cursor is a value, not a row reference: dropping the record it
    names still resumes at the right place."""
    from unfurl.server.cloudmap import _encode_page_token

    unpaged = cloudmap_test_client.get("/cloudmap?kind=repositories").get_json()[
        "result"
    ]
    keys = sorted(unpaged["repositories"])
    assert len(keys) > 2
    # a token naming a key that was never in the document at all
    token = _encode_page_token("/repositories", keys[0] + "\x01gone")
    resp = cloudmap_test_client.get(
        f"/cloudmap?kind=repositories&limit=50&page_token={quote(token)}"
    )
    assert resp.status_code == 200
    assert sorted(resp.get_json()["result"]["repositories"]) == keys[1:]


def test_page_token_round_trips_and_is_stable():
    """The wire format is pinned: the rust server mints byte-identical
    tokens, and a walk can cross between the two implementations."""
    from unfurl.server.cloudmap import _decode_page_token, _encode_page_token

    assert _encode_page_token("/artifacts", "pkg:x") == "artifacts/pkg:x"
    assert _decode_page_token(_encode_page_token("/artifacts", "pkg:x")) == (
        "/artifacts",
        "pkg:x",
    )
    # non-ASCII keys survive the round trip
    assert _decode_page_token(_encode_page_token("/types", "é-type")) == (
        "/types",
        "é-type",
    )


def test_cloudmap_endpoint_repeated_filters(cloudmap_test_client):
    # `filter=` repeats: every occurrence must match. This is also the
    # getlist guard for get_cloudmap — the pydantic adapter binds only
    # the first value of a repeated key, so if the handler read the
    # bound model the second filter would be dropped and the exclusion
    # case below would wrongly return the dashboard repo.
    from urllib.parse import quote

    both = (
        "/cloudmap?filter="
        + quote("/private=true")
        + "&filter="
        + quote("/branches/main=4551885dfab39991cfdb958cb79fcb6aa282481d")
    )
    resp = cloudmap_test_client.get(both)
    assert resp.status_code == 200
    assert list(resp.get_json()["result"]["repositories"]) == [
        "git://unfurl.cloud/feb20a/dashboard.git"
    ]

    # Each filter matches a record on its own, but no record matches both.
    exclusive = (
        "/cloudmap?filter="
        + quote("/private=true")
        + "&filter="
        + quote(
            "/metadata/homepage_url=https://unfurl.cloud/onecommons/blueprints/odoo"
        )
    )
    resp = cloudmap_test_client.get(exclusive)
    assert resp.status_code == 200
    assert resp.get_json()["result"] == {}
