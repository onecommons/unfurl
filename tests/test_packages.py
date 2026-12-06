import json
import os
import shutil
import sys
import traceback
from unittest import mock
from click.testing import CliRunner
from unfurl.__main__ import cli
from unfurl.job import JobOptions, Runner
import git
import pytest
from toscaparser.common.exception import FatalToscaImportError
from unfurl.localenv import LocalEnv
from unfurl.lock import Lock
from unfurl.packages import (
    PackageSpec,
    Package,
    ProxiedRepo,
    get_package_id_from_url,
    get_package_from_url,
    reverse_rules_for_canonical,
    find_canonical,
    is_semver,
    package_id_to_url,
    resolve_package,
)
from unfurl.repo import GitRepo, Repo, RepoView, get_remote_refs, get_remote_tags
from toscaparser.repositories import Repository
from unfurl.util import UnfurlError, taketwo
from unfurl.yamlmanifest import YamlManifest
from unfurl.yamlloader import get_tags_from_proxy


def _build_package_specs(env_package_spec):
    if isinstance(env_package_spec, PackageSpec):
        return [env_package_spec]
    package_specs = []
    for key, value in taketwo(env_package_spec.split()):
        package_specs.append(PackageSpec(key, value, None))
    return package_specs


def _apply_package_rules(test_url, env_package_spec):
    package_specs = _build_package_specs(env_package_spec)
    package = get_package_from_url(test_url)
    assert package
    changed = PackageSpec.update_package(package_specs, package)
    return package, package_specs


def test_package_rules():
    test_url = "https://unfurl.cloud/onecommons/blueprints/wordpress"
    env_package_spec = "gitlab.com/onecommons/* unfurl.cloud/onecommons/* unfurl.cloud/onecommons/* http://tunnel.abreidenbach.com:3000/onecommons/*#main"
    package, package_specs = _apply_package_rules(test_url, env_package_spec)
    assert (
        package.url
        == "http://tunnel.abreidenbach.com:3000/onecommons/blueprints/wordpress#main"
    )
    assert env_package_spec == " ".join([p.as_env_value() for p in package_specs])

    package, package_specs = _apply_package_rules(
        "https://gitlab.com/onecommons/unfurl-types", env_package_spec
    )
    assert (
        package.url
        == "http://tunnel.abreidenbach.com:3000/onecommons/unfurl-types#main"
    )

    env_package_spec = """unfurl.cloud/onecommons/* staging.unfurl.cloud/onecommons/*
    gitlab.com/onecommons/* staging.unfurl.cloud/onecommons/*
    app.dev.unfurl.cloud/* staging.unfurl.cloud/*
    staging.unfurl.cloud/onecommons/* #main"""

    package, package_specs = _apply_package_rules(
        "https://app.dev.unfurl.cloud/onecommons/unfurl-types", env_package_spec
    )
    assert (
        package.url == "https://staging.unfurl.cloud/onecommons/unfurl-types.git#main"
    )
    assert " ".join(env_package_spec.split()) == " ".join([
        p.as_env_value() for p in package_specs
    ])

    package, package_specs = _apply_package_rules(
        "https://app.dev.unfurl.cloud/onecommons/unfurl-types.git", env_package_spec
    )
    assert (
        package.url == "https://staging.unfurl.cloud/onecommons/unfurl-types.git#main"
    )

    package, package_specs = _apply_package_rules(
        "https://staging.unfurl.cloud/onecommons/unfurl-types", env_package_spec
    )
    assert package.url == "https://staging.unfurl.cloud/onecommons/unfurl-types#main"

    package, package_specs = _apply_package_rules(
        "https://app.dev.unfurl.cloud/user/dashboard", env_package_spec
    )
    assert package.url == "https://staging.unfurl.cloud/user/dashboard.git"

    with pytest.raises(UnfurlError) as err:
        _apply_package_rules(
            "https://app.dev.unfurl.cloud/user/dashboard",
            "http://tunnel.abreidenbach.com:3000/onecommons/* #main",
        )
    assert "Malformed package spec" in str(err)

    unfurl_spec = PackageSpec(
        "github.com/onecommons/unfurl", "file:///home/unfurl/unfurl", None
    )
    unfurl_package = Package(
        "github.com/onecommons/unfurl", "https://github.com/onecommons/unfurl", "v0.9.1"
    )
    assert unfurl_package.url
    changed = PackageSpec.update_package([unfurl_spec], unfurl_package)
    assert changed
    assert unfurl_package.url == "file:///home/unfurl/unfurl"

    # no wildcard in rule setting revision
    env_package_spec = """unfurl.cloud/onecommons/* staging.unfurl.cloud/onecommons/*
    gitlab.com/onecommons/* staging.unfurl.cloud/onecommons/*
    app.dev.unfurl.cloud/* staging.unfurl.cloud/*
    staging.unfurl.cloud/onecommons/unfurl-types #main"""

    package, package_specs = _apply_package_rules(
        "https://staging.unfurl.cloud/onecommons/unfurl-types", env_package_spec
    )
    assert package.url == "https://staging.unfurl.cloud/onecommons/unfurl-types#main"
    assert " ".join(env_package_spec.split()) == " ".join([
        p.as_env_value() for p in package_specs
    ])

    package, package_specs = _apply_package_rules(
        "staging.unfurl.cloud/onecommons/unfurl-types", env_package_spec
    )
    assert (
        package.url == "https://staging.unfurl.cloud/onecommons/unfurl-types.git#main"
    )

    for head_package_spec in [
        PackageSpec(
            "unfurl.cloud/onecommons/std", "https://gitlab.com/onecommons/std", "HEAD"
        ),
        "unfurl.cloud/onecommons/std https://gitlab.com/onecommons/std#HEAD",
    ]:
        package, package_specs = _apply_package_rules(
            "unfurl.cloud/onecommons/std", head_package_spec
        )
        assert package.url == "https://gitlab.com/onecommons/std"
        assert not package.revision
        assert package.locked

    package, package_specs = _apply_package_rules(
        "unfurl.cloud/onecommons/std", "unfurl.cloud/onecommons/std #HEAD"
    )
    assert package.url == "https://unfurl.cloud/onecommons/std.git"
    assert not package.revision
    assert package.locked

    package, package_specs = _apply_package_rules(
        "https://staging.unfurl.cloud/onecommons/unfurl-types#:v2", env_package_spec
    )
    # note: v2 is different package to #main rule isn't applied
    assert package.url == "https://staging.unfurl.cloud/onecommons/unfurl-types#:v2"


