"""Cloudmap URLs: normalizing, joining and templating them, and finding records by them."""

from unfurl.tosca_plugins.cloudmap_defs import (
    Artifact,
    is_label,
    join_resource_url,
    TypeRefs,
)
from unfurl.util import change_cwd, API_VERSION
from unfurl.cloudmap import (
    CloudMap,
    CloudMapDB,
)

from tests.cloudmap_utils import (
    OpenStore,
    MemoryStore,
    expected_cloudmap,
)


def test_is_label():
    # labels: word chars, '-', '.'
    assert is_label("web")
    assert is_label("Database")
    assert is_label(".gitlab-ci.yml")  # dotted file names look like labels
    assert is_label("software.Nginx")
    # not labels: urls, paths, global type ids (contain ':' '/' '@')
    assert not is_label("")
    assert not is_label("git://example.com/repo.git")
    assert not is_label("pkg:oci/nginx")
    assert not is_label("ensemble/ensemble.yaml")
    assert not is_label("CronicleApp@unfurl.cloud/onecommons/blueprints/cronicle")


def test_typed_urls_fromdict_and_asdict():
    tr = TypeRefs({"software.Nginx": {"version": "1.25"}})

    # 1. plain url form: url -> ("", url)
    d = TypeRefs.urls_fromdict({"git://example.com/repo.git": tr})
    assert d == {("", "git://example.com/repo.git"): tr}
    assert TypeRefs.urls_asdict(d) == {"git://example.com/repo.git": tr.asdict()}

    # 2. label with a plain typeRefs map (keys are type names) -> (label, "")
    d = TypeRefs.urls_fromdict({"Database": {"PostgresDB@ns/x": None}})
    assert d == {("Database", ""): TypeRefs({"PostgresDB@ns/x": None})}
    assert TypeRefs.urls_asdict(d) == {"Database": {"PostgresDB@ns/x": None}}

    # 3. label with a nested {url: typeRefs} map -> (label, url) per nested url
    d = TypeRefs.urls_fromdict({"the_db": {"git://example.com/db.git": None}})
    assert d == {("the_db", "git://example.com/db.git"): TypeRefs(None)}
    assert TypeRefs.urls_asdict(d) == {"the_db": {"git://example.com/db.git": None}}

    # 4. keys_are_urls=True: skip is_label, dotted file names stay url-parts
    d = TypeRefs.urls_fromdict(
        {".gitlab-ci.yml": {"cloudmap.artifacts.GitLabPipeline": None}},
        keys_are_urls=True,
    )
    assert d == {
        ("", ".gitlab-ci.yml"): TypeRefs({"cloudmap.artifacts.GitLabPipeline": None})
    }

    # 5. already-normalized (tuple keys) pass through unchanged
    tuple_keyed = {("lbl", "git://example.com/x.git"): tr}
    assert TypeRefs.urls_fromdict(tuple_keyed) == tuple_keyed


