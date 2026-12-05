# Copyright (c) 2026 Adam Souzis
# SPDX-License-Identifier: MIT
"""Unit tests for :class:`unfurl.cloudmap.CloudMapProxy` with HTTP mocked.

Integration coverage that exercises the live rust server lives in
``tests/test_server_cloudmap.py`` (see ``test_cloudmap_proxy_round_trip``).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock

import pytest

from unfurl.cloudmap.provenance import Provenance, ProvenanceTrackingContext
from unfurl.cloudmap.proxy import (
    CloudMapProxy,
    CloudMapProxyConflict,
    CloudMapProxyError,
    CloudMapProxyReset,
)
from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    ArtifactMetadata,
    Discovery,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _artifact_payload(
    url: str = "pkg:oci/example/image@1.0",
    *,
    version: int = 5,
    commit: Optional[str] = "deadbeef",
    type_name: str = "unfurl.artifacts.OCIImage",
) -> Dict[str, Any]:
    """Build a JSON-shaped artifact record (same shape the server emits)."""
    payload: Dict[str, Any] = {
        "type": {type_name: None},
        "metadata": {"title": "example"},
        "unfurl.server.version": version,
    }
    if commit is not None:
        payload["unfurl.server.commit"] = commit
    return payload


def _service_payload(
    url: str = "https://example.com/svc",
    *,
    version: int = 7,
) -> Dict[str, Any]:
    return {
        "type": {"unfurl.services.HTTP": None},
        "unfurl.server.version": version,
        "unfurl.server.commit": "cafef00d",
    }


def _make_response(payload: Any, *, status: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.ok = 200 <= status < 300
    resp.json.return_value = payload
    resp.text = ""
    return resp


def _response(result: Dict[str, Any], followed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The shape ``GET /cloudmap`` answers with: the document under
    ``result``, and ``followed`` only when the request asked to walk."""
    body: Dict[str, Any] = {"result": result}
    if followed is not None:
        body["followed"] = followed
    return body


def _make_proxy(
    get_returns: Optional[List[MagicMock]] = None,
    post_returns: Optional[List[MagicMock]] = None,
) -> Tuple[CloudMapProxy, MagicMock]:
    """Construct a CloudMapProxy with a mocked requests.Session.

    ``auth_project`` is passed via the base URL's query string so the
    proxy preserves it verbatim on every request.
    """
    session = MagicMock()
    if get_returns:
        session.get.side_effect = get_returns
    if post_returns:
        session.post.side_effect = post_returns
    proxy = CloudMapProxy(
        "https://api.example.com/services/unfurl-server?auth_project=acme/prod",
        username="bot",
        private_token="tok",
        session=session,
    )
    return proxy, session


# ---------------------------------------------------------------------------
# Tests — reads
# ---------------------------------------------------------------------------


def test_find_by_source_asks_once_and_keeps_what_is_staged() -> None:
    source = "pkg:oci/x?repository_url=docker.io/x"

    def produced(title: str) -> Dict[str, Any]:
        return {"metadata": {"title": title, "discovery": {"sources": {source: None}}}}

    def staged(url: str) -> Artifact:
        return Artifact(
            url=url,
            metadata=ArtifactMetadata(
                title="staged", discovery=Discovery(sources={source: None})
            ),
        )

    server = _response(
        {
            "artifacts": {
                "pkg:generic/a": produced("server"),
                "pkg:generic/edited": produced("server"),
                "pkg:generic/deleted": produced("server"),
            }
        }
    )
    proxy, session = _make_proxy(get_returns=[_make_response(server)])
    proxy.add_record(staged("pkg:generic/edited"))
    deleted = staged("pkg:generic/deleted")
    proxy.add_record(deleted)
    proxy.delete_record(deleted)
    proxy.add_record(staged("pkg:generic/new"))

    found = proxy.find_by_source(source)

    assert session.get.call_count == 1
    assert (
        "exists",
        "/metadata/discovery/sources/pkg:oci~1x?repository_url=docker.io~1x",
    ) in session.get.call_args.kwargs["params"]
    assert {key for _, key in found} == {
        "pkg:generic/a",
        "pkg:generic/edited",
        "pkg:generic/new",
    }
    assert found[("Artifact", "pkg:generic/edited")].metadata.title == "staged"


def test_search_sends_its_arguments_and_matches_what_is_staged() -> None:
    def titled(title: str) -> Dict[str, Any]:
        return {
            "metadata": {"title": title},
            "unfurl.server.version": 5,
            "unfurl.server.commit": "deadbeef",
        }

    def staged(url: str, title: str) -> Artifact:
        return Artifact(url=url, metadata=ArtifactMetadata(title=title))

    server = _response(
        {
            "artifacts": {
                "pkg:generic/a": titled("Grafana"),
                "pkg:generic/edited": titled("grafana"),
                "pkg:generic/deleted": titled("grafana"),
                # as a server that ignores `text` returns it
                "pkg:generic/other": titled("other"),
                # ...and one that ignores `any`
                "pkg:generic/b": titled("grafana b"),
            }
        }
    )
    proxy, session = _make_proxy(get_returns=[_make_response(server)])
    proxy.add_record(staged("pkg:generic/edited", "edited"))
    deleted = staged("pkg:generic/deleted", "grafana")
    proxy.add_record(deleted)
    proxy.delete_record(deleted)
    proxy.add_record(staged("pkg:generic/new", "new grafana"))

    found = list(
        proxy.search(
            kind="artifacts",
            filter=["/metadata/title"],
            exists=["/metadata/title"],
            any=["/metadata/title^=G,/metadata/title^=new"],
            text="GRAFANA",
        )
    )

    assert session.get.call_count == 1
    params = session.get.call_args.kwargs["params"]
    for param in (
        ("kind", "artifacts"),
        ("filter", "/metadata/title"),
        ("exists", "/metadata/title"),
        ("any", "/metadata/title^=G,/metadata/title^=new"),
        ("text", "GRAFANA"),
    ):
        assert param in params
    assert {record.key for record in found} == {"pkg:generic/a", "pkg:generic/new"}


def test_search_refuses_a_text_without_asking() -> None:
    proxy, session = _make_proxy()
    with pytest.raises(ValueError, match="letters or digits"):
        proxy.search(text="ab")
    with pytest.raises(ValueError, match="letters or digits"):
        proxy.search(types=["unfurl.artifacts.OCIImage"], text="ab")
    assert session.get.call_count == 0