def test_find_canonical():
    rules = "gitlab.com/onecommons/* staging.unfurl.cloud/onecommons/* unfurl.cloud/onecommons/* staging.unfurl.cloud/onecommons/*"
    specs = _build_package_specs(rules)
    assert len(specs) == 2
    canonical = "unfurl.cloud"
    assert reverse_rules_for_canonical(specs, canonical) == [
        PackageSpec("staging.unfurl.cloud/onecommons/*", "unfurl.cloud/onecommons/*")
    ]
    namespaces = [
        "staging.unfurl.cloud/onecommons/std:dns_services",
        "unfurl.cloud/onecommons/std",
        "gitlab.com/onecommons/blueprints/wordpress",
        "gitlab.com/some-user",
    ]
    expected = [
        "unfurl.cloud/onecommons/std:dns_services",
        "unfurl.cloud/onecommons/std",
        "unfurl.cloud/onecommons/blueprints/wordpress",
        "gitlab.com/some-user",
    ]
    for namespace_id, expected in zip(namespaces, expected):
        assert expected == find_canonical(specs, canonical, namespace_id)


def test_find_canonical_reverses_an_exact_rule():
    # the rule that points std at a mirror: types loaded from it are named for std
    specs = _build_package_specs("unfurl.cloud/onecommons/std https://gitlab.com/onecommons/std")
    canonical = "unfurl.cloud"
    for namespace_id, expected in [
        ("gitlab.com/onecommons/std:aws/compute", "unfurl.cloud/onecommons/std:aws/compute"),
        ("gitlab.com/onecommons/std", "unfurl.cloud/onecommons/std"),
        ("gitlab.com/onecommons/unfurl-types", "gitlab.com/onecommons/unfurl-types"),
    ]:
        assert find_canonical(specs, canonical, namespace_id) == expected


@pytest.mark.parametrize(
    "file, qualifier",
    [
        ("ensemble-template.yaml", ""),
        ("ensemble-template.yaml#spec/service_template", ""),
        ("aws.yaml", ":aws"),
        ("aws.yaml#spec/service_template", ":aws"),
    ],
)
def test_a_namespace_is_its_file_without_the_fragment(file, qualifier):
    """A fragment picks a part of a file, but its types are the file's,
    named as the cloudmap names them."""
    from unfurl.graphql import get_namespace_id

    info = dict(
        path="",
        repository="odoo",
        root="https://unfurl.cloud/onecommons/blueprints/odoo.git",
        file=file,
        namespace_uri=None,
    )
    assert get_namespace_id("", info) == "unfurl.cloud/onecommons/blueprints/odoo" + qualifier


def test_package_id_from_url():
    test_cases = [
        ("github.com/labstack/echo/v4", "https://github.com/labstack/echo.git#v4"),
        (
            "example.com/monorepo/foo/bar/v2",
            "https://example.com/monorepo/foo/bar.git#v2",
        ),
        (
            "example.com/monorepo.git/foo/bar/v2",
            "https://example.com/monorepo.git#foo/bar/v2:foo/bar",
        ),
        (
            "github.com/aws/aws-sdk-go-v2/service/amp",
            "https://github.com/aws/aws-sdk-go-v2.git#:service/amp",
        ),
        (
            "gitlab.com/onecommons/unfurl-types.git/v2",
            "https://gitlab.com/onecommons/unfurl-types.git#v2",
        ),
        ("github.com/labstack/echo.git/v4", "https://github.com/labstack/echo.git#v4"),
    ]
    for package_id, expected_url in test_cases:
        url = package_id_to_url(package_id)
        assert url == expected_url


SAVE_TMP = os.getenv("UNFURL_TEST_TMPDIR")


def test_remote_refs():
    # the tags and the default branch come back from one ls-remote: `--tags`
    # would filter HEAD (and so the symref) out of the response, so the tags
    # are requested by ref pattern instead.
    refs = get_remote_refs("https://gitlab.com/onecommons/std.git", "v*")
    assert refs.tags, refs
    assert all(tag.startswith("v") for tag in refs.tags), refs.tags
    assert refs.default_branch == "main", refs.default_branch


def _tagged_repo(path, tags) -> str:
    repo = git.Repo.init(path)
    repo.index.commit("tagged")
    for tag in tags:
        repo.create_tag(tag)
    return str(path)


def test_remote_tags_are_newest_first(tmp_path):
    """A release sorts above its pre-releases, and pre-release numbers
    compare as numbers."""
    tags = ["v1.0.0-alpha.1", "v1.0.0", "v1.0.0-alpha.10", "v0.9.0", "v1.0.0-alpha.2", "v1.0.1"]
    repo = _tagged_repo(tmp_path / "repo", tags)
    assert get_remote_tags(repo, "v*") == [
        "v1.0.1",
        "v1.0.0",
        "v1.0.0-alpha.10",
        "v1.0.0-alpha.2",
        "v1.0.0-alpha.1",
        "v0.9.0",
    ]


@pytest.mark.parametrize(
    "tags, latest, earliest",
    [
        (["v1.0.0-alpha.1", "v1.0.0", "v1.0.1", "v1.1.0-rc.1"], "1.0.1", "1.0.0"),
        (["v1.0.0-alpha.1", "v1.0.0-alpha.2"], "1.0.0-alpha.2", "1.0.0-alpha.1"),
        (["v0.9.0", "v1.0.0-rc.1"], "0.9.0", "0.9.0"),
        (["v1.0.0-1", "v1.0.0-2"], "1.0.0-2", "1.0.0-1"),
        (["v1.0-rc.1", "v0.0.0-rc.1", "vnext"], "", ""),
    ],
)
def test_latest_semver_prefers_releases(tmp_path, tags, latest, earliest):
    """Pre-releases count only if there's nothing else; a tag
    TOSCAVersionProperty would reject doesn't count."""
    package = Package("", _tagged_repo(tmp_path / "repo", tags), None)
    assert package.find_latest_semver_from_repo(get_remote_tags) == latest
    package.missing = True
    assert package.find_latest_semver_from_repo(get_remote_tags) == earliest


@pytest.mark.parametrize(
    "fragment, prefix", [("", "v"), ("#:foo", "foo/v"), ("#:foo/v2", "foo/v2")]
)
def test_version_tag_prefix(fragment, prefix):
    package = Package("", "https://example.com/repo.git" + fragment, None)
    assert package.version_tag_prefix() == prefix


def test_a_major_version_path_takes_its_own_tags(tmp_path):
    """A repository path ending in a major version, as Go lays out a module's
    later major versions, takes only that major version's tags and names its
    revision's tag the same way."""
    tags = ["foo/v1.0.0", "foo/v2.0.0", "foo/v2.1.0", "foo/v20.0.0", "v3.0.0"]
    package = Package("", _tagged_repo(tmp_path / "repo", tags) + "#:foo/v2", None)
    assert package.find_latest_semver_from_repo(get_remote_tags) == "2.1.0"
    package.revision = "2.1.0"
    assert package.revision_tag == "foo/v2.1.0"
    # unchecked remote: the checkout's tag stands in
    unchecked = Package("", "https://example.com/repo.git#:foo/v2", None)
    assert unchecked.set_version_from_repo(lambda url, pattern: None, "foo/v2.1.0")
    assert unchecked.revision == "2.1.0"