def test_normalize_url():
    # _normalize_url returns (cloudmap_url, key, path)
    normalize = CloudMapDB._normalize_url

    # json pointer fragment form
    assert normalize("#/services/https:~1~1example.com~1", "services") == (
        "",
        "https://example.com/",
        [],
    )
    assert normalize("#/artifacts/foo", "services") == ("", "#/artifacts/foo", [])
    # the keys after the record key are a path into the record
    assert normalize("#/services/blah/blah", "services") == ("", "blah", ["blah"])
    assert normalize("#/services/blah/a~1b/c", "services") == (
        "",
        "blah",
        ["a/b", "c"],
    )

    # opaque-key shorthand: first key has a ":" or "@" so the rest is the key
    assert normalize("service:https://example.com/", "services") == (
        "",
        "https://example.com/",
        [],
    )
    assert normalize("instantiation:https:foo.com/path#version", "instantiations") == (
        "",
        "https:foo.com/path#version",
        [],
    )
    assert normalize("type:Odoo@unfurl.cloud/onecommons/blueprints/odoo", "types") == (
        "",
        "Odoo@unfurl.cloud/onecommons/blueprints/odoo",
        [],
    )
    assert normalize("artifact:pkg:oci:docker.io/library/nginx", "artifacts") == (
        "",
        "pkg:oci:docker.io/library/nginx",
        [],
    )
    # percent-encoding in an opaque key is significant, don't decode it
    assert normalize(
        "artifact:git://example.com/foo.git#:ensemble-template.yaml%23spec/service_template",
        "artifacts",
    ) == (
        "",
        "git://example.com/foo.git#:ensemble-template.yaml%23spec/service_template",
        [],
    )

    # undelimited keys are percent-decoded
    assert normalize("component:Database", "components") == ("", "Database", [])
    assert normalize("component:a%2Fb", "components") == ("", "a/b", [])

    # delimited keys are used verbatim
    assert normalize("service:[https://x]", "services") == ("", "https://x", [])
    assert normalize("service:[https://x]/path", "services") == (
        "",
        "https://x",
        ["path"],
    )
    assert normalize("instantiation:foo/instantiated", "instantiations") == (
        "",
        "foo",
        ["instantiated"],
    )
    # nested brackets: the closing "]" is the one matching the opening "["
    assert normalize("component:[instantiation:[https://x]/foo]", "components") == (
        "",
        "instantiation:[https://x]/foo",
        [],
    )
    # the two equivalent forms in the schema reference resolve the same way
    expected = (
        "",
        "https://pipeline.com/myrepo/34",
        ["instantiated", "component:mycomponent@example.org:foo"],
    )
    assert (
        normalize(
            "#/instantiations/https:~1~1pipeline.com~1myrepo~134/instantiated/component:mycomponent@example.org:foo",
            "instantiations",
        )
        == expected
    )
    assert (
        normalize(
            "instantiation:[https://pipeline.com/myrepo/34]/instantiated/[component:mycomponent@example.org:foo]",
            "instantiations",
        )
        == expected
    )

    # the cloudmap document containing the record can be named explicitly
    assert normalize("cloudmap:[file:cm.yaml]:service:[https://x]", "services") == (
        "file:cm.yaml",
        "https://x",
        [],
    )
    assert normalize(
        "cloudmap:[git://github.com/cloudmap.git#:cloudmap.yaml]:service:https://x/1.2",
        "services",
    ) == ("git://github.com/cloudmap.git#:cloudmap.yaml", "https://x/1.2", [])
    # omitting it means this cloudmap
    assert normalize("cloudmap:service:[https://x]/path", "services") == (
        "",
        "https://x",
        ["path"],
    )

    # record type must match the section we're looking in
    assert normalize("artifact:x@y", "services") == ("", "artifact:x@y", [])
    assert normalize("bogus:x@y", "services") == ("", "bogus:x@y", [])
    assert normalize("cloudmap:[file:cm.yaml]:artifact:x@y", "services") == (
        "",
        "cloudmap:[file:cm.yaml]:artifact:x@y",
        [],
    )
    # not a pseudo-url at all
    assert normalize("pkg:oci:docker.io/library/nginx", "artifacts") == (
        "",
        "pkg:oci:docker.io/library/nginx",
        [],
    )
    assert normalize("https://example.com/", "services") == (
        "",
        "https://example.com/",
        [],
    )
    assert normalize("service:", "services") == ("", "service:", [])

    # malformed references are left alone
    for malformed in (
        "service:[https://x",  # missing the matching "]"
        "service:[https://x]junk",  # trailing characters after a delimited key
        "service:[https://x]/",  # trailing "/"
        "service:foo//bar",  # empty key
        "service:[]",  # empty delimited key
        "service:fo[o",  # undelimited bracket
        "cloudmap:[file:cm.yaml:service:x",  # unterminated cloudmap url
        "cloudmap:[file:cm.yaml]service:x",  # missing ":" after the cloudmap url
        "cloudmap:[]:service:x",  # empty cloudmap url
    ):
        assert normalize(malformed, "services") == ("", malformed, [])