def test_a_sweep_sends_what_it_changes() -> None:
    """A sweep through the proxy sends the sources and claims it drops, and
    deletes nothing."""
    gone, other = "git://e.com/gone.git", "git://e.com/other.git"
    took_part, absent = "git://e.com/a.git#:a.py#A", "git://e.com/b.git#:b.py#B"

    def record(
        sources: List[str], dependent: bool = False, claims: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        discovery: Dict[str, Any] = {
            "sources": {s: (claims or {}).get(s) for s in sources}
        }
        if dependent:
            discovery["dependent"] = True
        return {"metadata": {"discovery": discovery}}

    def claim(*analyzers: str) -> Dict[str, Any]:
        return {
            "cloudmap.artifacts.CloudMapAnalyzer": {
                "instantiated_by": {a: None for a in analyzers}
            }
        }

    server = _response(
        {
            "artifacts": {
                "pkg:generic/shared": record([gone, other], True),
                "pkg:generic/added": record([gone]),
                "pkg:generic/created": record([gone], True),
                "pkg:generic/claimed": record([gone], claims={gone: claim(took_part, absent)}),
            }
        }
    )
    proxy, _ = _make_proxy(get_returns=[_make_response(server)])
    proxy.logger = MagicMock()
    provenance = Provenance()
    provenance.touched.add((("Artifact", "pkg:generic/elsewhere"), took_part))
    provenance.analyzers.add(took_part)
    provenance.analyzed.add(gone)
    ProvenanceTrackingContext(proxy).replace_from_source(gone, provenance)

    staged = proxy._pending_writes["artifacts"]
    shared = staged["pkg:generic/shared"]["metadata"]["discovery"]
    assert shared["sources"] == {other: None}
    assert shared["dependent"] is True, "a sweep isn't a person's write"
    assert "sources" not in staged["pkg:generic/added"].get("metadata", {}).get("discovery", {})
    created = staged["pkg:generic/created"]
    assert not created.get("unfurl.server.deleted")
    assert created["metadata"]["discovery"]["dependent"] is True
    assert "sources" not in created["metadata"]["discovery"]
    # the claim of the analyzer that took part goes; the other's stays
    claimed = staged["pkg:generic/claimed"]["metadata"]["discovery"]
    assert claimed["sources"] == {gone: claim(absent)}


def test_get_artifact_fetches_then_caches() -> None:
    """A miss issues one GET; the second call is fully local."""
    url = "pkg:oci/example/image@1.0"
    fetched_pair = _response(
        {"artifacts": {url: _artifact_payload(url, version=5)}},
    )
    proxy, session = _make_proxy(get_returns=[_make_response(fetched_pair)])

    art = proxy.get_artifact(url)
    assert isinstance(art, Artifact)
    assert session.get.call_count == 1
    call = session.get.call_args
    assert call.args[0] == "https://api.example.com/services/unfurl-server/cloudmap"
    # ``params`` is a list of (k, v) pairs so multi-valued base_url query
    # entries round-trip; convert to dict for comparison.
    assert dict(call.kwargs["params"]) == {
        "auth_project": "acme/prod",
        "kind": "artifacts",
        "key": url,
        "follow": "1024",
    }

    # Second call is a local cache hit.
    art2 = proxy.get_artifact(url)
    assert art2 is art
    assert session.get.call_count == 1


def test_get_artifact_populates_followed_records() -> None:
    """Followed records pre-warm the cache for unrelated kinds."""
    art_url = "pkg:oci/example/image@1.0"
    svc_url = "https://example.com/svc"
    pair = _response(
        {"artifacts": {art_url: _artifact_payload(art_url, version=5)}},
        followed={"services": {svc_url: _service_payload(svc_url, version=7)}},
    )
    proxy, session = _make_proxy(get_returns=[_make_response(pair)])

    proxy.get_artifact(art_url)
    # The service was in `followed` — should be a cache hit, no extra GET.
    svc = proxy.get_service(svc_url)
    assert svc is not None
    assert session.get.call_count == 1


def test_get_record_by_cloudmap_url() -> None:
    """The endpoint identifies the cloudmap document the proxy mirrors."""
    endpoint = "https://api.example.com/services/unfurl-server/cloudmap"
    svc_url = "https://example.com/svc"
    pair = _response({"services": {svc_url: _service_payload(svc_url, version=7)}})
    proxy, session = _make_proxy(get_returns=[_make_response(pair)])
    assert proxy._cache.path == endpoint

    # a reference to the served cloudmap resolves, by url or relative to it
    assert proxy.get_service(f"cloudmap:[{endpoint}]:service:{svc_url}") is not None
    assert session.get.call_count == 1
    assert dict(session.get.call_args.kwargs["params"])["key"] == svc_url
    assert proxy.get_service(f"cloudmap:[cloudmap]:service:{svc_url}") is not None
    # a reference to another cloudmap doesn't, and isn't fetched
    assert proxy.get_service("cloudmap:[file:other.yaml]:service:" + svc_url) is None
    assert proxy.get_service(f"cloudmap:[{endpoint}/other]:service:{svc_url}") is None
    assert session.get.call_count == 1


def test_get_returns_none_on_404_and_caches_negative() -> None:
    proxy, session = _make_proxy(get_returns=[_make_response(None, status=404)])

    assert proxy.get_artifact("pkg:oci/missing") is None
    # Second call for the same key shouldn't refetch.
    assert proxy.get_artifact("pkg:oci/missing") is None
    assert session.get.call_count == 1


def test_find_artifacts_per_section_fetch_and_iterator() -> None:
    art_url = "pkg:oci/example/image@1.0"
    pair = _response(
        {"artifacts": {art_url: _artifact_payload(art_url)}},
    )
    proxy, session = _make_proxy(get_returns=[_make_response(pair)])

    result = proxy.find_artifacts()
    # Must be an iterator (forward-compatible with paging).
    assert iter(result) is result
    items = list(result)
    assert len(items) == 1
    assert isinstance(items[0], Artifact)

    # Verify the request shape: kind=artifacts, no key, no follow, paged.
    call = session.get.call_args
    assert dict(call.kwargs["params"]) == {
        "auth_project": "acme/prod",
        "kind": "artifacts",
        "limit": "500",
    }

    # Second call doesn't refetch.
    list(proxy.find_artifacts())
    assert session.get.call_count == 1


def test_find_filters_by_type() -> None:
    """A typed find asks the server for just that type, and still filters
    locally so a mixed cache (from an earlier full load) can't leak."""
    types_pair = _response({"types": {}})
    typed_pair = _response(
        {
            "artifacts": {
                "pkg:oci/a": {
                    "type": {"unfurl.artifacts.OCIImage": None},
                    "unfurl.server.version": 1,
                },
                "pkg:helm/b": {
                    "type": {"unfurl.artifacts.HelmChart": None},
                    "unfurl.server.version": 2,
                },
            }
        },
    )
    proxy, session = _make_proxy(
        get_returns=[_make_response(types_pair), _make_response(typed_pair)]
    )

    helm = list(proxy.find_artifacts(type="unfurl.artifacts.HelmChart"))
    assert len(helm) == 1
    assert helm[0].url == "pkg:helm/b"

    # The type went to the server rather than being applied only locally.
    assert session.get.call_count == 2, "the types section, then the artifacts"
    assert dict(session.get.call_args_list[1].kwargs["params"]) == {
        "auth_project": "acme/prod",
        "kind": "artifacts",
        "type": "unfurl.artifacts.HelmChart",
        "limit": "500",
    }


def test_find_by_type_loads_types_for_the_subtype_closure() -> None:
    """The server's ``type=`` matches subtypes, so the proxy must have the
    ``types`` section before filtering locally -- otherwise the local filter
    narrows to exact names and drops records the server deliberately sent."""
    types_pair = _response(
        {
            "types": {
                "ex.Base": {"name": "ex.Base", "kind": "artifact"},
                "ex.Derived": {
                    "name": "ex.Derived",
                    "kind": "artifact",
                    "extends": ["ex.Base"],
                },
            }
        },
    )
    typed_pair = _response(
        {
            "artifacts": {
                # declares only the *subtype*: the server sent it because
                # ex.Derived extends ex.Base
                "pkg:oci/derived": {
                    "type": {"ex.Derived": None},
                    "unfurl.server.version": 3,
                },
            }
        },
    )
    proxy, _session = _make_proxy(
        get_returns=[_make_response(types_pair), _make_response(typed_pair)]
    )

    found = list(proxy.find_artifacts(type="ex.Base"))
    assert [a.url for a in found] == ["pkg:oci/derived"]


def test_find_by_type_is_cached_per_type() -> None:
    """A repeat query for the same type is local; a full section load
    supersedes the typed one."""
    pair = _response({"artifacts": {}})
    proxy, session = _make_proxy(
        get_returns=[_make_response(_response({"types": {}}))] + [_make_response(pair)] * 4
    )

    list(proxy.find_artifacts(type="ex.A"))
    calls_after_first = session.get.call_count
    list(proxy.find_artifacts(type="ex.A"))
    assert session.get.call_count == calls_after_first, "same type refetched"

    # A different type is a fetch of its own...
    list(proxy.find_artifacts(type="ex.B"))
    assert session.get.call_count == calls_after_first + 1
    # ...but once the whole section is loaded, no type needs the network.
    list(proxy.find_artifacts())
    calls_after_full = session.get.call_count
    list(proxy.find_artifacts(type="ex.A"))
    list(proxy.find_artifacts(type="ex.C"))
    assert session.get.call_count == calls_after_full, (
        "a full section load answers every typed query"
    )


def test_find_pages_through_the_section() -> None:
    """A paged response is walked to the end, and every page is ingested."""
    page1 = {
        "result": {"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a", version=1)}},
        "next_page_token": "TOKEN1",
    }
    page2 = {
        "result": {"artifacts": {"pkg:oci/b": _artifact_payload("pkg:oci/b", version=2)}},
    }
    proxy, session = _make_proxy(
        get_returns=[_make_response(page1), _make_response(page2)]
    )

    found = sorted(a.url for a in proxy.find_artifacts())
    assert found == ["pkg:oci/a", "pkg:oci/b"]
    assert session.get.call_count == 2
    # The second request echoes the cursor from the first.
    first, second = (dict(c.kwargs["params"]) for c in session.get.call_args_list)
    assert "page_token" not in first
    assert second["page_token"] == "TOKEN1"
    # And the section counts as loaded, so a repeat is local.
    list(proxy.find_artifacts())
    assert session.get.call_count == 2