@pytest.mark.parametrize(
    "package_id, fragment, tags, revision_tag",
    [
        ("example.org/pkg/v2", "#v2", ["v1.0.0", "v2.0.0", "v2.1.0", "v3.0.0"], "v2.1.0"),
        (
            "example.org/repo.git/foo/v2",
            "#foo/v2:foo",
            ["foo/v1.0.0", "foo/v2.1.0", "foo/v3.0.0", "v2.2.0"],
            "foo/v2.1.0",
        ),
    ],
)
def test_a_major_version_package_takes_its_own_tags(
    tmp_path, package_id, fragment, tags, revision_tag
):
    """A package id ending in a major version, as package_id_to_url turns
    into a url, takes only that major version's tags."""
    url = _tagged_repo(tmp_path / "repo", tags) + fragment
    package = Package(package_id, url, None)
    assert package.set_version_from_repo(get_remote_tags)
    assert package.revision_tag == revision_tag


def test_is_semver():
    assert is_semver("1.0.0") and is_semver("v1.2")
    for unreleased in ["0.9.0", "1.0.0-rc.1", "1.0.0-1"]:
        assert not is_semver(unreleased) and is_semver(unreleased, True), unreleased
    for invalid in ["0.0.0-rc.1", "1.0-rc.1", "18.0.abc", "next"]:
        assert not is_semver(invalid, True), invalid


# setuptools-scm writes a v1.3.0-beta.1 tag as "1.3.0b1", which semver parsers
# rejected: a pre-release unfurl then never satisfied a std that required v1.3.0
@pytest.mark.parametrize(
    "installed, semver, prerelease, satisfies",
    [
        ("1.3.0", "1.3.0", "1.3.0", True),
        ("1.3.1.dev5", "1.3.1", "1.3.2-dev.5", True),
        ("1.3.0b1", "1.3.0-b1", "1.3.0-b1", True),
        ("1.3.0b2.dev5", "1.3.0-b2", "1.3.0-b2.dev.5", True),
        ("1.3.0rc1", "1.3.0-rc1", "1.3.0-rc1", True),
        ("1.2.1.dev1305", "1.2.1", "1.2.2-dev.1305", False),
    ],
)
def test_installed_version_as_semver(installed, semver, prerelease, satisfies):
    import unfurl

    with mock.patch.object(unfurl, "_dist_version", return_value=installed):
        assert unfurl.semver_version() == semver
        assert unfurl.semver_prerelease() == prerelease
        # --version-check passes the installed version to a remote unfurl
        assert unfurl.version_tuple(installed) == unfurl.version_tuple()
        running = Package("github.com/onecommons/unfurl", "file:/unfurl", semver)
        required = Package(
            "github.com/onecommons/unfurl",
            "https://github.com/onecommons/unfurl",
            "v1.3.0",
        )
        assert bool(running.compare_versions(required)) is satisfies


def test_remote_tags():
    # test:
    # * following multiple UNFURL_PACKAGE_RULES
    # * resolving remote tags work
    package_id, url, revision = get_package_id_from_url("unfurl.cloud/onecommons/*")
    assert package_id, (package_id, revision, url)
    assert not url, (package_id, revision, url)
    types_url = "https://unfurl.cloud/onecommons/std"
    latest_version_tag = Package("", types_url, None).find_latest_semver_from_repo(
        get_remote_tags
    )
    assert latest_version_tag
    # replace gitlab.com/onecommons packages unfurl.cloud/onecommons packages
    package_rules_envvar = "gitlab.com/onecommons/* unfurl.cloud/onecommons/*"
    runner = CliRunner()
    try:
        UNFURL_PACKAGE_RULES = os.environ.get("UNFURL_PACKAGE_RULES")
        with runner.isolated_filesystem(SAVE_TMP) as test_dir:
            if SAVE_TMP:
                print("saving to", test_dir)
            os.environ["UNFURL_PACKAGE_RULES"] = package_rules_envvar
            result = runner.invoke(
                cli,
                [
                    "--home",
                    "",
                    "clone",
                    "--mono",
                    "--skeleton=dashboard",
                    "--use-deployment-blueprint=testing",
                    "https://gitlab.com/onecommons/project-templates/application-blueprint.git",
                ],
            )
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )

            localConfig = LocalEnv("application-blueprint").project.localConfig
            localConfig.config.config["environments"] = dict(
                defaults={
                    "repositories": {
                        "gitlab.com/onecommons/std": dict(
                            url=f"https://gitlab.com/onecommons/std.git#v{latest_version_tag}"
                        )
                    }
                }
            )
            localConfig.config.save()

            result = runner.invoke(
                cli, ["--home", "", "plan", "--starttime=1", "application-blueprint"]
            )

            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            assert result.exit_code == 0, result
            # check that it actually used a proxied repo with the expected tag
            std_repo = Repo.make_repo("application-blueprint/std")
            assert isinstance(std_repo, ProxiedRepo), (
                "expected std clone or proxied package"
            )
            assert std_repo.find_remote_url(url=types_url) is not None, (
                f"std repo origin doesn't match {types_url}: "
                f"{std_repo!r} url={getattr(std_repo, 'url', None)!r}"
            )
            assert std_repo.current_tag == "v" + latest_version_tag, (
                std_repo.current_tag
            )

            # add a rule to set the version to the "main" branch
            os.environ["UNFURL_PACKAGE_RULES"] = (
                package_rules_envvar + " unfurl.cloud/onecommons/* #main"
            )
            result = runner.invoke(
                cli,
                [
                    "--home",
                    "",
                    "plan",
                    "--starttime=1",
                    "application-blueprint",
                ],
            )

            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            assert result.exit_code == 0, result
            # The rule change to `#main` (a non-semver ref) forces
            # `LocalEnv.find_or_create_working_dir` to convert the proxied repo to a git repo and checkout main
            std_repo = Repo.make_repo("application-blueprint/std")
            assert std_repo is not None
            assert std_repo.current_tag != "v" + latest_version_tag, (
                std_repo.current_tag
            )

    finally:
        if UNFURL_PACKAGE_RULES is None:
            os.environ.pop("UNFURL_PACKAGE_RULES", None)
        else:
            os.environ["UNFURL_PACKAGE_RULES"] = UNFURL_PACKAGE_RULES


def test_get_tags_from_proxy():
    tags = get_tags_from_proxy("unfurl.cloud/onecommons/blueprints/baserow")
    assert tags == ["v1.0.0", "v0.1.0"]
    # make missing packages return None instead of empty list:
    tags = get_tags_from_proxy("unfurl.cloud/onecommons/blueprints/nonexistent")
    assert tags is None
    tags = get_tags_from_proxy("https://gitlab.com/onecommons/std.git")
    assert tags[-1] == "v1.0.0", tags


_ENSEMBLE_TPL = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    repositories:
      unfurl:
        url: https://github.com/onecommons/unfurl
        revision: %s
    imports:
      - repository: unfurl
        file: configurators/templates/dns.yaml