def test_get_record_by_pseudo_url(tmp_path, open_store: OpenStore):
    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))

    repo_url = "git://unfurl.cloud/feb20a/dashboard.git"
    assert db.get_repository("repository:" + repo_url) is db.repositories[repo_url]

    artifact_url = "git://unfurl.cloud/onecommons/blueprints/odoo.git#:ensemble-template.yaml%23spec/service_template"
    assert db.get_artifact("artifact:" + artifact_url) is db.artifacts[artifact_url]

    service_url = "https://example.com/oodo"
    assert db.get_service("service:" + service_url) is db.services[service_url]

    inst_url = "git://unfurl.cloud/feb20a/dashboard.git#:environments/aws/onecommons/blueprints/odoo/odoo-aws-1/ensemble.yaml"
    assert (
        db.get_instantiation("instantiation:" + inst_url) is db.instantiations[inst_url]
    )

    type_name = "Odoo@unfurl.cloud/onecommons/blueprints/odoo"
    assert db.get_type("type:" + type_name) is db.types[type_name]
    # a plain (label-like) key
    relationship = "unfurl.relationships.ConnectsTo.AWSAccount"
    assert db.get_type("type:" + relationship) is db.types[relationship]
    # unprefixed keys still work
    assert db.get_type(type_name) is db.types[type_name]
    assert db.get_service(service_url) is db.services[service_url]
    # wrong record type doesn't resolve
    assert db.get_service("artifact:" + service_url) is None
    # a key path into the record is ignored, the record itself is returned
    assert (
        db.get_service(f"service:[{service_url}]/endpoints") is db.services[service_url]
    )


def test_get_record_by_cloudmap_url(tmp_path, open_store: OpenStore):
    cloudmap_path = tmp_path / "cloudmap.yaml"
    cloudmap_path.write_text(expected_cloudmap)
    db = open_store(str(cloudmap_path))
    assert db.path == str(cloudmap_path)

    service_url = "https://example.com/oodo"
    service = db.services[service_url]
    type_name = "Odoo@unfurl.cloud/onecommons/blueprints/odoo"

    def get_service(cloudmap_url: str):
        return db.get_service(f"cloudmap:[{cloudmap_url}]:service:{service_url}")

    # this cloudmap, named as a path or a file: url, absolute or relative to it
    assert get_service(str(cloudmap_path)) is service
    assert get_service("file:" + str(cloudmap_path)) is service
    assert get_service(cloudmap_path.as_uri()) is service
    assert get_service("cloudmap.yaml") is service
    assert get_service("file:cloudmap.yaml") is service
    assert get_service("file:./cloudmap.yaml") is service
    assert get_service(f"file:../{tmp_path.name}/cloudmap.yaml") is service
    # the directory containing it
    assert get_service(str(tmp_path)) is service
    assert get_service("file:.") is service
    assert (
        db.get_type(f"cloudmap:[{cloudmap_path}]:type:{type_name}")
        is db.types[type_name]
    )

    # another cloudmap document
    assert get_service("file:other.yaml") is None
    assert get_service(str(tmp_path / "sub" / "cloudmap.yaml")) is None
    assert get_service("git://github.com/cloudmap.git#:cloudmap.yaml") is None
    assert get_service("https://example.com/cloudmap.yaml") is None
    # a bare fragment or query isn't a document url
    assert get_service("#foo") is None
    assert get_service("?q") is None
    assert db.get_type(f"cloudmap:[file:other.yaml]:type:{type_name}") is None

    # a "file:" url percent-encodes what a bare path spells out
    spaced_path = tmp_path / "my map.yaml"
    spaced_path.write_text(expected_cloudmap)
    spaced = open_store(str(spaced_path))
    for cloudmap_url in (spaced_path.as_uri(), "file:my%20map.yaml", "my map.yaml"):
        assert (
            spaced.get_service(f"cloudmap:[{cloudmap_url}]:service:{service_url}")
            is not None
        )

    # a cloudmap that wasn't loaded from a file only matches the empty url
    in_memory = CloudMapDB("", contents=db.db, validate=False)
    assert not in_memory.path
    assert in_memory.get_service(f"service:{service_url}") is not None
    assert (
        in_memory.get_service(f"cloudmap:[cloudmap.yaml]:service:{service_url}") is None
    )

    # given contents, the path is just where the cloudmap came from -- it can
    # be relative (e.g. a path in a repository, as the server passes) and the
    # file it names is never read
    with change_cwd(str(tmp_path)):
        preloaded = CloudMapDB("cloudmap.yaml", contents=db.db, validate=False)
        assert preloaded.path == "cloudmap.yaml"
        for cloudmap_url in ("cloudmap.yaml", "file:cloudmap.yaml", "file:."):
            ref = f"cloudmap:[{cloudmap_url}]:service:{service_url}"
            assert preloaded.get_service(ref) is not None
        ref = f"cloudmap:[other.yaml]:service:{service_url}"
        assert preloaded.get_service(ref) is None
        # the file at that path exists but isn't loaded
        empty = CloudMapDB("cloudmap.yaml", contents=CloudMapDB.make_empty_cloudmap())
        assert not empty.services and not empty.repositories