def _paged(result: Dict[str, Any], token: Optional[str] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {"result": result}
    if token is not None:
        body["next_page_token"] = token
    return body


def test_exclude_param_is_bounded_by_the_url_budget() -> None:
    """`exclude` rides in the query string, and the server refuses more
    than 10000 ids outright. A cache big enough to breach either limit
    must send a short list, not a broken request."""
    from unfurl.cloudmap.proxy import _MAX_EXCLUDE_BYTES

    # One page holding far more records than the parameter can carry.
    big = {
        f"pkg:oci/a{i}": dict(_artifact_payload(f"pkg:oci/a{i}"), **{
            "unfurl.server.id": 1_000_000 + i,
        })
        for i in range(4000)
    }
    proxy, session = _make_proxy(
        get_returns=[_make_response(_response({"artifacts": big})), _make_response(None, status=404)]
    )
    assert len(list(proxy.find_artifacts())) == 4000

    # Now a get_* miss issues a follow fetch carrying `exclude`.
    proxy.get_service("https://example.com/absent")
    exclude = dict(session.get.call_args.kwargs["params"])["exclude"]
    assert len(exclude) <= _MAX_EXCLUDE_BYTES, "would risk a rejected request line"
    ids = exclude.split(",")
    assert len(ids) < 10000, "the server errors above 10000 ids"
    assert all(i.isdigit() for i in ids)


def test_find_fetches_pages_on_demand() -> None:
    """The point of paging: taking one record costs one request, not the
    whole section."""
    pages = [
        _make_response(
            _paged({"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a")}}, "T1")
        ),
        _make_response(
            _paged({"artifacts": {"pkg:oci/b": _artifact_payload("pkg:oci/b")}}, "T2")
        ),
        _make_response(
            _paged({"artifacts": {"pkg:oci/c": _artifact_payload("pkg:oci/c")}})
        ),
    ]
    proxy, session = _make_proxy(get_returns=pages)

    it = proxy.find_artifacts()
    assert next(it).url == "pkg:oci/a"
    assert session.get.call_count == 1, "the first record must not fetch the section"
    assert next(it).url == "pkg:oci/b"
    assert session.get.call_count == 2, "the second page is fetched only when needed"
    assert [a.url for a in it] == ["pkg:oci/c"]
    assert session.get.call_count == 3


def test_abandoned_iteration_resumes_where_it_stopped() -> None:
    """Clients that read a few records and stop are the common case, so
    the next walk must not re-request the pages already cached: it
    replays them locally and asks only for the remainder."""
    first = _paged({"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a")}}, "T1")
    rest = _paged({"artifacts": {"pkg:oci/b": _artifact_payload("pkg:oci/b")}})
    proxy, session = _make_proxy(
        get_returns=[_make_response(first), _make_response(rest)]
    )

    it = proxy.find_artifacts()
    assert next(it).url == "pkg:oci/a"
    del it
    # Incomplete, so not marked loaded -- but the page it did read is cached
    # and a cursor records how to continue.
    assert "artifacts" not in proxy._cache._section_loaded
    assert proxy._cache._section_cursor[("artifacts", "")] == ("T1", "pkg:oci/a")
    assert session.get.call_count == 1

    # The next walk yields the whole section for one more request: the
    # prefix comes from the cache, and only page two is fetched.
    assert [a.url for a in proxy.find_artifacts()] == ["pkg:oci/a", "pkg:oci/b"]
    assert session.get.call_count == 2, "page one must not be re-requested"
    assert dict(session.get.call_args_list[1].kwargs["params"])["page_token"] == "T1"

    # Having completed, the section is loaded and the cursor is spent.
    assert "artifacts" in proxy._cache._section_loaded
    assert not proxy._cache._section_cursor
    list(proxy.find_artifacts())
    assert session.get.call_count == 2


def test_resume_replays_the_cached_prefix_only_once() -> None:
    """Two abandoned walks in a row still yield each record exactly once
    when the section is finally drained."""
    pages = [
        _make_response(
            _paged({"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a")}}, "T1")
        ),
        _make_response(
            _paged({"artifacts": {"pkg:oci/b": _artifact_payload("pkg:oci/b")}}, "T2")
        ),
        _make_response(
            _paged({"artifacts": {"pkg:oci/c": _artifact_payload("pkg:oci/c")}})
        ),
    ]
    proxy, session = _make_proxy(get_returns=pages)

    it = proxy.find_artifacts()
    next(it)
    del it
    it = proxy.find_artifacts()
    assert [next(it).url, next(it).url] == ["pkg:oci/a", "pkg:oci/b"]
    del it

    assert [a.url for a in proxy.find_artifacts()] == [
        "pkg:oci/a",
        "pkg:oci/b",
        "pkg:oci/c",
    ]
    assert session.get.call_count == 3, "each page fetched exactly once"


def test_find_yields_locally_added_records() -> None:
    """A record staged by ``add_record`` was never sent by the server, so
    yielding page contents alone would silently drop it."""
    page = _paged({"artifacts": {"pkg:oci/remote": _artifact_payload("pkg:oci/remote")}})
    proxy, _session = _make_proxy(get_returns=[_make_response(page)])

    local = Artifact(url="pkg:oci/local", metadata=ArtifactMetadata(title="local"))
    proxy.add_record(local)

    assert sorted(a.url for a in proxy.find_artifacts()) == [
        "pkg:oci/local",
        "pkg:oci/remote",
    ]


def test_a_walk_keeps_what_is_staged() -> None:
    """A page holding a record staged here neither replaces the staged edit
    nor brings back a staged delete."""
    page = _paged(
        {
            "artifacts": {
                "pkg:oci/edited": _artifact_payload("pkg:oci/edited"),
                "pkg:oci/deleted": _artifact_payload("pkg:oci/deleted"),
            }
        }
    )
    proxy, _session = _make_proxy(get_returns=[_make_response(page)])
    proxy.add_record(Artifact(url="pkg:oci/edited", metadata=ArtifactMetadata(title="staged")))
    deleted = Artifact(url="pkg:oci/deleted", metadata=ArtifactMetadata(title="staged"))
    proxy.add_record(deleted)
    proxy.delete_record(deleted)

    assert {a.url: a.metadata.title for a in proxy.find_artifacts()} == {
        "pkg:oci/edited": "staged"
    }
    edited = proxy._cache.get_artifact("pkg:oci/edited")
    assert edited is not None and edited.metadata.title == "staged"
    assert proxy._cache.get_artifact("pkg:oci/deleted") is None