"""
ENSEMBLE_UNFURL_UNRELEASED = _ENSEMBLE_TPL % "v0.9.1"
ENSEMBLE_UNFURL_PAST = _ENSEMBLE_TPL % "v1.0"
ENSEMBLE_UNFURL_FUTURE = _ENSEMBLE_TPL % "2.0"

def test_unfurl_dependencies():
    assert YamlManifest(ENSEMBLE_UNFURL_UNRELEASED) # warns
    assert YamlManifest(ENSEMBLE_UNFURL_PAST) # ok
    with pytest.raises(UnfurlError) as err:
        YamlManifest(ENSEMBLE_UNFURL_FUTURE)  # fails
    assert "was specified but the running version is" in str(err)


def test_unfurl_head_rule(tmp_path):
    ensemble_path = tmp_path / "ensemble.yaml"
    ensemble_path.write_text(ENSEMBLE_UNFURL_FUTURE)
    with pytest.raises(UnfurlError) as err:
        LocalEnv(str(ensemble_path), homePath="").get_manifest()
    assert "was specified but the running version is" in str(err)

    local_env = LocalEnv(
        str(ensemble_path),
        homePath="",
        overrides={"UNFURL_PACKAGE_RULES": "github.com/onecommons/unfurl #HEAD"},
    )
    assert local_env.get_manifest()


_HEAD_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    repositories:
      std:
        url: https://unfurl.cloud/onecommons/std.git#v1.0.0
%s
    imports:
      - file: types.yaml
        repository: std
%s
    topology_template: {}
%s
"""


@pytest.fixture
def head_pkg(tmp_path):
    """A package checkout outside the project whose main branch is ahead of its v1.0.0 tag."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    repo = git.Repo.init(pkg, initial_branch="main")
    with repo.config_writer() as config:
        config.set_value("user", "name", "test")
        config.set_value("user", "email", "test@example.com")
    (pkg / "types.yaml").write_text(
        "node_types:\n  FromTag: {derived_from: tosca.nodes.Root}\n"
    )
    repo.index.add(["types.yaml"])
    repo.index.commit("v1")
    repo.create_tag("v1.0.0")
    (pkg / "types.yaml").write_text(
        "imports:\n  - nested.yaml\n"
        "node_types:\n  FromMain: {derived_from: tosca.nodes.Root}\n"
    )
    (pkg / "nested.yaml").write_text(
        "node_types:\n  FromMainNested: {derived_from: tosca.nodes.Root}\n"
    )
    repo.index.add(["types.yaml", "nested.yaml"])
    repo.index.commit("main")
    project = tmp_path / "proj"
    project.mkdir()
    (project / "unfurl.yaml").write_text("apiVersion: unfurl/v1alpha1\nkind: Project\n")
    return pkg, project


def _load_head_pkg(
    project, rules=None, repositories="", imports="", extra="", safe_mode=None
):
    path = project / "ensemble.yaml"
    path.write_text(_HEAD_ENSEMBLE % (repositories, imports, extra))
    overrides = {"UNFURL_PACKAGE_RULES": rules} if rules else None
    local_env = LocalEnv(str(path), homePath="", overrides=overrides)
    return local_env.get_manifest(safe_mode=safe_mode)


def _node_types(manifest):
    return sorted(
        name
        for name in manifest.tosca.template.topology_template.custom_defs
        if name.startswith("From")
    )


def _assert_untouched(pkg, project):
    repo = git.Repo(pkg)
    assert repo.active_branch.name == "main"
    assert repo.head.commit.message == "main"
    assert not repo.is_dirty()
    assert not (project / "pkg").exists()


@pytest.mark.parametrize("form", ["{pkg}#HEAD", "file://{pkg}#HEAD"])
def test_local_head_rule(head_pkg, form):
    pkg, project = head_pkg
    rule = "unfurl.cloud/onecommons/std " + form.format(pkg=pkg)
    spec = PackageSpec(*rule.split())
    assert spec.revision == "HEAD"
    assert PackageSpec(*spec.as_env_value().split()) == spec

    manifest = _load_head_pkg(project, rule)
    assert _node_types(manifest) == ["FromMain", "FromMainNested"]
    _assert_untouched(pkg, project)


_YAML_HEAD_RULES = [
    "url: {pkg}\n  revision: HEAD",
    "url: {pkg}#HEAD",
    "url: file://{pkg}#HEAD",
]


def _yaml_rule(pkg, form, indent):
    rule = "unfurl.cloud/onecommons/std:\n  " + form.format(pkg=pkg)
    return "".join(" " * indent + line + "\n" for line in rule.splitlines())


def test_local_head_rule_yaml_spec(head_pkg):
    pkg, project = head_pkg
    spec = PackageSpec("unfurl.cloud/onecommons/std", str(pkg), "HEAD")
    assert spec.as_env_value() == f"unfurl.cloud/onecommons/std {pkg}#HEAD"
    assert PackageSpec(*spec.as_env_value().split()) == spec


@pytest.mark.parametrize("form", _YAML_HEAD_RULES)
def test_local_head_rule_project(head_pkg, form):
    pkg, project = head_pkg
    (project / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1alpha1\nkind: Project\n"
        "environments:\n  defaults:\n    repositories:\n"
        + _yaml_rule(pkg, form, 6)
    )
    manifest = _load_head_pkg(project)
    assert _node_types(manifest) == ["FromMain", "FromMainNested"]
    _assert_untouched(pkg, project)


@pytest.mark.parametrize("form", _YAML_HEAD_RULES)
def test_local_head_rule_ensemble(head_pkg, form):
    pkg, project = head_pkg
    environment = "environment:\n  repositories:\n" + _yaml_rule(pkg, form, 4)
    manifest = _load_head_pkg(project, extra=environment)
    assert "unfurl.cloud/onecommons/std" not in manifest.repositories
    assert _node_types(manifest) == ["FromMain", "FromMainNested"]
    _assert_untouched(pkg, project)

    with pytest.raises(FatalToscaImportError):
        _load_head_pkg(project, extra=environment, safe_mode=True)


def test_local_head_rule_lock_round_trip(head_pkg):
    pkg, project = head_pkg
    rule = f"unfurl.cloud/onecommons/std {pkg}#HEAD"
    manifest = _load_head_pkg(project, rule)
    package_rules = Lock(manifest).lock()["package_rules"]
    assert package_rules == [rule]

    lock = "lock:\n  package_rules:\n" + "".join(
        f"    - {rule}\n" for rule in package_rules
    )
    manifest = _load_head_pkg(project, extra=lock)
    assert PackageSpec(*rule.split()) in manifest.package_specs
    assert _node_types(manifest) == ["FromMain", "FromMainNested"]
    _assert_untouched(pkg, project)

    # a tag recorded for the checkout doesn't override the rule
    package_specs = [PackageSpec(*rule.split())]
    repo_view = RepoView(
        Repository("std", dict(url="https://unfurl.cloud/onecommons/std.git#v1.0.0")), None
    )
    lock_dict = dict(url=f"file://{pkg}", tag="v1.1.0", discovered_revision="")
    package = resolve_package(repo_view, {}, package_specs, None, lock_dict)
    assert package and package.local_path == str(pkg)


def test_local_head_rule_two_pins(head_pkg):
    pkg, project = head_pkg
    manifest = _load_head_pkg(
        project,
        f"unfurl.cloud/onecommons/std {pkg}#HEAD",
        repositories="      std2:\n        url: https://unfurl.cloud/onecommons/std.git#v2.0.0",
        imports="      - file: nested.yaml\n        repository: std2",
    )
    assert _node_types(manifest) == ["FromMain", "FromMainNested"]
    _assert_untouched(pkg, project)


def test_local_head_rule_python(head_pkg):
    pkg, project = head_pkg
    manifest = _load_head_pkg(project, f"unfurl.cloud/onecommons/std {pkg}#HEAD")
    path = manifest.get_import_resolver().find_repository_path("std")
    assert path and os.path.samefile(path, pkg)
    assert os.path.samefile(project / "tosca_repositories" / "std", pkg)
    _assert_untouched(pkg, project)


_COMPUTED_ENSEMBLE = """
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    tosca_definitions_version: tosca_simple_unfurl_1_0_0
    repositories:
      %(name)s:
        url: https://unfurl.cloud/onecommons/widgets.git
    imports:
      - file: widgets.py
        repository: %(name)s
    topology_template:
      node_templates:
        widget:
          type: Widget
        consumer:
          type: tosca.nodes.Root
          interfaces:
            Standard:
              operations:
                configure:
                  implementation: Template
                  inputs:
                    done:
                      outputs:
                        out:
                          eval: ::widget::label