def test_join_resource_url_merges_query_params_with_join_precedence():
    merged = join_resource_url(
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest&source=base",
        "?tag=1.0&new=value",
    )
    assert (
        merged
        == "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&source=base&tag=1.0&new=value"
    )


def test_join_resource_url_replaces_repeated_base_key_with_join_values():
    merged = join_resource_url(
        "pkg:oci/name?tag=base1&tag=base2&keep=yes", "?tag=a&tag=b"
    )
    assert merged == "pkg:oci/name?keep=yes&tag=a&tag=b"


def test_join_resource_url_uri_template_version_keys():
    """A version key that is a URI template sets the url part its operator names."""
    # "?" starts a query string, "&" continues one -- either way the parameters
    # the expression sets replace the base's, like literal query keys do
    purl = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest"
    merged = "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo{&tag}"
    assert join_resource_url(purl, "{?tag}") == merged
    assert join_resource_url(purl, "{&tag}") == merged
    assert (
        join_resource_url("pkg:oci/name?tag=base1&tag=base2&keep=yes", "{?tag,digest}")
        == "pkg:oci/name?keep=yes{&tag,digest}"
    )
    assert (
        join_resource_url("https://example.com/app", "{?tag}")
        == "https://example.com/app{?tag}"
    )
    assert (
        join_resource_url("https://example.com/app?a=1#frag", "{?tag}")
        == "https://example.com/app?a=1{&tag}#frag"
    )
    # a url has one query and one fragment, so an expression setting the same
    # part of the base is replaced, not appended to
    assert (
        join_resource_url("https://example.com/app{?tag,digest}", "{?tag}")
        == "https://example.com/app{?tag}"
    )
    assert (
        join_resource_url("https://example.com/app?a=1{&tag}", "{?tag}")
        == "https://example.com/app?a=1{&tag}"
    )
    assert (
        join_resource_url("https://example.com/app{#version}", "{#v2}")
        == "https://example.com/app{#v2}"
    )
    # "#" is the fragment, "/", ";" and "." extend the path
    assert (
        join_resource_url("https://example.com/app#v1", "{#version}")
        == "https://example.com/app{#version}"
    )
    assert join_resource_url("git://x.com/r.git", "{#branch}") == (
        "git://x.com/r.git{#branch}"
    )
    assert (
        join_resource_url("https://example.com/app?a=1", "{/segment}")
        == "https://example.com/app{/segment}?a=1"
    )
    assert (
        join_resource_url("https://example.com/app", "{;matrix}")
        == "https://example.com/app{;matrix}"
    )
    assert (
        join_resource_url("https://example.com/app", "{.label}")
        == "https://example.com/app{.label}"
    )
    # "+" can expand into a whole url, so the key is used as-is
    assert join_resource_url("https://example.com/app", "{+urlvar}") == "{+urlvar}"
    assert join_resource_url("git://a.com/x.git", "{+urlvar}") == "{+urlvar}"
    # the default operator expands to a single percent-encoded value, so the key
    # is merged like a bare version key: a git ref for a git url, else as-is
    assert join_resource_url("https://example.com/app", "{version}") == "{version}"
    assert join_resource_url("git://a.com/x.git", "{version}") == (
        "git://a.com/x.git#{version}"
    )
    assert join_resource_url("git://a.com/x.git#:f.yaml", "{version}") == (
        "git://a.com/x.git#{version}:f.yaml"
    )
    # the operators RFC 6570 reserves aren't valid, so those keys are plain too
    assert (
        join_resource_url("git://a.com/x.git", "{=var}") == "git://a.com/x.git#{=var}"
    )
    assert join_resource_url("https://example.com/app", "{,var}") == "{,var}"