def test_a_followed_record_keeps_a_staged_delete() -> None:
    body = _response(
        {"artifacts": {"pkg:oci/other": _artifact_payload("pkg:oci/other")}},
        {"artifacts": {"pkg:oci/deleted": _artifact_payload("pkg:oci/deleted")}},
    )
    proxy, _session = _make_proxy(get_returns=[_make_response(body)])
    deleted = Artifact(url="pkg:oci/deleted", metadata=ArtifactMetadata(title="staged"))
    proxy.add_record(deleted)
    proxy.delete_record(deleted)

    assert proxy.get_artifact("pkg:oci/other") is not None
    assert proxy._cache.get_artifact("pkg:oci/deleted") is None


def test_truncated_walk_is_not_marked_loaded() -> None:
    """The stuck-token guard stops mid-section; recording that as fully
    loaded would freeze the truncated view in place."""
    stuck = _paged({"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a")}}, "STUCK")
    proxy, _session = _make_proxy(get_returns=[_make_response(stuck)] * 4)

    list(proxy.find_artifacts())
    assert "artifacts" not in proxy._cache._section_loaded


def test_find_stops_if_a_server_repeats_a_page_token() -> None:
    """A cursor names the last record of its own page, so it can't repeat.
    A server that returns one anyway must not spin the client forever."""
    page = {
        "result": {"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a", version=1)}},
        "next_page_token": "STUCK",
    }
    proxy, session = _make_proxy(get_returns=[_make_response(page)] * 10)

    assert [a.url for a in proxy.find_artifacts()] == ["pkg:oci/a"]
    assert session.get.call_count == 2, "second identical token ends the walk"


def test_find_accepts_a_server_predating_the_object_response() -> None:
    """An older server ignores the unknown ``limit`` and answers with the
    bare ``[result, followed]`` pair. Both halves still have to land, and
    the absent cursor ends the walk in one request."""
    legacy_pair = [
        {"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a", version=1)}},
        {"services": {"https://example.com/svc": _service_payload(version=2)}},
    ]
    proxy, session = _make_proxy(get_returns=[_make_response(legacy_pair)])

    assert [a.url for a in proxy.find_artifacts()] == ["pkg:oci/a"]
    assert session.get.call_count == 1
    # the second half of a legacy pair is the followed document
    assert proxy._cache.get_service("https://example.com/svc") is not None


def test_page_size_zero_disables_paging() -> None:
    session = MagicMock()
    session.get.side_effect = [_make_response(_response({"artifacts": {}}))]
    proxy = CloudMapProxy(
        "https://api.example.com/services/unfurl-server",
        session=session,
        page_size=0,
    )
    list(proxy.find_artifacts())
    assert "limit" not in dict(session.get.call_args.kwargs["params"])


def test_refresh_drops_records_the_server_reports_deleted() -> None:
    """A delete is unobservable to a merge -- the record just stops being
    sent -- so the server flags it and the cache removes it."""
    loaded = _response(
        {
            "artifacts": {
                "pkg:oci/keep": _artifact_payload("pkg:oci/keep", version=1),
                "pkg:oci/gone": _artifact_payload("pkg:oci/gone", version=2),
            }
        }
    )
    tombstone = _response(
        {
            "artifacts": {
                "pkg:oci/gone": {
                    "type": {"unfurl.artifacts.OCIImage": None},
                    "unfurl.server.version": 7,
                    "unfurl.server.deleted": True,
                }
            }
        }
    )
    proxy, _session = _make_proxy(
        get_returns=[_make_response(loaded), _make_response(tombstone)]
    )

    assert sorted(a.url for a in proxy.find_artifacts()) == [
        "pkg:oci/gone",
        "pkg:oci/keep",
    ]

    proxy.refresh()

    assert [a.url for a in proxy.find_artifacts()] == ["pkg:oci/keep"]
    assert "pkg:oci/gone" not in proxy._cache.artifacts
    # The tombstone still advances the watermark, or it would be re-sent
    # on every refresh forever.
    assert proxy._cache._max_version == 7


def test_tombstone_for_an_unknown_record_is_harmless() -> None:
    """A delete for something never cached is a no-op, not an error."""
    tombstone = _response(
        {"artifacts": {"pkg:oci/never-seen": {"unfurl.server.deleted": True}}}
    )
    proxy, _session = _make_proxy(get_returns=[_make_response(tombstone)])
    proxy.refresh()
    assert not proxy._cache.artifacts


def test_refresh_pages_with_a_fixed_since_version() -> None:
    """Ingesting a page raises ``_max_version``; the walk must keep using
    the watermark it started from or later pages would skip records."""
    page1 = {
        "result": {"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a", version=20)}},
        "next_page_token": "T",
    }
    page2 = {
        "result": {"artifacts": {"pkg:oci/b": _artifact_payload("pkg:oci/b", version=21)}},
    }
    proxy, session = _make_proxy(
        get_returns=[_make_response(page1), _make_response(page2)]
    )
    proxy._cache._max_version = 5

    proxy.refresh()

    versions = [
        dict(c.kwargs["params"])["since_version"] for c in session.get.call_args_list
    ]
    assert versions == ["5", "5"], "the watermark is read once, before the walk"
    assert proxy._cache._max_version == 21


def test_max_version_tracked_from_records() -> None:
    pair = _response(
        {
            "artifacts": {
                "pkg:oci/a": _artifact_payload("pkg:oci/a", version=4),
                "pkg:oci/b": _artifact_payload("pkg:oci/b", version=11),
            }
        },
    )
    proxy, _ = _make_proxy(get_returns=[_make_response(pair)])

    list(proxy.find_artifacts())
    assert proxy._cache._max_version == 11
    # OCC tokens live as private attrs on the cached dataclass — no
    # parallel payload dict.
    record = proxy.get_artifact("pkg:oci/b")
    assert record is not None
    assert record._unfurl_server_version == 11
    assert record._unfurl_server_commit == "deadbeef"


# ---------------------------------------------------------------------------
# Tests — writes
# ---------------------------------------------------------------------------


def test_save_no_pending_writes_is_noop() -> None:
    """Nothing buffered and no commit asked for: don't touch the network."""
    proxy, session = _make_proxy()
    assert proxy.save(commit=False) is None
    assert session.post.call_count == 0


def test_save_with_nothing_pending_still_commits() -> None:
    """An empty body means "commit whatever is already staged".

    Records POSTed with ``commit=False`` sit in the server's database
    uncommitted; this is how a later run asks for them to be committed.
    """
    proxy, session = _make_proxy(post_returns=[_make_response({"commit": "abc123"})])
    assert proxy.save("flush", commit=True) == "abc123"
    assert session.post.call_count == 1
    body = session.post.call_args.kwargs["json"]
    assert body["commit"] is True
    assert body["commit_msg"] == "flush"


def test_save_sends_commit_only_when_given() -> None:
    """`commit=None` leaves it to the server's default; a bool is sent."""
    url = "pkg:oci/example/image@1.0"
    for requested in (True, False, None):
        proxy, session = _make_proxy(post_returns=[_make_response({"commit": "c"})])
        proxy.add_record(Artifact(url=url, metadata=ArtifactMetadata(title="x")))
        proxy.save("msg", commit=requested)
        body = session.post.call_args.kwargs["json"]
        assert body.get("commit", None) is requested and (
            requested is not None or "commit" not in body
        )