"""

_WIDGETS_PY = """
import tosca

class Widget(tosca.nodes.Root):
    def _label(self) -> str:
        return "computed label"

    label: str = tosca.Computed(factory=_label)
"""


@pytest.mark.parametrize("subdir", ["", "widgets"])
def test_local_head_rule_python_computed(tmp_path, monkeypatch, subdir):
    # the same checkout used in place by projects that name its repository differently
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    git.Repo.init(tmp_path / "checkout")
    pkg = tmp_path / "checkout" / subdir
    pkg.mkdir(exist_ok=True)
    (pkg / "widgets.py").write_text(_WIDGETS_PY)
    # so the first project's conversion is newer even if written within the same second
    old = os.stat(pkg / "widgets.py").st_mtime - 60
    os.utime(pkg / "widgets.py", (old, old))
    rule = f"unfurl.cloud/onecommons/widgets {pkg}#HEAD"
    for name in ("first", "second"):
        project = tmp_path / name
        project.mkdir()
        (project / "unfurl.yaml").write_text(
            "apiVersion: unfurl/v1alpha1\nkind: Project\n"
        )
        path = project / "ensemble.yaml"
        path.write_text(_COMPUTED_ENSEMBLE % dict(name=name))
        local_env = LocalEnv(
            str(path), homePath="", overrides={"UNFURL_PACKAGE_RULES": rule}
        )
        job = Runner(local_env.get_manifest()).run(JobOptions(skip_save=True))
        assert job
        (task,) = [t for t in job.workDone.values() if t.target.name == "consumer"]
        assert task.result.success
        assert task.outputs == {"out": "computed label"}
        # the module the runtime imports to compute the property
        cached = (pkg / "__pycache__" / "widgets.yaml").read_text()
        assert f"tosca_repositories.{name}.widgets:Widget._label" in cached


def test_local_head_rule_safe_mode(head_pkg):
    pkg, project = head_pkg
    with pytest.raises(FatalToscaImportError):
        _load_head_pkg(
            project, f"unfurl.cloud/onecommons/std {pkg}#HEAD", safe_mode=True
        )
    assert not (project / "pkg").exists()


@pytest.mark.parametrize("form", ["{pkg}", "file://{pkg}"])
def test_local_rule_without_head(head_pkg, form):
    pkg, project = head_pkg
    # without #HEAD a local path still has to be inside the project
    with pytest.raises(FatalToscaImportError):
        _load_head_pkg(project, "unfurl.cloud/onecommons/std " + form.format(pkg=pkg))


def test_local_file_url_rule_with_revision(head_pkg):
    pkg, project = head_pkg
    manifest = _load_head_pkg(
        project, f"unfurl.cloud/onecommons/std file://{pkg}#v1.0.0"
    )
    assert _node_types(manifest) == ["FromTag"]
    assert (project / "pkg" / "types.yaml").exists()  # cloned at the tag
    repo = git.Repo(pkg)
    assert repo.active_branch.name == "main" and not repo.is_dirty()


_SAMPLE_INFO = {
    "Version": "v1.0.0",
    "Time": "2024-01-12T16:15:59Z",
    "Origin": {
        "VCS": "git",
        "URL": "https://unfurl.cloud/onecommons/blueprints/baserow.git",
        "Hash": "f3d902ae0ec52d4f869f8dbeb0c6438eeeb83030",
        "Ref": "refs/tags/v1.0.0",
    },
}


@pytest.fixture
def proxied_repo(tmp_path) -> ProxiedRepo:
    """Create a ProxiedRepo with sample metadata, a dummy file, and files.json."""
    import zlib

    proxied_dir = tmp_path / ".proxied"
    proxied_dir.mkdir()
    (proxied_dir / "info.json").write_text(json.dumps(_SAMPLE_INFO))
    content = b"hello"
    (tmp_path / "dummy.txt").write_bytes(content)
    crc = zlib.crc32(content) & 0xFFFFFFFF
    (proxied_dir / "files.json").write_text(json.dumps({"dummy.txt": crc}))
    return ProxiedRepo(str(tmp_path))


def test_proxied_repo_properties(proxied_repo: ProxiedRepo):
    assert os.path.isdir(proxied_repo.working_dir)
    assert proxied_repo.revision == "f3d902ae0ec52d4f869f8dbeb0c6438eeeb83030"
    assert proxied_repo.current_tag == "v1.0.0"
    assert proxied_repo.url == "https://unfurl.cloud/onecommons/blueprints/baserow.git"


def test_proxied_repo_resolve_rev_spec(proxied_repo: ProxiedRepo):
    full_hash = "f3d902ae0ec52d4f869f8dbeb0c6438eeeb83030"
    # Exact hash
    assert proxied_repo.resolve_rev_spec(full_hash) == full_hash
    # Tag
    assert proxied_repo.resolve_rev_spec("v1.0.0") == full_hash
    # Hash prefix (7+ chars)
    assert proxied_repo.resolve_rev_spec("f3d902a") == full_hash
    # Non-match
    assert proxied_repo.resolve_rev_spec("v2.0.0") is None
    assert proxied_repo.resolve_rev_spec("abc") is None


def test_proxied_repo_find_remote_url(proxied_repo: ProxiedRepo):
    origin = "https://unfurl.cloud/onecommons/blueprints/baserow.git"
    # URL match
    assert proxied_repo.find_remote_url(url=origin) == origin
    # URL mismatch
    assert proxied_repo.find_remote_url(url="github.com") is None
    # Host match
    assert proxied_repo.find_remote_url(host="unfurl.cloud") == origin
    # Host mismatch
    assert proxied_repo.find_remote_url(host="github.com") is None


def test_proxied_repo_clone(proxied_repo: ProxiedRepo, tmp_path):
    clone_path = str(tmp_path / "clone")
    cloned = proxied_repo.clone(clone_path)
    assert isinstance(cloned, ProxiedRepo)
    assert cloned.working_dir == clone_path
    assert cloned.revision == proxied_repo.revision
    assert cloned.current_tag == proxied_repo.current_tag
    assert os.path.exists(os.path.join(clone_path, "dummy.txt"))


def test_proxied_repo_is_dirty_clean(proxied_repo: ProxiedRepo):
    """Unmodified repo is not dirty."""
    assert not proxied_repo.is_dirty()
    assert not proxied_repo.is_dirty(untracked_files=True)


def test_proxied_repo_is_dirty_modified(proxied_repo: ProxiedRepo):
    """Modifying a tracked file makes the repo dirty."""
    dummy = os.path.join(proxied_repo.working_dir, "dummy.txt")
    with open(dummy, "w") as f:
        f.write("modified content")
    assert proxied_repo.is_dirty()


def test_proxied_repo_is_dirty_deleted(proxied_repo: ProxiedRepo):
    """Deleting a tracked file makes the repo dirty."""
    os.remove(os.path.join(proxied_repo.working_dir, "dummy.txt"))
    assert proxied_repo.is_dirty()


def test_proxied_repo_is_dirty_untracked(proxied_repo: ProxiedRepo):
    """Untracked file only counts when untracked_files=True."""
    new_file = os.path.join(proxied_repo.working_dir, "new_file.txt")
    with open(new_file, "w") as f:
        f.write("I'm new")
    # Without untracked_files, still clean (tracked files unchanged).
    assert not proxied_repo.is_dirty(untracked_files=False)
    # With untracked_files, now dirty.
    assert proxied_repo.is_dirty(untracked_files=True)


def test_proxied_repo_is_dirty_gitignore(proxied_repo: ProxiedRepo):
    """Files matching .gitignore patterns are not considered untracked."""
    gitignore = os.path.join(proxied_repo.working_dir, ".gitignore")
    with open(gitignore, "w") as f:
        f.write("*.log\nbuild/\n")
    # Create files matching the ignore patterns.
    with open(os.path.join(proxied_repo.working_dir, "debug.log"), "w") as f:
        f.write("log data")
    build_dir = os.path.join(proxied_repo.working_dir, "build")
    os.makedirs(build_dir)
    with open(os.path.join(build_dir, "output.o"), "w") as f:
        f.write("binary")
    # .gitignore itself is untracked, so we expect dirty.
    assert proxied_repo.is_dirty(untracked_files=True)
    # But if we only check ignored files (remove .gitignore from untracked),
    # add .gitignore to the ignore list too.
    with open(gitignore, "w") as f:
        f.write("*.log\nbuild/\n.gitignore\n")
    assert not proxied_repo.is_dirty(untracked_files=True)


def test_proxied_repo_is_dirty_path_filter(proxied_repo: ProxiedRepo):
    """The path parameter restricts dirty checks to a subdirectory."""
    subdir = os.path.join(proxied_repo.working_dir, "sub")
    os.makedirs(subdir)
    with open(os.path.join(subdir, "extra.txt"), "w") as f:
        f.write("extra")
    # Untracked file is in "sub/", not in root "dummy.txt" area.
    assert not proxied_repo.is_dirty(untracked_files=True, path=os.path.join(proxied_repo.working_dir, "dummy"))
    assert proxied_repo.is_dirty(untracked_files=True, path=subdir)


def test_proxied_repo_is_dirty_no_files_json(tmp_path):
    """When files.json doesn't exist, is_dirty returns True."""
    proxied_dir = tmp_path / ".proxied"
    proxied_dir.mkdir()
    (proxied_dir / "info.json").write_text(json.dumps(_SAMPLE_INFO))
    repo = ProxiedRepo(str(tmp_path))
    assert repo.is_dirty()
    assert repo.is_dirty(untracked_files=True)


