import json
import os
import re
import pytest
import requests
import yaml
from click.testing import CliRunner
from git import Repo
from multiprocessing import get_context
from unfurl.repo import GitRepo
from unfurl.server import cloudmap as server_cloudmap, serve as server
from tests.server_utils import (
    RERUN_ON_SERVER_ERROR,
    HOST,
    _canonical,
    _cloudmap_db_url,
    _env_for,
    _next_port,
    _terminate_process,
    runner,
    serve_server,
    server_env,
    start_server_process,
)

pytestmark = RERUN_ON_SERVER_ERROR


@pytest.mark.parametrize("server_env", server_env)
def test_server_cloudmap(server_env):
    """Test /cloudmap and /cloudmap/graph endpoints across all server variants.

    Variants exercised:

    - ``no-redis`` / ``redis``: pure Python; /cloudmap and /cloudmap/graph read
      ``cloudmap.yaml`` directly.
    - ``redis-rust``: rust proxy with the cloudmap fast-path
      (``UNFURL_CLOUDMAP_REPO`` + ``UNFURL_CLOUDMAP_DB_URL`` set).
      /cloudmap/graph reaches the fast-path through ``CloudMapProxy`` (wired up
      via ``UNFURL_LOCAL_CLOUDMAP_URL``); /cloudmap POSTs stage in-flight
      (``commit=None``) instead of committing synchronously.
    - ``queue-rust``: rust proxy *without* a cloudmap-sync DB. /cloudmap
      and /cloudmap/graph are proxied through to Python — same behavior as the
      pure-Python variants. This is the rust passthrough path.
    """
    from pathlib import Path

    is_rust = "rust" in server_env
    # Only the ``redis-rust`` variant configures the rust cloudmap
    # fast-path; ``queue-rust`` runs the rust proxy *without* a
    # cloudmap-sync DB, so /cloudmap and /cloudmap/graph are proxied through to
    # the Python backend (the YAML path) — that's the variant we use to
    # exercise the passthrough.
    rust_cloudmap_local = server_env == "redis-rust"

    fixture_dir = Path(__file__).parent / "fixtures"
    cloudmap_content = (fixture_dir / "expected_cloudmap.yaml").read_text()

    runner = CliRunner()
    port = _next_port()
    with runner.isolated_filesystem() as tmpdir:
        # Create a git repo with cloudmap.yaml at CWD
        with open("cloudmap.yaml", "w") as f:
            f.write(cloudmap_content)
        # A second cloudmap document for the `cloudmap_path` assertions. It
        # must exist before the server starts because the rust fast-path
        # indexes the worktree once, at startup. The name sorts after
        # cloudmap.yaml so the worktree's auto-picked `default_file_path`
        # (MIN(file_path)) still points at the primary cloudmap.
        alt_path = "zz-alt-cloudmap.yaml"
        alt_key = "git://example.com/only-in-alt.git"
        with open(alt_path, "w") as f:
            f.write(
                "apiVersion: unfurl/v1.0.0\nkind: CloudMap\n"
                "repositories:\n"
                f"  {alt_key}:\n"
                f"    git: {alt_key}\n"
                "    path: only/in-alt\n"
                "    name: only-in-alt\n"
            )
        repo = GitRepo(Repo.init("."))
        repo.add_all(os.path.abspath("."))
        repo.commit_files(
            [os.path.abspath("cloudmap.yaml"), os.path.abspath(alt_path)],
            "Add cloudmap",
        )

        extra_env = _env_for(server_env, "server-cloudmap")
        if rust_cloudmap_local:
            extra_env["UNFURL_CLOUDMAP_REPO"] = os.path.abspath(".")
            extra_env["UNFURL_CLOUDMAP_DB_URL"] = _cloudmap_db_url()

        ctx = get_context("spawn")
        error_queue = ctx.Queue()
        p = ctx.Process(
            target=serve_server,
            args=(HOST, port, None, ".", f"{tmpdir}", {"home": ""}),
            kwargs={"error_queue": error_queue, "extra_env": extra_env},
        )
        p._error_queue = error_queue
        try:
            start_server_process(p, port, is_rust=is_rust)
            base = f"http://{HOST}:{port}/cloudmap/graph"

            # Full graph. Scoped to cloudmap.yaml so the second cloudmap in
            # the worktree stays out of it: a request naming no cloudmap_path
            # means "the default file" to the Python handler but "every
            # indexed file" to the rust one (see the rust integration test
            # `get_without_cloudmap_path_spans_every_file`).
            res = requests.get(base, params={"cloudmap_path": "cloudmap.yaml"})
            assert res.status_code == 200
            expected_full = json.loads(
                (fixture_dir / "cloudmap_graph.json").read_text()
            )
            # Compared through `_canonical` because a postgres-backed rust
            # fast-path returns the record maps in jsonb's normalised key
            # order, which reorders the `rels` lists built from them.
            assert _canonical(res.json()) == _canonical(expected_full)

            # Single artifact query
            artifact_url = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
            res = requests.get(base, params={"url": artifact_url})
            assert res.status_code == 200
            expected_artifact = json.loads(
                (fixture_dir / "cloudmap_graph_artifact.json").read_text()
            )
            assert _canonical(res.json()) == _canonical(expected_artifact)

            # Dual record query (URL in both artifacts and instantiations)
            dual_url = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
            res = requests.get(base, params={"url": dual_url})
            assert res.status_code == 200
            expected_dual = json.loads(
                (fixture_dir / "cloudmap_graph_dual.json").read_text()
            )
            assert _canonical(res.json()) == _canonical(expected_dual)

            # Not found
            res = requests.get(base, params={"url": "nonexistent://url"})
            assert res.status_code == 404

            # ----- GET /cloudmap?type=... (rust fast-path and Python
            # YAML fallback must agree) -----
            cloudmap_url = f"http://{HOST}:{port}/cloudmap"

            # Exact declared-type match: only the four .gitlab-ci.yml
            # artifacts declare the pipeline type, so the filtered doc
            # contains just the artifacts section.
            res = requests.get(
                cloudmap_url, params={"type": "cloudmap.artifacts.GitLabPipeline"}
            )
            assert res.status_code == 200, res.text
            body = res.json()
            primary = body["result"]
            assert list(primary) == ["artifacts"]
            assert len(primary["artifacts"]) == 4
            assert all(k.endswith(".gitlab-ci.yml") for k in primary["artifacts"])
            assert "followed" not in body

            # Subtype match via `extends`: the service declares type
            # `Odoo@…`, whose type record (transitively) extends
            # `SoftwareService@…` — querying the base type matches it.
            res = requests.get(
                cloudmap_url,
                params={
                    "type": "unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types"
                },
            )
            assert res.status_code == 200, res.text
            primary = res.json()["result"]
            assert list(primary) == ["services"]
            assert list(primary["services"]) == ["https://example.com/oodo"]

            # `rels`: the GUI's blueprint request takes only the
            # relationships it names, one hop out from the blueprints
            blueprints = {
                "kind": "artifacts",
                "type": "cloudmap.artifacts.tosca.ServiceTemplate",
                "follow": 100,
                "rels": "instantiates,repository",
                "select": "/instantiates,/dependencies,/metadata/title,"
                "/metadata/description,/metadata/thumbnail_url,/name,/extends,/protocols",
            }
            res = requests.get(cloudmap_url, params=blueprints)
            assert res.status_code == 200, res.text
            body = res.json()
            template = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
            assert {s: list(r) for s, r in body["result"].items()} == {
                "artifacts": [template]
            }
            assert {s: sorted(r) for s, r in body["followed"].items()} == {
                "repositories": ["git://unfurl.cloud/onecommons/blueprints/odoo.git"],
                "types": ["Odoo@unfurl.cloud/onecommons/blueprints/odoo"],
            }
            assert "followed_truncated" not in body
            # one hop: odoo.git's own `contains` isn't walked
            res = requests.get(
                cloudmap_url, params={**blueprints, "rels": "repository,contains"}
            )
            assert {s: sorted(r) for s, r in res.json()["followed"].items()} == {
                "repositories": ["git://unfurl.cloud/onecommons/blueprints/odoo.git"]
            }, res.text
            res = requests.get(cloudmap_url, params={**blueprints, "follow": 1})
            assert res.json().get("followed_truncated") is True, res.text
            assert sum(map(len, res.json()["followed"].values())) == 1
            res = requests.get(
                cloudmap_url, params={**blueprints, "rels": "instantiates,nosuch"}
            )
            assert res.status_code == 400, res.text

            # `rels` paths: a relationship per hop, from the instantiation
            # to its source, then that artifact's repository or the types
            # its dependencies name
            from_instantiation = {"kind": "instantiations", "follow": 10}
            odoo = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
            connects_to = [
                "PostgresDB@unfurl.cloud/onecommons/unfurl-types",
                "unfurl.relationships.ConnectsTo.AWSAccount",
                "unfurl.relationships.ConnectsTo.GoogleCloudProject",
            ]
            for rels, followed in [
                ("source", {"artifacts": [template]}),
                (
                    "source/repository",
                    {"artifacts": [template], "repositories": [odoo]},
                ),
                (
                    "source/dependencies",
                    {"artifacts": [template], "types": connects_to},
                ),
                (
                    "source/repository,source/dependencies",
                    {
                        "artifacts": [template],
                        "repositories": [odoo],
                        "types": connects_to,
                    },
                ),
            ]:
                res = requests.get(
                    cloudmap_url, params={**from_instantiation, "rels": rels}
                )
                assert res.status_code == 200, res.text
                assert {
                    s: sorted(r) for s, r in res.json()["followed"].items()
                } == followed, rels
            for rels in [
                "source/nosuch",
                "source//repository",
                "source/repository/contains/contains/contains",
                "source,model,repository,contains,references,dependencies,"
                "inputs,service,connections",
            ]:
                res = requests.get(
                    cloudmap_url, params={**from_instantiation, "rels": rels}
                )
                assert res.status_code == 400, f"{rels}: {res.text}"

            # No record declares the type (or a subtype) → empty doc,
            # not an error.
            res = requests.get(
                cloudmap_url, params={"type": "tosca.relationships.ConnectsTo"}
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {}

            # kind + key + type AND together: matching type (via
            # extends: Odoo@… extends tosca.nodes.Root) → 200 ...
            service_key = "https://example.com/oodo"
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "services",
                    "key": service_key,
                    "type": "tosca.nodes.Root",
                },
            )
            assert res.status_code == 200, res.text
            assert service_key in res.json()["result"]["services"]

            # ... and a record whose type doesn't satisfy the filter
            # → 404.
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "services",
                    "key": service_key,
                    "type": "cloudmap.artifacts.oci.Image",
                },
            )
            assert res.status_code == 404, res.text

            # ----- GET /cloudmap?key=... without a kind: the records at the
            # key in every section; none is an empty result, not a 404 -----
            ensemble_key = (
                "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/"
                "onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
            )
            for key, expected in [
                (service_key, {"services": [service_key]}),
                (ensemble_key, {"artifacts": [ensemble_key], "instantiations": [ensemble_key]}),
                ("git://nope.example.com/none.git", {}),
            ]:
                res = requests.get(cloudmap_url, params={"key": key})
                assert res.status_code == 200, res.text
                found = {s: list(r) for s, r in res.json()["result"].items()}
                assert found == expected, (key, found)
            res = requests.get(
                cloudmap_url, params={"key": service_key, "type": "cloudmap.artifacts.oci.Image"}
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {}

            # ----- GET /cloudmap?follow=... without a key (both servers
            # walk outward from every record the query selected) -----

            res = requests.get(
                cloudmap_url, params={"kind": "repositories", "follow": 100}
            )
            assert res.status_code == 200, res.text
            body = res.json()
            roots = set(body["result"]["repositories"])
            assert roots, "fixture should have repositories to walk from"
            followed = body["followed"]
            assert followed, "repositories reference records in other sections"
            assert set(followed) - {"repositories"}, (
                f"the walk should leave the starting section: {list(followed)}"
            )
            # roots are already in `result`; they are not repeated
            assert not (set(followed.get("repositories", {})) & roots)

            # the cap counts records, not roots
            res = requests.get(
                cloudmap_url, params={"kind": "repositories", "follow": 3}
            )
            assert res.status_code == 200, res.text
            capped = res.json()["followed"]
            assert sum(len(v) for v in capped.values()) == 3, capped

            # a paged walk starts from that page's records, capped per page
            res = requests.get(
                cloudmap_url,
                params={"kind": "repositories", "limit": 2, "follow": 10},
            )
            assert res.status_code == 200, res.text
            paged = res.json()
            assert len(paged["result"]["repositories"]) == 2
            assert paged["followed"], "the page references other records"
            assert sum(len(v) for v in paged["followed"].values()) <= 10

            # a one-record page walks exactly what that record reaches --
            # not what the limit+1 probe record reaches
            res = requests.get(
                cloudmap_url,
                params={"kind": "repositories", "limit": 1, "follow": 100},
            )
            assert res.status_code == 200, res.text
            one = res.json()
            only_key = next(iter(one["result"]["repositories"]))
            res = requests.get(
                cloudmap_url,
                params={"kind": "repositories", "key": only_key, "follow": 100},
            )
            assert res.status_code == 200, res.text
            assert _canonical(one["followed"]) == _canonical(res.json()["followed"])

            # ----- GET /cloudmap?limit=... (paging; the rust fast-path
            # cuts the page in SQL, the Python fallback slices the loaded
            # document — the walks must agree, and a page token minted by
            # one has to be understood by the other) -----

            res = requests.get(cloudmap_url, params={"kind": "artifacts"})
            assert res.status_code == 200, res.text
            unpaged = sorted(res.json()["result"]["artifacts"])
            assert len(unpaged) > 2, "fixture should be worth paging"

            seen: list = []
            token = None
            for _ in range(50):
                params = {"kind": "artifacts", "limit": 2}
                if token:
                    params["page_token"] = token
                res = requests.get(cloudmap_url, params=params)
                assert res.status_code == 200, res.text
                body = res.json()
                assert "followed" not in body, "a paged request is keyless"
                seen.extend(body["result"].get("artifacts", {}))
                token = body.get("next_page_token")
                if not token:
                    break
            else:
                raise AssertionError("paging failed to terminate")
            assert seen == sorted(seen), "records come back in key order"
            assert seen == unpaged, "pages concatenate to the unpaged section"

            # A limit at or above the section size is one page, no token.
            res = requests.get(
                cloudmap_url, params={"kind": "artifacts", "limit": len(unpaged)}
            )
            assert res.status_code == 200, res.text
            assert "next_page_token" not in res.json()
            # and the largest: the spare record fetched past it can't overflow
            res = requests.get(
                cloudmap_url, params={"kind": "artifacts", "limit": 2**63 - 1}
            )
            assert res.status_code == 200, res.text
            assert "next_page_token" not in res.json()

            # `type` narrows before the page is cut.
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "artifacts",
                    "type": "cloudmap.artifacts.GitLabPipeline",
                    "limit": 50,
                },
            )
            assert res.status_code == 200, res.text
            assert len(res.json()["result"]["artifacts"]) == 4

            # Error parity: a key can't be paged, a limit below 1 violates
            # its schema bound, and a malformed cursor is a bad request.
            res = requests.get(
                cloudmap_url,
                params={"kind": "services", "key": service_key, "limit": 2},
            )
            assert res.status_code == 400, res.text
            res = requests.get(cloudmap_url, params={"kind": "artifacts", "limit": 0})
            assert res.status_code == 422, res.text
            res = requests.get(
                cloudmap_url,
                params={"kind": "artifacts", "limit": 2, "page_token": "nosuchsection/key"},
            )
            assert res.status_code == 400, res.text

            # ----- GET /cloudmap?text=... (the record's text contains it,
            # ASCII case ignored; the rust fast-path and the Python fallback
            # must agree) -----
            def record_text(key, record):
                """The key, the map keys with a character outside
                [A-Za-z0-9_] but not the record's own type's, and the strings."""
                items = [key]

                def walk(value, keys):
                    if isinstance(value, str):
                        items.append(value)
                    elif isinstance(value, list):
                        for item in value:
                            walk(item, keys)
                    elif isinstance(value, dict):
                        for name, item in value.items():
                            if keys and re.search(r"[^A-Za-z0-9_]", name):
                                items.append(name)
                            walk(item, keys)

                for name, value in record.items():
                    walk({name: value}, name != "type")
                return "\n".join(items).lower()

            fixture = yaml.safe_load(cloudmap_content)
            res = requests.get(cloudmap_url, params={"text": "oDoO"})
            assert res.status_code == 200, res.text
            found = {s: sorted(r) for s, r in res.json()["result"].items()}
            expected = {
                s: sorted(k for k, r in fixture[s].items() if "odoo" in record_text(k, r))
                for s in ("repositories", "artifacts", "services", "instantiations", "types")
            }
            assert found == {s: keys for s, keys in expected.items() if keys}
            # by the service's own key and a key in the instantiation's map
            res = requests.get(cloudmap_url, params={"text": "example.com/OODO"})
            assert res.status_code == 200, res.text
            assert {s: list(r) for s, r in res.json()["result"].items()} == {
                "instantiations": [ensemble_key],
                "services": [service_key],
            }
            res = requests.get(
                cloudmap_url,
                params={"text": "unfurl", "filter": "/metadata/topics=documentation"},
            )
            assert res.status_code == 200, res.text
            assert {s: list(r) for s, r in res.json()["result"].items()} == {
                "repositories": ["git://unfurl.cloud/onecommons/std.git"]
            }
            res = requests.get(cloudmap_url, params={"text": "zzqqxxnomatch"})
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {}
            res = requests.get(cloudmap_url, params={"text": "ab"})
            assert res.status_code == 400, res.text
            assert "letters or digits" in res.text, res.text

            # ----- GET /cloudmap?filter=... (content filter; the rust
            # fast-path pushes it into SQL, the Python fallback runs the
            # same predicate over the loaded document — they must agree) -----

            # Each value form gets a positive and a negative case. The
            # expected records come from the fixture, which happens to carry
            # every JSON type: a boolean (`private`), a float
            # (`metadata/version`), nulls (typeRef values), arrays
            # (`topics`) and objects (`branches`).
            def cloudmap_filter(expr):
                res = requests.get(cloudmap_url, params={"filter": expr})
                assert res.status_code == 200, res.text
                body = res.json()
                primary = body["result"]
                assert "followed" not in body, primary
                return primary

            dashboard = "git://unfurl.cloud/feb20a/dashboard.git"

            # a string equals the value at the path
            hit = cloudmap_filter(
                "/metadata/homepage_url=https://unfurl.cloud/feb20a/dashboard"
            )
            assert list(hit["repositories"]) == [dashboard], hit
            assert cloudmap_filter("/metadata/homepage_url=https://nope.example.com") == {}

            # an array *contains* the value
            hit = cloudmap_filter("/metadata/topics=documentation")
            assert list(hit) == ["repositories"], hit
            assert list(hit["repositories"]) == [
                "git://unfurl.cloud/onecommons/std.git"
            ], hit
            assert cloudmap_filter("/metadata/topics=nope") == {}

            # a member of an object is addressed by its key in the path;
            # searching the object's values isn't supported (postgres can't
            # serve that from a GIN index, so neither backend does it)
            hit = cloudmap_filter(
                "/branches/main=4551885dfab39991cfdb958cb79fcb6aa282481d"
            )
            assert list(hit["repositories"]) == [dashboard], hit
            assert (
                cloudmap_filter(
                    "/branches/main=0000000000000000000000000000000000000000"
                )
                == {}
            )
            assert (
                cloudmap_filter("/branches=4551885dfab39991cfdb958cb79fcb6aa282481d")
                == {}
            ), "the object itself doesn't match one of its members"

            # `true` / `false` are JSON booleans, not the strings "true"/"false"
            hit = cloudmap_filter("/private=true")
            assert list(hit["repositories"]) == [dashboard], hit
            assert cloudmap_filter("/private=false") == {}

            # `filter` repeats: every occurrence must match (ANDed in the
            # rust fast-path's SQL, ANDed predicates in the Python fold).
            res = requests.get(
                cloudmap_url,
                params=[
                    ("filter", "/private=true"),
                    ("filter", "/branches/main=4551885dfab39991cfdb958cb79fcb6aa282481d"),
                ],
            )
            assert res.status_code == 200, res.text
            assert list(res.json()["result"]["repositories"]) == [dashboard]
            # each filter matches a record on its own, but none matches both
            res = requests.get(
                cloudmap_url,
                params=[
                    ("filter", "/private=true"),
                    (
                        "filter",
                        "/metadata/homepage_url=https://unfurl.cloud/onecommons/blueprints/odoo",
                    ),
                ],
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {}

            # `null` matches a null value — a typeRef map's members are null,
            # so the type name goes in the path
            hit = cloudmap_filter("/type/cloudmap.artifacts.GitLabPipeline=null")
            assert len(hit["artifacts"]) == 4, hit
            assert all(k.endswith(".gitlab-ci.yml") for k in hit["artifacts"]), hit
            assert cloudmap_filter("/type/cloudmap.artifacts.GitLabPipeline=x") == {}
            assert cloudmap_filter("/type=null") == {}, "the map isn't null itself"

            # numbers are compared as JSON numbers
            hit = cloudmap_filter("/metadata/version=0.1")
            assert len(hit["artifacts"]) == 2, hit
            assert cloudmap_filter("/metadata/version=0.2") == {}

            # ...so a quoted value doesn't match a number: `"0.1"` is a string
            assert cloudmap_filter('/metadata/version="0.1"') == {}

            # an array *literal* is an exact match, not a containment test
            std_repo = "git://unfurl.cloud/onecommons/std.git"
            hit = cloudmap_filter('/metadata/topics=["documentation","library"]')
            assert list(hit["repositories"]) == [std_repo], hit
            # a subset isn't equal, and neither is a different order
            assert cloudmap_filter('/metadata/topics=["library"]') == {}
            assert cloudmap_filter('/metadata/topics=["library","documentation"]') == {}
            # ...while a scalar still means "contains"
            hit = cloudmap_filter("/metadata/topics=library")
            assert list(hit["repositories"]) == [std_repo], hit

            # `^=` matches a prefix: of a scalar, or of any element of an array
            hit = cloudmap_filter(
                "/metadata/homepage_url^=https://unfurl.cloud/feb20a"
            )
            assert list(hit["repositories"]) == [dashboard], hit
            hit = cloudmap_filter("/metadata/topics^=doc")
            assert list(hit["repositories"]) == [std_repo], hit
            assert cloudmap_filter("/metadata/homepage_url^=https://nope") == {}
            # case and all, on every backend
            assert cloudmap_filter("/metadata/homepage_url^=HTTPS://unfurl.cloud") == {}
            # a number never matches a prefix, and `%` and `_` are literal
            # rather than wildcards
            assert cloudmap_filter("/metadata/version^=0.") == {}
            assert cloudmap_filter("/metadata/homepage_url^=https://%") == {}

            # a bare path (no "=") tests that the path exists
            hit = cloudmap_filter("/metadata/topics")
            assert list(hit["repositories"]) == [std_repo], hit
            # a null-valued member still counts as present
            assert "repositories" in cloudmap_filter("/contains"), "null counts"
            assert cloudmap_filter("/metadata/no_such_field") == {}
            assert cloudmap_filter("/nope/deeper") == {}

            # an object literal is rejected, and so is a malformed array
            for bad in ('/metadata={"title":"x"}', "/metadata/topics=[1,"):
                res = requests.get(cloudmap_url, params={"filter": bad})
                assert res.status_code == 400, f"{bad}: {res.text}"

            # a path that doesn't resolve never matches
            assert cloudmap_filter("/metadata/nope/deeper=anything") == {}

            # `filter` combines with `kind` (both have to match)
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "repositories",
                    "filter": "/metadata/homepage_url="
                    "https://unfurl.cloud/feb20a/dashboard",
                },
            )
            assert res.status_code == 200, res.text
            assert list(res.json()["result"]["repositories"]) == [dashboard], res.text
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "artifacts",
                    "filter": "/metadata/homepage_url="
                    "https://unfurl.cloud/feb20a/dashboard",
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {}, "kind and query must both match"

            # Malformed filter → 400 from both handlers. (A filter with no
            # "=" isn't malformed any more -- it's an existence test.)
            res = requests.get(cloudmap_url, params={"filter": "//empty/segment"})
            assert res.status_code == 400, res.text

            # ----- `!=`, `!`, quoted paths and values, `any` -----
            # scoped to one file: the rust fast-path reads every file when
            # `cloudmap_path` is omitted, the python fallback only one
            sections = (
                "repositories",
                "artifacts",
                "components",
                "services",
                "instantiations",
                "types",
            )

            def selected(params):
                res = requests.get(
                    cloudmap_url, params=[("cloudmap_path", "cloudmap.yaml"), *params]
                )
                assert res.status_code == 200, res.text
                return {
                    (section, key)
                    for section, records in res.json()["result"].items()
                    if section in sections
                    for key in records
                }

            everything = selected([])
            std = ("repositories", std_repo)
            dash = ("repositories", dashboard)
            # std and the types with a category
            topics = selected([("filter", "/metadata/topics")])
            assert std in topics and len(topics) > 1
            # `!=` and `!` select exactly what `=` and the bare path don't,
            # the records without the path included
            assert selected([("filter", "/metadata/topics!=documentation")]) == (
                everything - {std}
            )
            assert selected(
                [("filter", '/metadata/topics!=["documentation","library"]')]
            ) == (everything - {std})
            assert selected([("filter", "/metadata/topics!=[]")]) == everything
            assert selected([("filter", "/private!=true")]) == everything - {dash}
            assert selected([("filter", "!/metadata/topics")]) == everything - topics
            # a leading `!` negates any term
            assert selected([("filter", "!/private=true")]) == everything - {dash}
            assert selected(
                [("filter", "!/metadata/homepage_url^=https://unfurl.cloud/feb20a")]
            ) == (everything - {dash})
            present = selected([("filter", "/contains")])
            assert present and selected([("filter", "!/contains")]) == (
                everything - present
            ), "a null-valued member exists"

            # a quoted path or value is a JSON string: a key may hold "="
            ref = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest"
            pointer = "/references/" + ref.replace("~", "~0").replace("/", "~1")
            with_ref = selected([("filter", json.dumps(pointer))])
            assert len(with_ref) == 2, "two artifacts reference the image"
            assert {section for section, _ in with_ref} == {"artifacts"}, with_ref
            assert selected([("filter", "!" + json.dumps(pointer))]) == (
                everything - with_ref
            )
            assert selected([("filter", '"/metadata/topics"=library')]) == {std}
            assert selected(
                [("filter", '/metadata/homepage_url^="https://unfurl.cloud/feb20a"')]
            ) == {dash}
            assert selected(
                [("filter", '/metadata/homepage_url!="https://unfurl.cloud/feb20a/dashboard"')]
            ) == (everything - {dash})

            # `any` ORs its terms; several `any`s AND with each other and the
            # rest, and a comma inside an array doesn't end a term
            either = [("any", "/private=true,/metadata/topics=library")]
            assert selected(either) == {std, dash}
            assert selected(either + [("any", "/metadata/topics")]) == {std}
            assert selected(either + [("filter", "/private!=true")]) == {std}
            assert selected(
                [("any", '/metadata/topics=["documentation","library"], /private=true')]
            ) == {std, dash}
            assert selected([("any", "!/metadata/topics,/metadata/topics=[]")]) == (
                everything - topics
            )
            assert selected([("any", " , ")]) == everything, "blank terms drop"

            for name, bad in [
                ("filter", "!/private!=true"),
                ("filter", '/private="x"y'),
                ("filter", '/metadata/title="C:\\dir"'),
                ("filter", '"/private"x'),
                ("filter", '/metadata/"title'),
                ("any", "/private=[1,2]x,/metadata"),
                ("any", '/private=true,/metadata/"title'),
            ]:
                res = requests.get(cloudmap_url, params={name: bad})
                assert res.status_code == 400, f"{name}={bad}: {res.text}"

            # ----- GET /cloudmap?select=... (projection; rust and
            # Python must return byte-identical records since the
            # `unfurl.server.*` annotations are dropped unless
            # selected) -----

            # `$key` + a top-level property: exact record equality
            # across all server variants.
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "services",
                    "key": service_key,
                    "select": "/type,$key",
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {
                "services": {
                    service_key: {
                        "type": {
                            "Odoo@unfurl.cloud/onecommons/blueprints/odoo": None
                        },
                        "$key": service_key,
                    }
                }
            }

            # Composes with the type filter.
            res = requests.get(
                cloudmap_url,
                params={
                    "type": "cloudmap.artifacts.GitLabPipeline",
                    "select": "$key",
                },
            )
            assert res.status_code == 200, res.text
            primary = res.json()["result"]
            assert list(primary) == ["artifacts"]
            assert primary["artifacts"] == {
                k: {"$key": k} for k in primary["artifacts"]
            }

            # Nested pointer keeps structure; unresolvable paths are
            # omitted.
            template_key = (
                "git://unfurl.cloud/onecommons/blueprints/odoo.git"
                "#:ensemble-template.yaml%23spec/service_template"
            )
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "artifacts",
                    "key": template_key,
                    "select": "/metadata/title,/no/such/path",
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {
                "artifacts": {template_key: {"metadata": {"title": "Odoo"}}}
            }

            # ----- GET /cloudmap/facets (grouped counts; the rust
            # fast-path aggregates in SQL, the Python fallback folds the
            # loaded document — every count must agree with what the
            # same server's /cloudmap selects) -----
            facets_url = f"http://{HOST}:{port}/cloudmap/facets"

            # The rollup invariant, self-calibrating: each type bucket
            # (subtypes default on) equals the record count ?type= selects.
            res = requests.get(
                facets_url, params={"kind": "artifacts", "group_by": "type"}
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["meta"] == {
                "group_by": "/type",
                "facets": [],
                "subtypes": True,
                "missing": False,
            }
            for type_name, entry in body["groups"].items():
                sel = requests.get(
                    cloudmap_url, params={"kind": "artifacts", "type": type_name}
                )
                assert sel.status_code == 200, sel.text
                selected = sel.json()["result"]
                count = sum(
                    len(records)
                    for records in selected.values()
                    if isinstance(records, dict)
                )
                assert entry["count"] == count, (
                    f"bucket for {type_name!r} must count what ?type= selects"
                )

            # `text` counts a record found by its own key
            res = requests.get(
                facets_url,
                params={"group_by": "type", "subtypes": "false", "text": "example.com/OODO"},
            )
            assert res.status_code == 200, res.text
            assert res.json()["total"] == 2, res.text
            assert sorted(res.json()["groups"]) == [
                "Odoo@unfurl.cloud/onecommons/blueprints/odoo",
                "cloudmap.artifacts.unfurl.Ensemble",
            ], res.text

            # subtypes=false counts exact declared names — calibrate
            # against the artifact records themselves.
            res = requests.get(cloudmap_url, params={"kind": "artifacts"})
            assert res.status_code == 200, res.text
            artifacts = res.json()["result"]["artifacts"]
            declared: dict = {}
            for record in artifacts.values():
                type_ref = record.get("type")
                if isinstance(type_ref, dict):
                    for name in type_ref:
                        declared[name] = declared.get(name, 0) + 1
            res = requests.get(
                facets_url,
                params={
                    "kind": "artifacts",
                    "group_by": "type",
                    "subtypes": "false",
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["meta"]["subtypes"] is False
            assert body["total"] == len(artifacts)
            assert {g: e["count"] for g, e in body["groups"].items()} == declared

            # Repeated `facet=` params (one composite, one simple): the
            # spelling both servers must accept — the rust side through
            # its repeated-key extractor, the Python side through
            # getlist. A single-member "composite" equals the simple
            # column, which pins the two column forms to each other.
            res = requests.get(
                facets_url,
                params=[
                    ("kind", "artifacts"),
                    ("group_by", "type"),
                    ("facet", "type,type"),
                    ("facet", "type"),
                    ("subtypes", "false"),
                ],
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["meta"]["facets"] == [["/type", "/type"], ["/type"]]
            for group_key, entry in body["groups"].items():
                composite, simple = entry["facets"]
                assert simple == {group_key: entry["count"]}, entry
                assert composite == {
                    json.dumps(
                        [group_key, group_key],
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ): entry["count"]
                }, entry

            # A literal, for cross-variant byte-parity: exactly one
            # repository is private. Scoped to the primary file because
            # an unscoped request means "every indexed file" to the rust
            # fast-path, which also sees zz-alt-cloudmap.yaml's
            # repository (see the /cloudmap/graph request above).
            res = requests.get(
                facets_url,
                params={
                    "kind": "repositories",
                    "group_by": "private",
                    "cloudmap_path": "cloudmap.yaml",
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["groups"] == {"true": {"count": 1}}
            assert body["total"] == 4

            # `$kind` groups by section: each group counts what `kind=`
            # selects, and its rolled-up `type` column is that section's
            # own `group_by=type`. Scoped like the request above.
            scoped = {"cloudmap_path": "cloudmap.yaml"}
            res = requests.get(
                facets_url, params={"group_by": "$kind", "facet": "type", **scoped}
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["meta"] == {
                "group_by": "$kind",
                "facets": [["/type"]],
                "subtypes": True,
                "missing": False,
            }
            assert {"artifacts", "repositories"} <= set(body["groups"]), body
            for kind, entry in body["groups"].items():
                sel = requests.get(cloudmap_url, params={"kind": kind, **scoped})
                assert sel.status_code == 200, sel.text
                assert entry["count"] == len(sel.json()["result"][kind]), kind
                res = requests.get(
                    facets_url, params={"kind": kind, "group_by": "type", **scoped}
                )
                assert res.status_code == 200, res.text
                assert entry["facets"][0] == {
                    name: group["count"] for name, group in res.json()["groups"].items()
                }, kind

            # In a composite column, under a `kind=` selection: one group,
            # and every cell pairs the section with a declared type
            # (unscoped, like `declared`).
            res = requests.get(
                facets_url,
                params={
                    "kind": "artifacts",
                    "group_by": "$kind",
                    "facet": "$kind,type",
                    "subtypes": "false",
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["meta"]["facets"] == [["$kind", "/type"]]
            assert list(body["groups"]) == ["artifacts"]
            assert body["groups"]["artifacts"]["facets"][0] == {
                json.dumps(["artifacts", name], separators=(",", ":")): count
                for name, count in declared.items()
            }

            # With a leading slash it's an ordinary pointer.
            res = requests.get(facets_url, params={"group_by": "/$kind", **scoped})
            assert res.status_code == 200, res.text
            assert res.json()["meta"]["group_by"] == "/$kind"
            assert res.json()["groups"] == {}

            # Error parity: a missing group_by violates the schema (422);
            # an empty path segment is a bad request (400).
            res = requests.get(facets_url, params={"kind": "artifacts"})
            assert res.status_code == 422, res.text
            res = requests.get(facets_url, params={"group_by": "a//b"})
            assert res.status_code == 400, res.text

            # the selection parameters `!=`, `!` and `any` apply to facets too
            res = requests.get(
                facets_url,
                params={
                    "group_by": "$kind",
                    "any": "/private=true,/metadata/topics=library",
                    **scoped,
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["groups"] == {"repositories": {"count": 2}}
            res = requests.get(
                facets_url,
                params={"group_by": "$kind", "filter": "!/metadata/topics", **scoped},
            )
            assert res.status_code == 200, res.text
            assert res.json()["total"] == len(everything - topics)
            res = requests.get(facets_url, params={"group_by": "$kind", "any": "/a=[1"})
            assert res.status_code == 400, res.text

            # `sample` and `missing`: each count's first records are the
            # first page `/cloudmap` returns for the same records, and
            # `$missing` holds the records `!` selects
            def page(**params):
                res = requests.get(
                    cloudmap_url,
                    params={**params, **scoped, "select": "$key,/metadata/title"},
                )
                assert res.status_code == 200, res.text
                return res.json()["result"]

            def facets(**params):
                res = requests.get(
                    facets_url,
                    params={
                        "group_by": "$kind",
                        "facet": "/metadata/topics",
                        "select": "$key,/metadata/title",
                        **scoped,
                        **params,
                    },
                )
                assert res.status_code == 200, res.text
                return res.json()

            body = facets(sample=2, missing="true")
            assert body["meta"]["missing"] is True
            repos = body["groups"]["repositories"]
            assert repos["sample"] == page(kind="repositories", limit=2)
            without = page(kind="repositories", filter="!/metadata/topics")
            assert repos["facets"][0] == {
                "$missing": len(without["repositories"]),
                "documentation": 1,
                "library": 1,
            }
            first_two = dict(list(without["repositories"].items())[:2])
            assert repos["samples"][0]["$missing"] == {"repositories": first_two}
            assert repos["samples"][0]["library"] == page(
                kind="repositories", filter="/metadata/topics=library"
            )
            # off by default; without `sample`, no samples
            body = facets()
            assert body["meta"]["missing"] is False
            assert "$missing" not in body["groups"]["repositories"]["facets"][0]
            assert "sample" not in body["groups"]["repositories"]
            # a composite member without a value is "$missing" in its place
            body = facets(facet="/metadata/topics,/private", missing="true")
            cells = body["groups"]["repositories"]["facets"][0]
            assert cells['["$missing",true]'] == 1, cells
            for bad in ("0", "-1"):
                res = requests.get(facets_url, params={"group_by": "$kind", "sample": bad})
                assert res.status_code == 422, res.text

            # ----- POST /cloudmap end-to-end -----
            cloudmap_path = os.path.abspath("cloudmap.yaml")

            # 1. Upsert: rewrite an existing repository entry. The
            #    fixture's `repository` schema requires `path`, so
            #    include it alongside `name`.
            existing_key = "git://unfurl.cloud/onecommons/std.git"
            res = requests.post(
                cloudmap_url,
                json={
                    "repositories": {
                        existing_key: {
                            "path": "onecommons/std",
                            "name": "renamed-via-post",
                        }
                    }
                },
            )
            assert res.status_code == 200, res.text
            response = res.json()
            # Both paths report the repository's current HEAD in ``commit``.
            # They differ in whether this request moved it: the python YAML
            # handler (including the queue-rust passthrough) commits
            # synchronously, while the rust local handler stages the record
            # in-flight and answers with the unchanged HEAD.
            assert isinstance(response.get("commit"), str), response
            assert response["commit"], "commit oid should be non-empty"
            if not rust_cloudmap_local:
                on_disk = Path(cloudmap_path).read_text()
                assert "renamed-via-post" in on_disk
            # GET-after-upsert: both paths reflect the change. GET
            # returns ``{"result": ..., "followed": ...}``; result is a
            # CloudMap-shaped doc keyed by section -> key -> record.
            read_back = requests.get(
                cloudmap_url,
                params={"kind": "repositories", "key": existing_key},
            )
            assert read_back.status_code == 200, read_back.text
            primary = read_back.json()["result"]["repositories"][existing_key]
            assert primary.get("name") == "renamed-via-post"

            # 1b. A `components` POST + GET round trip. Every layer keeps
            #     its own list of cloudmap sections and `components` used to
            #     be missing from several: python rejected the POST with
            #     "unknown section" and the rust handler collected no write
            #     ops for it (a silent no-op).
            component_key = "software.PostgresSchema@example.org"
            res = requests.post(
                cloudmap_url,
                json={
                    "components": {
                        component_key: {
                            # `version` is a *string* here, which the query
                            # assertions below use to pin the quoting rule.
                            "metadata": {"title": "App schema", "version": "42"}
                        }
                    }
                },
            )
            assert res.status_code == 200, res.text
            read_back = requests.get(
                cloudmap_url,
                params={"kind": "components", "key": component_key},
            )
            assert read_back.status_code == 200, read_back.text
            component = read_back.json()["result"]["components"][component_key]
            assert component["metadata"]["title"] == "App schema", component

            # A quoted value forces a string comparison, so it matches the
            # component posted just above; the bare form is the number 42 and
            # matches nothing.
            res = requests.get(
                cloudmap_url, params={"filter": '/metadata/version="42"'}
            )
            assert res.status_code == 200, res.text
            assert list(res.json()["result"]["components"]) == [component_key], res.text
            res = requests.get(cloudmap_url, params={"filter": "/metadata/version=42"})
            assert res.status_code == 200, res.text
            assert res.json()["result"] == {}, res.text

            # 1c. A type's relationships round-trip, e.g. a TOSCA type's
            #     requirements as type references under `dependencies`.
            type_key = "app.Server@example.org"
            relationships = {
                "dependencies": {"db": {"PostgresDB@example.org": None}},
                "references": {"git://example.org/lib.git": None},
            }
            res = requests.post(
                cloudmap_url,
                json={
                    "types": {
                        type_key: {"name": type_key, "kind": "component", **relationships}
                    }
                },
            )
            assert res.status_code == 200, res.text
            read_back = requests.get(
                cloudmap_url, params={"kind": "types", "key": type_key}
            )
            assert read_back.status_code == 200, read_back.text
            record = read_back.json()["result"]["types"][type_key]
            assert {k: record.get(k) for k in relationships} == relationships, record

            # 1d. A type constraint takes the relationships and its own keys,
            #     and nothing else: a misspelled key is refused.
            constrained = "pkg:generic/constrained"
            for constraint, status in [
                ({"version": "1.0", **relationships}, 200),
                ({"verison": "1.0"}, 422),
            ]:
                res = requests.post(
                    cloudmap_url,
                    json={
                        "artifacts": {
                            constrained: {"type": {"tosca.artifacts.File": constraint}}
                        }
                    },
                )
                assert res.status_code == status, f"{constraint}: {res.text}"

            # 2. Delete via `unfurl.server.deleted: true`.
            import yaml as _yaml

            delete_key = "git://unfurl.cloud/feb20a/dashboard.git"
            res = requests.post(
                cloudmap_url,
                json={
                    "repositories": {
                        delete_key: {"unfurl.server.deleted": True}
                    }
                },
            )
            assert res.status_code == 200, res.text
            response = res.json()
            # Same as the upsert: ``commit`` is the repository's HEAD on both
            # paths, moved by python's synchronous commit and unchanged by the
            # rust handler's in-flight staging.
            assert isinstance(response.get("commit"), str), response
            # GET-after-delete: both paths return 404 for the gone key.
            read_back = requests.get(
                cloudmap_url,
                params={"kind": "repositories", "key": delete_key},
            )
            assert read_back.status_code == 404, read_back.text
            if not rust_cloudmap_local:
                # Python YAML path commits the delete synchronously, so
                # the file on disk no longer mentions the key.
                on_disk_doc = _yaml.safe_load(Path(cloudmap_path).read_text())
                assert delete_key not in on_disk_doc.get("repositories", {})

            # 3. Unknown section → 400. Both Python and the rust local
            #    handler explicitly check unknown top-level keys before
            #    applying (rust inspects the typed request's
            #    `additional_properties` flatten bag, mirroring
            #    Pydantic's `extra="allow"` + manual section check).
            res = requests.post(cloudmap_url, json={"flarp": {}})
            assert res.status_code == 400, res.text

            # 3b. ...but `branch` is an envelope key, not a section. Both
            #     handlers accept it: Python resolves the clone with it,
            #     and the rust local handler routes on it (a write naming
            #     a branch other than the one its worktree is checked out
            #     on is proxied). An envelope-only body is a no-op, so
            #     this asserts acceptance without writing anything.
            res = requests.post(cloudmap_url, json={"branch": repo.active_branch})
            assert res.status_code == 200, res.text

            # 4. Schema-violating record → 422. The repository schema
            #    requires `protocols` to be an array of strings.
            res = requests.post(
                cloudmap_url,
                json={
                    "repositories": {
                        existing_key: {
                            "path": "onecommons/std",
                            "protocols": "not-an-array",
                        }
                    }
                },
            )
            assert res.status_code == 422, (
                f"expected 422 schema violation, got {res.status_code}: {res.text}"
            )
            if not rust_cloudmap_local:
                # APIFlask wraps Pydantic validation errors under
                # `detail.json._schema`; the message includes
                # 'cloudmap schema violation' from our model_validator.
                assert "cloudmap schema violation" in res.text

            # 5. cloudmap_path round-trip: the second cloudmap seeded above
            #    must be reachable through its own path, and must not leak
            #    into the default file's view. Before `cloudmap_path` was
            #    honored by the reads, a POST wrote to the alt file while
            #    both GETs kept serving `cloudmap.yaml`.
            res = requests.get(
                cloudmap_url,
                params={"kind": "repositories", "cloudmap_path": alt_path},
            )
            assert res.status_code == 200, res.text
            assert list(res.json()["result"]["repositories"]) == [alt_key], res.text

            res = requests.get(
                cloudmap_url,
                params={"kind": "repositories", "cloudmap_path": "cloudmap.yaml"},
            )
            assert res.status_code == 200, res.text
            assert alt_key not in res.json()["result"]["repositories"], (
                "the cloudmap.yaml view must not include the alt file"
            )

            # POST to the alt path, then read it back through the same path
            res = requests.post(
                cloudmap_url,
                json={
                    "cloudmap_path": alt_path,
                    "repositories": {
                        alt_key: {"path": "only/in-alt", "name": "renamed-in-alt"}
                    },
                },
            )
            assert res.status_code == 200, res.text
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "repositories",
                    "key": alt_key,
                    "cloudmap_path": alt_path,
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"]["repositories"][alt_key]["name"] == "renamed-in-alt"

            # a submission is written where a read naming no branch reads
            res = requests.post(
                cloudmap_url,
                params={"submit": "true"},
                json={"branch": "main", "repositories": {alt_key: {"name": "x"}}},
            )
            assert res.status_code == 400, res.text

            # a record's id, which a client sends back with its tokens, isn't
            # saved with it
            id_key = "git://example.com/sent-with-an-id.git"
            res = requests.post(
                cloudmap_url,
                json={
                    "repositories": {
                        id_key: {"name": "with-id", "unfurl.server.id": 987654}
                    }
                },
            )
            assert res.status_code == 200, res.text
            res = requests.get(cloudmap_url, params={"kind": "repositories", "key": id_key})
            assert res.status_code == 200, res.text
            sent_back = res.json()["result"]["repositories"][id_key]
            assert sent_back.get("unfurl.server.id") != 987654, sent_back

            # /cloudmap/graph honors it too
            res = requests.get(
                f"http://{HOST}:{port}/cloudmap/graph",
                params={"cloudmap_path": alt_path},
            )
            assert res.status_code == 200, res.text

            # 6. POST to a cloudmap_path that doesn't exist yet creates the
            #    file (in a subdirectory it also has to create) and adds it
            #    to the repository, rather than failing to load it.
            new_path = "maps/new-cloudmap.yaml"
            new_url = "git://example.com/in-brand-new-file.git"
            res = requests.post(
                cloudmap_url,
                json={
                    "cloudmap_path": new_path,
                    "repositories": {
                        new_url: {"path": "in/brand-new", "name": "brand-new"}
                    },
                },
            )
            assert res.status_code == 200, res.text
            if not rust_cloudmap_local:
                created = Path(os.path.abspath(new_path))
                assert created.is_file(), "the new cloudmap should be on disk"
                created_doc = _yaml.safe_load(created.read_text())
                # `apiVersion` + `kind` are both required by
                # unfurl/cloudmap/cloudmap-schema.json, and `kind` is what
                # identifies the file as a cloudmap to the rust scanner.
                assert created_doc["apiVersion"] == "unfurl/v1.0.0"
                assert created_doc["kind"] == "CloudMap"
                assert new_url in created_doc["repositories"]
                # committed, not just written
                assert new_path in repo.run_cmd(["ls-files", new_path])[1]
            # 6b. A stale `latest_commit` is refused with 409 by both
            #     handlers: it pins the write to the repository revision the
            #     client last saw.
            res = requests.post(
                cloudmap_url,
                json={
                    "latest_commit": "0" * 40,
                    "repositories": {
                        existing_key: {"path": "onecommons/std", "name": "stale-occ"}
                    },
                },
            )
            assert res.status_code == 409, res.text
            assert "latest_commit" in res.text

            # ... while the current revision is accepted.
            res = requests.post(
                cloudmap_url,
                json={
                    "latest_commit": repo.revision,
                    "repositories": {
                        existing_key: {"path": "onecommons/std", "name": "fresh-occ"}
                    },
                },
            )
            assert res.status_code == 200, res.text

            # 7. `commit: false` writes without committing; a later
            #    `commit: true` (with no records at all) commits it.
            head_before = repo.revision
            res = requests.post(
                cloudmap_url,
                json={
                    "commit": False,
                    "repositories": {
                        existing_key: {"path": "onecommons/std", "name": "uncommitted"}
                    },
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["commit"] == head_before, (
                "commit=false reports the unchanged HEAD"
            )
            assert repo.revision == head_before, "commit=false must not move HEAD"
            if not rust_cloudmap_local:
                assert "uncommitted" in Path(cloudmap_path).read_text(), (
                    "commit=false should still write the file"
                )
                assert repo.is_dirty(True, cloudmap_path), "left dirty for a later commit"

            res = requests.post(
                cloudmap_url,
                json={"commit": True, "commit_msg": "commit the pending write"},
            )
            assert res.status_code == 200, res.text
            assert res.json()["commit"], res.text
            assert repo.revision != head_before, "commit=true should move HEAD"
            assert not repo.is_dirty(True, cloudmap_path), "working tree is clean now"
            assert (
                "commit the pending write"
                in repo.run_cmd(["log", "-1", "--format=%s"])[1]
            )

            # An empty commit=true against a clean tree is a no-op.
            head_after = repo.revision
            res = requests.post(cloudmap_url, json={"commit": True})
            assert res.status_code == 200, res.text
            assert repo.revision == head_after, "nothing dirty -> no new commit"

            # readable back through the same path
            res = requests.get(
                cloudmap_url,
                params={
                    "kind": "repositories",
                    "key": new_url,
                    "cloudmap_path": new_path,
                },
            )
            assert res.status_code == 200, res.text
            assert res.json()["result"]["repositories"][new_url]["name"] == "brand-new"

            # 8. `unfurl.server.merge` merges into the existing record and
            #    `unfurl.server.if_exists` skips a record that doesn't exist.
            before_merge = requests.get(
                cloudmap_url, params={"kind": "repositories", "key": existing_key}
            ).json()["result"]["repositories"][existing_key]
            missing_key = "git://example.com/no-such-repo.git"
            res = requests.post(
                cloudmap_url,
                json={
                    "commit": True,
                    "repositories": {
                        existing_key: {
                            "status": "archived",
                            "unfurl.server.merge": True,
                            "unfurl.server.if_exists": True,
                        },
                        missing_key: {
                            "status": "deleted",
                            "unfurl.server.merge": True,
                            "unfurl.server.if_exists": True,
                        },
                    },
                },
            )
            assert res.status_code == 200, res.text
            assert [r["key"] for r in res.json()["applied"]] == [existing_key], res.text
            merged = requests.get(
                cloudmap_url, params={"kind": "repositories", "key": existing_key}
            ).json()["result"]["repositories"][existing_key]
            assert merged["status"] == "archived"
            for field in ("path", "name"):
                assert merged[field] == before_merge[field], merged
            assert (
                requests.get(
                    cloudmap_url, params={"kind": "repositories", "key": missing_key}
                ).status_code
                == 404
            )
            # a merge directive can delete fields
            res = requests.post(
                cloudmap_url,
                json={
                    "commit": True,
                    "repositories": {
                        existing_key: {"unfurl.server.merge": {"delete": ["status"]}}
                    },
                },
            )
            assert res.status_code == 200, res.text
            unmerged = requests.get(
                cloudmap_url, params={"kind": "repositories", "key": existing_key}
            ).json()["result"]["repositories"][existing_key]
            assert "status" not in unmerged, unmerged
            assert unmerged["path"] == before_merge["path"]
            res = requests.post(
                cloudmap_url,
                json={
                    "repositories": {
                        existing_key: {"unfurl.server.merge": {"strategy": "replace"}}
                    }
                },
            )
            assert res.status_code == 400, res.text
            # merge without if_exists creates a record that's missing
            res = requests.post(
                cloudmap_url,
                json={
                    "commit": True,
                    "repositories": {
                        missing_key: {"path": "no-such-repo", "unfurl.server.merge": True}
                    },
                },
            )
            assert res.status_code == 200, res.text
            assert [r["key"] for r in res.json()["applied"]] == [missing_key], res.text
            created = requests.get(
                cloudmap_url, params={"kind": "repositories", "key": missing_key}
            ).json()["result"]["repositories"][missing_key]
            assert created["path"] == "no-such-repo"
            if not rust_cloudmap_local:
                on_disk_doc = _yaml.safe_load(Path(cloudmap_path).read_text())
                on_disk = on_disk_doc["repositories"][existing_key]
                # merged, then its status deleted again by the merge directive
                assert "status" not in on_disk and on_disk["path"] == before_merge["path"]
                assert "unfurl.server.merge" not in on_disk

            # 8b. a write takes over the fields it changes from the analysis
            #     that wrote them (its analysis's `applied`), unless
            #     it says it maintains `applied` itself
            owned_key = "git://example.com/owned.git"
            analyzer = "git://e.com/a.git#:a.py#A"
            applied = ["metadata/description", {"path": "orig"}]

            def owned(description, path="owned", **markers):
                record = {
                    "path": path,
                    "metadata": {
                        "description": description,
                        "discovery": {"sources": {analyzer: {"applied": applied}}},
                    },
                    **markers,
                }
                res = requests.post(
                    cloudmap_url,
                    json={"commit": True, "repositories": {owned_key: record}},
                )
                assert res.status_code == 200, res.text
                res = requests.get(
                    cloudmap_url, params={"kind": "repositories", "key": owned_key}
                )
                assert res.status_code == 200, res.text
                record = res.json()["result"]["repositories"][owned_key]
                return record["metadata"]["discovery"]["sources"][analyzer]["applied"]

            keep = {"unfurl.server.keep_applied": True}
            assert owned("a", **keep) == applied
            assert owned("b") == [{"path": "orig"}]
            assert owned("b", path="moved", **keep) == applied

            # 8c. ...and drops `dependent`, which only analysis sets
            def marked(**markers):
                record = {
                    "path": "owned",
                    "metadata": {"discovery": {"dependent": "owners"}},
                    **markers,
                }
                res = requests.post(
                    cloudmap_url,
                    json={"commit": True, "repositories": {owned_key: record}},
                )
                assert res.status_code == 200, res.text
                res = requests.get(
                    cloudmap_url, params={"kind": "repositories", "key": owned_key}
                )
                assert res.status_code == 200, res.text
                return res.json()["result"]["repositories"][owned_key]

            assert marked(**keep)["metadata"]["discovery"] == {"dependent": "owners"}
            assert "metadata" not in marked(), "nothing left empty"

            # ...a file artifact's too, though its key derives from its
            # repository's
            file_key = owned_key + "#:f.yaml"
            sent = {"metadata": {"title": "f", "discovery": {"dependent": "namespace"}}}
            res = requests.post(
                cloudmap_url, json={"commit": True, "artifacts": {file_key: sent}}
            )
            assert res.status_code == 200, res.text
            res = requests.get(cloudmap_url, params={"kind": "artifacts", "key": file_key})
            assert res.status_code == 200, res.text
            file_record = res.json()["result"]["artifacts"][file_key]
            assert file_record["metadata"] == {"title": "f"}

            # 8d. `exists` reads its path whole, so a key may contain "=",
            #     which a `filter` would split on
            image = "pkg:oci/x?repository_url=docker.io/x"
            res = requests.post(
                cloudmap_url,
                json={
                    "commit": True,
                    "repositories": {
                        owned_key: {
                            "path": "owned",
                            "metadata": {
                                "discovery": {"sources": {image: {"applied": []}}}
                            },
                        }
                    },
                },
            )
            assert res.status_code == 200, res.text

            def exists(path):
                res = requests.get(cloudmap_url, params={"exists": path})
                assert res.status_code == 200, res.text
                return res.json()["result"]

            sources = "/metadata/discovery/sources/"
            hit = exists(sources + image.replace("/", "~1"))
            assert list(hit) == ["repositories"] and list(hit["repositories"]) == [
                owned_key
            ], hit
            assert exists(sources + "pkg:oci~1x?repository_url=docker.io~1y") == {}

            # 9. POST /cloudmap/analyze mirrors `unfurl cloudmap analyze`; a
            #    service url produces a record without touching the network.
            analyze_url = f"http://{HOST}:{port}/cloudmap/analyze"
            service_url = "https://analyze.example.com/app"
            head_before = repo.revision
            # dev mode leaves a write without `commit` staged
            res = requests.post(
                analyze_url, json={"add": [service_url], "commit": True}
            )
            assert res.status_code == 200, res.text
            assert res.json()["added"] == [
                {"url": service_url, "section": "services", "key": service_url}
            ], res.text
            assert res.json()["skipped"] == []
            assert repo.revision != head_before, "committed, as asked"
            assert res.json()["commit"] == repo.revision
            read_back = requests.get(
                cloudmap_url, params={"kind": "services", "key": service_url}
            )
            assert read_back.status_code == 200, read_back.text
            if not rust_cloudmap_local:
                on_disk_doc = _yaml.safe_load(Path(cloudmap_path).read_text())
                assert service_url in on_disk_doc["services"]
                # the rest of the document is untouched
                assert existing_key in on_disk_doc["repositories"]

            # already present: skipped, as `--add` does without --analyze yes
            head_before = repo.revision
            res = requests.post(analyze_url, json={"add": [service_url]})
            assert res.status_code == 200, res.text
            assert res.json()["added"] == [] and res.json()["skipped"] == [service_url]
            assert repo.revision == head_before, "nothing added -> no commit"

            # --analyze yes analyzes it again
            res = requests.post(
                analyze_url,
                json={
                    "add": [service_url],
                    "analyze": "yes",
                    "commit_msg": "re-analyze the service",
                },
            )
            assert res.status_code == 200, res.text
            assert [r["key"] for r in res.json()["added"]] == [service_url]

            # the server's own filesystem is off limits
            res = requests.post(analyze_url, json={"add": ["file:///etc"]})
            assert res.status_code == 400, res.text
            res = requests.post(analyze_url, json={})
            assert res.status_code == 400, res.text

            # deleted / private / moved update the records, never remove them
            types_key = "git://unfurl.cloud/onecommons/unfurl-types.git"
            odoo_key = "git://unfurl.cloud/onecommons/blueprints/odoo.git"
            std_key = "git://unfurl.cloud/onecommons/std.git"
            res = requests.post(
                analyze_url,
                json={
                    "deleted": [
                        "https://unfurl.cloud/onecommons/unfurl-types.git",
                        "https://example.com/never-added.git",
                    ],
                    "private": ["https://unfurl.cloud/onecommons/blueprints/odoo.git"],
                    "moved": [
                        {
                            "from": "https://unfurl.cloud/onecommons/std.git",
                            "to": "https://unfurl.cloud/onecommons/std-lib.git",
                        }
                    ],
                },
            )
            assert res.status_code == 200, res.text
            assert sorted(r["key"] for r in res.json()["added"]) == sorted(
                [types_key, odoo_key, std_key]
            ), res.text
            assert res.json()["skipped"] == ["https://example.com/never-added.git"]

            def repository(key):
                res = requests.get(cloudmap_url, params={"kind": "repositories", "key": key})
                assert res.status_code == 200, res.text
                return res.json()["result"]["repositories"][key]

            assert repository(types_key)["status"] == "deleted"
            assert repository(odoo_key)["private"] is True
            std = repository(std_key)
            assert std["status"] == "moved"
            assert std["moved_to"] == "git://unfurl.cloud/onecommons/std-lib.git"
            # nothing left to change the second time
            res = requests.post(
                analyze_url,
                json={"deleted": ["https://unfurl.cloud/onecommons/unfurl-types.git"]},
            )
            assert res.status_code == 200, res.text
            assert res.json()["added"] == []
        finally:
            _terminate_process(p)


@pytest.mark.parametrize("server_env", server_env)
def test_cloudmap_proxy_round_trip(server_env):
    """End-to-end CloudMapProxy round-trip against every server variant.

    Runs against the four server flavours from :data:`server_env`:

    - ``no-redis`` / ``redis``: pure Python server. The /cloudmap
      handler reads / writes ``cloudmap.yaml`` directly. No
      ``unfurl.server.{id,version,commit}`` annotations on records;
      ``since_version`` / ``exclude`` are accepted but ignored. Each
      successful POST produces a real git commit oid in the response.
    - ``redis-rust``: rust proxy in front of Python, with the rust
      cloudmap fast-path enabled (``UNFURL_CLOUDMAP_REPO`` +
      ``UNFURL_CLOUDMAP_DB_URL``). Records carry the OCC + id
      annotations; POST stages an in-flight write (commit=None,
      queueid bumped).
    """
    from pathlib import Path
    from unfurl.cloudmap.proxy import CloudMapProxy
    from unfurl.tosca_plugins.cloudmap_defs import (
        Artifact,
        ArtifactMetadata,
    )

    if server_env == "queue-rust":
        pytest.skip(
            "cloudmap endpoints on a server using git-sync doesn't queue writes, so this test is redundant."
        )

    is_rust = "rust" in server_env

    fixture_dir = Path(__file__).parent / "fixtures"
    cloudmap_content = (fixture_dir / "expected_cloudmap.yaml").read_text()

    runner = CliRunner()
    port = _next_port()
    with runner.isolated_filesystem() as tmpdir:
        # cloudmap repo: a real git worktree with cloudmap.yaml.
        cloudmap_path = os.path.abspath("cloudmap.yaml")
        with open(cloudmap_path, "w") as f:
            f.write(cloudmap_content)
        repo = GitRepo(Repo.init("."))
        repo.add_all(os.path.abspath("."))
        repo.commit_files([cloudmap_path], "Add cloudmap")

        extra_env = _env_for(server_env, "cloudmap-proxy")
        if is_rust:
            # sqlite db file for the rust SyncedRepo backend.
            extra_env["UNFURL_CLOUDMAP_REPO"] = os.path.abspath(".")
            extra_env["UNFURL_CLOUDMAP_DB_URL"] = _cloudmap_db_url()

        ctx = get_context("spawn")
        error_queue = ctx.Queue()
        p = ctx.Process(
            target=serve_server,
            args=(HOST, port, None, ".", f"{tmpdir}", {"home": ""}),
            kwargs={
                "error_queue": error_queue,
                "extra_env": extra_env,
            },
        )
        p._error_queue = error_queue
        try:
            start_server_process(p, port, is_rust=is_rust)

            base_url = f"http://{HOST}:{port}"

            # search: the server selects what CloudMapDB does from the same file
            from unfurl.cloudmap.db import CloudMapDB
            from unfurl.tosca_plugins.cloudmap_defs import section_of

            local = CloudMapDB(cloudmap_path)
            searcher = CloudMapProxy(base_url)
            for args in (
                {"text": "oDoO"},
                # the service by its own key alone
                {"text": "example.com/OODO"},
                {
                    "kind": "repositories",
                    "text": "unfurl",
                    "filter": ["/metadata/topics=documentation"],
                },
                {"types": ["unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types"]},
                {"types": ["unfurl.nodes.SoftwareService@unfurl.cloud/onecommons/unfurl-types", "cloudmap.artifacts.GitLabPipeline"]},
                {"kind": "repositories", "exists": ["/metadata/topics"]},
                {"any": ["/private=true,/metadata/topics=library"]},
                {"kind": "repositories", "filter": ["!/metadata/topics"]},
                {"kind": "repositories", "filter": ["/metadata/topics!=library"]},
                # one request: a server refuses `limit` with `key`
                {
                    "key": "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws"
                    "/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
                },
                {"kind": "repositories", "key": "git://unfurl.cloud/onecommons/std.git"},
            ):
                expected = {(section_of(r), r.key) for r in local.search(**args)}
                assert expected, args
                found = {(section_of(r), r.key) for r in searcher.search(**args)}
                assert found == expected, args

            proxy = CloudMapProxy(base_url)

            # find_repositories triggers a per-section fetch and returns
            # an iterator (not a list) — paging-ready.
            repos_iter = proxy.find_repositories()
            assert iter(repos_iter) is repos_iter
            repos = list(repos_iter)
            assert repos, "expected fixture cloudmap to have repositories"

            # OCC tokens are only stamped on the rust path; the
            # Python YAML fallback returns records without them.
            if is_rust:
                assert proxy._cache._max_version > 0
            else:
                assert proxy._cache._max_version == 0

            # Second find_repositories call is local-only (no HTTP).
            list(proxy.find_repositories())
            assert "repositories" in proxy._cache._section_loaded

            # find_artifacts is a separate fetch.
            artifacts = list(proxy.find_artifacts())
            assert artifacts, "expected fixture cloudmap to have artifacts"

            # get_artifact for one we already have is a cache hit.
            first_url = artifacts[0].url
            assert proxy.get_artifact(first_url) is artifacts[0]

            # Stage a new artifact and save().
            initial_max = proxy._cache._max_version
            new = Artifact(
                url="pkg:oci/proxy-test/new@1.0",
                metadata=ArtifactMetadata(title="proxy-injected"),
            )
            proxy.add_record(new)
            commit_oid = proxy.save()

            if is_rust:
                # Rust local handler stages to its in-flight db: `commit`
                # reports the repository's unchanged HEAD (nothing was
                # committed), and the response's queueid (== largest
                # unfurl.server.version stamped) is folded into the cache's
                # _max_version, which is the OCC token for a staged write.
                assert isinstance(commit_oid, str) and commit_oid
                assert proxy._cache._max_version > initial_max
                cached_record = proxy.get_artifact(new.url)
                assert cached_record is not None
                assert (
                    cached_record._unfurl_server_version
                    == proxy._cache._max_version
                )
                # In-flight: no commit yet.
                assert cached_record._unfurl_server_commit is None
            else:
                # Python handler commits to git and returns the oid.
                assert isinstance(commit_oid, str) and commit_oid
                # _max_version doesn't advance — Python doesn't stamp
                # version tokens on records.
                assert proxy._cache._max_version == 0

            # Refresh: server returns the latest. With no since_version
            # filter (Python ignores it; rust's since=0 returns
            # everything > 0), at minimum the cache stays consistent.
            after_save_max = proxy._cache._max_version
            proxy.refresh()
            assert proxy._cache._max_version >= after_save_max

            # The new artifact should now be retrievable from a fresh
            # proxy instance — tests the server-side persistence.
            proxy2 = CloudMapProxy(base_url)
            fetched = proxy2.get_artifact(new.url)
            assert fetched is not None
            assert fetched.url == new.url
        finally:
            _terminate_process(p)


@pytest.mark.parametrize("server_env", server_env)
def test_type_operators_select_what_the_gui_requirement_rule_does(server_env):
    """`:>` over a type's implementation requirements selects the types the
    GUI's ``meetsImplementationRequirements`` accepts in an environment, on
    every server variant, through CloudMapProxy and in CloudMapDB, using the
    GUI's own types (``type_requirements_cloudmap.yaml``)."""
    from pathlib import Path
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.cloudmap.proxy import CloudMapProxy

    is_rust = "rust" in server_env
    fixture = Path(__file__).parent / "fixtures" / "type_requirements_cloudmap.yaml"
    types = yaml.safe_load(fixture.read_text())["types"]
    requirements = "/dependencies/implementation_requirements"

    def required(name):
        return (types[name].get("dependencies") or {}).get(
            "implementation_requirements"
        ) or {}

    def gui_rule(connections):
        # oc-pages' hasMatchingConnection: a connection type's `extends`
        # names the requirement; a type without a record is only itself
        reach = [types.get(c, {}).get("extends") or [c] for c in connections]
        return {
            name
            for name in types
            if all(any(req in r for r in reach) for req in required(name))
        }

    without_requirements = {name for name in types if not required(name)}
    environments = [
        (["unfurl.relationships.ConnectsTo.AWSAccount"], 26),
        (["unfurl.relationships.ConnectsTo.GoogleCloudProject"], 26),
        # no record: the name is itself only
        (["unfurl.relationships.ConnectsTo.ComputeMachines"], 16),
        (
            [
                "unfurl.relationships.ConnectsTo.K8sCluster@unfurl.cloud/onecommons/unfurl-types"
            ],
            12,
        ),
        (["ConnectsTo.AzureEnvironment@unfurl.cloud/onecommons/std:azure/compute"], 19),
        (
            [
                "unfurl.relationships.ConnectsTo.AWSAccount",
                "unfurl.relationships.ConnectsTo.GoogleCloudProject",
            ],
            36,
        ),
    ]
    cloud_account = "unfurl.relationships.ConnectsTo.CloudAccount"
    cloud_accounts = {
        name for name, t in types.items() if cloud_account in (t.get("extends") or [])
    }
    assert len(cloud_accounts) == 6

    runner = CliRunner()
    port = _next_port()
    with runner.isolated_filesystem() as tmpdir:
        cloudmap_path = os.path.abspath("cloudmap.yaml")
        with open(cloudmap_path, "w") as f:
            f.write(fixture.read_text())
        repo = GitRepo(Repo.init("."))
        repo.add_all(os.path.abspath("."))
        repo.commit_files([cloudmap_path], "Add cloudmap")

        extra_env = _env_for(server_env, "cloudmap-types")
        if is_rust:
            extra_env["UNFURL_CLOUDMAP_REPO"] = os.path.abspath(".")
            extra_env["UNFURL_CLOUDMAP_DB_URL"] = _cloudmap_db_url()

        ctx = get_context("spawn")
        error_queue = ctx.Queue()
        p = ctx.Process(
            target=serve_server,
            args=(HOST, port, None, ".", f"{tmpdir}", {"home": ""}),
            kwargs={"error_queue": error_queue, "extra_env": extra_env},
        )
        p._error_queue = error_queue
        try:
            start_server_process(p, port, is_rust=is_rust)
            base_url = f"http://{HOST}:{port}"

            def selected(**params):
                res = requests.get(f"{base_url}/cloudmap", params=params)
                assert res.status_code == 200, res.text
                return set(res.json()["result"].get("types", {}))

            local = CloudMapDB(cloudmap_path)
            proxy = CloudMapProxy(base_url)
            for connections, count in environments:
                expected = gui_rule(connections)
                assert len(expected) == count, connections
                usable = f"!{requirements},{requirements}:>{json.dumps(connections)}"
                assert selected(kind="types", any=usable) == expected, connections
                for store in (local, proxy):
                    found = {r.key for r in store.search(kind="types", any=[usable])}
                    assert found == expected, (type(store).__name__, connections)
                # negated: no requirement is met, or there's none
                met = expected - without_requirements
                unmet = f"!{requirements}:>{json.dumps(connections)}"
                assert selected(kind="types", filter=unmet) == set(types) - met

            subtypes = selected(kind="types", filter=f"/name<:{cloud_account}")
            assert subtypes == cloud_accounts
        finally:
            _terminate_process(p)


_APP = "git://example.com/org/app.git#:ensemble.yaml"
_VERSIONED_CLOUDMAP = f"""\
apiVersion: unfurl/v1.0.0
kind: CloudMap
artifacts:
  {_APP}:
    type:
      cloudmap.artifacts.unfurl.Ensemble:
    versions:
      v1.0: {{}}
      git://example.com/org/app-v2.git#:ensemble.yaml: {{}}
  pkg:npm/lib:
    type:
      cloudmap.artifacts.unfurl.Package:
    versions:
      "@1.0": {{}}
instantiations:
  {_APP}:
    type:
      cloudmap.artifacts.unfurl.Ensemble:
"""


@pytest.mark.parametrize("server_env", server_env)
def test_a_key_finds_the_record_holding_a_version_at_it(server_env):
    """``key`` selects the records at it or with a version at it, on every
    server variant, through CloudMapProxy and in CloudMapDB."""
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.cloudmap.proxy import CloudMapProxy
    from unfurl.tosca_plugins.cloudmap_defs import section_of

    is_rust = "rust" in server_env
    cases = [
        (_APP, "", {("artifacts", _APP), ("instantiations", _APP)}),
        # a git ref, joined into the parent's url
        ("git://example.com/org/app.git#v1.0:ensemble.yaml", "", {("artifacts", _APP)}),
        # a version key that is a url is the url
        ("git://example.com/org/app-v2.git#:ensemble.yaml", "artifacts", {("artifacts", _APP)}),
        ("pkg:npm/lib@1.0", "", {("artifacts", "pkg:npm/lib")}),
        ("pkg:npm/lib@2.0", "", set()),
        ("git://example.com/org/app.git#v1.0:ensemble.yaml", "instantiations", set()),
    ]

    runner = CliRunner()
    port = _next_port()
    with runner.isolated_filesystem() as tmpdir:
        cloudmap_path = os.path.abspath("cloudmap.yaml")
        with open(cloudmap_path, "w") as f:
            f.write(_VERSIONED_CLOUDMAP)
        repo = GitRepo(Repo.init("."))
        repo.add_all(os.path.abspath("."))
        repo.commit_files([cloudmap_path], "Add cloudmap")

        extra_env = _env_for(server_env, "cloudmap-versions")
        if is_rust:
            extra_env["UNFURL_CLOUDMAP_REPO"] = os.path.abspath(".")
            extra_env["UNFURL_CLOUDMAP_DB_URL"] = _cloudmap_db_url()

        ctx = get_context("spawn")
        error_queue = ctx.Queue()
        p = ctx.Process(
            target=serve_server,
            args=(HOST, port, None, ".", f"{tmpdir}", {"home": ""}),
            kwargs={"error_queue": error_queue, "extra_env": extra_env},
        )
        p._error_queue = error_queue
        try:
            start_server_process(p, port, is_rust=is_rust)
            base_url = f"http://{HOST}:{port}"
            local = CloudMapDB(cloudmap_path)
            proxy = CloudMapProxy(base_url)
            for key, kind, expected in cases:
                params = {"key": key, **({"kind": kind} if kind else {})}
                res = requests.get(f"{base_url}/cloudmap", params=params)
                if kind and not expected:
                    assert res.status_code == 404, (params, res.text)
                else:
                    assert res.status_code == 200, (params, res.text)
                    result = res.json()["result"]
                    got = {
                        (section, record_key)
                        for section in ("artifacts", "instantiations")
                        for record_key in result.get(section) or {}
                    }
                    assert got == expected, params
                for store in (local, proxy):
                    found = {(section_of(r), r.key) for r in store.search(**params)}
                    assert found == expected, (type(store).__name__, params)
        finally:
            _terminate_process(p)


_FILTERED_CLOUDMAP = """\
apiVersion: unfurl/v1.0.0
kind: CloudMap
repositories:
  git://example.com/r1.git:
    git: git://example.com/r1.git
    path: r1
    upstream_refs:
      git://unfurl.cloud/a.git:
        branches:
          main: {status: ahead}
      git://staging.unfurl.cloud/b.git:
        branches:
          main: {status: diverged}
  git://example.com/r2.git:
    git: git://example.com/r2.git
    path: r2
    upstream_refs:
      git://staging.unfurl.cloud/b.git:
        branches:
          main: {status: ahead}
  git://example.com/r3.git:
    git: git://example.com/r3.git
    path: r3
    upstream_refs:
      git://unfurl.cloud/c.git:
        branches:
          dev: {status: diverged}
          main: {status: behind}
artifacts:
  pkg:npm/lib:
    type:
      cloudmap.artifacts.unfurl.Package:
    versions:
      "@1.0": {}
  pkg:generic/a_b:
    type:
      cloudmap.artifacts.unfurl.Package:
  pkg:generic/a%25b:
    type:
      cloudmap.artifacts.unfurl.Package:
  pkg:generic/aXb:
    type:
      cloudmap.artifacts.unfurl.Package:
  pkg:generic/A_b:
    type:
      cloudmap.artifacts.unfurl.Package:
"""


@pytest.mark.parametrize("server_env", server_env)
def test_key_and_wildcard_filters_agree(server_env):
    """``$key`` and ``*`` filter terms select the same records on every
    server variant (git-sync's SQL on the rust fast-path), in CloudMapDB and
    through CloudMapProxy; ``/cloudmap/facets`` counts them."""
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.cloudmap.proxy import CloudMapProxy
    from unfurl.tosca_plugins.cloudmap_defs import section_of

    is_rust = "rust" in server_env
    lib = ("artifacts", "pkg:npm/lib")
    a_b, a_pct, a_x, cap = (
        ("artifacts", f"pkg:generic/{name}") for name in ("a_b", "a%25b", "aXb", "A_b")
    )
    r1, r2, r3 = (("repositories", f"git://example.com/r{i}.git") for i in (1, 2, 3))
    everything = {lib, a_b, a_pct, a_x, cap, r1, r2, r3}
    prod = "/upstream_refs/git:~1~1unfurl.cloud~1*/branches/*/status"
    cases = [
        ([("filter", "$key=pkg:npm/lib@1.0")], {lib}),
        ([("filter", '"$key"=pkg:npm/lib')], {lib}),
        ([("filter", "$key^=pkg:npm/lib@")], {lib}),
        ([("filter", "$key!=pkg:npm/lib@1.0")], everything - {lib}),
        ([("filter", "!$key^=pkg:npm/lib@")], everything - {lib}),
        ([("filter", "$key^=pkg:generic/a_")], {a_b}),
        ([("filter", "$key^=pkg:generic/a%")], {a_pct}),
        ([("filter", "$key^=pkg:generic/a")], {a_b, a_pct, a_x}),
        ([("any", "$key^=pkg:generic/a_,$key^=pkg:generic/A")], {a_b, cap}),
        (
            [("filter", "$key^=pkg:generic/"), ("filter", "$key!=pkg:generic/aXb")],
            {a_b, a_pct, cap},
        ),
        ([("filter", "/upstream_refs/*/branches/*/status=ahead")], {r1, r2}),
        ([("filter", "!/upstream_refs/*/branches/*/status=ahead")], everything - {r1, r2}),
        ([("filter", "/upstream_refs/*/branches/*/status^=div")], {r1, r3}),
        ([("filter", "/upstream_refs/*/branches/dev")], {r3}),
        ([("exists", "/upstream_refs/*/branches/dev")], {r3}),
        ([("filter", f"{prod}=ahead")], {r1}),
        ([("filter", f"{prod}=diverged")], {r3}),
        ([("any", f"{prod}=ahead,{prod}=diverged")], {r1, r3}),
        ([("filter", "!" + f"{prod}=ahead")], everything - {r1}),
        ([("filter", '"/upstream_refs/*"')], set()),
        (
            [("filter", "$key^=git://example.com/"), ("any", f"{prod}=ahead,{prod}=behind")],
            {r1, r3},
        ),
    ]
    rejected = [
        ("filter", "$key"),
        ("filter", "$key<:Foo"),
        ("filter", "!$key!=x"),
        ("filter", "/upstream_refs/*=[1]"),
        ("filter", "/type/*<:Foo"),
        ("filter", "/upstream_refs/a*b"),
        ("any", "/upstream_refs/*b,$key=x"),
    ]

    runner = CliRunner()
    port = _next_port()
    with runner.isolated_filesystem() as tmpdir:
        cloudmap_path = os.path.abspath("cloudmap.yaml")
        with open(cloudmap_path, "w") as f:
            f.write(_FILTERED_CLOUDMAP)
        repo = GitRepo(Repo.init("."))
        repo.add_all(os.path.abspath("."))
        repo.commit_files([cloudmap_path], "Add cloudmap")

        extra_env = _env_for(server_env, "cloudmap-filters")
        if is_rust:
            extra_env["UNFURL_CLOUDMAP_REPO"] = os.path.abspath(".")
            extra_env["UNFURL_CLOUDMAP_DB_URL"] = _cloudmap_db_url()

        ctx = get_context("spawn")
        error_queue = ctx.Queue()
        p = ctx.Process(
            target=serve_server,
            args=(HOST, port, None, ".", f"{tmpdir}", {"home": ""}),
            kwargs={"error_queue": error_queue, "extra_env": extra_env},
        )
        p._error_queue = error_queue
        try:
            start_server_process(p, port, is_rust=is_rust)
            base_url = f"http://{HOST}:{port}"
            local = CloudMapDB(cloudmap_path)
            proxy = CloudMapProxy(base_url)
            for params, expected in cases:
                res = requests.get(f"{base_url}/cloudmap", params=params)
                assert res.status_code == 200, (params, res.text)
                result = res.json()["result"]
                got = {
                    (section, key)
                    for section in ("artifacts", "repositories")
                    for key in result.get(section) or {}
                }
                assert got == expected, params
                facets = requests.get(
                    f"{base_url}/cloudmap/facets", params=[("group_by", "type"), *params]
                )
                assert facets.status_code == 200, (params, facets.text)
                assert facets.json()["total"] == len(expected), (params, facets.text)
                kwargs = {
                    name: [value for n, value in params if n == name]
                    for name in ("filter", "any", "exists")
                }
                for store in (local, proxy):
                    found = {(section_of(r), r.key) for r in store.search(**kwargs)}
                    assert found == expected, (type(store).__name__, params)
            for name, bad in rejected:
                res = requests.get(f"{base_url}/cloudmap", params={name: bad})
                assert res.status_code == 400, (name, bad, res.text)
                res = requests.get(
                    f"{base_url}/cloudmap/facets", params={"group_by": "type", name: bad}
                )
                assert res.status_code == 400, (name, bad, res.text)
        finally:
            _terminate_process(p)


_UPSTREAM_CLOUDMAP = """\
apiVersion: unfurl/v1.0.0
kind: CloudMap
repositories:
  git://example.com/local.git:
    path: local
    default_branch: trunk
    upstream_refs:
      git://example.com/upstream.git:
        branches:
          trunk: {status: diverged, ahead: 1, behind: 3}
          dev: {status: ahead, ahead: 2}
        tags:
          v1: {status: missing}
      git://example.com/gone.git: {}
  git://example.com/upstream.git:
    path: upstream
"""


@pytest.mark.parametrize("server_env", server_env)
def test_upstream_refs_edges_agree(server_env):
    """Every server variant follows ``upstream_refs`` to each upstream, and
    its graph labels each with the entry's summary and the entry itself."""
    is_rust = "rust" in server_env
    local = "git://example.com/local.git"
    upstream = "git://example.com/upstream.git"
    gone = "git://example.com/gone.git"
    runner = CliRunner()
    port = _next_port()
    with runner.isolated_filesystem() as tmpdir:
        cloudmap_path = os.path.abspath("cloudmap.yaml")
        with open(cloudmap_path, "w") as f:
            f.write(_UPSTREAM_CLOUDMAP)
        repo = GitRepo(Repo.init("."))
        repo.add_all(os.path.abspath("."))
        repo.commit_files([cloudmap_path], "Add cloudmap")

        extra_env = _env_for(server_env, "cloudmap-upstreams")
        if is_rust:
            extra_env["UNFURL_CLOUDMAP_REPO"] = os.path.abspath(".")
            extra_env["UNFURL_CLOUDMAP_DB_URL"] = _cloudmap_db_url()

        ctx = get_context("spawn")
        error_queue = ctx.Queue()
        p = ctx.Process(
            target=serve_server,
            args=(HOST, port, None, ".", f"{tmpdir}", {"home": ""}),
            kwargs={"error_queue": error_queue, "extra_env": extra_env},
        )
        p._error_queue = error_queue
        try:
            start_server_process(p, port, is_rust=is_rust)
            base_url = f"http://{HOST}:{port}"
            for rels in ("upstream_refs", None):
                params = {"kind": "repositories", "key": local, "follow": 10}
                if rels:
                    params["rels"] = rels
                res = requests.get(f"{base_url}/cloudmap", params=params)
                assert res.status_code == 200, (rels, res.text)
                followed = res.json()["followed"]
                assert {s: list(r) for s, r in followed.items()} == {
                    "repositories": [upstream]
                }, rels

            expected = [
                {
                    "url": upstream,
                    "kind": "Repository",
                    "label": "trunk: diverged (ahead 1, behind 3); 1 branch ahead; 1 tag missing",
                    "refs": {
                        "branches": {
                            "trunk": {"status": "diverged", "ahead": 1, "behind": 3},
                            "dev": {"status": "ahead", "ahead": 2},
                        },
                        "tags": {"v1": {"status": "missing"}},
                    },
                },
                {"url": gone, "missing": True, "label": "up to date", "refs": {}},
            ]
            for params in ({"url": local}, {"cloudmap_path": "cloudmap.yaml"}):
                res = requests.get(f"{base_url}/cloudmap/graph", params=params)
                assert res.status_code == 200, (params, res.text)
                node = res.json()["sections"]["Repositories"][local]
                assert _canonical(node["rels"]) == _canonical(
                    {"upstream_refs": expected}
                ), params
        finally:
            _terminate_process(p)


def test_default_cloudmap_resolution(monkeypatch):
    """A request naming no project reads the rust server's worktree when there
    is one, else the public cloudmap; a server not started by the cli refuses
    to write without one either way."""
    import flask

    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_ENV", None)
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", None)

    def resolve(query, rust_url=None, through_rust=True):
        monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", rust_url)
        with server.app.test_request_context(query_string=query):
            return server_cloudmap._cloudmap_project_id(flask.request, through_rust)

    rust_url = "http://127.0.0.1:8081"
    assert resolve("auth_project=me/proj", rust_url) == "me/proj"
    assert resolve("", rust_url) == ""  # get_cloudmap_proxy sends it there
    assert resolve("", rust_url, through_rust=False) == server_cloudmap.CLOUDMAP_PROJECT
    assert resolve("") == server_cloudmap.CLOUDMAP_PROJECT

    client = server.app.test_client()
    for url in (None, rust_url):
        monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", url)
        res = client.post("/cloudmap", json={"repositories": {}})
        assert res.status_code == 400, res.json
        assert "auth_project" in res.json["message"]


def test_cli_server_uses_its_local_environments_cloudmap(monkeypatch, tmp_path):
    """A server started by the cli with no rust worktree reads and writes the
    cloudmap its local environment configures."""
    import yaml as pyyaml
    from unfurl.localenv import LocalEnv

    project = tmp_path / "project"
    project.mkdir()
    cloudmap_file = project / "maps" / "cloudmap.yaml"
    cloudmap_file.parent.mkdir()
    cloudmap_file.write_text(
        pyyaml.safe_dump(
            {
                "apiVersion": "unfurl/v1.0.0",
                "kind": "CloudMap",
                "repositories": {
                    "git://example.com/org/a.git": {"name": "a", "path": "org/a"}
                },
            }
        )
    )
    (project / "unfurl.yaml").write_text(
        pyyaml.safe_dump(
            {
                "apiVersion": "unfurl/v1.0.0",
                "kind": "Project",
                "environments": {
                    "defaults": {
                        "cloudmaps": {
                            "repositories": {"cloudmap": {"url": str(cloudmap_file)}}
                        }
                    }
                },
            }
        )
    )
    # the served directory's own cloudmap, which the configured one overrides
    (project / "cloudmap.yaml").write_text(
        pyyaml.safe_dump({"apiVersion": "unfurl/v1.0.0", "kind": "CloudMap"})
    )
    repo = Repo.init(project)
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "test")
    repo.git.add(A=True)
    repo.git.commit("-m", "init")

    monkeypatch.setenv("UNFURL_SERVE_PATH", str(project))
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", None)
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_WORKING_DIR", str(project))
    monkeypatch.setitem(
        server.app.config,
        "UNFURL_LOCAL_ENV",
        LocalEnv(str(project), homePath="", can_be_empty=True),
    )
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", None)
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_PROJECTS", {})
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_PULL_TIMEOUT", 120)
    monkeypatch.setitem(server.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    monkeypatch.setitem(server.app.config, "UNFURL_CLONE_ROOT", str(tmp_path / "clones"))
    client = server.app.test_client()

    # resolving it is locked like cloning a project: a request that finds it
    # locked fails rather than using another cloudmap
    lock = tmp_path / "clones" / ".cloudmap.lock"
    lock.parent.mkdir()
    lock.write_text("1")
    res = client.get("/cloudmap?kind=repositories")
    assert res.status_code == 500, res.get_data(as_text=True)
    assert res.json["code"] == "BAD_REPOSITORY"
    lock.unlink()

    res = client.get("/cloudmap?kind=repositories")
    assert res.status_code == 200, res.get_data(as_text=True)
    assert "git://example.com/org/a.git" in res.json["result"]["repositories"]
    assert not lock.exists()

    commits = len(list(repo.iter_commits()))
    res = client.post(
        "/cloudmap",
        json={"repositories": {"git://example.com/org/b.git": {"name": "b", "path": "org/b"}}},
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    assert "git://example.com/org/b.git" in pyyaml.safe_load(cloudmap_file.read_text())[
        "repositories"
    ]
    assert len(list(repo.iter_commits())) == commits + 1
    assert res.json["commit"] == repo.head.commit.hexsha

    # analysis saves through the CloudMap, also as one commit
    res = client.post(
        "/cloudmap/analyze",
        json={"add": ["pkg:generic/example@1.0"], "analyze": "no"},
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    assert res.json["added"], res.json
    assert len(list(repo.iter_commits())) == commits + 2
    assert res.json["commit"] == repo.head.commit.hexsha
    assert "artifacts" in pyyaml.safe_load(cloudmap_file.read_text())


def test_cli_server_without_a_configured_cloudmap_uses_its_own(monkeypatch, tmp_path):
    """A server started by the cli whose local environment configures no
    cloudmap reads the one in the project it serves, rather than
    ``CloudMap.from_name``'s default."""
    import yaml as pyyaml
    from unfurl.cloudmap import CloudMap
    from unfurl.localenv import LocalEnv

    (tmp_path / "unfurl.yaml").write_text(
        pyyaml.safe_dump({"apiVersion": "unfurl/v1.0.0", "kind": "Project"})
    )
    (tmp_path / "cloudmap.yaml").write_text(
        pyyaml.safe_dump(
            {
                "apiVersion": "unfurl/v1.0.0",
                "kind": "CloudMap",
                "repositories": {
                    "git://example.com/org/own.git": {"name": "own", "path": "org/own"}
                },
            }
        )
    )
    repo = Repo.init(tmp_path)
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "test")
    repo.git.add(A=True)
    repo.git.commit("-m", "init")

    def from_name(*args, **kw):
        raise AssertionError("resolved a default cloudmap")

    monkeypatch.setattr(CloudMap, "from_name", from_name)
    monkeypatch.setenv("UNFURL_SERVE_PATH", str(tmp_path))
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", None)
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_WORKING_DIR", str(tmp_path))
    monkeypatch.setitem(
        server.app.config,
        "UNFURL_LOCAL_ENV",
        LocalEnv(str(tmp_path), homePath="", can_be_empty=True),
    )
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", None)
    monkeypatch.setitem(server.app.config, "CACHE_DEFAULT_PULL_TIMEOUT", 120)
    res = server.app.test_client().get("/cloudmap?kind=repositories")
    assert res.status_code == 200, res.get_data(as_text=True)
    assert "git://example.com/org/own.git" in res.json["result"]["repositories"]


def test_follow_starts_from_the_records_selected(monkeypatch):
    """``follow`` walks from the records the query selected: the dashboard
    ensemble is both an artifact and an instantiation, and with one selected
    the other is a record the walk reaches, not a second starting point."""
    from pathlib import Path
    from ruamel.yaml import YAML
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.server import cache

    fixture = Path(__file__).parent / "fixtures" / "expected_cloudmap.yaml"
    doc = YAML(typ="safe").load(fixture.read_text())
    db = CloudMapDB(str(fixture))
    monkeypatch.setattr(
        cache,
        "load_cloudmap_local",
        lambda project_id, *args, create_db=True, **kw: (None, doc, db if create_db else None),
    )
    url = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
    client = server.app.test_client()

    def follow(**query):
        res = client.get(
            "/cloudmap",
            query_string={"auth_project": server_cloudmap.CLOUDMAP_PROJECT, "follow": 100, **query},
        )
        assert res.status_code == 200, res.get_data(as_text=True)
        return res.json["result"], res.json["followed"]

    result, followed = follow(kind="artifacts", key=url)
    assert list(result["artifacts"]) == [url]
    assert url not in followed.get("artifacts", {})
    assert url in followed["instantiations"]
    assert "https://example.com/oodo" in followed["services"]

    result, followed = follow(kind="instantiations", key=url)
    assert url not in followed.get("instantiations", {})
    assert url in followed["artifacts"]

    # without a key, the records the filter selects are the roots
    result, followed = follow(kind="artifacts", filter="/metadata/title=Odoo")
    assert url in result["artifacts"]
    assert url in followed["instantiations"]


def test_a_walk_takes_a_bare_relationship_as_a_one_hop_path():
    """``rels`` may name bare relationships, as callers outside unfurl pass
    them: each is a one-hop path, not a string of one-letter hops."""
    from pathlib import Path
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.reporting import CollectVisitor, walk_cloudmap_graph_from

    fixture = Path(__file__).parent / "fixtures" / "expected_cloudmap.yaml"
    db = CloudMapDB(str(fixture))
    root = (
        "instantiations",
        "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml",
    )
    template = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"

    def walk(rels):
        visitor = CollectVisitor({root}, limit=10)
        walk_cloudmap_graph_from(db, visitor, [root], rels)
        return {section: sorted(found) for section, found in visitor.result.items()}

    source = {"artifacts": [template]}
    assert walk({"source"}) == source
    assert walk({"source", "repository"}) == source
    assert walk([("source", "repository")]) == {
        **source,
        "repositories": ["git://unfurl.cloud/onecommons/blueprints/odoo.git"],
    }


def test_a_path_walk_goes_on_from_a_record_reached_again_earlier_on_the_path(
    tmp_path,
):
    """R references A and B, and A references B: along
    ``references/references`` the depth-first walk reaches B at its second
    hop through A, and only reaching it again at the first, from R, goes on
    to C."""
    from ruamel.yaml import YAML
    from unfurl.cloudmap.db import CloudMapDB
    from unfurl.reporting import CollectVisitor, walk_cloudmap_graph_from

    def artifact(*references):
        return {
            "type": {"cloudmap.artifacts.Text": None},
            "references": {url: None for url in references},
        }

    r, a, b, c = (f"pkg:generic/{name}" for name in "rabc")
    doc = {
        "apiVersion": "unfurl/v1.0.0",
        "kind": "CloudMap",
        "artifacts": {r: artifact(a, b), a: artifact(b), b: artifact(c), c: artifact()},
    }
    path = tmp_path / "cloudmap.yaml"
    with path.open("w") as f:
        YAML().dump(doc, f)
    db = CloudMapDB(str(path))
    root = ("artifacts", r)
    visitor = CollectVisitor({root}, limit=10)
    walk_cloudmap_graph_from(db, visitor, [root], [("references", "references")])
    assert sorted(visitor.result["artifacts"]) == [a, b, c]


def test_a_type_keeps_its_relationships_through_load_and_save(tmp_path):
    from ruamel.yaml import YAML
    from unfurl.cloudmap.db import CloudMapDB

    type_key = "app.Server@example.org"
    relationships = {
        "dependencies": {"db": {"PostgresDB@example.org": None}},
        "references": {"git://example.org/lib.git": None},
    }
    record = {"name": type_key, "kind": "component", **relationships}
    path = tmp_path / "cloudmap.yaml"
    with path.open("w") as f:
        YAML().dump(
            {"apiVersion": "unfurl/v1.0.0", "kind": "CloudMap", "types": {type_key: record}},
            f,
        )
    db = CloudMapDB(str(path))
    cloud_type = db.get_type(type_key)
    assert cloud_type is not None
    assert list(cloud_type.dependencies) == [("db", "")]
    assert list(cloud_type.references) == [("", "git://example.org/lib.git")]
    db.save()
    saved = YAML(typ="safe").load(path.read_text())["types"][type_key]
    assert saved == record


def test_a_request_naming_no_project_isnt_forwarded_to_the_rust_server(monkeypatch):
    """A rust server in front answers a read naming no project itself unless
    it has no default cloudmap, so python reads its own default rather than
    send one back."""
    from unfurl.cloudmap.proxy import CloudMapProxy
    from unfurl.server import cache

    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    monkeypatch.setitem(
        server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", "http://127.0.0.1:8081"
    )
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_ENV", None)
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", None)
    sent = []
    monkeypatch.setattr(
        CloudMapProxy, "forward", lambda self, *args, **kw: sent.append(args)
    )
    loaded = []

    def load_cloudmap_local(project_id, *args, **kw):
        loaded.append(project_id)
        return None, {"apiVersion": "unfurl/v1.0.0", "kind": "CloudMap"}, None

    monkeypatch.setattr(cache, "load_cloudmap_local", load_cloudmap_local)
    client = server.app.test_client()
    res = client.get(
        "/cloudmap/facets?group_by=type", headers={"Via": "1.1 unfurl-server-1"}
    )
    assert res.status_code == 200, res.json
    res = client.get("/cloudmap?kind=repositories")
    assert res.status_code == 200, res.json
    assert not sent
    assert loaded == [server_cloudmap.CLOUDMAP_PROJECT] * 2


def test_refreshing_the_local_env_updates_the_current_cloudmap(monkeypatch):
    """The saved LocalEnv, and the default cloudmap resolved from it, follow a
    refresh."""
    from types import SimpleNamespace

    refreshed = object()
    default = SimpleNamespace(local_env=object())
    monkeypatch.setattr(server, "set_current_ensemble_git_url", lambda gui: refreshed)
    monkeypatch.setitem(server.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_ENV", None)
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", default)
    server.refresh_current_localenv()
    assert server.app.config["UNFURL_LOCAL_ENV"] is refreshed
    assert default.local_env is refreshed


@pytest.mark.parametrize("rust_url", [None, "http://127.0.0.1:8081"])
def test_default_upstream_cloudmap_is_forwarded_to(monkeypatch, tmp_path, rust_url):
    """Without a project, a server whose local environment configures an
    upstream cloudmap server forwards reads and writes to it, behind a rust
    server or not: with the request's own parameters and its Via, and the
    credentials configured for it, through a new proxy for each request."""
    import yaml as pyyaml
    from unfurl.cloudmap.proxy import CloudMapProxy
    from unfurl.localenv import LocalEnv

    upstream = {
        "url": "https://upstream.example/?auth_project=org/cloudmap",
        "username": "user",
        "password": "token",
    }
    (tmp_path / "unfurl.yaml").write_text(
        pyyaml.safe_dump(
            {
                "apiVersion": "unfurl/v1.0.0",
                "kind": "Project",
                "environments": {
                    "defaults": {"cloudmaps": {"servers": {"cloudmap": upstream}}}
                },
            }
        )
    )
    monkeypatch.setenv("UNFURL_SERVE_PATH", str(tmp_path))
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", rust_url)
    monkeypatch.setitem(
        server.app.config,
        "UNFURL_LOCAL_ENV",
        LocalEnv(str(tmp_path), homePath="", can_be_empty=True),
    )
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", None)
    sent = []

    class Answer:
        content = b'{"forwarded": true}'
        status_code = 200
        headers = {"Content-Type": "application/json"}

    def forward(self, method, path, params, body=None, headers=None, own_query=True):
        assert own_query
        sent.append(
            (
                self,
                self._endpoint,
                self._base_query,
                self._headers(),
                (method, path, params, body, headers),
            )
        )
        return Answer()

    monkeypatch.setattr(CloudMapProxy, "forward", forward)
    client = server.app.test_client()
    res = client.get("/cloudmap?kind=repositories&auth_project=")
    assert res.json == {"forwarded": True}
    res = client.get(
        "/cloudmap/facets?group_by=type&facet=type",
        headers={"Via": "1.1 unfurl-server-1"},
    )
    assert res.json == {"forwarded": True}
    # a server started by the cli writes without a project too
    res = client.post("/cloudmap", json={"repositories": {}})
    assert res.json == {"forwarded": True}
    (first, endpoint, query, headers, _), (second, *_), _ = sent
    assert first is not second
    assert endpoint == "https://upstream.example/cloudmap"
    assert query == [("auth_project", "org/cloudmap")]
    assert "X-Git-Credentials" in headers
    assert [request for *_, request in sent] == [
        ("GET", "", [("kind", "repositories")], None, {"Via": "1.1 unfurl"}),
        (
            "GET",
            "/facets",
            [("group_by", "type"), ("facet", "type")],
            None,
            {"Via": "1.1 unfurl-server-1, 1.1 unfurl"},
        ),
        ("POST", "", [], {"repositories": {}}, {"Via": "1.1 unfurl"}),
    ]
    # so pushes are analyzed into it too
    with server.app.app_context():
        assert server_cloudmap._proxied_default()


@pytest.mark.parametrize("mode", ["gui", "local", "hosted"])
def test_a_project_read_naming_no_branch_is_forwarded_upstream(
    monkeypatch, tmp_path, mode
):
    """In the gui or local developer mode, a read naming a project and no
    branch goes to the upstream cloudmap server with the request's own
    parameters, not the upstream's configured ones, so the upstream combines
    the default cloudmaps with that project's. A read naming a branch, or on
    any other server, is answered from the project's checkout."""
    import requests
    import yaml as pyyaml
    from unfurl.localenv import LocalEnv
    from unfurl.server import cache

    upstream = {
        "url": "https://upstream.example/?auth_project=org/cloudmap&branch=main",
        "username": "user",
        "password": "token",
    }
    (tmp_path / "unfurl.yaml").write_text(
        pyyaml.safe_dump(
            {
                "apiVersion": "unfurl/v1.0.0",
                "kind": "Project",
                "environments": {
                    "defaults": {"cloudmaps": {"servers": {"cloudmap": upstream}}}
                },
            }
        )
    )
    monkeypatch.setenv("UNFURL_SERVE_PATH", str(tmp_path))
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_CLOUDMAP_URL", None)
    local_env = LocalEnv(str(tmp_path), homePath="", can_be_empty=True)
    monkeypatch.setitem(server.app.config, "UNFURL_LOCAL_ENV", local_env)
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", None)
    monkeypatch.setitem(
        server.app.config, "UNFURL_GUI_MODE", local_env if mode == "gui" else None
    )
    # the gui's local env always comes with the url
    monkeypatch.setitem(
        server.app.config,
        "UNFURL_CURRENT_GIT_URL",
        None if mode == "hosted" else "https://unfurl.cloud/user/dashboard.git",
    )
    sent = []

    class Answer:
        content = b'{"forwarded": true}'
        status_code = 200
        headers = {"Content-Type": "application/json"}

    def request(self, method, url, params=None, **kw):
        sent.append((method, url, params))
        return Answer()

    monkeypatch.setattr(requests.Session, "request", request)
    loaded = []

    def load_cloudmap_local(project_id, branch, *args, **kw):
        loaded.append((project_id, branch))
        return None, {"apiVersion": "unfurl/v1.0.0", "kind": "CloudMap"}, None

    monkeypatch.setattr(cache, "load_cloudmap_local", load_cloudmap_local)
    client = server.app.test_client()
    forwarding = mode != "hosted"
    res = client.get(
        "/cloudmap?auth_project=user/dashboard&cloudmap_path=cloudmap.yaml&branch="
    )
    assert res.status_code == 200, res.json
    assert (res.json == {"forwarded": True}) == forwarding
    res = client.get("/cloudmap/facets?auth_project=user/dashboard&group_by=type")
    assert res.status_code == 200, res.json
    for named in ("main", "HEAD"):
        res = client.get(f"/cloudmap?auth_project=user/dashboard&branch={named}")
        assert res.status_code == 200, res.json
    if forwarding:
        assert sent == [
            (
                "GET",
                "https://upstream.example/cloudmap",
                [
                    ("auth_project", "user/dashboard"),
                    ("cloudmap_path", "cloudmap.yaml"),
                    ("branch", ""),
                ],
            ),
            (
                "GET",
                "https://upstream.example/cloudmap/facets",
                [("auth_project", "user/dashboard"), ("group_by", "type")],
            ),
        ]
        assert [branch for _, branch in loaded] == ["main", "main"]
    else:
        assert sent == []
        assert len(loaded) == 4


def test_analyze_submits_only_when_asked(monkeypatch):
    """``POST /cloudmap/analyze?submit=true`` reads through the proxy with no
    branch, and no file the request didn't name, and submits, and naming a
    branch is refused; without it, analysis reads the project's cloudmap
    alone, on the branch named, else its default one, ``HEAD``, as before."""
    from unfurl.server import cache

    class Stop(Exception):
        pass

    asked = []

    def get_cloudmap_proxy(project_id, file_name=None, latest_commit=None, branch=None, submit=False):
        asked.append((project_id, file_name, branch, submit))
        raise Stop()

    monkeypatch.setattr(cache, "get_cloudmap_proxy", get_cloudmap_proxy)
    monkeypatch.setitem(server.app.config, "UNFURL_CURRENT_CLOUDMAP", None)
    monkeypatch.setitem(server.app.config, "PROPAGATE_EXCEPTIONS", True)
    client = server.app.test_client()
    url = "git://example.com/org/x.git"
    own = ("org/proj", "cloudmap.yaml")
    # a blank branch names none; HEAD names the default one; submit=true
    # names none
    cases = [
        ("?submit=true", None, ("org/proj", None, None, True)),
        ("?submit=true", " ", ("org/proj", None, None, True)),
        ("?submit=true", "dev", 400),
        ("?submit=true", "HEAD", 400),
        ("", None, (*own, "HEAD", False)),
        ("", "dev", (*own, "dev", False)),
    ]
    for params, branch, expected in cases:
        uri = f"/cloudmap/analyze{params}{'&' if params else '?'}auth_project=org/proj"
        body = {"add": [url], "branch": branch}
        if expected == 400:
            res = client.post(uri, json=body)
            assert res.status_code == 400, (branch, res.get_data(as_text=True))
            assert not asked, branch
            continue
        with pytest.raises(Stop):
            client.post(uri, json=body)
        assert asked.pop() == expected, (params, branch)


def test_head_names_the_default_branch(monkeypatch):
    """A request's branch ``HEAD``, like none or a blank one, reads the
    project's default branch where python picks one, as for a request the
    rust server forwards for a project it doesn't hold."""
    from unfurl.server import cache

    monkeypatch.setattr(server_cloudmap, "guess_branch", lambda project_id, args: "trunk")
    with server.app.test_request_context():
        for branch in (None, " ", "HEAD"):
            assert server_cloudmap._cloudmap_branch("org/proj", branch) == "trunk", branch
        assert server_cloudmap._cloudmap_branch("org/proj", "dev") == "dev"
    loaded = []

    def load_cloudmap_db(project_id, branch, *args):
        loaded.append(branch)
        return None, None

    monkeypatch.setattr(cache, "get_cloudmap_proxy", lambda *args, **kw: None)
    monkeypatch.setattr(cache, "load_cloudmap_db", load_cloudmap_db)
    with server.app.test_request_context():
        for branch in (None, "HEAD", "dev"):
            cache.get_cloudmap_view("org/proj", branch)
    assert loaded == ["trunk", "trunk", "dev"]


def test_a_view_naming_no_file_reads_the_current_cloudmaps_own(monkeypatch):
    """Without a proxy, ``/types?cloudmap=`` naming the current cloudmap's
    checkout reads that cloudmap's file, as ``/cloudmap/graph`` and analysis do, and
    any other project's ``cloudmap.yaml``."""
    from unfurl.server import cache

    monkeypatch.setattr(
        server_cloudmap,
        "_current_cloudmap_local_path",
        lambda project_id: "maps/cm.yaml" if project_id == "local:cm" else None,
    )
    monkeypatch.setattr(server_cloudmap, "guess_branch", lambda project_id, args: "main")
    monkeypatch.setattr(cache, "get_cloudmap_proxy", lambda *args, **kw: None)
    loaded = []

    def load_cloudmap_db(project_id, branch, file_name, *args):
        loaded.append(file_name)
        return None, None

    monkeypatch.setattr(cache, "load_cloudmap_db", load_cloudmap_db)
    with server.app.test_request_context():
        cache.get_cloudmap_types("local:cm", None)
        cache.get_cloudmap_types("org/proj", None)
    # load_cloudmap_db reads cloudmap.yaml for none
    assert loaded == ["maps/cm.yaml", None]