def test_save_includes_envelope_and_round_trips_occ_for_known_key() -> None:
    """Updating a previously-fetched record carries forward
    unfurl.server.{version,commit}.
    """
    url = "pkg:oci/example/image@1.0"
    pair = _response(
        {"artifacts": {url: _artifact_payload(url, version=5)}},
    )
    proxy, session = _make_proxy(
        get_returns=[_make_response(pair)],
        post_returns=[_make_response({"commit": "newoid", "queueid": 6})],
    )

    # Fetch the existing record so the OCC tokens land on the dataclass.
    fetched = proxy.get_artifact(url)
    assert fetched is not None
    # Mutate by re-adding a record with the same URL.
    fetched.metadata = ArtifactMetadata(title="renamed")
    proxy.add_record(fetched)

    new_commit = proxy.save()
    assert new_commit == "newoid"
    assert proxy._cache._latest_commit == "newoid"
    # The response's queueid is folded into _max_version (same monotonic
    # counter as unfurl.server.version, per cloudmap.rs:329-333).
    assert proxy._cache._max_version == 6

    # The POST body should carry envelope + the section payload, with
    # OCC keys copied forward from the cached payload.
    post_call = session.post.call_args
    assert post_call.args[0].endswith("/cloudmap")
    body = post_call.kwargs["json"]
    assert body["latest_commit"] == "deadbeef"  # captured on prior GET
    # Credentials are sent as the X-Git-Credentials header (matching the
    # JS client) and additionally echoed in the body for backward
    # compatibility with the Python server's pre-header path.
    assert body["username"] == "bot"
    assert body["private_token"] == "tok"
    headers = post_call.kwargs["headers"]
    import base64 as _b64

    assert _b64.b64decode(headers["X-Git-Credentials"]).decode() == "bot:tok"
    # The proxy no longer sends a top-level queueid — that field is
    # only relevant on the rust proxy's redis-batched-write path,
    # which the proxy doesn't drive.
    assert "queueid" not in body
    record = body["artifacts"][url]
    assert record["unfurl.server.version"] == 5
    assert record["unfurl.server.commit"] == "deadbeef"
    # Pending buffer is cleared on success.
    assert proxy._pending_writes == {}

    # The just-posted dataclass now carries the response's OCC tokens
    # as private attrs, so a follow-up add_artifact + save() round-
    # trips them back to the server (instead of the stale pre-POST
    # values).
    record = proxy.get_artifact(url)
    assert record is not None
    assert record._unfurl_server_version == 6
    # The response carried a queueid, so that is the token stamped and the
    # response's `commit` is left off the record. `commit` reports where the
    # *repository* is, which is not the same as where this row landed: the rust
    # handler answers with HEAD whether it committed the row or left it staged.
    # A `Pending(version)` token is valid in both cases (it survives
    # `commit_repository` rolling the commit forward), while a `Commit(oid)`
    # token only matches a row that really carries that commit -- and the
    # server's `pop_commit_ref` prefers the commit key when both are sent, so
    # stamping it would be the riskier of the two.
    assert record._unfurl_server_commit is None


def test_save_brand_new_record_has_no_occ_keys() -> None:
    """Adding a record we've never fetched omits OCC keys (none to send)."""
    proxy, session = _make_proxy(
        post_returns=[_make_response({"commit": "abc123", "queueid": 1})],
    )

    art = Artifact(
        url="pkg:oci/brand/new@1.0",
        metadata=ArtifactMetadata(title="new"),
    )
    proxy.add_record(art)
    proxy.save()

    body = session.post.call_args.kwargs["json"]
    record = body["artifacts"]["pkg:oci/brand/new@1.0"]
    assert "unfurl.server.version" not in record
    assert "unfurl.server.commit" not in record


def test_save_writes_the_file_and_branch_it_reads() -> None:
    """A proxy built for a file and a branch names them in a write's body,
    which is where the server reads them, not its query."""
    session = MagicMock()
    session.post.side_effect = [_make_response({"commit": "abc123", "queueid": 1})]
    proxy = CloudMapProxy(
        "https://api.example.com/services/unfurl-server"
        "?auth_project=acme/prod&cloudmap_path=maps/x.yaml&branch=dev",
        session=session,
    )
    proxy.add_record(Artifact(url="pkg:oci/x@1.0", metadata=ArtifactMetadata(title="x")))
    proxy.save()
    body = session.post.call_args.kwargs["json"]
    assert (body["cloudmap_path"], body["branch"]) == ("maps/x.yaml", "dev")


def test_a_submitting_proxy_submits_with_the_rows_id() -> None:
    """A proxy made with ``submit`` posts its writes with ``submit=true``,
    and a write carrying a record's tokens carries its id too, so a
    submission can tell which repository's they are."""
    url = "pkg:oci/example/image@1.0"
    payload = dict(_artifact_payload(url, version=5), **{"unfurl.server.id": 42})
    session = MagicMock()
    session.get.side_effect = [_make_response(_response({"artifacts": {url: payload}}))]
    session.post.side_effect = [_make_response({"commit": "abc123", "queueid": 6})]
    proxy = CloudMapProxy(
        "https://api.example.com/services/unfurl-server?auth_project=acme/prod",
        session=session,
        submit=True,
    )
    fetched = proxy.get_artifact(url)
    assert fetched is not None
    fetched.metadata = ArtifactMetadata(title="renamed")
    proxy.add_record(fetched)
    proxy.save()
    assert ("submit", "true") in session.post.call_args.kwargs["params"]
    record = session.post.call_args.kwargs["json"]["artifacts"][url]
    assert (record["unfurl.server.id"], record["unfurl.server.version"]) == (42, 5)


def test_save_marks_a_record_the_server_lacked_as_new() -> None:
    """A record whose key a lookup found missing, or that a loaded section
    lacks, goes with version 0, so the server refuses one another writer
    added since."""
    missing, other = "pkg:oci/missing@1.0", "pkg:oci/example/image@1.0"
    section = _response({"artifacts": {other: _artifact_payload(other)}})
    proxy, session = _make_proxy(
        get_returns=[_make_response(None, status=404), _make_response(section)],
        post_returns=[_make_response({"commit": "abc123", "queueid": 1})],
    )
    assert proxy.get_artifact(missing) is None
    list(proxy.find_artifacts())
    proxy.add_record(Artifact(url=missing, metadata=ArtifactMetadata(title="new")))
    added = "pkg:oci/added@1.0"
    proxy.add_record(Artifact(url=added, metadata=ArtifactMetadata(title="new")))
    proxy.save()

    body = session.post.call_args.kwargs["json"]
    assert body["artifacts"][missing]["unfurl.server.version"] == 0
    assert body["artifacts"][added]["unfurl.server.version"] == 0


def test_save_a_fresh_record_for_a_key_the_server_has_sends_no_token() -> None:
    """A new object for a record the proxy loaded, as a re-analysis builds,
    isn't new: it goes without a token, as before."""
    url = "pkg:oci/example/image@1.0"
    proxy, session = _make_proxy(
        get_returns=[_make_response(_response({"artifacts": {url: _artifact_payload(url)}}))],
        post_returns=[_make_response({"commit": "abc123", "queueid": 1})],
    )
    assert proxy.get_artifact(url) is not None
    proxy.add_record(Artifact(url=url, metadata=ArtifactMetadata(title="again")))
    proxy.save()

    record = session.post.call_args.kwargs["json"]["artifacts"][url]
    assert "unfurl.server.version" not in record


def test_save_default_does_not_send_atomic_field() -> None:
    """``atomic=True`` is the server default, so ``save()`` omits it
    from the body to keep payloads minimal."""
    proxy, session = _make_proxy(
        post_returns=[_make_response({"commit": "x", "queueid": 1, "applied": []})]
    )
    proxy.add_record(Artifact(url="pkg:oci/x", metadata=ArtifactMetadata(title="x")))
    proxy.save()
    assert "atomic" not in session.post.call_args.kwargs["json"]