def test_proxied_repo_missing_info(tmp_path):
    with pytest.raises(FileNotFoundError):
        ProxiedRepo(str(tmp_path))


def test_get_proxy_url():
    url = ProxiedRepo.get_proxy_url("https://unfurl.cloud/onecommons/blueprints/baserow.git")
    assert url == "https://proxy.golang.org/unfurl.cloud/onecommons/blueprints/baserow/"

    # Custom GOPROXY
    old = os.environ.get("GOPROXY")
    try:
        os.environ["GOPROXY"] = "https://custom.proxy/"
        url = ProxiedRepo.get_proxy_url("https://unfurl.cloud/onecommons/blueprints/baserow.git")
        assert url == "https://custom.proxy/unfurl.cloud/onecommons/blueprints/baserow/"

        # GOPROXY=direct
        os.environ["GOPROXY"] = "direct"
        assert ProxiedRepo.get_proxy_url("https://unfurl.cloud/onecommons/blueprints/baserow.git") is None
    finally:
        if old is None:
            os.environ.pop("GOPROXY", None)
        else:
            os.environ["GOPROXY"] = old

    # Invalid URL (relative path)
    assert ProxiedRepo.get_proxy_url("./local/path") is None


def test_proxied_repo_create_repo(tmp_path):
    """Integration test: download a real package from Go proxy."""
    working_dir = str(tmp_path / "baserow")
    repo = ProxiedRepo.create_repo(
        "https://unfurl.cloud/onecommons/blueprints/baserow.git",
        working_dir,
        "v1.0.0",
    )
    assert repo is not None
    assert isinstance(repo, ProxiedRepo)
    assert repo.url == "https://unfurl.cloud/onecommons/blueprints/baserow.git"
    assert repo.current_tag == "v1.0.0"
    assert repo.revision  # should be a git hash
    # Verify files were extracted
    assert os.path.exists(os.path.join(working_dir, ".proxied", "info.json"))
    # Verify files.json was created with CRC-32 checksums
    files_json_path = os.path.join(working_dir, ".proxied", "files.json")
    assert os.path.exists(files_json_path)
    with open(files_json_path) as f:
        file_checksums = json.load(f)
    assert len(file_checksums) > 0, "files.json should list extracted files"
    # Every value should be a non-negative integer (CRC-32)
    for rel_path, crc in file_checksums.items():
        assert isinstance(crc, int) and crc >= 0, f"Bad CRC for {rel_path}: {crc}"
        assert os.path.exists(os.path.join(working_dir, rel_path)), (
            f"files.json references missing file: {rel_path}"
        )
    # The baserow blueprint should have at least one file
    extracted = [
        f for f in os.listdir(working_dir) if f != ".proxied"
    ]
    assert len(extracted) > 0, "Expected extracted files from zip"
    # Freshly created repo should not be dirty
    assert not repo.is_dirty()
    assert not repo.is_dirty(untracked_files=True)