def test_uri_template_artifact_urls():
    """Artifact keys can be URI templates; an expression isn't a label."""
    assert Artifact(url="git://a.com/x.git{#ref}").get_repository_url() == (
        "git://a.com/x.git{#ref}"
    )
    # an expression can expand into the ".git" suffix, so it isn't added
    assert Artifact(url="git://a.com/x{#ref}#v1.0:.").get_repository_url() == (
        "git://a.com/x{#ref}"
    )
    assert Artifact(url="git://a.com/x#v1.0:.").get_repository_url() == (
        "git://a.com/x.git"
    )
    # a template key is not a label, so it is treated as a url (rust's is_url()
    # makes the same distinction)
    assert not is_label("{+urlvar}")
    assert not is_label("docker.io/{name}")
    assert not is_label("{version}")
    assert is_label("v1.0")


def test_uri_template_record_keys(memory_store: MemoryStore):
    """URI templates are usable as record keys, including as version keys."""
    doc = {
        "apiVersion": API_VERSION,
        "kind": "CloudMap",
        "artifacts": {
            "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest": {
                "versions": {"{?tag}": {}}
            },
            # a template can expand into the whole url, including the scheme
            "{+urlvar}": {},
        },
        "services": {
            "https://example.com/app": {"versions": {"{#version}": {}}},
        },
    }
    db = memory_store(doc)
    assert set(db.artifacts) == {
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo&tag=latest",
        "pkg:oci/odoo?repository_url=docker.io/bitnami/odoo{&tag}",
        "{+urlvar}",
    }
    assert set(db.services) == {
        "https://example.com/app",
        "https://example.com/app{#version}",
    }
    # and they can be looked up by pseudo-URL
    assert db.get_artifact("artifact:{+urlvar}") is db.artifacts["{+urlvar}"]
    version_url = "https://example.com/app{#version}"
    assert db.get_service(f"service:[{version_url}]") is db.services[version_url]


def test_cloudmap_schema_typed_url_keys():
    """A typedURLs key is a url, a URI template or a type name -- never two of them.

    The nested ``{label: {url: typeRef}}`` form is a ``oneOf`` between a map of
    type names and a map of urls, so a key matching both patterns invalidates
    the whole document.
    """
    from unfurl.util import UnfurlSchemaError

    def validates(references) -> bool:
        doc = {
            "apiVersion": API_VERSION,
            "kind": "CloudMap",
            "artifacts": {"pkg:oci/x": {"references": references}},
        }
        try:
            CloudMapDB("cloudmap.yaml", contents=doc, validate=True)
            return True
        except UnfurlSchemaError:
            return False

    for key in (
        "git://x/r.git",  # a url
        "pkg:oci/n",
        "{+urlvar}",  # a URI template, which is a url, not a type name
        "{?tag}",
        "software.Nginx",  # a type name
        "WebApp@unfurl.cloud/onecommons/std:generic",
    ):
        assert validates({"the_db": {key: None}}), key
        assert validates({key: None}), key
    # a label is only a key of the outer map, and whitespace is never a key
    assert validates({"the_db": None})
    assert not validates({"has space": None})
    assert not validates({"the_db": {"has space": None}})