def test_save_atomic_false_sends_flag() -> None:
    proxy, session = _make_proxy(
        post_returns=[_make_response({"commit": "x", "queueid": 1, "applied": []})]
    )
    proxy.add_record(Artifact(url="pkg:oci/x", metadata=ArtifactMetadata(title="x")))
    proxy.save(atomic=False)
    assert session.post.call_args.kwargs["json"].get("atomic") is False


def test_save_non_atomic_partial_stamps_applied_and_evicts_failed() -> None:
    """In non-atomic mode the 409 body lists ``applied`` (records that
    landed) and ``failed`` (records that didn't). The proxy stamps OCC
    tokens on the applied records so retries don't double-apply, and
    evicts the failed ones from cache + pending writes."""
    proxy, session = _make_proxy(
        post_returns=[
            _make_response(
                {
                    "code": "CONFLICT",
                    "message": "a record changed since latest_commit",
                    "error": "conflict",
                    "section": "artifacts",
                    "key": "pkg:oci/bad",
                    "actual": "newer",
                    "commit": "c0ffee",
                    "applied": [
                        {"section": "artifacts", "key": "pkg:oci/good", "version": 17}
                    ],
                    "failed": [
                        {
                            "section": "artifacts",
                            "key": "pkg:oci/bad",
                            "actual": "newer",
                            "error": "conflict",
                        }
                    ],
                },
                status=409,
            )
        ]
    )
    good = Artifact(url="pkg:oci/good", metadata=ArtifactMetadata(title="good"))
    bad = Artifact(url="pkg:oci/bad", metadata=ArtifactMetadata(title="bad"))
    proxy.add_record(good)
    proxy.add_record(bad)

    with pytest.raises(CloudMapProxyConflict) as excinfo:
        proxy.save(atomic=False)

    err = excinfo.value
    assert err.applied == [("artifacts", "pkg:oci/good", 17)]
    assert err.failed == [("artifacts", "pkg:oci/bad", "newer", "conflict")]
    assert err.commit == "c0ffee"
    # Both records dropped from pending writes (good was applied; bad
    # was evicted).
    assert proxy._pending_writes == {}
    # Good record is still in the cache (it was committed) and now
    # carries the server's OCC version.
    cached_good = proxy._cache.get_artifact("pkg:oci/good")
    assert cached_good is not None
    assert cached_good._unfurl_server_version == 17
    # Bad record was evicted from the cache so the next get_* refetches.
    assert proxy._cache.get_artifact("pkg:oci/bad") is None


def test_save_conflict_drops_conflicting_keeps_others() -> None:
    """On 409 the conflicting record is dropped from ``_pending_writes``
    and evicted from the cache; other pending writes survive so the
    caller can retry them after reconciling the conflict.
    """
    proxy, session = _make_proxy(
        post_returns=[
            _make_response(
                {
                    "code": "CONFLICT",
                    "message": "a record changed since latest_commit",
                    "error": "conflict",
                    "section": "artifacts",
                    "key": "pkg:oci/x",
                    "actual": "deadbeef",
                    "applied": [],
                    "failed": [
                        {
                            "section": "artifacts",
                            "key": "pkg:oci/x",
                            "actual": "deadbeef",
                            "error": "conflict",
                        }
                    ],
                },
                status=409,
            )
        ]
    )

    conflicted = Artifact(
        url="pkg:oci/x",
        metadata=ArtifactMetadata(title="x"),
    )
    other = Artifact(
        url="pkg:oci/y",
        metadata=ArtifactMetadata(title="y"),
    )
    proxy.add_record(conflicted)
    proxy.add_record(other)

    with pytest.raises(CloudMapProxyConflict) as excinfo:
        proxy.save()

    assert excinfo.value.section == "artifacts"
    assert excinfo.value.key == "pkg:oci/x"
    assert excinfo.value.actual == "deadbeef"
    # Conflicting record is gone from pending writes and from the cache.
    assert "pkg:oci/x" not in proxy._pending_writes.get("artifacts", {})
    assert proxy._cache.artifacts.get("pkg:oci/x") is None
    # Non-conflicting pending write survives.
    assert "pkg:oci/y" in proxy._pending_writes["artifacts"]


def test_save_conflict_logs_warning(caplog) -> None:
    """A 409 logs a warning with section/key/actual before raising."""
    proxy, _ = _make_proxy(
        post_returns=[
            _make_response(
                {
                    "code": "CONFLICT",
                    "message": "a record changed since latest_commit",
                    "error": "conflict",
                    "section": "artifacts",
                    "key": "pkg:oci/x",
                    "actual": "newer",
                },
                status=409,
            )
        ]
    )
    proxy.add_record(Artifact(url="pkg:oci/x", metadata=ArtifactMetadata(title="x")))
    with caplog.at_level("WARNING", logger="unfurl.cloudmap.proxy"):
        with pytest.raises(CloudMapProxyConflict):
            proxy.save()
    record_messages = [r.getMessage() for r in caplog.records]
    assert any(
        "cloudmap conflict on artifacts/pkg:oci/x" in m and "newer" in m
        for m in record_messages
    ), record_messages


def test_save_conflict_that_isnt_a_conflict_body_warns(caplog) -> None:
    """A 409 the client can't read as a `ConflictBody` still raises the
    conflict, with a warning, since its record lists are lost."""
    proxy, _ = _make_proxy(
        post_returns=[
            _make_response(
                {"error": "conflict", "section": "artifacts", "key": "pkg:oci/x"},
                status=409,
            )
        ]
    )
    proxy.add_record(Artifact(url="pkg:oci/x", metadata=ArtifactMetadata(title="x")))
    with caplog.at_level("WARNING", logger="unfurl.cloudmap.proxy"):
        with pytest.raises(CloudMapProxyConflict) as excinfo:
            proxy.save()
    assert excinfo.value.applied == [] and excinfo.value.failed == []
    messages = [r.getMessage() for r in caplog.records]
    assert any("isn't a ConflictBody" in m for m in messages), messages


def test_save_propagates_other_http_errors() -> None:
    proxy, _ = _make_proxy(post_returns=[_make_response({"error": "boom"}, status=500)])
    art = Artifact(
        url="pkg:oci/y",
        metadata=ArtifactMetadata(title="y"),
    )
    proxy.add_record(art)
    with pytest.raises(CloudMapProxyError):
        proxy.save()


def test_refresh_uses_since_version() -> None:
    """After ingesting some records, refresh() must pass the highest
    observed version as `since_version`.
    """
    pair = _response(
        {
            "artifacts": {
                "pkg:oci/a": _artifact_payload("pkg:oci/a", version=11),
            }
        },
    )
    delta_pair = _response(
        {
            "artifacts": {
                "pkg:oci/b": _artifact_payload("pkg:oci/b", version=12),
            }
        },
    )
    proxy, session = _make_proxy(
        get_returns=[
            _make_response(pair),
            _make_response(delta_pair),
        ]
    )

    list(proxy.find_artifacts())
    proxy.refresh()

    second_call = session.get.call_args_list[1]
    assert dict(second_call.kwargs["params"]) == {
        "auth_project": "acme/prod",
        "since_version": "11",
        "limit": "500",
    }
    assert proxy._cache._max_version == 12