def test_proxied_repo_create_repo_failure(tmp_path):
    """Nonexistent package should return None."""
    working_dir = str(tmp_path / "nonexistent")
    repo = ProxiedRepo.create_repo(
        "https://unfurl.cloud/onecommons/blueprints/this-does-not-exist.git",
        "v99.99.99",
        working_dir,
    )
    assert repo is None


def test_proxied_repo_convert_to_git(tmp_path):
    """Integration test: create a proxied repo then convert it to a real git repo."""
    working_dir = str(tmp_path / "baserow")
    proxied = ProxiedRepo.create_repo(
        "https://unfurl.cloud/onecommons/blueprints/baserow.git",
        working_dir,
        "v1.0.0",
    )
    assert proxied is not None
    original_revision = proxied.revision
    original_files = sorted(f for f in os.listdir(working_dir) if f != ".proxied")

    git_repo = proxied.convert_to_git()

    # .proxied directory should be gone
    assert not os.path.exists(os.path.join(working_dir, ".proxied"))
    # .git directory should exist
    assert os.path.isdir(os.path.join(working_dir, ".git"))
    # Original files should still be present
    current_files = sorted(f for f in os.listdir(working_dir) if f not in (".git",))
    assert current_files == original_files
    # RepoView should have the correct url and revision
    assert "unfurl.cloud" in git_repo.url
    assert git_repo.revision == original_revision
    # Working tree should be clean (no modifications)
    assert not git_repo.repo.is_dirty()


@pytest.fixture
def proxied_repo_with_origin(tmp_path) -> ProxiedRepo:
    """Create a ProxiedRepo whose Origin.URL points to a real local git repo.

    This allows convert_to_git() / _ensure_git() to successfully clone.
    """
    import zlib

    # 1. Create a local bare git repo as the "origin"
    origin_path = str(tmp_path / "origin.git")
    origin = git.Repo.init(origin_path, bare=True)

    # Create a temporary working copy, add a file, commit, tag, push
    work = str(tmp_path / "work")
    work_repo = git.Repo.init(work)
    dummy = os.path.join(work, "dummy.txt")
    with open(dummy, "w") as f:
        f.write("hello")
    work_repo.index.add(["dummy.txt"])
    commit = work_repo.index.commit("initial")
    work_repo.create_remote("origin", origin_path)
    work_repo.remotes.origin.push("HEAD:refs/heads/main")
    work_repo.create_tag("v1.0.0")
    work_repo.remotes.origin.push("v1.0.0")

    # 2. Create the proxied repo directory
    repo_dir = tmp_path / "proxied"
    repo_dir.mkdir()
    proxied_dir = repo_dir / ".proxied"
    proxied_dir.mkdir()

    info = {
        "Version": "v1.0.0",
        "Time": "2024-01-12T16:15:59Z",
        "Origin": {
            "VCS": "git",
            "URL": origin_path,
            "Hash": commit.hexsha,
            "Ref": "refs/tags/v1.0.0",
        },
    }
    (proxied_dir / "info.json").write_text(json.dumps(info))
    content = b"hello"
    (repo_dir / "dummy.txt").write_bytes(content)
    crc = zlib.crc32(content) & 0xFFFFFFFF
    (proxied_dir / "files.json").write_text(json.dumps({"dummy.txt": crc}))

    return ProxiedRepo(str(repo_dir))


def test_proxied_repo_commit_no_changes(proxied_repo_with_origin: ProxiedRepo):
    """Calling commit() with no staged changes converts to git and creates a commit."""
    repo = proxied_repo_with_origin
    wd = repo.working_dir
    # Before commit: .proxied should exist, .git should not
    assert os.path.isdir(os.path.join(wd, ".proxied"))
    assert not os.path.isdir(os.path.join(wd, ".git"))

    # this commit is a no-op since nothing changed
    repo.commit("no op commit")

    # After commit: converted to git, .proxied removed
    assert not os.path.isdir(os.path.join(wd, ".proxied"))
    assert os.path.isdir(os.path.join(wd, ".git"))
    # The commit message should appear in the log
    git_repo = git.Repo(wd)
    assert git_repo.head.commit.message == "initial", str(
        git_repo.head.commit.diff(None, create_patch=True)
    )


def test_proxied_repo_add_all_and_commit(proxied_repo_with_origin, tmp_path):
    """add_all() stages new files, commit() creates a commit with them."""
    repo = proxied_repo_with_origin
    wd = repo.working_dir
    # Add a new file before committing
    new_file = os.path.join(wd, "new_file.txt")
    with open(new_file, "w") as f:
        f.write("new content")

    repo.as_repo_view().add_all()
    repo.commit("add new file")

    git_repo = git.Repo(wd)
    assert "new_file.txt" in [
        item.path for item in git_repo.head.commit.tree.traverse()
    ]
    assert git_repo.head.commit.message == "add new file", (
        git_repo.head.commit.stats.files
    )


def test_proxied_repo_add_files_and_commit(proxied_repo_with_origin):
    """add_files() stages specific files, commit() creates a commit."""
    repo = proxied_repo_with_origin
    wd = repo.working_dir
    # Create two files but only stage one
    file_a = os.path.join(wd, "a.txt")
    file_b = os.path.join(wd, "b.txt")
    with open(file_a, "w") as f:
        f.write("aaa")
    with open(file_b, "w") as f:
        f.write("bbb")

    repo.add_relative_path("a.txt")
    repo.commit("add a only")

    git_repo = git.Repo(wd)
    committed_paths = [item.path for item in git_repo.head.commit.tree.traverse()]
    assert "a.txt" in committed_paths
    # b.txt was not staged so should not be committed
    assert "b.txt" not in committed_paths


def test_proxied_repo_clone_after_convert(proxied_repo_with_origin, tmp_path):
    """After convert_to_git, clone() delegates to GitRepo.clone()."""
    repo = proxied_repo_with_origin
    # Convert to git first
    repo._ensure_git()
    assert repo._git_repo is not None

    clone_path = str(tmp_path / "clone")
    cloned = repo.clone(clone_path)
    # Should be a GitRepo clone, not a ProxiedRepo copytree
    from unfurl.repo import GitRepo

    assert isinstance(cloned, GitRepo)
    assert os.path.isdir(os.path.join(clone_path, ".git"))