def test_is_git_url():
    """Test the _is_git_url static method with various URL formats."""
    from unfurl.cloudmap import CloudMap

    # git scheme or .git suffix
    assert CloudMap._is_git_url("git://github.com/org/repo") is True
    assert CloudMap._is_git_url("git+https://github.com/org/repo") is True
    assert CloudMap._is_git_url("git+ssh://github.com/org/repo") is True
    assert CloudMap._is_git_url("https://github.com/org/repo.git") is True
    assert CloudMap._is_git_url("https://example.com/repo.git") is True
    assert CloudMap._is_git_url("https://example.com/repo.git#:path/file") is True
    # github.com "org/repo" paths are treated as git repos even without .git
    assert CloudMap._is_git_url("https://github.com/org/repo") is True
    assert CloudMap._is_git_url("https://github.com/org/repo/subdir") is True
    # unfurl.cloud project paths (no hyphen) are git repos too
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo") is True
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo/name") is True
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo-name") is True
    assert CloudMap._is_git_url("https://unfurl.cloud/org/repo/-/pipelines") is False
    # other hosts without a git scheme or .git suffix are not git URLs
    assert CloudMap._is_git_url("https://gitlab.com/org/repo") is False
    assert CloudMap._is_git_url("https://example.com/service") is False
    assert (
        CloudMap._is_git_url("pkg:oci/nginx?repository_url=docker.io/library/nginx")
        is False
    )


def test_find_host_config_longest_path_match():
    """_find_host_config should prefer the host whose URL path is the longest prefix match."""
    hosts = {
        "broad": {"url": "https://gitlab.com", "type": "gitlab"},
        "org": {"url": "https://gitlab.com/myorg", "type": "gitlab"},
        "team": {"url": "https://gitlab.com/myorg/team", "type": "gitlab"},
        "other": {"url": "https://other.com/foo", "type": "gitlab"},
    }

    # Exact org match
    name, config = CloudMap._find_host_config(hosts, "gitlab.com", "myorg/repo")
    assert name == "org"

    # Deeper path matches team
    name, config = CloudMap._find_host_config(hosts, "gitlab.com", "myorg/team/repo")
    assert name == "team"

    # Path not under any org falls back to broad
    name, config = CloudMap._find_host_config(hosts, "gitlab.com", "other-org/repo")
    assert name == "broad"

    # No hostname match
    name, config = CloudMap._find_host_config(hosts, "example.com", "foo")
    assert config is None

    # No path given — broad wins as fallback
    name, config = CloudMap._find_host_config(hosts, "gitlab.com")
    assert name == "broad"

    # Different host entirely
    name, config = CloudMap._find_host_config(hosts, "other.com", "foo/bar")
    assert name == "other"

    # Single host, no path in config — always matches
    single = {"only": {"url": "https://gitlab.com", "type": "gitlab"}}
    name, config = CloudMap._find_host_config(single, "gitlab.com", "anything/here")
    assert name == "only"


def test_matches_source_by_branch():
    from unfurl.cloudmap.provenance import ProvenanceTrackingContext

    matches = ProvenanceTrackingContext.matches_source
    repo = "git://example.com/r.git"
    assert matches(f"{repo}#:f.yaml", repo)
    assert matches(f"{repo}#feature:f.yaml", f"{repo}#feature")
    # each branch collects only its own files
    assert not matches(f"{repo}#feature:f.yaml", repo)
    assert not matches(f"{repo}#:f.yaml", f"{repo}#feature")
    assert not matches(f"{repo}#feature2:f.yaml", f"{repo}#feature")
    # a file's url doesn't collect other paths
    assert not matches(f"{repo}#feature:f.yaml.bak", f"{repo}#feature:f.yaml")