def test_refresh_resumes_from_the_reported_version() -> None:
    """A server reporting ``version`` sets where the next refresh resumes,
    not the highest record version, which a rewrite can leave below it."""
    first = _response({"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a", version=11)}})
    first["version"] = 20
    delta = _response({})
    delta["version"] = 25
    proxy, session = _make_proxy(
        get_returns=[_make_response(first), _make_response(delta), _make_response(_response({}))]
    )

    proxy.refresh()
    proxy.refresh()
    proxy.refresh()

    sent = [dict(c.kwargs["params"]).get("since_version") for c in session.get.call_args_list]
    assert sent == ["0", "20", "25"]


def test_refresh_after_a_reset_drops_the_cache_and_rereads() -> None:
    """A 409 RESET means records may have left without tombstones: the
    cache is replaced by a whole re-read, which sets the next cursor, and
    staged writes survive, in the cache too."""
    first = _response({"artifacts": {"pkg:oci/a": _artifact_payload("pkg:oci/a", version=11)}})
    first["version"] = 20
    reread = _response({"artifacts": {"pkg:oci/b": _artifact_payload("pkg:oci/b", version=3)}})
    reread["version"] = 30
    proxy, session = _make_proxy(
        get_returns=[
            _make_response(first),
            _make_response({"code": "RESET", "message": "stale"}, status=409),
            _make_response(reread),
            _make_response(_response({})),
        ]
    )
    proxy.refresh()
    proxy.add_record(Artifact(url="pkg:oci/staged", metadata=ArtifactMetadata(title="s")))

    proxy.refresh()

    calls = [dict(c.kwargs["params"]) for c in session.get.call_args_list]
    assert calls[1]["since_version"] == "20"
    assert "since_version" not in calls[2], "the re-read is whole"
    assert proxy._cache.get_record("artifacts", "pkg:oci/a") is None
    assert proxy._cache.get_record("artifacts", "pkg:oci/b") is not None
    assert "pkg:oci/staged" in proxy._pending_writes["artifacts"]
    assert proxy._cache.get_record("artifacts", "pkg:oci/staged") is not None
    proxy.refresh()
    assert dict(session.get.call_args.kwargs["params"])["since_version"] == "30"


def test_a_conflict_other_than_reset_is_an_error() -> None:
    proxy, _ = _make_proxy(
        get_returns=[_make_response({"code": "CONFLICT", "message": "x"}, status=409)]
    )
    with pytest.raises(CloudMapProxyError) as err:
        proxy.refresh()
    assert not isinstance(err.value, CloudMapProxyReset)


def test_base_url_query_preserved_on_every_call() -> None:
    """Query params on the base URL ride along on every GET and POST."""
    pair = _response({"artifacts": {}})
    proxy, session = _make_proxy(
        get_returns=[_make_response(pair)],
        post_returns=[_make_response({"commit": "x", "queueid": 1})],
    )

    list(proxy.find_artifacts())
    art = Artifact(
        url="pkg:oci/z",
        metadata=ArtifactMetadata(title="z"),
    )
    proxy.add_record(art)
    proxy.save()

    assert dict(session.get.call_args.kwargs["params"])["auth_project"] == "acme/prod"
    assert dict(session.post.call_args.kwargs["params"]) == {
        "auth_project": "acme/prod"
    }
    # Credentials are sent in the X-Git-Credentials header (base64
    # username:token), matching the JS client. They're also echoed in
    # the body for the Python server's pre-header path.
    post_body = session.post.call_args.kwargs["json"]
    assert post_body["username"] == "bot"
    assert post_body["private_token"] == "tok"
    import base64 as _b64

    assert (
        _b64.b64decode(
            session.post.call_args.kwargs["headers"]["X-Git-Credentials"]
        ).decode()
        == "bot:tok"
    )
    # And on the GET path too.
    assert (
        _b64.b64decode(
            session.get.call_args.kwargs["headers"]["X-Git-Credentials"]
        ).decode()
        == "bot:tok"
    )


def test_credentials_only_when_both_set() -> None:
    """Header is omitted unless both username and private_token are set."""
    session = MagicMock()
    session.get.return_value = _make_response(_response({"artifacts": {}}))
    proxy = CloudMapProxy(
        "https://api.example.com/services/unfurl-server?auth_project=acme/prod",
        username="bot",
        # no private_token
        session=session,
    )
    list(proxy.find_artifacts())
    assert "X-Git-Credentials" not in session.get.call_args.kwargs["headers"]


def test_save_does_not_acquire_latest_commit_for_a_write_only_client() -> None:
    """A POST response's ``commit`` is not a read-set marker.

    It reports where the repository is, so echoing it back on the next write
    asks the server to reject that write if *anything* was committed meanwhile
    -- including changes to records this client never looked at. A client that
    has only ever written has no read set to assert, so it shouldn't start
    asserting one.
    """
    proxy, session = _make_proxy(
        post_returns=[
            _make_response({"commit": "headoid", "queueid": 1, "applied": []}),
            _make_response({"commit": "headoid", "queueid": 2, "applied": []}),
        ],
    )
    proxy.add_record(Artifact(url="pkg:oci/x", metadata=ArtifactMetadata(title="x")))
    assert proxy.save() == "headoid"
    # The repo's HEAD came back, but the client didn't adopt it...
    assert proxy._cache._latest_commit is None
    # ... so the next write carries no repository-level OCC token.
    proxy.add_record(Artifact(url="pkg:oci/y", metadata=ArtifactMetadata(title="y")))
    proxy.save()
    assert "latest_commit" not in session.post.call_args.kwargs["json"]


def test_save_refreshes_an_existing_latest_commit() -> None:
    """A client that *does* hold a read-set token keeps it current.

    Without this the client's own commit would move HEAD past the token it is
    still sending, and its next write would conflict with itself.
    """
    proxy, _session = _make_proxy(
        post_returns=[_make_response({"commit": "newoid", "queueid": 1, "applied": []})]
    )
    proxy._cache._latest_commit = "oldoid"  # as a prior GET would have set it
    proxy.add_record(Artifact(url="pkg:oci/x", metadata=ArtifactMetadata(title="x")))
    proxy.save()
    assert proxy._cache._latest_commit == "newoid"


def test_configured_server_replaces_the_local_cloudmap(tmp_path) -> None:
    """A configured cloudmap server is used instead of a local clone.

    `CloudMap` puts the proxy where its `CloudMapDB` would go, so everything
    downstream -- the analyzers, `Directory`, the CLI -- is unchanged; only
    where the records land differs.
    """
    from unfurl.cloudmap import CloudMap
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.localenv import LocalEnv

    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\n"
        "environments:\n  defaults:\n    cloudmaps:\n      servers:\n"
        "        cloudmap:\n          url: https://api.example.com/\n"
    )
    local_env = LocalEnv(str(tmp_path / "unfurl.yaml"), can_be_empty=True)
    cloud_map = CloudMap.from_name(
        local_env, "cloudmap", "", "", True, False, use_server=True
    )

    assert isinstance(cloud_map.directory.store, CloudMapProxy)
    assert not isinstance(cloud_map.directory.store, CloudMapDB)
    assert cloud_map.repo is None, "nothing to clone when the cloudmap is remote"
    # analyzers write through a tracking context wrapping it, so their
    # records are attributed and then go upstream
    assert isinstance(cloud_map.directory.context, ProvenanceTrackingContext)

    # Syncing with a repository host needs a local clone -- `to_host` merges
    # the host branch into the source branch and commits -- so it doesn't opt
    # in, and a configured server is ignored.
    (tmp_path / "cloudmap.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: CloudMap\n")
    syncing = CloudMap.from_name(
        local_env, str(tmp_path / "cloudmap.yaml"), "", "", True, False
    )
    assert isinstance(syncing.directory.store, CloudMapDB)