def test_proxied_repo_is_dirty_after_convert(proxied_repo_with_origin):
    """After convert_to_git, is_dirty() delegates to GitRepo."""
    repo = proxied_repo_with_origin
    wd = repo.working_dir
    # Convert to git
    repo._ensure_git()

    # Clean state
    assert not repo.is_dirty()

    # Modify a file — should be dirty via git
    with open(os.path.join(wd, "dummy.txt"), "w") as f:
        f.write("changed")
    assert repo.is_dirty()


# The repository as it is declared, and the url a package rule rewrites it to.
DECLARED_URL = "https://unfurl.test/onecommons/std.git"
REWRITTEN_URL = "https://gitlab.test/onecommons/std.git"

_TYPES_YAML = """\
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  %s:
    derived_from: tosca.nodes.Root
"""


def _imports(*files: str) -> str:
    return "tosca_definitions_version: tosca_simple_unfurl_1_0_0\nimports:\n" + "".join(
        f"  - file: {f}\n" for f in files
    )


def _make_project(tmp_path, declared_url: str, files: dict) -> str:
    """Write a project declaring `std` at declared_url, cloned from REWRITTEN_URL.

    `files` are written into the clone; the ensemble imports its "main.yaml".
    Returns the path of the ensemble manifest.
    """
    project = tmp_path / "project"
    std = project / "std"
    for name, contents in files.items():
        path = std / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    std_repo = git.Repo.init(std, initial_branch="main")
    std_repo.create_remote("origin", REWRITTEN_URL)
    std_repo.git.add(all=True)
    std_repo.index.commit("initial")

    (project / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1alpha1\nkind: Project\nenvironments:\n  defaults: {}\n"
    )
    ensemble = project / "ensemble"
    ensemble.mkdir()
    (ensemble / "ensemble.yaml").write_text(
        f"""\
apiVersion: unfurl/v1alpha1
kind: Ensemble
spec:
  service_template:
    repositories:
      std:
        url: {declared_url}
        revision: main
    imports:
      - repository: std
        file: main.yaml
"""
    )
    return str(ensemble / "ensemble.yaml")


@pytest.fixture
def rewritten_package_env(monkeypatch):
    monkeypatch.setenv(
        "UNFURL_PACKAGE_RULES", "unfurl.test/onecommons/* gitlab.test/onecommons/*"
    )
    monkeypatch.setenv("UNFURL_HOME", "")
    # .test never resolves; without this the loader tries to pull from it
    monkeypatch.setenv("UNFURL_SKIP_UPSTREAM_CHECK", "1")


def test_import_nested_in_rewritten_package(tmp_path, rewritten_package_env):
    """Imports nested in a repository a package rule rewrote still resolve."""
    manifest_path = _make_project(
        tmp_path,
        DECLARED_URL,
        {"main.yaml": _imports("types.yaml"), "types.yaml": _TYPES_YAML % "Marker"},
    )
    manifest = LocalEnv(manifest_path).get_manifest(skip_validation=True, safe_mode=True)

    repo_view = manifest.repositories["std"]
    assert repo_view.original_url == DECLARED_URL, "the rule should have rewritten it"
    assert repo_view.url != DECLARED_URL

    custom_defs = manifest.tosca.template.topology_template.custom_defs
    assert [name for name in custom_defs if name.startswith("Marker")], (
        f"types.yaml was not imported: {sorted(custom_defs)}"
    )


def test_nested_import_confined_to_rewritten_package_path(
    tmp_path, rewritten_package_env
):
    """A repository pinned to a subdirectory confines its nested imports to it.

    The whole clone is a git repository, so falling back to the containing repo
    would confine only to the clone root and let "../" out of the subdirectory.
    """
    manifest_path = _make_project(
        tmp_path,
        DECLARED_URL + "#:subdir",
        {
            "subdir/main.yaml": _imports("../outside.yaml"),
            "outside.yaml": _TYPES_YAML % "Escaped",
        },
    )
    with pytest.raises(FatalToscaImportError) as err:
        LocalEnv(manifest_path).get_manifest(skip_validation=True, safe_mode=True)
    assert "can not import" in str(err.value), err.value


if __name__ == "__main__":
    import sys

    test_url = sys.argv[1]
    package = get_package_from_url(test_url)
    assert package
    print("initial package", package.package_id, package.url, package.revision)
    if len(sys.argv) > 2:
        env_package_spec = sys.argv[2]
        package, package_specs = _apply_package_rules(test_url, env_package_spec)
        print("applying specs", package_specs)
        print(f"converted {test_url} to {package.url}")


@pytest.mark.parametrize(
    "tag, revision, path",
    [
        ("v1.0.0", "1.0.0", ""),
        ("v0.3.0", "0.3.0", ""),
        # not a version: the package is left unversioned rather than refused
        ("vnext", "", ""),
        ("", "", ""),
        ("foo/v2.1.0", "2.1.0", "#:foo/v2"),
        ("foo/v20.0.0", "", "#:foo/v2"),
    ],
)
def test_skipped_upstream_check_uses_the_local_tag(tag, revision, path):
    """With the upstream check skipped, an existing checkout's version tag
    stands in for the remote's."""
    from types import SimpleNamespace
    from unfurl.repo import RepoView
    from unfurl.yamlloader import ImportResolver

    checkout = SimpleNamespace(current_tag=tag)
    local_env = SimpleNamespace(
        overrides={"UNFURL_SKIP_UPSTREAM_CHECK": True},
        readonly=False,
        find_repo=lambda url: checkout,
    )
    resolver = ImportResolver(None, local_env=local_env)
    repo_view = RepoView(dict(name="", url="https://unfurl.test/org/pkg.git" + path), None)
    packages = {}
    package = resolve_package(repo_view, packages, [], resolver.get_remote_tags)
    assert package, "an existing checkout is a package, versioned or not"
    assert package.revision == revision


def test_switching_a_proxied_package_returns_the_converted_repo(
    proxied_repo_with_origin: ProxiedRepo, tmp_path
) -> None:
    """A proxied package switched to a branch comes back as the git repo it
    became, which the lock section records, and the ProxiedRepo still
    answers for it."""
    proxied = proxied_repo_with_origin
    work = git.Repo(tmp_path / "work")
    (tmp_path / "work" / "dummy.txt").write_text("changed on main")
    work.index.add(["dummy.txt"])
    main = work.index.commit("after the release").hexsha
    work.remotes.origin.push("HEAD:refs/heads/main")
    project = tmp_path / "project"
    project.mkdir()
    git.Repo.init(project)
    (project / "unfurl.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: Project\n")
    env = LocalEnv(str(project), homePath="", can_be_empty=True)
    env.overrides["UNFURL_SKIP_UPSTREAM_CHECK"] = True
    env.project.workingDirs[proxied.working_dir] = proxied.as_repo_view()

    repo, revision, created = env.find_or_create_working_dir(proxied.url, "main")
    assert isinstance(repo, GitRepo) and not created
    assert repo.revision == revision == main
    lock = repo.as_repo_view().lock()
    assert (lock["commit"], lock.get("branch")) == (main, "main")
    assert not proxied.is_dirty()