def test_the_cloudmap_command_graphs_a_configured_server(tmp_path, monkeypatch) -> None:
    """``unfurl cloudmap graph`` draws the cloudmap a configured server
    holds, without cloning one."""
    from click.testing import CliRunner
    from unfurl.__main__ import cli
    from unfurl.cloudmap import CloudMap

    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\n"
        "environments:\n  defaults:\n    cloudmaps:\n      servers:\n"
        "        cloudmap:\n          url: https://api.example.com/\n"
    )
    on_the_server = "git://example.com/org/only-on-the-server.git"
    doc: Dict[str, Dict[str, Any]] = {
        "repositories": {on_the_server: {"path": "org/only-on-the-server"}}
    }

    def get(self: CloudMapProxy, params: List[Tuple[str, str]]) -> Any:
        query = dict(params)
        section = query.get("kind") or ""
        records = doc.get(section, {})
        if "key" in query:
            records = {k: v for k, v in records.items() if k == query["key"]}
            if not records:
                return None
        return {"result": {section: records} if section else doc}

    def clone(*args: Any, **kw: Any) -> Any:
        raise AssertionError("cloned the cloudmap")

    monkeypatch.setattr(CloudMapProxy, "_get", get)
    monkeypatch.setattr(CloudMap, "_checkout_cloudmap", clone)
    result = CliRunner().invoke(
        cli,
        ["--home", "", "cloudmap", "graph", "--project", str(tmp_path), "--output", "json"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert on_the_server in result.output


def test_search_asks_for_no_more_than_its_limit() -> None:
    """Each page asks for what the limit still allows, and once it's reached
    no more is asked for, nor are the records staged here returned."""
    first = _paged(
        {
            "artifacts": {
                "pkg:oci/a": _artifact_payload("pkg:oci/a"),
                "pkg:oci/b": _artifact_payload("pkg:oci/b"),
            }
        },
        "after-b",
    )
    second = _paged({"artifacts": {"pkg:oci/c": _artifact_payload("pkg:oci/c")}}, "after-c")
    proxy, session = _make_proxy(get_returns=[_make_response(first), _make_response(second)])
    proxy.add_record(Artifact(url="pkg:oci/staged", metadata=ArtifactMetadata(title="s")))

    found = [a.url for a in proxy.search(kind="artifacts", limit=3)]

    assert found == ["pkg:oci/a", "pkg:oci/b", "pkg:oci/c"]
    limits = [dict(c.kwargs["params"])["limit"] for c in session.get.call_args_list]
    assert limits == ["3", "1"]


def test_search_asks_for_a_page_when_it_s_reached() -> None:
    proxy, session = _make_proxy(get_returns=[_make_response(_paged({}))])
    found = proxy.search(kind="artifacts")
    assert session.get.call_count == 0
    assert list(found) == []
    assert session.get.call_count == 1


def test_the_search_command_searches_a_configured_server(tmp_path, monkeypatch) -> None:
    """``unfurl cloudmap search`` sends its options to a configured server, and
    ``--path`` as the file it reads."""
    import json
    from click.testing import CliRunner
    from unfurl.__main__ import cli
    from unfurl.cloudmap import CloudMap

    (tmp_path / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\n"
        "environments:\n  defaults:\n    cloudmaps:\n      servers:\n"
        "        cloudmap:\n          url: https://api.example.com/\n"
    )
    on_the_server = "pkg:generic/only-on-the-server"
    record = {
        "type": {"cloudmap.artifacts.Example": None},
        "metadata": {"title": "Only on the server", "topics": ["x"]},
    }
    sent: List[Dict[str, List[str]]] = []

    def get(self: CloudMapProxy, params: List[Tuple[str, str]]) -> Any:
        query: Dict[str, List[str]] = {}
        for name, value in params:
            query.setdefault(name, []).append(value)
        sent.append(query)
        section = query["kind"][0]
        return {"result": {section: {on_the_server: record} if section == "artifacts" else {}}}

    def clone(*args: Any, **kw: Any) -> Any:
        raise AssertionError("cloned the cloudmap")

    monkeypatch.setattr(CloudMapProxy, "_get", get)
    monkeypatch.setattr(CloudMap, "_checkout_cloudmap", clone)
    options = [
        "--kind", "artifacts",
        "--type", "cloudmap.artifacts.Example",
        "--type", "cloudmap.artifacts.Other",
        "--filter", "/metadata/topics=x",
        "--exists", "/metadata/title",
        "--text", "only on",
        "--path", "maps/main.yaml",
        "--output", "json",
    ]
    result = CliRunner().invoke(
        cli,
        ["--home", "", "cloudmap", "search", "--project", str(tmp_path), *options],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert list(json.loads(result.output)["artifacts"]) == [on_the_server]
    (searched,) = [query for query in sent if query["kind"] == ["artifacts"]]
    assert searched["type"] == ["cloudmap.artifacts.Example", "cloudmap.artifacts.Other"]
    assert searched["filter"] == ["/metadata/topics=x"]
    assert searched["exists"] == ["/metadata/title"]
    assert searched["text"] == ["only on"]
    assert all(query["cloudmap_path"] == ["maps/main.yaml"] for query in sent)


def test_the_url_s_own_record_written_again_keeps_its_applied() -> None:
    """Through the proxy too, the second write of the record ``analyze_url``
    returns leaves its ``applied`` as it was."""
    from unfurl.cloudmap import CloudMap
    from tests.utils import second_write_applied

    session = MagicMock()
    session.get.return_value = _make_response({})
    proxy = CloudMapProxy("https://api.example.com/", session=session)
    cloud_map = CloudMap(None, "", skip_analysis=True, db=proxy)
    before, after = second_write_applied(cloud_map, "pkg:npm/express@4.18.2")
    assert before and before == after


def test_analysis_against_a_server_stages_records() -> None:
    """Analyzing a url with a server-backed cloudmap stages it for the server."""
    from unfurl.cloudmap import CloudMap

    session = MagicMock()
    # every lookup misses, so the analyzer creates the record
    session.get.return_value = _make_response({})
    proxy = CloudMapProxy("https://api.example.com/", session=session)
    cloud_map = CloudMap(None, "", skip_analysis=True, db=proxy)

    # a PURL is analyzed without touching the network
    record = cloud_map.analyze_url("pkg:npm/express@4.18.2", "no")

    assert record is not None and record.key == "pkg:npm/express@4.18.2"
    assert proxy.get_record("artifacts", "pkg:npm/express@4.18.2") is record
    staged = proxy._pending_writes["artifacts"]["pkg:npm/express@4.18.2"]
    assert staged["metadata"]["title"] == "express", staged


def test_the_cache_keys_a_record_by_its_key_and_skips_one_it_cant_build() -> None:
    """A record the server returns is cached under its key whatever its
    ``name`` says, and one its class refuses is skipped, not the read."""
    import copy

    from tests.cloudmap_utils import UNLOADABLE_DOCUMENT

    proxy, _ = _make_proxy(get_returns=[])
    hydrated = proxy._cache.ingest_document(copy.deepcopy(UNLOADABLE_DOCUMENT))
    real = proxy._cache.get_record("types", "Compute@unfurl.cloud/onecommons/std")
    assert real is not None and real.source == "https://example.com/real"
    submitted = proxy._cache.get_record("types", "Z@unfurl.cloud/user1/x")
    assert submitted is not None and submitted.name == "Z@unfurl.cloud/user1/x"
    assert ("artifacts", "https://unfurl.cloud/user1/x") not in hydrated
    assert ("repositories", "git://unfurl.cloud/user1/bad.git") not in hydrated
    assert ("repositories", "git://unfurl.cloud/user1/good.git") in hydrated
    renamed = ("repositories", "git://unfurl.cloud/user1/renamed.git")
    assert renamed in hydrated
    assert proxy._cache.get_record("repositories", "git://github.com/victim/x.git") is None
