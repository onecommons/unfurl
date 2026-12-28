import contextlib
import unittest
import os
import shutil
import traceback
import pytest
from pathlib import Path
from urllib.parse import quote
from click.testing import CliRunner
from unfurl.__main__ import cli, _latestJobs
from unfurl.localenv import LocalEnv
from unfurl.projectpaths import rmtree
from unfurl.repo import (
    split_git_url,
    split_git_url_with_commit,
    is_url_or_git_path,
    make_actor,
    RepoView,
    normalize_git_url,
    normalize_git_url_hard,
    GitRepo,
)
from git import Repo
from unfurl.configurator import Configurator, Status
from toscaparser.common.exception import URLException
from unfurl.testing import run_cmd
from unfurl.util import split_url_fragment
from unfurl.yamlmanifest import YamlManifest
from .utils import print_config

SAVE_TMP = os.getenv("UNFURL_TEST_TMPDIR")

def createUnrelatedRepo(gitDir):
    os.makedirs(gitDir)
    repo = Repo.init(gitDir)
    filename = "README"
    filepath = os.path.join(gitDir, filename)
    with open(filepath, "w") as f:
        f.write("""just another git repository""")

    repo.index.add([filename])
    repo.index.commit("Initial Commit")
    return repo


installDirs = [
    ("terraform", "0.13.6", "bin"),
    ("gcloud", "313.0.0", "bin"),
    ("helm", "3.3.4", "bin"),
]


def makeAsdfFixtures(base):
    # make install dirs so we can pretend we already downloaded these
    for subdir in installDirs:
        path = os.path.join(base, "plugins", subdir[0])
        if not os.path.exists(path):
            os.makedirs(path)
        path = os.path.join(base, "installs", *subdir)
        if not os.path.exists(path):
            os.makedirs(path)


class AConfigurator(Configurator):
    def run(self, task):
        assert self.can_run(task)
        yield task.done(True, Status.ok)


manifestContent = """\
  apiVersion: unfurl/v1.0.0
  kind: Ensemble
  +include:
    file: ensemble-template.yaml
    repository: spec
  spec:
    service_template:
      topology_template:
        node_templates:
          my_server:
            type: tosca.nodes.Compute
            interfaces:
             Standard:
              create: A
  status: {}
  """

awsTestManifest = """\
  apiVersion: unfurl/v1.0.0
  kind: Ensemble
  +include:
    file: ensemble-template.yaml
    repository: spec
  environment:
    variables:
      AWS_ACCESS_KEY_ID: mockAWS_ACCESS_KEY_ID
    connections:
      aws_test: primary_provider
  changes: [] # set this so we save changes here instead of the job changelog files
  spec:
    service_template:
      topology_template:
        node_templates:
          testNode:
            type: tosca.nodes.Root
            interfaces:
             Install:
              operations:
                check:
                  implementation:
                    className: unfurl.configurators.TemplateConfigurator
                  inputs:
                    # test that the aws connection (defined in the home manifest and renamed in the context to aws_test)
                    # set its AWS_ACCESS_KEY_ID to the environment variable set in the current context
                    resultTemplate: |
                      - name: SELF
                        attributes:
                          # all connections available to the OPERATION_HOST as a dictionary
                          access_key: {{ "$connections::aws_test::AWS_ACCESS_KEY_ID" | eval }}
                          # the current connections between the OPERATION_HOST and the target or the target's HOSTs
                          access_key2: {{ "$connections::*::AWS_ACCESS_KEY_ID?" | eval }}
                          access_key3: {{ "$connections::AWSAccount::AWS_ACCESS_KEY_ID" | eval }}
  """


class GitRepoTest(unittest.TestCase):
    """
    test that .gitignore, local/unfurl.yaml is created
    test that init cmd committed the project config and related files
    """

    def test_init_in_existing_repo(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            repoDir = "./arepo"
            repo = createUnrelatedRepo(repoDir)
            os.chdir(repoDir)
            # override home so to avoid interfering with other tests
            result = runner.invoke(
                cli,
                [
                    "--home",
                    "../unfurl_home",
                    "init",
                    "--existing",
                    "--mono",
                    "deploy_dir",
                ],
            )
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)

            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            expectedCommittedFiles = {
                "unfurl.yaml",
                ".unfurl-local-template.yaml",
                "AGENTS.md",
                "ensemble-template.yaml",
                "service_template.py",
                ".gitignore",
                ".gitattributes",
            }
            expectedFiles = expectedCommittedFiles | {
                "local",
                "ensemble",
                "secrets",
                ".secrets",
            }
            self.assertEqual(set(os.listdir("deploy_dir")), expectedFiles)
            files = set(_path for (_path, _stage) in repo.index.entries)
            expectedCommittedFiles.add("ensemble/ensemble.yaml")
            expectedCommittedFiles.add(".secrets/secrets.yaml")
            expected = {"deploy_dir/" + f for f in expectedCommittedFiles}
            expected.add("README")  # the original file in the repo
            self.assertEqual(files, expected)
            # for n in expectedFiles:
            #     with open("deploy_dir/" + n) as f:
            #         print(n)
            #         print(f.read())

            with open("deploy_dir/ensemble/ensemble.yaml", "w") as f:
                f.write(manifestContent)

            result = runner.invoke(
                cli,
                [
                    "--home",
                    "../unfurl_home",
                    "git",
                    "--dir",
                    "deploy_dir",
                    "commit",
                    "-m",
                    "update manifest",
                    "deploy_dir/ensemble/ensemble.yaml",
                ],
            )
            # uncomment this to see output:
            # print("commit result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )

            # "-vvv",
            args = [
                "--home",
                "../unfurl_home",
                "deploy",
                "deploy_dir",
                "--jobexitcode",
                "degraded",
            ]
            result = runner.invoke(cli, args)
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

    def test_split_repos(self):
        """
        test that the init cli command sets git repos correctly in "polyrepo" mode.
        """
        self.maxDiff = None
        runner = CliRunner()
        with runner.isolated_filesystem():
            result = runner.invoke(
                cli, ["--home", "", "init", "--use-environment", "test"]
            )
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            result = runner.invoke(cli, ["--home", "", "git", "ls-files"])
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            output = """\
*** Running 'git ls-files' in '.'
.gitattributes
.gitignore
.unfurl-local-template.yaml
AGENTS.md
ensemble-template.yaml
service_template.py
unfurl.yaml

*** Running 'git ls-files' in './ensemble'
.gitattributes
.gitignore
.secrets/secrets.yaml
.unfurl-local-template.yaml
ensemble.yaml
unfurl.yaml
"""
            self.assertEqual(
                output.strip(), result.output.strip(), result.output.strip()
            )

            with open(".git/info/exclude") as f:
                contents = f.read()
                self.assertIn("ensemble", contents)

            result = runner.invoke(cli, ["--home", "", "deploy", "--commit"])
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            result = runner.invoke(
                cli, ["--home", "", "clone", "ensemble", "cloned-ensemble"]
            )
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)
            assert os.path.isdir("cloned-ensemble")

    def test_home_manifest(self):
        """
        test that we can connect to AWS account
        """
        runner = CliRunner()
        with runner.isolated_filesystem():
            # override home so to avoid interferring with other tests
            result = runner.invoke(
                cli,
                [
                    "--home",
                    "./unfurl_home",
                    "init",
                    "--mono",
                    "--skeleton=aws",
                ],
            )
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            assert os.path.isdir("./unfurl_home"), "home project not created"
            assert os.path.isfile("./unfurl_home/unfurl.yaml"), (
                "home unfurl.yaml not created"
            )

            with open("ensemble/ensemble.yaml", "w") as f:
                f.write(awsTestManifest)

            result = runner.invoke(
                cli,
                [
                    "--home",
                    "./unfurl_home",
                    "git",
                    "commit",
                    "-m",
                    "update manifest",
                    "ensemble/ensemble.yaml",
                ],
            )
            # uncomment this to see output:
            # print("commit result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )

            args = [
                #  "-vvv",
                "--home",
                "./unfurl_home",
                "check",
                "--dirty=ok",
                "--commit",
                "--jobexitcode",
                "degraded",
            ]
            result = runner.invoke(cli, args)
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            assert _latestJobs
            job = _latestJobs[-1]
            attrs = job.rootResource.find_resource("testNode").attributes
            access_key = attrs["access_key"]
            self.assertEqual(access_key, "mockAWS_ACCESS_KEY_ID")
            access_key2 = attrs["access_key2"]
            self.assertEqual(access_key2, "mockAWS_ACCESS_KEY_ID", access_key2)
            access_key3 = attrs["access_key3"]
            self.assertEqual(access_key3, "mockAWS_ACCESS_KEY_ID", access_key3)

            # check that these are the only recorded changes
            expected = {
                ":::testNode": {
                    "access_key": "mockAWS_ACCESS_KEY_ID",
                    "access_key2": "mockAWS_ACCESS_KEY_ID",
                    "access_key3": "mockAWS_ACCESS_KEY_ID",
                }
            }
            changes = job.manifest.manifest.config["changes"][0]["changes"]
            assert expected == changes

            # changeLogPath = (
            #     "ensemble/" + job.manifest.manifest.config["lastJob"]["changes"]
            # )
            # with open(changeLogPath) as f:
            #     print(f.read())

            # tasks = list(job.workDone.values())
            # print("task", tasks[0].summary())
            # print("job", job.stats(), job.getOutputs())
            # self.assertEqual(job.status.name, "ok")
            # self.assertEqual(job.stats()["ok"], 1)
            # self.assertEqual(job.getOutputs()["aOutput"], "set")

    def test_repo_urls(self):
        url="https://gitlab.com/onecommons/kubernetes-deployment-kicker.git#:.unfurl"
        r = RepoView(dict(name="",url=url), None)
        assert r.url == url
        assert r.url == r.as_git_url()

        url="git-local://5e661139cd335cf557c087ac18afaea24d320732:/csar_wordpress_valid_artifact_multi"
        r = RepoView(dict(name="",url=url), None)
        assert r.url == r.as_git_url()

        url="git-local://5e661139cd335cf557c087ac18afaea24d320732#:csar_wordpress_valid_artifact_multi"
        r = RepoView(dict(name="",url=url), None)
        assert r.url == url
        assert r.url == r.as_git_url()

        urls = {
            "foo/file": None,
            "git@github.com:onecommons/unfurl_site.git": (
                "git@github.com:onecommons/unfurl_site.git",
                "",
                "",
            ),
            "git-local://e67559c0bc47e8ed2afb11819fa55ecc29a87c97:spec/unfurl": (
                "git-local://e67559c0bc47e8ed2afb11819fa55ecc29a87c97:spec",
                "unfurl",
                "",
            ),
            "/home/foo/file": None,
            "/home/foo/repo.git": ("/home/foo/repo.git", "", ""),
            "/home/foo/repo.git#branch:unfurl": (
                "/home/foo/repo.git",
                "unfurl",
                "branch",
            ),
            "https://github.com/onecommons/": (
                "https://github.com/onecommons/",
                "",
                "",
            ),
            "foo/repo.git": ("foo/repo.git", "", ""),
            "https://github.com/onecommons/base.git#branch:unfurl": (
                "https://github.com/onecommons/base.git",
                "unfurl",
                "branch",
            ),
            "file:foo/file": None,
            "foo/repo.git#branch:unfurl": ("foo/repo.git", "unfurl", "branch"),
            "https://github.com/onecommons/base.git": (
                "https://github.com/onecommons/base.git",
                "",
                "",
            ),
            "https://github.com/onecommons/base.git#ref": (
                "https://github.com/onecommons/base.git",
                "",
                "ref",
            ),
            "git@github.com:onecommons/unfurl_site.git#rev:unfurl": (
                "git@github.com:onecommons/unfurl_site.git",
                "unfurl",
                "rev",
            ),
            "file:foo/repo.git#branch:unfurl": (
                "file:foo/repo.git",
                "unfurl",
                "branch",
            ),
            "file:foo/repo.git": ("file:foo/repo.git", "", ""),
            "file:foo/repo#": ("file:foo/repo#", "", ""),
            "file:foo/repo#:path": ("file:foo/repo", "path", ""),
        }
        for url, expected in urls.items():
            if expected:
                isurl = expected[0] != "foo/repo.git"
                assert is_url_or_git_path(url), url
                self.assertEqual(split_git_url(url), expected)
            else:
                isurl = url[0] == "/" or ":" in url
                assert not is_url_or_git_path(url), url

            if isurl:
                # relative urls aren't allowed here, skip those
                rv = RepoView(dict(name="", url=url), None)
                self.assertEqual(normalize_git_url(rv.url), normalize_git_url(url))
                if not rv.url.startswith("file:"):
                    assert rv.url.strip("#:") == rv.as_git_url().strip("#:"), url
            else:
                self.assertRaises(URLException, RepoView, dict(name="", url=url), None)

    def test_split_git_url_with_commit(self):
        cases = {
            "https://example.com/repo.git#v1.0.0": ("https://example.com/repo.git", "", "v1.0.0", ""),
            "https://example.com/repo.git#~abc123": ("https://example.com/repo.git", "", "", "abc123"),
            "https://example.com/repo.git#v1.0.0~abc123": ("https://example.com/repo.git", "", "v1.0.0", "abc123"),
            "https://example.com/repo.git#v1.0.0~abc123:src/main.py": ("https://example.com/repo.git", "src/main.py", "v1.0.0", "abc123"),
            "https://example.com/repo.git#~abc123:src/main.py": ("https://example.com/repo.git", "src/main.py", "", "abc123"),
        }
        for url, expected in cases.items():
            self.assertEqual(split_git_url_with_commit(url), expected, url)

    def test_home_template(self):
        # test creating and deploying the home template
        runner = CliRunner()
        with runner.isolated_filesystem():
            # override home so to avoid interferring with other tests
            result = runner.invoke(
                cli, ["--no-runtime", "--home", "./unfurl_home", "home", "--init"]
            )
            # uncomment this to see output:
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )

            assert not os.path.exists("./unfurl_home/.tool_versions")
            makeAsdfFixtures("test_asdf")
            os.environ["ASDF_DATA_DIR"] = os.path.abspath("test_asdf")
            args = [
                #  "-vvv",
                "deploy",
                "./unfurl_home",
                "--jobexitcode",
                "degraded",
            ]
            result = runner.invoke(cli, args)
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            # we use this ensemble because it is in a repository with a non-local origin set:
            project = os.path.join(
                os.path.dirname(__file__), "examples/import/testimport-ensemble.yaml"
            )
            result = runner.invoke(
                cli, ["--home", "./unfurl_home", "home", "--register", project]
            )
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            # XXX replace above command with deploying an ensemble with an implementation artifact
            #     that will trigger asdf to be installed so we can re-enable testing it:
            # assert os.path.exists("unfurl_home/.tool-versions")
            # assert LocalEnv("unfurl_home").get_manifest()
            # paths = os.environ["PATH"].split(os.pathsep)
            # assert len(paths) >= len(installDirs)
            # for dirs, path in zip(installDirs, paths):
            #     self.assertIn(os.sep.join(dirs), path)

            # assert added to projects
            basedir = os.path.dirname(os.path.dirname(__file__))
            repo = GitRepo(Repo(basedir))
            gitUrl = normalize_git_url(repo.url) + "#:tests/examples"
            # assert added to projects
            # travis-ci does a shallow clone so it doesn't have the initial initial revision
            initial = repo.get_initial_revision()
            with open("./unfurl_home/unfurl.yaml") as f:
                contents = f.read()
                # print("home:\n", contents)
                for line in [
                    "examples:",
                    "url: " + gitUrl,
                    "initial: " + initial,
                ]:
                    self.assertIn(line, contents), line

            # assert added to localRepositories
            with open("./unfurl_home/local/unfurl.yaml") as f:
                contents = f.read()
                # print("local:\n", contents)
                for line in [
                    "url: " + normalize_git_url(gitUrl),
                    "initial: " + initial,
                ]:
                    self.assertIn(line, contents)
                self.assertNotIn("origin:", contents)
            rmtree(os.path.join(os.path.dirname(project), "jobs"))

            externalProjectManifest = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
environment:
 external:
  test:
    manifest:
      file: import/testimport-ensemble.yaml
      project: examples
spec:
  service_template:
    topology_template:
      node_templates:
        testNode:
          type: tosca.nodes.Root
          properties:
            externalEnsemble:
              eval:
                external: test
"""
            with open("externalproject.yaml", "w") as f:
                f.write(externalProjectManifest)

            result = runner.invoke(
                cli,
                [
                    "--home",
                    "./unfurl_home",
                    "plan",
                    "--starttime=1",
                    "externalproject.yaml",
                ],
            )
            # print("result.output", result.exit_code, result.output)
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            self.assertEqual(result.exit_code, 0, result)

            # assert that we loaded the external ensemble from the test "examples" project
            # and we're able to reference its outputs
            assert _latestJobs
            testNode = _latestJobs[-1].rootResource.find_resource("testNode")
            assert testNode and testNode.attributes["externalEnsemble"]
            externalEnsemble = testNode.attributes["externalEnsemble"]
            assert "aOutput" in externalEnsemble.attributes["outputs"]
            # make sure we loaded it from the source (not a local checkout)
            assert externalEnsemble.base_dir.startswith(os.path.dirname(__file__))

    def test_remote_git_repo(self):
        runner = CliRunner()
        with runner.isolated_filesystem():
            result = runner.invoke(cli, ["init", "--mono"])
            assert not result.exception, "\n".join(
                traceback.format_exception(*result.exc_info)
            )
            with open("ensemble/ensemble.yaml", "w") as f:
                f.write(repoManifestContent)
            ensemble = LocalEnv().get_manifest()
            # Updated origin/master to a319ac1914862b8ded469d3b53f9e72c65ba4b7f
            ensemble.commit("test", True)
            assert ensemble.repo
            assert not ensemble.repo.is_dirty()
            rev = ensemble.repo.revision
            ensemble.repo.reset()
            assert rev != ensemble.repo.revision
            with open("ensemble/ensemble.yaml") as f:
                assert repoManifestContent != f.read()

            path = "base-payments"
            self.assertEqual(
                os.path.abspath(path),
                ensemble.rootResource.find_resource("my_server").attributes[
                    "repo_path"
                ],
            )
            assert os.path.isdir(os.path.join(path, ".git"))
            repo = GitRepo(Repo(path))
            repo.set_url_credentials("a", "pw", True)
            lines = repo.run_cmd(["remote", "-v"])[1].split("\n")
            assert "(fetch)" in lines[0] and "a:pw" in lines[0], lines[0]  # fetch url
            assert "(push)" in lines[1] and "a:pw@" not in lines[1], lines[
                1
            ]  # push url
            assert repo.push_url == repo.repo.git.remote(
                "get-url", "--push", repo.remote.name
            )

    def test_submodules(self):
        runner = CliRunner()
        # Since CVE-2022-39253 (git 2.38.1), `git clone --recurse-submodules` refuses
        # the file:// transport by default. Override via env so we don't touch the
        # user's global git config: GIT_CONFIG_COUNT/KEY_N/VALUE_N layers config onto
        # every git subprocess without modifying any config file.
        git_env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "protocol.file.allow",
            "GIT_CONFIG_VALUE_0": "always",
        }
        prev_env = {k: os.environ.get(k) for k in git_env}
        os.environ.update(git_env)
        try:
            with runner.isolated_filesystem(
                os.getenv("UNFURL_TEST_TMPDIR")
            ) as tmp_dir:
                print("saving to", tmp_dir)
                # override home so to avoid interferring with other tests
                result = runner.invoke(
                    cli, ["--home", "./unfurl_home", "init", "test", "--submodule"]
                )
                assert not result.exception, "\n".join(
                    traceback.format_exception(*result.exc_info)
                )
                self.assertEqual(result.exit_code, 0, result)

                result = runner.invoke(cli, ["clone", "file:test#:", "cloned"])
                assert not result.exception, "\n".join(
                    traceback.format_exception(*result.exc_info)
                )
                self.assertEqual(result.exit_code, 0, result)
                assert os.path.isfile("cloned/ensemble/.git") and not os.path.isdir(
                    "cloned/ensemble/.git"
                )
                assert not os.path.exists("cloned/ensemble1"), result.output
        finally:
            for k, v in prev_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


repoManifestContent = """\
  apiVersion: unfurl/v1.0.0
  kind: Ensemble
  spec:
    instances:
      my_server:
        template: my_server
    service_template:
      repositories:
        remote-git-repo:
          # use a remote git repository that is fast to download but big enough to test the fetching progress output
          url: https://github.com/onecommons/base-payments.git
      topology_template:
        node_templates:
          my_server:
            type: tosca.nodes.Compute
            properties:
              repo_path:
                eval:
                  get_dir: remote-git-repo
  """

reifiedManifestContent = """\
  apiVersion: unfurl/v1.0.0
  kind: Ensemble
  spec:
    # test that we can reference a repository declared in the environment during parse-time
    +?include:
      file: missing.yaml
      repository:
        name: include-early-repo
        url: file:///different-than-env
    instances:
      git-repo:
        template: git-repo
    service_template:
      topology_template:
        node_templates:
          git-repo:
            type: unfurl.nodes.Repository
  """

projectManifest = """\
apiVersion: unfurl/v1.0.0
kind: Project
environments:
  defaults:
    variables:
      git_token: secret
    repositories:
      spec:
        url: https://github.com/onecommons/blueprints/example.git
        credential:
          user: deploy-token
          token:
            get_env: git_token
      git-repo:
        url: https://github.com/onecommons/base-payments.git
        revision: 8454bc
      include-early-repo:
        url: file:nowhere
"""


def test_reified_repo(caplog):
    runner = CliRunner()
    with runner.isolated_filesystem():
        with open("unfurl.yaml", "w") as f:
            f.write(projectManifest)
        os.mkdir("ensemble")
        with open("ensemble/ensemble.yaml", "w") as f:
            f.write(reifiedManifestContent)
        manifest = LocalEnv().get_manifest()
        # .repository works on reified instances:
        repository = manifest.repositories.get("git-repo")
        assert isinstance(repository, RepoView), repository
        assert (
            manifest.rootResource.query("::git-repo::.repository::revision") == "8454bc"
        )
        # test that credentials for repository are rewrite urls and evaluate env vars
        # and make sure the environment can override the built-in "spec" repository
        assert (
            manifest.repositories.get("spec").url
            == "https://deploy-token:secret@github.com/onecommons/blueprints/example.git"
        )
        assert (
            'skipping inline repository definition for "include-early-repo", it was previously defined'
            in caplog.text
        )


def test_clone_ensemble_repo():
    runner = CliRunner()
    with runner.isolated_filesystem(SAVE_TMP) as test_dir:
        if SAVE_TMP:
            print("saving to", test_dir)

        run_cmd(runner, ["--home", "local_home", "--no-runtime", "home", "--init"])
        skeletons_vars = "--var vaultid e1 --var VAULT_PASSWORD uvdAr58vO0ZHo7".split()
        run_cmd(
            runner,
            ["--home", "local_home", "init", "--use-environment", "inner", "src"]
            + skeletons_vars,
        )
        # use a home project so git-local: url resolve across projects
        # we need this because we are doing a remote clone of an ensemble repo with a git-local spec url
        run_cmd(
            runner, ["--home", "local_home", "home", "--register", "src"]
        )
        ensemble_repo_files = set(
            [
                "unfurl.yaml",
                ".gitignore",
                ".gitattributes",
                ".git",
                "ensemble.yaml",
                ".secrets",
                ".unfurl-local-template.yaml",
                "local",
            ]
        )
        assert set(os.listdir("src/ensemble")) == (
            ensemble_repo_files | set(["secrets"])
        )
        run_cmd(
            runner,
            ["--home", "local_home", "init", "--use-environment", "outer", "dst"],
        )
        # use URL with fragment instead of file path to induce remote cloning semantics
        run_cmd(
            runner,
            ["--home", "local_home", "clone", "file:src/ensemble#:", "dst"]
            + skeletons_vars,
        )
        assert "ensemble1" in os.listdir("dst")
        assert set(os.listdir("dst/ensemble1")) == ensemble_repo_files
        local_env = LocalEnv("dst/ensemble1")
        assert local_env.manifest_environment_name == "inner"
        assert local_env.project.projectRoot.endswith("dst")
        local_env2 = LocalEnv("dst")
        assert local_env2.manifest_environment_name == "outer"
        # print_config("dst/ensemble1")
        run_cmd(runner, ["--home", "local_home", "deploy", "dst/ensemble1"])
        # secrets folder should be decrypted now
        assert "secrets" in os.listdir("dst/ensemble1")
        # test that unfurl commit updates repository urls:
        remote_url = "ssh://git@unfurl.cloud/remote/blueprint.git"
        os.system("git -C src remote add origin git@unfurl.cloud:remote/blueprint.git")
        run_cmd(
            runner,
            [
                "--home",
                "local_home",
                "commit",
                "--update-repositories-only",
                "dst/ensemble1",
            ],
        )
        with open("dst/ensemble1/ensemble.yaml") as f:
            content = f.read()
            assert remote_url in content, content


skeletons_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "unfurl", "skeletons")
skeletons = [
    p.name
    for p in os.scandir(skeletons_dir)
    if p.is_dir()
]


@pytest.mark.parametrize("skeleton", skeletons)
def test_skeletons(skeleton):
    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(runner, ["init", "--skeleton", skeleton, "--use-environment", "test", skeleton, "myensemble"])
        run_cmd(runner, ["validate", skeleton])


# --- commit authorship -------------------------------------------------------


@pytest.fixture
def author_env(monkeypatch):
    """Pin the ambient git identity so author/committer defaults are predictable.

    ``git.Actor.author()`` consults ``GIT_AUTHOR_*`` before falling back to
    ``user.name`` / ``user.email``, so the tests set the env explicitly rather than
    relying on whatever the developer's or CI runner's git config happens to be.
    """
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Default Author")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "default-author@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Server Bot")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "bot@server.local")


def _new_repo(path) -> GitRepo:
    os.makedirs(path, exist_ok=True)
    return GitRepo(Repo.init(path))


def _write(repo: GitRepo, name: str, contents: str) -> str:
    path = os.path.join(repo.working_dir, name)
    with open(path, "w") as f:
        f.write(contents)
    return path


@pytest.mark.parametrize(
    "actor,expected",
    [
        # fully specified: used verbatim
        ("Jo Tester <jo@example.com>", ("Jo Tester", "jo@example.com")),
        # bare name / bare email: the missing half comes from GIT_AUTHOR_*
        ("Jo Tester", ("Jo Tester", "default-author@example.com")),
        ("jo@example.com", ("Default Author", "jo@example.com")),
        ("<jo@example.com>", ("Default Author", "jo@example.com")),
        # a name with spaces isn't mistaken for an email address
        ("Jo Q. Tester", ("Jo Q. Tester", "default-author@example.com")),
    ],
)
def test_make_actor(author_env, actor, expected):
    made = make_actor(actor, None, "author")
    assert made is not None
    assert (made.name, made.email) == expected


@pytest.mark.parametrize("actor", [None, "", "   "])
def test_make_actor_empty(author_env, actor):
    # no actor -> None, so git applies its own configured identity
    assert make_actor(actor) is None


def test_make_actor_role(author_env):
    # `role` selects which of GIT_AUTHOR_* / GIT_COMMITTER_* fills a missing half
    assert make_actor("Jo Tester", None, "author").email == "default-author@example.com"
    assert make_actor("Jo Tester", None, "committer").email == "bot@server.local"
    # the default role is "committer"
    assert make_actor("Jo Tester").email == "bot@server.local"


def test_commit_files_author(author_env, tmp_path):
    repo = _new_repo(tmp_path / "repo")
    path = _write(repo, "a.txt", "one")
    commit = repo.commit_files([path], "with author", "Jo Tester <jo@example.com>")
    assert (commit.author.name, commit.author.email) == ("Jo Tester", "jo@example.com")
    # only the author is overridden; the committer stays the ambient identity
    assert (commit.committer.name, commit.committer.email) == (
        "Server Bot",
        "bot@server.local",
    )

    # no author -> git's configured author
    path = _write(repo, "a.txt", "two")
    commit = repo.commit_files([path], "no author")
    assert (commit.author.name, commit.author.email) == (
        "Default Author",
        "default-author@example.com",
    )


def test_commit_author(author_env, tmp_path):
    repo = _new_repo(tmp_path / "repo")
    repo.repo.index.add([_write(repo, "a.txt", "one")])
    commit = repo.commit("first", "Jo Tester <jo@example.com>")
    assert commit is not None
    assert (commit.author.name, commit.author.email) == ("Jo Tester", "jo@example.com")
    assert commit.committer.name == "Server Bot"


def test_commit_unborn_head(author_env, tmp_path):
    """The first commit has no HEAD to diff against."""
    repo = _new_repo(tmp_path / "repo")
    assert not repo.repo.head.is_valid()
    # nothing staged -> no empty root commit
    assert repo.commit("nothing staged") is None
    assert not repo.repo.head.is_valid()
    # staged -> the root commit is created
    repo.repo.index.add([_write(repo, "a.txt", "one")])
    assert repo.commit("root commit") is not None
    assert repo.revision


def test_commit_skipped_when_unchanged(author_env, tmp_path):
    repo = _new_repo(tmp_path / "repo")
    repo.commit_files([_write(repo, "a.txt", "one")], "first")
    revision = repo.revision
    # index matches HEAD, so there is nothing to commit
    assert repo.commit("no-op") is None
    assert repo.revision == revision
    # ... and RepoView reports that nothing was committed
    view = RepoView({"name": "test", "url": repo.working_dir}, repo)
    assert view.commit("no-op") == 0


def test_init_commit_author(author_env, tmp_path):
    """`author` passed to create_project/clone reaches every commit they make."""
    from unfurl import init

    project = str(tmp_path / "project")
    init.create_project(
        project, home="", no_runtime=True, author="Jo Tester <jo@example.com>"
    )
    init.clone(
        project,
        project,
        "ensemble2",
        existing=True,
        mono=True,
        home="",
        author="Ada Lovelace <ada@example.com>",
    )
    repo = GitRepo(Repo(project))
    authors = [
        (c.author.name, c.author.email, c.committer.name)
        for c in repo.repo.iter_commits()
    ]
    # newest first: clone's commits, then create_project's
    assert authors[-2:] == [
        ("Jo Tester", "jo@example.com", "Server Bot"),
        ("Jo Tester", "jo@example.com", "Server Bot"),
    ]
    assert all(a[:2] == ("Ada Lovelace", "ada@example.com") for a in authors[:-2])
    # the initial commit is still tagged, i.e. it wasn't skipped
    assert "INITIAL" in [t.name for t in repo.repo.tags]


def test_uri_template_git_urls():
    """A "#" inside an expression is part of it, not the start of the fragment."""
    assert split_url_fragment("git://a.com/x.git{#ref}") == (
        "git://a.com/x.git{#ref}",
        "",
    )
    assert split_url_fragment("git://a.com/x.git#{+ref}:src") == (
        "git://a.com/x.git",
        "{+ref}:src",
    )
    # unchanged for urls without templates
    assert split_url_fragment("git://a.com/x.git#v1:src") == (
        "git://a.com/x.git",
        "v1:src",
    )
    assert split_git_url("git://a.com/x.git{#ref}") == (
        "git://a.com/x.git{#ref}",
        "",
        "",
    )
    assert split_git_url("git://a.com/x.git#{+ref}:src/{name}") == (
        "git://a.com/x.git",
        "src/{name}",
        "{+ref}",
    )
    assert split_git_url_with_commit("git://a.com/x.git#main~abc123:src") == (
        "git://a.com/x.git",
        "src",
        "main",
        "abc123",
    )


SELF_REFERENCING_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
spec:
  service_template:
    repositories:
      bar:
        url: https://example.com/foo/bar.git
        revision: main
    imports:
      - file: types.yaml
        repository: bar
    topology_template:
      node_templates:
        n1:
          type: My.Node
"""

SELF_REFERENCING_TYPES = """
tosca_definitions_version: tosca_simple_unfurl_1_0_0
node_types:
  My.Node:
    derived_from: tosca.nodes.Root
"""


def test_repository_referencing_its_own_repo(tmp_path):
    """A repository can name the repo the ensemble already lives in.

    The Python DSL emits exactly that for a cross-module import whenever the
    module was loaded through a repository, so the generated YAML imports from
    the repository it is already inside. That has to resolve without cloning:
    when the ensemble isn't in an Unfurl project -- how the server exports a
    standalone repository -- there is nowhere to clone to.
    """
    repo_dir = tmp_path / "myrepo"
    repo_dir.mkdir()
    (repo_dir / "types.yaml").write_text(SELF_REFERENCING_TYPES)
    (repo_dir / "ensemble.yaml").write_text(SELF_REFERENCING_ENSEMBLE)
    repo = Repo.init(repo_dir)
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "test")
    repo.create_remote("origin", "https://example.com/foo/bar.git")
    repo.git.add(A=True)
    repo.git.commit("-m", "init")

    # UNFURL_SEARCH_ROOT confines the search for unfurl.yaml to the repository,
    # so the ensemble has no project -- the same shape the server's export
    # builds in _make_readonly_localenv().
    local_env = LocalEnv(
        str(repo_dir / "ensemble.yaml"),
        homePath="",
        overrides={"UNFURL_SEARCH_ROOT": str(repo_dir)},
    )
    # no project and no home project means nowhere to clone to
    assert local_env.project is None
    assert local_env.homeProject is None
    manifest = local_env.get_manifest(skip_validation=True)

    resolved = manifest.repositories["bar"].repo
    assert resolved, "repository 'bar' was not resolved to the containing repo"
    assert os.path.normpath(resolved.working_dir) == os.path.normpath(str(repo_dir))
    # the import actually loaded
    assert "My.Node" in manifest.tosca.template.topology_template.custom_defs


@pytest.mark.parametrize(
    "url,expected",
    [
        # Every spelling of one repository folds to one identity. This is
        # what makes it usable as a key: the same repo cloned over https by
        # one user and ssh by another must not read as two.
        ("https://unfurl.cloud/onecommons/cloudmap.git", "unfurl.cloud/onecommons/cloudmap"),
        ("https://unfurl.cloud/onecommons/cloudmap", "unfurl.cloud/onecommons/cloudmap"),
        ("https://unfurl.cloud/onecommons/cloudmap/", "unfurl.cloud/onecommons/cloudmap"),
        ("ssh://git@unfurl.cloud/onecommons/cloudmap.git", "unfurl.cloud/onecommons/cloudmap"),
        # scp-style, which git accepts and no URL parser handles natively
        ("git@unfurl.cloud:onecommons/cloudmap.git", "unfurl.cloud/onecommons/cloudmap"),
        ("git://unfurl.cloud/onecommons/cloudmap.git", "unfurl.cloud/onecommons/cloudmap"),
        # credentials are dropped, so a URL with a token in it still matches
        (
            "https://user:pass@unfurl.cloud/onecommons/cloudmap.git",
            "unfurl.cloud/onecommons/cloudmap",
        ),
        ("https://unfurl.cloud/onecommons/cloudmap.git#main:sub/dir", "unfurl.cloud/onecommons/cloudmap"),
        # a non-default port distinguishes hosts and is kept
        ("https://unfurl.cloud:8443/onecommons/cloudmap.git", "unfurl.cloud:8443/onecommons/cloudmap"),
        # DNS is case-insensitive, so the host folds...
        ("https://UNFURL.cloud/onecommons/cloudmap.git", "unfurl.cloud/onecommons/cloudmap"),
        ("HTTPS://UNFURL.CLOUD/onecommons/cloudmap.git", "unfurl.cloud/onecommons/cloudmap"),
        # ...but the path does not: a case-sensitive backend can serve
        # these as different repositories, and merging two repos under one
        # identity is worse than failing to merge one.
        ("https://unfurl.cloud/OneCommons/CloudMap.git", "unfurl.cloud/OneCommons/CloudMap"),
        # local paths pass through
        ("/tmp/local/repo", "/tmp/local/repo"),
        ("file:///tmp/local/repo", "/tmp/local/repo"),
        ("", ""),
    ],
)
def test_normalize_git_url_hard(url, expected):
    assert normalize_git_url_hard(url) == expected
    # Idempotent: feeding the result back in must not change it, or a
    # value normalized twice would stop matching one normalized once.
    assert normalize_git_url_hard(normalize_git_url_hard(url)) == expected


def test_normalize_git_url_case_folding_scope():
    # hard=1 keeps the user name (case-sensitive) while still folding the host.
    assert normalize_git_url("https://User:pw@HOST/a/b.git", hard=1) == "https://User@host/a/b.git"
    # hard=0 is untouched -- callers using it want the URL as given.
    assert normalize_git_url("https://HOST/A/b.git") == "https://HOST/A/b.git"


@pytest.mark.parametrize("remote", ["", "https://example.com/org/outer.git"])
def test_saving_keeps_a_nested_projects_spec_url(tmp_path, monkeypatch, remote):
    """A project inside a larger git repo still loads after its manifest is
    saved: the save doesn't drop the project's folder from the ``spec``
    repository's url."""
    outer = tmp_path / "outer"
    (outer / "sub").mkdir(parents=True)
    repo = Repo.init(outer)
    with repo.config_writer() as cw:
        cw.set_value("user", "email", "test@example.com")
        cw.set_value("user", "name", "test")
    (outer / "README").write_text("readme")
    repo.git.add(A=True)
    repo.git.commit("-m", "init")
    monkeypatch.chdir(outer / "sub")
    run_cmd(CliRunner(), ["--home", "", "init", ".", "--existing"])
    if remote:
        # added later, which is what updating the url is for
        repo.create_remote("origin", remote)

    ensemble_path = str(outer / "sub" / "ensemble" / "ensemble.yaml")
    manifest = LocalEnv(ensemble_path, homePath="").get_manifest()
    manifest.update_repositories()  # as saving a job does
    manifest.manifest.save()

    reloaded = LocalEnv(ensemble_path, homePath="").get_manifest()
    spec_url = reloaded.repositories["spec"].url
    if remote:
        assert spec_url == remote + "#:sub"
    else:
        assert spec_url.startswith("git-local://") and spec_url.endswith("/sub")


USER, TOKEN = "deploy", "t=k@n:x/y"


class AuthGitServer:
    """Bare repositories served by `git http-backend` behind basic auth for
    USER and TOKEN."""

    def __init__(self, root, port):
        self.root = root
        self.port = port

    def url(self, name, credentials=False):
        userinfo = f"{USER}:{quote(TOKEN, safe='')}@" if credentials else ""
        return f"http://{userinfo}127.0.0.1:{self.port}/{name}.git"

    def commit(self, name, files, symlinks={}):
        """Commit ``files`` (path: text) and ``symlinks`` (path: target) to
        repository ``name``, creating it."""
        work = self.root / "work" / name
        if not work.exists():
            work.mkdir(parents=True)
            _git("init", "-q", "-b", "main", cwd=work)
        for path, text in files.items():
            (work / path).write_text(text)
        for path, target in symlinks.items():
            os.symlink(target, work / path)
        _git("add", "-A", cwd=work)
        _git("commit", "-q", "-m", "commit", cwd=work)
        bare = self.root / "served" / f"{name}.git"
        if not bare.exists():
            _git("clone", "-q", "--bare", str(work), str(bare), cwd=self.root)
        else:
            _git("push", "-q", str(bare), "main", cwd=work)


def _git(*args, cwd):
    import subprocess

    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _serve_git(handler, root, remote_user=""):
    """Answer ``handler``'s request with `git http-backend` serving the
    repositories in ``root``, pushes too for ``remote_user``."""
    import subprocess

    path, _, query = handler.path.partition("?")
    length = int(handler.headers.get("Content-Length") or 0)
    env = dict(
        os.environ,
        GIT_PROJECT_ROOT=str(root),
        GIT_HTTP_EXPORT_ALL="1",
        PATH_INFO=path,
        QUERY_STRING=query,
        REQUEST_METHOD=handler.command,
        CONTENT_TYPE=handler.headers.get("Content-Type", ""),
        HTTP_CONTENT_ENCODING=handler.headers.get("Content-Encoding", ""),
        HTTP_GIT_PROTOCOL=handler.headers.get("Git-Protocol", ""),
        REMOTE_USER=remote_user,
    )
    out = subprocess.run(
        ["git", "http-backend"],
        input=handler.rfile.read(length),
        env=env,
        capture_output=True,
    ).stdout
    sep = b"\r\n\r\n" if b"\r\n\r\n" in out else b"\n\n"
    head, _, body = out.partition(sep)
    status, headers = 200, []
    for line in head.decode().splitlines():
        key, _, value = line.partition(":")
        if key.lower() == "status":
            status = int(value.split()[0])
        else:
            headers.append((key, value.strip()))
    handler.send_response(status)
    for key, value in headers:
        handler.send_header(key, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@contextlib.contextmanager
def _http_server(handle):
    """The port of an HTTP server on 127.0.0.1 that answers every request with
    ``handle(handler)``."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            handle(self)

        do_POST = do_GET

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()


def _challenge(handler):
    handler.send_response(401)
    handler.send_header("WWW-Authenticate", 'Basic realm="git"')
    handler.send_header("Content-Length", "0")
    handler.end_headers()


@pytest.fixture
def auth_git_server(tmp_path, monkeypatch):
    """An AuthGitServer with repository "repo" (a README). Git is isolated
    from this machine's config, so nothing prompts or stores the token."""
    import base64

    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    # left set by tests that run the cli, where it would skip the pulls tested
    monkeypatch.delenv("UNFURL_SKIP_UPSTREAM_CHECK", raising=False)
    (tmp_path / "served").mkdir()
    expected = "Basic " + base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()

    def handle(handler):
        if handler.headers.get("Authorization") != expected:
            _challenge(handler)
        else:
            _serve_git(handler, tmp_path / "served", USER)

    with _http_server(handle) as port:
        git_server = AuthGitServer(tmp_path, port)
        git_server.commit("repo", {"README": "hi\n"})
        yield git_server


def test_a_credentialed_clone_stores_no_credentials(auth_git_server, tmp_path):
    from unfurl.repo import Repo as UnfurlRepo
    from unfurl.util import UnfurlError

    url = auth_git_server.url("repo")
    with pytest.raises(UnfurlError):
        UnfurlRepo.create_working_dir(url, str(tmp_path / "anon"))

    for symlinks in (True, False):
        dest = tmp_path / f"clone-{symlinks}"
        repo = UnfurlRepo.create_working_dir(
            url, str(dest), username=USER, password=TOKEN, symlinks=symlinks
        )
        assert (dest / "README").exists()
        assert repo.repo.git.config("remote.origin.url") == url
        config = (dest / ".git" / "config").read_text()
        assert "t%3Dk" not in config and USER not in config
        if not symlinks:
            assert repo.repo.git.config("core.symlinks") == "false"
        # nor does the repository object the clone returns, which is cached
        # and used for later requests
        fetched = repo.run_cmd(["fetch", "-q"])[0] == 0
        assert not fetched, f"fetched with the clone's credentials ({symlinks=})"


def test_git_config_env_appends():
    from unfurl.repo import git_config_env

    inherited = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b"}
    assert git_config_env([("c.d", "1"), ("e.f", "2")], inherited) == {
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_1": "c.d",
        "GIT_CONFIG_VALUE_1": "1",
        "GIT_CONFIG_KEY_2": "e.f",
        "GIT_CONFIG_VALUE_2": "2",
    }
    assert git_config_env([("c.d", "1")], {})["GIT_CONFIG_KEY_0"] == "c.d"


MODES = {
    "hosted": dict(apply_url_credentials=True, transient_url_credentials=True),
    "gui": dict(apply_url_credentials=True),
    "cli": {},
}


def _project_env(tmp_path, mode="hosted", **overrides):
    """A LocalEnv on an empty project, with the overrides of ``mode``:
    the hosted server's, the local gui's, or the command line's, and
    ``overrides``."""
    from unfurl.localenv import LocalEnv

    project = tmp_path / "project"
    project.mkdir()
    _git("init", "-q", cwd=project)
    (project / "unfurl.yaml").write_text("apiVersion: unfurl/v1.0.0\nkind: Project\n")
    return LocalEnv(
        str(project), homePath="", can_be_empty=True, overrides={**MODES[mode], **overrides}
    )


@pytest.mark.parametrize("mode", MODES)
def test_hosted_server_clones_keep_no_credentials(auth_git_server, tmp_path, mode):
    env = _project_env(tmp_path, mode)
    given = auth_git_server.url("repo", credentials=True)
    repo, _, created = env.find_or_create_working_dir(given)
    assert created
    stored = repo.repo.git.config("remote.origin.url")
    # on a user's own machine the url is kept as given, as git does
    assert stored == (auth_git_server.url("repo") if mode == "hosted" else given)


def test_the_server_clones_and_pulls_with_the_requests_credentials(
    auth_git_server, tmp_path
):
    """The server's clones on the cloud server's host are made and pulled
    with the request's credentials, which none of them stores."""
    from unfurl.repo import request_credentials

    env = _project_env(tmp_path)
    host = f"http://127.0.0.1:{auth_git_server.port}/"
    url = auth_git_server.url("repo")
    token = request_credentials.set((host, USER, TOKEN))
    try:
        repo, _, created = env.find_or_create_working_dir(url)
        assert created and repo.repo.git.config("remote.origin.url") == url
        auth_git_server.commit("repo", {"README": "updated\n"})
        repo, _, created = env.find_or_create_working_dir(url)
        assert not created
    finally:
        request_credentials.reset(token)
    assert open(os.path.join(repo.working_dir, "README")).read() == "updated\n"


@pytest.fixture
def hosted_client(auth_git_server, tmp_path, monkeypatch):
    """A client of a hosted server whose projects are on ``auth_git_server``."""
    from cachelib import SimpleCache
    from unfurl.server import serve

    monkeypatch.setattr(serve, "_cache", SimpleCache())
    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    for name, value in {
        "UNFURL_CLONE_ROOT": str(tmp_path / "clones"),
        "UNFURL_CLOUD_SERVER": f"http://127.0.0.1:{auth_git_server.port}/",
        "UNFURL_LOCAL_PROJECTS": {},
        "UNFURL_GUI_MODE": None,
        "UNFURL_OPTIONS": {"home": ""},
        "CACHE_CONTROL_SERVE_STALE": 0,
        "CACHE_DEFAULT_PULL_TIMEOUT": 0,
        "CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT": 300,
    }.items():
        monkeypatch.setitem(serve.app.config, name, value)
    auth_git_server.commit(
        "project", {"unfurl.yaml": "apiVersion: unfurl/v1.0.0\nkind: Project\n"}
    )
    return serve.app.test_client()


def _credentials(password):
    from base64 import b64encode

    if not password:
        return {}
    return {"X-Git-Credentials": b64encode(f"{USER}:{password}".encode()).decode()}


def _export_with(client, password, **query):
    headers = _credentials(password)
    query = {"format": "environments", "auth_project": "project", "branch": "main", **query}
    return client.get("/export", query_string=query, headers=headers)


MISSING = "This project doesn't exist or needs git credentials."
REFUSED = "This project doesn't exist or its git credentials were refused."


@pytest.mark.parametrize("password, message", [("", MISSING), ("wrong", REFUSED)])
def test_an_export_without_working_credentials_is_unauthorized(
    hosted_client, password, message
):
    # not only on the first try, which clones
    for _ in range(2):
        res = _export_with(hosted_client, password)
        assert res.status_code == 401, res.get_data(as_text=True)
        assert res.get_json() == {"code": "UNAUTHORIZED", "message": message}
    res = _export_with(hosted_client, TOKEN)
    assert res.status_code == 200, res.get_data(as_text=True)


def test_a_pull_without_working_credentials_is_unauthorized(hosted_client, auth_git_server):
    assert _export_with(hosted_client, TOKEN).status_code == 200
    auth_git_server.commit("project", {"README": "changed"})
    res = _export_with(hosted_client, "wrong")
    assert res.status_code == 401, res.get_data(as_text=True)
    assert res.get_json() == {"code": "UNAUTHORIZED", "message": REFUSED}


def test_a_project_hidden_from_the_credentials_is_unauthorized(hosted_client):
    """Git servers answer for it as for one that doesn't exist."""
    res = _export_with(hosted_client, TOKEN, auth_project="hidden")
    assert res.status_code == 401, res.get_data(as_text=True)
    assert res.get_json() == {"code": "UNAUTHORIZED", "message": REFUSED}


@pytest.mark.parametrize(
    "error, refused",
    [
        ("fatal: could not read Username for 'http://h': terminal prompts disabled", True),
        ("fatal: Authentication failed for 'https://h/x.git/'", True),
        ("remote: HTTP Basic: Access denied", True),
        ("The requested URL returned error: 403", True),
        ("fatal: repository 'https://h/org/proj.git/' not found", True),
        ("remote: The project you were looking for could not be found or you don't have permission to view it.", True),
        ("fatal: unable to access 'https://h/': Could not resolve host: h", False),
        ("fatal: Remote branch exported not found in upstream origin", False),
        ("fatal: repository '/a/path' does not exist", False),
    ],
)
def test_a_refusal_of_credentials_is_told_apart(error, refused):
    from git import GitCommandError
    from unfurl.repo import credentials_refused

    assert credentials_refused(GitCommandError("git", 128, stderr=error)) == refused


def test_a_cloudmap_without_credentials_is_unauthorized(hosted_client):
    res = hosted_client.get(
        "/cloudmap", query_string={"auth_project": "project", "branch": "main"}
    )
    assert res.status_code == 401, res.get_data(as_text=True)
    assert res.get_json() == {"code": "UNAUTHORIZED", "message": MISSING}


CLOUDMAP = "apiVersion: unfurl/v1.0.0\nkind: CloudMap\nrepositories: {}\n"


@pytest.mark.parametrize("path", ["/cloudmap", "/cloudmap/graph"])
def test_a_cloudmap_is_cloned_with_the_requests_credentials(
    hosted_client, auth_git_server, tmp_path, path
):
    auth_git_server.commit("project", {"cloudmap.yaml": CLOUDMAP})
    query = {"auth_project": "project", "branch": "main"}
    res = hosted_client.get(path, query_string=query, headers=_credentials("wrong"))
    assert res.status_code == 401, res.get_data(as_text=True)
    assert res.get_json() == {"code": "UNAUTHORIZED", "message": REFUSED}
    res = hosted_client.get(path, query_string=query, headers=_credentials(TOKEN))
    assert res.status_code == 200, res.get_data(as_text=True)
    # not where requests without credentials are served from, which stay refused
    assert hosted_client.get(path, query_string=query).status_code == 401
    assert os.path.isdir(tmp_path / "clones/private/project/main/.git")
    assert not os.path.exists(tmp_path / "clones/public/project/main/.git")


def test_everyone_shares_the_clone_of_a_public_cloudmap(
    hosted_client, auth_git_server, tmp_path, monkeypatch
):
    """A write is committed there without a push, so others see it."""
    from unfurl.server import serve

    auth_git_server.commit("project", {"cloudmap.yaml": CLOUDMAP})
    served = f"{auth_git_server.root / 'served'}/"  # needs no credentials
    monkeypatch.setitem(serve.app.config, "UNFURL_CLOUD_SERVER", served)
    url = "example.com/a/repo.git"
    query = {"auth_project": "project", "branch": "main"}
    res = hosted_client.post(
        "/cloudmap",
        query_string={"auth_project": "project"},
        json={
            "branch": "main",
            "username": USER,
            "private_token": TOKEN,
            "repositories": {url: {"git": url, "protocols": ["https"]}},
        },
    )
    assert res.status_code == 200, res.get_data(as_text=True)
    for headers in (_credentials(TOKEN), {}):
        res = hosted_client.get("/cloudmap", query_string=query, headers=headers)
        assert url in res.get_data(as_text=True)
    assert not os.path.exists(tmp_path / "clones/private")


def test_a_cloudmap_write_clones_with_the_requests_credentials(
    hosted_client, auth_git_server, tmp_path
):
    auth_git_server.commit("project", {"cloudmap.yaml": CLOUDMAP})
    url = "example.com/a/repo.git"
    body = {
        "branch": "main",
        "username": USER,
        "private_token": "wrong",
        "repositories": {url: {"git": url, "protocols": ["https"]}},
    }
    query = {"auth_project": "project"}
    res = hosted_client.post("/cloudmap", query_string=query, json=body)
    assert res.status_code == 401, res.get_data(as_text=True)
    body["private_token"] = TOKEN
    res = hosted_client.post("/cloudmap", query_string=query, json=body)
    assert res.status_code == 200, res.get_data(as_text=True)
    clone = Repo(tmp_path / "clones/private/project/main")
    assert url in clone.git.show("main:cloudmap.yaml")
    res = hosted_client.get(
        "/cloudmap",
        query_string=dict(query, branch="main"),
        headers=_credentials(TOKEN),
    )
    assert url in res.get_data(as_text=True)


def test_only_the_projects_own_credentials_are_unauthorized():
    """Another repository's refusal isn't reported as the project's."""
    from unfurl.repo import GitCredentialsError
    from unfurl.server.serve import app, create_exception_response

    with app.test_request_context():
        res = create_exception_response(GitCredentialsError("git clone of /a/path"))
    assert res.status_code == 500
    assert res.get_json()["message"] == "An internal error occurred"


def test_other_clone_failures_are_internal_errors(hosted_client):
    res = _export_with(hosted_client, TOKEN, branch="missing")
    assert res.status_code == 500, res.get_data(as_text=True)
    assert res.get_json()["code"] == "INTERNAL_ERROR"


@pytest.mark.parametrize("hosted", [True, False])
def test_the_hosted_server_logs_tracebacks(hosted_client, monkeypatch, caplog, hosted):
    if not hosted:
        monkeypatch.setenv("UNFURL_SERVE_PATH", ".")
    res = _export_with(hosted_client, TOKEN, branch="missing")
    assert res.status_code == 500, res.get_data(as_text=True)
    assert ("details" not in res.get_json()) == hosted
    logged = "An internal error occurred\nTraceback (most recent call last)"
    assert (logged in caplog.text) == hosted


def test_the_server_borrows_no_clones_stored_credentials(auth_git_server, tmp_path):
    """Without the request's credentials, the server doesn't use those stored
    in another clone's url, which could be another user's."""
    import git as gitpython
    from unfurl.util import UnfurlError

    env = _project_env(tmp_path)
    auth_git_server.commit("project", {"unfurl.yaml": "x\n"})
    keeper = tmp_path / "project" / "keeper"
    given = auth_git_server.url("project", credentials=True)
    _git("clone", "-q", given, str(keeper), cwd=tmp_path)
    env.project.workingDirs[str(keeper)] = GitRepo(gitpython.Repo(keeper)).as_repo_view()
    with pytest.raises(UnfurlError):
        env.find_or_create_working_dir(auth_git_server.url("repo"))


@pytest.mark.parametrize("mode", MODES)
def test_a_blueprint_clone_keeps_no_credentials(auth_git_server, tmp_path, mode):
    from unfurl.init import EnsembleBuilder

    project_yaml = "apiVersion: unfurl/v1.0.0\nkind: Project\n"
    auth_git_server.commit("blueprint", {"unfurl.yaml": project_yaml})
    given = auth_git_server.url("blueprint", credentials=True)
    options: dict = {"home": ""}
    if mode != "cli":
        options["parent_localenv"] = _project_env(tmp_path, mode)
    dest = tmp_path / "dest"
    EnsembleBuilder(given, "ensemble", options).clone_remote_project(None, str(dest))
    stored = gitpython_config(dest, "remote.origin.url")
    assert stored == (auth_git_server.url("blueprint") if mode == "hosted" else given)


@pytest.mark.parametrize("safe_mode", [True, False])
def test_an_untrusted_projects_clones_check_out_no_symlinks(
    auth_git_server, tmp_path, safe_mode
):
    """In safe mode, the server's, a committed symlink could expose a file
    outside the clone: it's written as a plain file, at the first checkout
    and every later one."""
    auth_git_server.commit("links", {"README": "x"}, symlinks={"first": "/etc/hosts"})
    env = _project_env(tmp_path, "cli", safe_mode=safe_mode)
    url = auth_git_server.url("links", credentials=True)
    repo, _, created = env.find_or_create_working_dir(url)
    assert created
    auth_git_server.commit("links", {}, symlinks={"later": "/etc/hosts"})
    env.find_or_create_working_dir(url)
    for name in ["first", "later"]:
        path = os.path.join(repo.working_dir, name)
        assert os.path.lexists(path)
        assert os.path.islink(path) != safe_mode, name



def test_a_local_copy_of_a_clone_without_symlinks_has_none(tmp_path):
    """Copying a working directory, as cloning a local project does, keeps
    its ``core.symlinks=false``."""
    source = tmp_path / "source"
    source.mkdir()
    _git("init", "-q", "-b", "main", cwd=source)
    os.symlink("/etc/hosts", source / "link")
    _git("add", "-A", cwd=source)
    _git("commit", "-q", "-m", "commit", cwd=source)
    for symlinks in (True, False):
        _git("config", "core.symlinks", str(symlinks).lower(), cwd=source)
        copy = GitRepo(Repo(source)).clone(str(tmp_path / f"copy-{symlinks}"))
        assert os.path.islink(os.path.join(copy.working_dir, "link")) == symlinks
        if not symlinks:
            assert copy.repo.git.config("core.symlinks") == "false"

def test_a_clone_made_before_safe_mode_stops_checking_out_symlinks(
    auth_git_server, tmp_path
):
    auth_git_server.commit("links", {"README": "x"})
    env = _project_env(tmp_path, "cli")
    url = auth_git_server.url("links", credentials=True)
    repo, _, _ = env.find_or_create_working_dir(url)
    env.overrides["safe_mode"] = True
    auth_git_server.commit("links", {}, symlinks={"later": "/etc/hosts"})
    env.find_or_create_working_dir(url)
    assert not os.path.islink(os.path.join(repo.working_dir, "later"))


def test_an_untrusted_blueprint_clone_checks_out_no_symlinks(auth_git_server, tmp_path):
    from unfurl.init import EnsembleBuilder

    project_yaml = "apiVersion: unfurl/v1.0.0\nkind: Project\n"
    auth_git_server.commit(
        "blueprint", {"unfurl.yaml": project_yaml}, symlinks={"link": "/etc/hosts"}
    )
    options: dict = {
        "home": "",
        "parent_localenv": _project_env(tmp_path, "hosted", safe_mode=True),
    }
    dest = tmp_path / "dest"
    given = auth_git_server.url("blueprint", credentials=True)
    EnsembleBuilder(given, "ensemble", options).clone_remote_project(None, str(dest))
    assert (dest / "link").exists() and not (dest / "link").is_symlink()


def gitpython_config(path, key):
    import git as gitpython

    return gitpython.Repo(path).git.config(key)


@pytest.mark.parametrize("gui", [False, True])
def test_only_the_hosted_server_keeps_clones_free_of_credentials(
    tmp_path, monkeypatch, gui
):
    from unfurl.server.serve import app, _make_readonly_localenv

    project_env = _project_env(tmp_path, "cli")
    monkeypatch.setitem(app.config, "UNFURL_GUI_MODE", project_env if gui else None)
    monkeypatch.setitem(app.config, "UNFURL_OPTIONS", {})
    with app.app_context():
        err, local_env = _make_readonly_localenv(str(tmp_path), "project")
    assert not err and local_env
    assert local_env.overrides.get("apply_url_credentials")
    assert bool(local_env.overrides.get("transient_url_credentials")) == (not gui)


def _serve(monkeypatch, auth_git_server, tmp_path, gui=False):
    """The server app, with its cloud server at the test git server, in
    server mode or, with ``gui``, the local gui's."""
    from unfurl.server import serve

    config = serve.app.config
    monkeypatch.setitem(
        config, "UNFURL_CLOUD_SERVER", f"http://127.0.0.1:{auth_git_server.port}/"
    )
    # hosted, not `unfurl serve <path>` serving a local project
    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    monkeypatch.setitem(config, "UNFURL_CLONE_ROOT", str(tmp_path / "clones"))
    monkeypatch.setitem(config, "UNFURL_LOCAL_PROJECTS", {})
    monkeypatch.setitem(
        config, "UNFURL_GUI_MODE", _project_env(tmp_path, "gui") if gui else None
    )
    return serve


def _git_credentials_header():
    from base64 import b64encode

    return {"X-Git-Credentials": b64encode(f"{USER}:{TOKEN}".encode()).decode()}


def _stored_config(repo):
    with open(os.path.join(repo.working_dir, ".git", "config")) as f:
        return f.read()


def test_the_servers_project_clones_keep_no_credentials(
    auth_git_server, tmp_path, monkeypatch
):
    """The server clones and pulls a project with the request's credentials,
    and stores them nowhere; once the request ends, nothing holds them."""
    from unfurl.repo import request_credentials

    serve = _serve(monkeypatch, auth_git_server, tmp_path)
    args = {"username": USER, "private_token": TOKEN}
    with serve.app.test_request_context(headers=_git_credentials_header()):
        serve.app.preprocess_request()
        repo = serve._clone_repo("repo", "main", None, args)
        assert TOKEN not in _stored_config(repo)
        assert quote(TOKEN, safe="") not in _stored_config(repo)
        auth_git_server.commit("repo", {"later": "x"})
        serve.pull(repo, "main")
        assert os.path.exists(os.path.join(repo.working_dir, "later"))
    assert request_credentials.get() is None


def test_the_local_guis_clones_keep_their_credentials(
    auth_git_server, tmp_path, monkeypatch
):
    """The local gui's clones are the user's own, and keep their credentials
    in their url so the user's later pulls work."""
    from unfurl.repo import request_credentials

    serve = _serve(monkeypatch, auth_git_server, tmp_path, gui=True)
    args = {"username": USER, "private_token": TOKEN}
    with serve.app.test_request_context(headers=_git_credentials_header()):
        serve.app.preprocess_request()
        assert request_credentials.get() is None
        repo = serve._clone_repo("repo", "main", None, args)
        assert quote(TOKEN, safe="") in _stored_config(repo)


def test_a_clone_made_with_stored_credentials_is_cleaned(
    auth_git_server, tmp_path, monkeypatch
):
    serve = _serve(monkeypatch, auth_git_server, tmp_path)
    args = {"username": USER, "private_token": TOKEN}
    with serve.app.test_request_context():
        path = serve._get_project_repo_dir("repo", "main", args)
    os.makedirs(os.path.dirname(path))
    stored = auth_git_server.url("repo", credentials=True)
    _git("clone", "-q", stored, path, cwd=tmp_path)
    _git("remote", "set-url", "--push", "origin", stored, cwd=path)
    with serve.app.test_request_context(headers=_git_credentials_header()):
        serve.app.preprocess_request()
        repo = serve._get_project_repo("repo", "main", args)
        assert repo
        config = _stored_config(repo)
    assert quote(TOKEN, safe="") not in config, config
    assert auth_git_server.url("repo") in config


def test_credentials_set_during_a_request_end_with_it(tmp_path, monkeypatch):
    """As a batch sets each of its requests' credentials: the request's
    teardown undoes them, whether or not it brought its own."""
    from unfurl.repo import request_credentials
    from unfurl.server import serve

    monkeypatch.setitem(serve.app.config, "UNFURL_GUI_MODE", None)
    monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    with serve.app.test_request_context():
        serve.app.preprocess_request()
        serve.set_request_credentials("someone", "their-token")
        assert request_credentials.get()
    assert request_credentials.get() is None


def test_a_shared_servers_requests_bring_their_credentials(monkeypatch):
    """Each request to a server other users share, hosted or `unfurl serve`,
    binds its credentials; in GUI mode, none does."""
    import base64

    from unfurl.repo import request_credentials
    from unfurl.server import serve

    header = {"X-Git-Credentials": base64.b64encode(b"someone:their-token").decode()}
    for serve_path, gui, bound in (
        ("", None, True),
        ("/srv/project", None, True),
        ("", True, False),
    ):
        monkeypatch.setenv("UNFURL_SERVE_PATH", serve_path)
        monkeypatch.setitem(serve.app.config, "UNFURL_GUI_MODE", gui)
        with serve.app.test_request_context(headers=header):
            serve.bind_request_credentials()
            assert (request_credentials.get() is not None) == bound, (serve_path, gui)
        assert request_credentials.get() is None


def test_a_local_project_is_found_by_either_spelling_of_a_symlinked_path(
    tmp_path, monkeypatch
):
    """In GUI mode, a local: project id finds its project whether or not its
    path goes through a symlink; an id the server doesn't serve is a 404."""
    from werkzeug.exceptions import HTTPException

    from unfurl.server import serve

    real = tmp_path / "real"
    link = tmp_path / "link"
    result = CliRunner().invoke(cli, ["--home", "", "init", "--empty", str(real)])
    assert result.exit_code == 0, result.output
    link.symlink_to(real)
    monkeypatch.setitem(serve.app.config, "UNFURL_CLOUD_SERVER", "https://unfurl.cloud")
    monkeypatch.setitem(serve.app.config, "UNFURL_LOCAL_PROJECTS", {})
    for served, requested in ((link, real), (real, link)):
        local_env = LocalEnv(str(served), can_be_empty=True)
        monkeypatch.setitem(serve.app.config, "UNFURL_GUI_MODE", local_env)
        serve.set_local_projects(local_env, str(tmp_path / "clones"), True)
        path = serve._get_project_repo_dir(f"local:{requested}", "main", None)
        assert os.path.realpath(path) == os.path.realpath(real), (served, requested)

    with serve.app.test_request_context():
        with pytest.raises(HTTPException) as refused:
            serve._get_project_repo_dir(f"local:{tmp_path / 'other'}", "main", None)
    response = refused.value.get_response()
    assert response.status_code == 404
    assert "isn't one this server serves" in response.get_data(as_text=True)


def test_the_server_pushes_with_credentials_it_doesnt_store(
    auth_git_server, tmp_path, monkeypatch
):
    from unfurl.server import endpoints

    serve = _serve(monkeypatch, auth_git_server, tmp_path)
    monkeypatch.setattr(endpoints, "set_branch_head", lambda *args: None)
    args = {"username": USER, "private_token": TOKEN}
    with serve.app.test_request_context(headers=_git_credentials_header()):
        serve.app.preprocess_request()
        repo = serve._clone_repo("repo", "main", None, args)
        start = repo.revision
        with open(os.path.join(repo.working_dir, "pushed"), "w") as f:
            f.write("x")
        repo.commit_files([os.path.join(repo.working_dir, "pushed")], "push it")
        err = endpoints._push_changes(repo, USER, TOKEN, start, "repo", "main")
        assert err is None, err
    assert repo.revision == _git_out("rev-parse", "main", cwd=auth_git_server.root / "served" / "repo.git")
    assert quote(TOKEN, safe="") not in _stored_config(repo)


def test_a_push_keeps_its_credentials_off_the_command_line(
    auth_git_server, tmp_path, monkeypatch
):
    """A server that isn't hosted pushes a write with the request's
    credentials, which its push command doesn't hold."""
    from unfurl.server import endpoints

    serve = _serve(monkeypatch, auth_git_server, tmp_path)
    monkeypatch.setattr(endpoints, "_hosted", lambda: False)
    monkeypatch.setattr(endpoints, "set_branch_head", lambda *args: None)
    args = {"username": USER, "private_token": TOKEN}
    trace = tmp_path / "trace"
    with serve.app.test_request_context():
        # a clone that keeps no credentials, so only the request's can push
        repo = serve._clone_repo("repo", "main", None, args)
        start = repo.revision
        with open(os.path.join(repo.working_dir, "pushed"), "w") as f:
            f.write("x")
        repo.commit_files([os.path.join(repo.working_dir, "pushed")], "push it")
        monkeypatch.setenv("GIT_TRACE", str(trace))
        err = endpoints._push_changes(repo, USER, TOKEN, start, "repo", "main")
    assert err is None, err
    assert _git_out("rev-parse", "main", cwd=auth_git_server.root / "served" / "repo.git") == repo.revision
    traced = trace.read_text()
    assert " push " in traced
    for secret in (TOKEN, quote(TOKEN, safe="")):
        assert secret not in traced


def test_a_push_rejected_because_the_branch_moved_isnt_merged(
    auth_git_server, tmp_path, monkeypatch
):
    """A write whose push is rejected because another commit reached the
    branch first is rolled back, not merged with a commit its client hasn't
    seen, on a server that isn't hosted too."""
    from unfurl.server import endpoints

    serve = _serve(monkeypatch, auth_git_server, tmp_path)
    for module in [serve, endpoints]:
        monkeypatch.setattr(module, "_hosted", lambda: False)
    args = {"username": USER, "private_token": TOKEN}
    with serve.app.test_request_context():
        repo = serve._clone_repo("repo", "main", None, args)
        start = repo.revision
        auth_git_server.commit("repo", {"README": "moved\n"})
        moved = _git_out("rev-parse", "main", cwd=auth_git_server.root / "served" / "repo.git")
        with open(os.path.join(repo.working_dir, "pushed"), "w") as f:
            f.write("x")
        repo.commit_files([os.path.join(repo.working_dir, "pushed")], "push it")
        err = endpoints._push_changes(repo, USER, TOKEN, start, "repo", "main")
    assert err is not None
    assert repo.revision == start
    assert _git_out("rev-parse", "main", cwd=auth_git_server.root / "served" / "repo.git") == moved


def test_a_later_requests_credentials_pull_and_push(
    auth_git_server, tmp_path, monkeypatch
):
    """A server that isn't hosted pulls and pushes its clone with a later
    request's credentials, which a token holding characters a url reserves
    doesn't break."""
    from unfurl.server import endpoints

    serve = _serve(monkeypatch, auth_git_server, tmp_path)
    for module in [serve, endpoints]:
        monkeypatch.setattr(module, "_hosted", lambda: False)
    monkeypatch.setattr(endpoints, "set_branch_head", lambda *args: None)
    served = auth_git_server.root / "served" / "repo.git"
    args = {"username": USER, "private_token": TOKEN}
    with serve.app.test_request_context():
        serve._clone_repo("repo", "main", None, args)
        repo = serve._get_project_repo("repo", "main", args)
        assert isinstance(repo, GitRepo)
        auth_git_server.commit("repo", {"README": "moved\n"})
        assert repo.pull(with_exceptions=True)
        assert repo.revision == _git_out("rev-parse", "main", cwd=served)
        with open(os.path.join(repo.working_dir, "pushed"), "w") as f:
            f.write("x")
        start = repo.revision
        repo.commit_files([os.path.join(repo.working_dir, "pushed")], "push it")
        err = endpoints._push_changes(repo, USER, TOKEN, start, "repo", "main")
    assert err is None, err
    assert _git_out("rev-parse", "main", cwd=served) == repo.revision


@pytest.mark.parametrize("rejected", [False, True], ids=["pushed", "rejected"])
def test_an_environment_patch_pushes_with_credentials_off_the_command_line(
    auth_git_server, tmp_path, monkeypatch, caplog, rejected
):
    """/update_environment commits and pushes with the request's credentials,
    which no command line git runs, no response and no log holds, whether the
    host takes the push or rejects it."""
    import base64
    import logging
    import sys

    from unfurl.server import endpoints

    auth_git_server.commit(
        "repo", {"unfurl.yaml": "apiVersion: unfurl/v1.0.0\nkind: Project\n"}
    )
    serve, _ = _serve_in_process(monkeypatch, auth_git_server, tmp_path)
    monkeypatch.setattr(endpoints, "set_branch_head", lambda *args: None)
    if rejected:
        serve_git = _serve_git

        def no_pushes(handler, root, remote_user=""):
            # without a user, git http-backend refuses a push
            serve_git(handler, root)

        monkeypatch.setattr(sys.modules[__name__], "_serve_git", no_pushes)
    served = auth_git_server.root / "served" / "repo.git"
    head = _git_out("rev-parse", "main", cwd=served)
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    patch = [{"name": "staging", "__typename": "DeploymentEnvironment"}]
    with caplog.at_level(logging.DEBUG):
        res = serve.app.test_client().post(
            "/update_environment?auth_project=repo",
            json={
                "patch": patch,
                "branch": "main",
                "latest_commit": head,
                "username": USER,
                "private_token": TOKEN,
            },
        )
    response = res.get_data(as_text=True)
    assert res.status_code == (500 if rejected else 200), response
    assert (_git_out("rev-parse", "main", cwd=served) != head) == (not rejected)
    traced = trace.read_text()
    assert " push " in traced
    basic = base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()
    for secret in (TOKEN, quote(TOKEN, safe=""), basic):
        assert secret not in traced
        assert secret not in response
        assert secret not in caplog.text


def _git_out(*args, cwd):
    import subprocess

    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _serve_in_process(monkeypatch, auth_git_server, tmp_path):
    """The hosted server's app, as `_serve` sets it up, with a cache, for
    requests through its test client; and the cache."""
    from flask_caching import Cache

    serve = _serve(monkeypatch, auth_git_server, tmp_path)
    cache = Cache(config={"CACHE_TYPE": "SimpleCache"})
    cache.init_app(serve.app)
    monkeypatch.setattr(serve, "_cache", cache)
    for timeout in (
        "CACHE_DEFAULT_PULL_TIMEOUT",
        "CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT",
        "CACHE_CONTROL_SERVE_STALE",
    ):
        monkeypatch.setitem(serve.app.config, timeout, 0)
    monkeypatch.setitem(serve.app.config, "UNFURL_OPTIONS", {"home": ""})
    return serve, cache


DEP_USER, DEP_TOKEN = "dep", "d3p=t0k+n"


def _dependency_ensemble(url, credential, token=DEP_TOKEN):
    lines = [
        "apiVersion: unfurl/v1.0.0",
        "kind: Ensemble",
        "spec:",
        "  service_template:",
        "    repositories:",
        "      dep:",
        f"        url: {url}",
    ]
    if credential:
        lines += [
            "        credential:",
            f"          user: {DEP_USER}",
            f'          token: "{token}"',
        ]
    lines += [
        "    imports:",
        "      - file: types.yaml",
        "        repository: dep",
        "    topology_template:",
        "      node_templates:",
        "        n:",
        "          type: DepMarker",
        "",
    ]
    return "\n".join(lines)


def _dependency_exports(
    auth_git_server,
    tmp_path,
    monkeypatch,
    projects,
    token=DEP_TOKEN,
    fmt="deployment",
    unfurl_yaml="apiVersion: unfurl/v1.0.0\nkind: Project\n",
    then=None,
):
    """Export each of ``projects`` (name: whether its repository definition
    holds the credential, ``token``) in turn through the hosted server, in
    format ``fmt``. Each imports type DepMarker from a repository on another
    host that serves only DEP_USER and DEP_TOKEN. Then, with the hosts still
    up, calls ``then`` with the server's test client. Returns each export's status and text; for each request to
    that host, the project being exported and whether it carried them; and
    the paths the package proxy was asked for."""
    import base64

    dep_host = AuthGitServer(tmp_path / "dep-host", 0)
    (dep_host.root / "served").mkdir(parents=True)
    dep_host.commit(
        "dep",
        {
            "types.yaml": "tosca_definitions_version: tosca_simple_unfurl_1_0_0\n"
            "node_types:\n  DepMarker:\n    derived_from: tosca.nodes.Root\n",
            "more.yaml": "tosca_definitions_version: tosca_simple_unfurl_1_0_0\n"
            "node_types:\n  MoreMarker:\n    derived_from: tosca.nodes.Root\n",
        },
    )
    expected = "Basic " + base64.b64encode(f"{DEP_USER}:{DEP_TOKEN}".encode()).decode()
    seen = []
    exporting = [""]

    def handle(handler):
        authorized = handler.headers.get("Authorization") == expected
        seen.append((exporting[0], authorized))
        if authorized:
            _serve_git(handler, dep_host.root / "served")
        else:
            _challenge(handler)

    proxied = []

    def proxy(handler):
        proxied.append(handler.path)
        handler.send_response(404)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    serve, _ = _serve_in_process(monkeypatch, auth_git_server, tmp_path)
    exports = {}
    with _http_server(handle) as port, _http_server(proxy) as proxy_port:
        monkeypatch.setenv("GOPROXY", f"http://127.0.0.1:{proxy_port}/")
        for name, credential in projects.items():
            auth_git_server.commit(name, {"unfurl.yaml": unfurl_yaml})
            (auth_git_server.root / "work" / name / "ensemble").mkdir()
            ensemble = _dependency_ensemble(
                f"http://127.0.0.1:{port}/dep.git", credential, token
            )
            auth_git_server.commit(
                name,
                {
                    "ensemble/ensemble.yaml": ensemble,
                    "ensemble-template.yaml": ensemble,
                },
            )
        for name in projects:
            exporting[0] = name
            res = serve.app.test_client().get(
                "/export",
                query_string={"auth_project": name, "format": fmt, "branch": "main"},
                headers=_git_credentials_header(),
            )
            exports[name] = (res.status_code, res.get_data(as_text=True))
        if then:
            then(serve.app.test_client())
    return exports, seen, proxied


CONNECTED_ENSEMBLE = """
apiVersion: unfurl/v1.0.0
kind: Ensemble
environment:
  external:
    other:
      manifest:
        file: ensemble/ensemble.yaml
        repository: other
spec:
  service_template:
    repositories:
      other:
        url: http://127.0.0.1:%s/feb20a/dashboard.git
    topology_template:
      node_templates:
        app:
          type: tosca.nodes.Root
          directives: [select]
          imported: other:the_app
"""


def test_the_server_doesnt_fetch_an_ensemble_it_cant_import(
    auth_git_server, tmp_path, monkeypatch
):
    """The server's resolver gives no local path for a file in another
    repository, so exporting a deployment that imports from an ensemble
    there asks neither that repository nor the package proxy for its tags."""
    requested = []

    def record(handler):
        requested.append(handler.path)
        handler.send_response(404)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    serve, _ = _serve_in_process(monkeypatch, auth_git_server, tmp_path)
    with _http_server(record) as port:
        monkeypatch.setenv("GOPROXY", f"http://127.0.0.1:{port}/proxy/")
        auth_git_server.commit(
            "a", {"unfurl.yaml": "apiVersion: unfurl/v1.0.0\nkind: Project\n"}
        )
        (auth_git_server.root / "work" / "a" / "ensemble").mkdir()
        auth_git_server.commit("a", {"ensemble/ensemble.yaml": CONNECTED_ENSEMBLE % port})
        res = serve.app.test_client().get(
            "/export",
            query_string={"auth_project": "a", "format": "deployment", "branch": "main"},
            headers=_git_credentials_header(),
        )
    assert res.status_code == 200, res.get_data(as_text=True)
    assert "app" in res.json["ResourceTemplate"]
    assert requested == []


def test_only_an_export_naming_its_commit_is_cached_for_a_day(
    auth_git_server, tmp_path, monkeypatch
):
    """An export requested without latest_commit can change, so browsers keep it
    only for the pull timeout, even though the response names its commit."""
    serve, _ = _serve_in_process(monkeypatch, auth_git_server, tmp_path)
    monkeypatch.setitem(serve.app.config, "CACHE_CONTROL_SERVE_STALE", 2592000)
    monkeypatch.setitem(serve.app.config, "CACHE_DEFAULT_PULL_TIMEOUT", 120)
    auth_git_server.commit(
        "a", {"unfurl.yaml": "apiVersion: unfurl/v1.0.0\nkind: Project\n"}
    )
    client = serve.app.test_client()
    query = {"auth_project": "a", "format": "environments", "branch": "main"}

    unpinned = client.get("/export", query_string=query, headers=_git_credentials_header())
    assert unpinned.status_code == 200, unpinned.get_data(as_text=True)
    assert unpinned.json["latest_commit"]
    assert unpinned.headers["Cache-Control"] == "max-age=120"

    pinned = client.get(
        "/export",
        query_string={**query, "latest_commit": unpinned.json["latest_commit"]},
        headers=_git_credentials_header(),
    )
    assert pinned.status_code == 200, pinned.get_data(as_text=True)
    assert pinned.headers["Cache-Control"] == (
        "max-age=86400, stale-while-revalidate=2592000"
    )


def test_a_repository_credential_reaches_git_through_its_credential_helper(
    auth_git_server, tmp_path, monkeypatch, caplog
):
    """A dependency's credential from its repository definition reaches the
    dependency's host, and no command line git runs, no checkout's config and
    no log holds it."""
    import base64

    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    with caplog.at_level(1), caplog.at_level(1, logger="unfurl"):
        exports, seen, proxied = _dependency_exports(
            auth_git_server, tmp_path, monkeypatch, {"a": True}
        )
    status, text = exports["a"]
    assert status == 200 and "DepMarker" in text, text
    assert ("a", True) in seen
    assert not [path for path in proxied if "dep" in path]
    traced = trace.read_text()
    assert " ls-remote " in traced and " clone " in traced
    configs = [
        path.read_text()
        for path in (tmp_path / "clones").rglob("config")
        if path.parent.name == ".git"
    ]
    assert configs
    basic = base64.b64encode(f"{DEP_USER}:{DEP_TOKEN}".encode()).decode()
    for secret in (DEP_TOKEN, quote(DEP_TOKEN, safe=""), basic):
        assert secret not in traced
        assert secret not in caplog.text
        assert not any(secret in config for config in configs)


@pytest.mark.parametrize("fmt", ["deployment", "blueprint"])
def test_a_refused_repository_credential_stays_out_of_responses_and_logs(
    auth_git_server, tmp_path, monkeypatch, caplog, fmt
):
    """An import from a repository whose host refuses its credential fails
    with the credential in neither the response nor any log record."""
    import base64

    wrong = "wr0ng=d3p+t"
    with caplog.at_level(1), caplog.at_level(1, logger="unfurl"):
        exports, seen, _ = _dependency_exports(
            auth_git_server, tmp_path, monkeypatch, {"a": True}, wrong, fmt
        )
    status, text = exports["a"]
    assert status == 500 and "types.yaml" in text, text
    assert ("a", False) in seen
    basic = base64.b64encode(f"{DEP_USER}:{wrong}".encode()).decode()
    for secret in (wrong, quote(wrong, safe=""), basic):
        assert secret not in text
        assert secret not in caplog.text


@pytest.mark.parametrize("hosted", [True, False])
def test_an_error_response_holds_no_url_credentials(monkeypatch, caplog, hosted):
    """create_error_response masks a url's password in its message and in
    the error's traceback, which the hosted server logs."""
    import json

    from unfurl.server.serve import app, create_error_response

    monkeypatch.setitem(app.config, "UNFURL_GUI_MODE", None)
    if hosted:
        monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    else:
        monkeypatch.setenv("UNFURL_SERVE_PATH", ".")
    url = "https://deploy:s3cr3t-t0k@example.com/r.git"
    try:
        raise ValueError(f"couldn't clone {url}")
    except ValueError as err:
        with app.test_request_context():
            res = create_error_response("INTERNAL_ERROR", f"failed: {url}", err)
    body = json.loads(res.get_data(as_text=True))
    assert "example.com/r.git" in body["message"]
    assert "ValueError" in (caplog.text if hosted else body["details"])
    assert "s3cr3t-t0k" not in json.dumps(body) + caplog.text


ENV_USER, ENV_TOKEN = "envuser", "env-t0k=9q"
ENVIRONMENT_REPOSITORY = (
    "apiVersion: unfurl/v1.0.0\nkind: Project\nenvironments:\n  defaults:\n"
    "    repositories:\n      envrepo:\n        url: https://example.com/env.git\n"
    f"        credential:\n          user: {ENV_USER}\n"
    f'          token: "{ENV_TOKEN}"\n'
)


def _repository_definitions(export):
    yield from (export.get("repositories") or {}).values()
    environments = export.get("DeploymentEnvironment") or {}
    if "repositories" in environments:
        # a deployment's own environment, not environments by name
        environments = {"": environments}
    for environment in environments.values():
        yield from (environment.get("repositories") or {}).values()


@pytest.mark.parametrize("fmt", ["deployment", "blueprint", "environments"])
def test_an_export_holds_no_repository_credentials(
    auth_git_server, tmp_path, monkeypatch, fmt
):
    """An export's repository definitions, the ensemble's and its
    environments', come without their credentials."""
    import base64
    import json

    exports, _, _ = _dependency_exports(
        auth_git_server,
        tmp_path,
        monkeypatch,
        {"a": True},
        fmt=fmt,
        unfurl_yaml=ENVIRONMENT_REPOSITORY,
    )
    status, text = exports["a"]
    assert status == 200, text
    definitions = list(_repository_definitions(json.loads(text)))
    urls = [definition["url"] for definition in definitions]
    assert any(url.endswith("/dep.git") for url in urls)
    if fmt != "blueprint":
        assert "https://example.com/env.git" in urls
    assert not [definition for definition in definitions if "credential" in definition]
    secrets = ["$ANSIBLE_VAULT"]
    for user, token in ((DEP_USER, DEP_TOKEN), (ENV_USER, ENV_TOKEN)):
        basic = base64.b64encode(f"{user}:{token}".encode()).decode()
        secrets += [token, quote(token, safe=""), basic]
    for secret in secrets:
        assert secret not in text


def test_patching_an_export_back_keeps_the_repository_credentials(
    auth_git_server, tmp_path, monkeypatch
):
    """The ensemble and environment patches a client builds from an export,
    which has no credentials, leave the stored ones as they are, including an
    ensemble patch that imports another file from a repository it declares."""
    from unfurl.server import endpoints

    monkeypatch.setattr(endpoints, "set_branch_head", lambda *args: None)
    served = auth_git_server.root / "served" / "a.git"

    def patch_back(client):
        export = client.get(
            "/export",
            query_string={
                "auth_project": "a",
                "format": "deployment",
                "branch": "main",
            },
            headers=_git_credentials_header(),
        ).get_json()
        dep_type = export["ResourceTemplate"]["n"]["type"]
        source = export["ResourceType"][dep_type]["_sourceinfo"]
        assert source["repository"] == "dep"
        connection = {"name": "added", "type": "tosca.relationships.ConnectsTo"}
        patches = {
            "/update_ensemble": {
                "__typename": "ResourceTemplate",
                "name": "added",
                "type": "MoreMarker@" + dep_type.partition("@")[2],
                "_sourceinfo": {**source, "file": "more.yaml"},
            },
            "/update_environment": {
                **export["DeploymentEnvironment"],
                "__typename": "DeploymentEnvironment",
                "name": "defaults",
                "connections": {"added": connection},
            },
        }
        for path, patch in patches.items():
            head = _git_out("rev-parse", "main", cwd=served)
            res = client.post(
                f"{path}?auth_project=a",
                json={
                    "patch": [patch],
                    "branch": "main",
                    "latest_commit": head,
                    "username": USER,
                    "private_token": TOKEN,
                },
            )
            assert res.status_code == 200, res.get_data(as_text=True)
            assert _git_out("rev-parse", "main", cwd=served) != head

    _dependency_exports(
        auth_git_server,
        tmp_path,
        monkeypatch,
        {"a": True},
        unfurl_yaml=ENVIRONMENT_REPOSITORY,
        then=patch_back,
    )
    ensemble = _git_out("show", "main:ensemble/ensemble.yaml", cwd=served)
    assert "more.yaml" in ensemble and DEP_TOKEN in ensemble
    project = _git_out("show", "main:unfurl.yaml", cwd=served)
    assert "added" in project and ENV_TOKEN in project


def test_a_dependency_checkout_serves_only_its_own_project(
    auth_git_server, tmp_path, monkeypatch
):
    """Project b, importing the same repository without its credential, neither
    reads project a's checkout of it nor reaches its host with a's credential."""
    exports, seen, _ = _dependency_exports(
        auth_git_server, tmp_path, monkeypatch, {"a": True, "b": False}
    )
    assert "DepMarker" in exports["a"][1]
    status, text = exports["b"]
    assert status != 200 and "DepMarker" not in text
    b_requests = [authorized for project, authorized in seen if project == "b"]
    assert b_requests and not any(b_requests)


def test_remote_refs_reach_a_credentialed_url_through_the_credential_helper(
    auth_git_server, tmp_path, monkeypatch
):
    """get_remote_refs authenticates with the credentials in its url, which
    neither a command line git runs nor its error holds."""
    from git.exc import GitCommandError

    from unfurl.repo import get_remote_refs

    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    refs = get_remote_refs(auth_git_server.url("repo", credentials=True))
    assert refs.default_branch == "main"
    wrong = "wr=ng+t0k"
    url = f"http://{USER}:{quote(wrong, safe='')}@127.0.0.1:{auth_git_server.port}/repo.git"
    with pytest.raises(GitCommandError) as refused:
        get_remote_refs(url)
    traced = trace.read_text()
    assert " ls-remote " in traced
    for secret in (TOKEN, quote(TOKEN, safe=""), wrong, quote(wrong, safe="")):
        assert secret not in traced
        assert secret not in str(refused.value)


def test_cached_remote_refs_stay_with_the_credentials_that_read_them(
    auth_git_server, tmp_path, monkeypatch
):
    """The server caches tags read with a url's credentials, its username alone
    included, or a request's for those credentials only, and shares the tags
    of a public repository; no cache entry holds the credentials."""
    import base64

    from git.exc import GitCommandError

    from unfurl.server.cache import get_remote_refs_cached

    monkeypatch.setenv("GOPROXY", "direct")
    served = auth_git_server.root / "served"
    _git("tag", "v1.0.0", "main", cwd=served / "repo.git")
    serve, cache = _serve_in_process(monkeypatch, auth_git_server, tmp_path)
    plain = auth_git_server.url("repo")
    username_only = "us3r-t0k"
    requests_seen = []

    def public(handler):
        requests_seen.append(handler.path)
        _serve_git(handler, served)

    def token_as_username(handler):
        given = handler.headers.get("Authorization")
        if given == "Basic " + base64.b64encode(f"{username_only}:".encode()).decode():
            _serve_git(handler, served)
        else:
            _challenge(handler)

    with (
        serve.app.test_request_context(),
        _http_server(public) as port,
        _http_server(token_as_username) as token_port,
    ):
        token_plain = f"http://127.0.0.1:{token_port}/repo.git"
        lookups = [
            (auth_git_server.url("repo", credentials=True), None, plain),
            (plain, {"username": USER, "private_token": TOKEN}, plain),
            (
                f"http://{username_only}@127.0.0.1:{token_port}/repo.git",
                None,
                token_plain,
            ),
        ]
        basic = base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()
        secrets = (TOKEN, quote(TOKEN, safe=""), basic, username_only)
        for url, args, without_credentials in lookups:
            cache.clear()
            assert get_remote_refs_cached(url, "*", args).tags == ["v1.0.0"]
            with pytest.raises(GitCommandError):
                get_remote_refs_cached(without_credentials, "*", None)
            for key, (_, value) in cache.cache._cache.items():
                for secret in secrets:
                    assert secret not in key
                    assert secret.encode() not in value
        public_url = f"http://127.0.0.1:{port}/repo.git"
        assert get_remote_refs_cached(public_url, "*", None).tags == ["v1.0.0"]
        served = len(requests_seen)
        assert get_remote_refs_cached(public_url, "*", None).tags == ["v1.0.0"]
        assert len(requests_seen) == served


def _hostile_git_config(tmp_path, monkeypatch, url):
    """The host's git config and GIT_* variables, each rewriting ``url`` to
    somewhere that isn't there."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        f'[url "file:///nonexistent/"]\n\tinsteadOf = {url}\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.setenv(
        "GIT_CONFIG_PARAMETERS", f"'url.file:///nonexistent/.insteadOf'='{url}'"
    )


def test_isolated_git_ignores_the_hosts_configuration(tmp_path, monkeypatch):
    from unittest.mock import patch
    from unfurl.repo import Repo as UnfurlRepo, isolate_git

    source = tmp_path / "source"
    source.mkdir()
    _git("init", "-q", "-b", "main", cwd=source)
    _git("commit", "-q", "--allow-empty", "-m", "x", cwd=source)
    url = f"file://{source}"
    with patch.dict(os.environ):
        _hostile_git_config(tmp_path, monkeypatch, url)
        isolate_git(["file"])
        repo = UnfurlRepo.create_working_dir(url, str(tmp_path / "clone"))
        assert repo.revision


@pytest.mark.parametrize("url", ["file:///srv/repo.git", "git://127.0.0.1:9/repo.git"])
def test_isolated_git_uses_only_its_protocols(tmp_path, url):
    import git as gitpython
    from unittest.mock import patch
    from unfurl.repo import isolate_git

    with patch.dict(os.environ):
        isolate_git(["https", "ssh"])
        with pytest.raises(gitpython.exc.GitCommandError) as refused:
            gitpython.cmd.Git().ls_remote(url)
    assert "not allowed" in refused.value.stderr


def test_the_servers_git_allows_https_ssh_and_the_cloud_servers_protocol(monkeypatch):
    from unittest.mock import patch
    from unfurl.server import serve

    monkeypatch.setitem(serve.app.config, "UNFURL_CLOUD_SERVER", "/srv/cloud")
    with patch.dict(os.environ):
        serve._isolate_git()
        assert os.environ["GIT_ALLOW_PROTOCOL"] == "https:ssh:file"
        assert os.environ["GIT_CONFIG_GLOBAL"] == os.devnull


def test_a_submodule_on_the_cloud_server_gets_the_requests_credentials(
    auth_git_server, tmp_path
):
    """With git isolated, a private submodule on the same host is fetched
    with the request's credentials, which no clone stores; one on another
    protocol isn't fetched at all."""
    from unittest.mock import patch
    from unfurl.repo import Repo as UnfurlRepo, isolate_git

    auth_git_server.commit("sub", {"README": "submodule\n"})
    work = auth_git_server.root / "work" / "super"
    work.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=work)
    sub_url = auth_git_server.url("sub", credentials=True)
    _git(
        "-c", "protocol.file.allow=always",
        "submodule", "add", "-q", sub_url, "sub", cwd=work,
    )
    _git("config", "-f", ".gitmodules", "submodule.sub.url", auth_git_server.url("sub"), cwd=work)
    _git("add", "-A", cwd=work)
    auth_git_server.commit("super", {"README": "super\n"})

    with patch.dict(os.environ):
        isolate_git(["http"])
        dest = tmp_path / "clone"
        repo = UnfurlRepo.create_working_dir(
            auth_git_server.url("super"), str(dest), username=USER, password=TOKEN
        )
    assert (dest / "sub" / "README").read_text() == "submodule\n"
    for config in [dest / ".git" / "config", *dest.joinpath(".git", "modules").rglob("config")]:
        assert quote(TOKEN, safe="") not in config.read_text(), config


def test_a_submodule_on_another_protocol_is_refused(
    auth_git_server, tmp_path, monkeypatch
):
    """A file:// submodule would read a repository on the server's own disk,
    another user's clone say: with git isolated, the clone is refused, even
    on a host whose git config allows them."""
    from unittest.mock import patch
    from unfurl.repo import Repo as UnfurlRepo, isolate_git
    from unfurl.util import UnfurlError

    secret = tmp_path / "someone-elses"
    secret.mkdir()
    _git("init", "-q", "-b", "main", cwd=secret)
    (secret / "private").write_text("not yours\n")
    _git("add", "-A", cwd=secret)
    _git("commit", "-q", "-m", "x", cwd=secret)
    work = auth_git_server.root / "work" / "super"
    work.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=work)
    _git(
        "-c", "protocol.file.allow=always",
        "submodule", "add", "-q", f"file://{secret}", "sub", cwd=work,
    )
    _git("add", "-A", cwd=work)
    auth_git_server.commit("super", {"README": "super\n"})

    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text('[protocol "file"]\n\tallow = always\n')
    dest = tmp_path / "clone"
    with patch.dict(os.environ):
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
        isolate_git(["http"])
        with pytest.raises(UnfurlError):
            UnfurlRepo.create_working_dir(
                auth_git_server.url("super"), str(dest), username=USER, password=TOKEN
            )
    assert not (dest / "sub" / "private").exists()


def test_isolated_git_keeps_who_commits(monkeypatch):
    """The identity the server commits as comes from GIT_* variables
    (UNFURL_SET_GIT_USER), not the host's git config: isolating keeps it."""
    from unittest.mock import patch
    from unfurl.repo import isolate_git

    with patch.dict(os.environ):
        monkeypatch.setenv("GIT_AUTHOR_NAME", "server")
        monkeypatch.setenv("GIT_COMMITTER_NAME", "server")
        isolate_git(["https"])
        assert os.environ["GIT_AUTHOR_NAME"] == "server"
        assert os.environ["GIT_COMMITTER_NAME"] == "server"


def test_the_servers_git_has_someone_to_commit_as(monkeypatch, tmp_path):
    """With the host's git config ignored, a server with no
    UNFURL_SET_GIT_USER still commits, as itself."""
    from unittest.mock import patch
    from unfurl.server import serve

    repo = tmp_path / "repo"
    repo.mkdir()
    with patch.dict(os.environ):
        for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "EMAIL"):
            monkeypatch.delenv(name, raising=False)
        serve._isolate_git()
        _git_plain("init", "-q", cwd=repo)
        _git_plain("commit", "-q", "--allow-empty", "-m", "x", cwd=repo)
        author = _git_out("log", "-1", "--format=%an <%ae>", cwd=repo)
    assert author.startswith("unfurl unfurl-server-"), author


def _git_plain(*args, cwd):
    """git ``args`` with no identity of the test's own."""
    import subprocess

    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)



@pytest.mark.parametrize(
    "gui, local_path, hosted",
    [(False, None, True), (False, ".", False), (True, None, False)],
    ids=["hosted", "developer", "gui"],
)
def test_only_the_hosted_server_is_hosted(monkeypatch, tmp_path, gui, local_path, hosted):
    """The hosted server's clones keep no credentials and its git ignores the
    host's; a developer's `unfurl serve <path>` and the local gui keep the
    user's own."""
    from unfurl.server import serve

    gui_env = _project_env(tmp_path, "gui") if gui else None
    monkeypatch.setitem(serve.app.config, "UNFURL_GUI_MODE", gui_env)
    if local_path:
        monkeypatch.setenv("UNFURL_SERVE_PATH", local_path)
    else:
        monkeypatch.delenv("UNFURL_SERVE_PATH", raising=False)
    assert serve._hosted() == hosted


def test_the_server_under_gunicorn_isolates_git(tmp_path):
    """Imported as gunicorn imports it, the server starts, with its git
    isolated and someone to commit as."""
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "UNFURL_SERVE_PATH"}
    env.update(SERVER_SOFTWARE="gunicorn/test", UNFURL_HOME="")
    env.pop("GIT_AUTHOR_NAME", None)
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; from unfurl.server import serve; "
            "print(os.environ.get('GIT_ALLOW_PROTOCOL'), os.environ.get('GIT_CONFIG_GLOBAL'),"
            " bool(os.environ.get('GIT_AUTHOR_NAME')))",
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.split()[-3:] == ["https:ssh", os.devnull, "True"], out.stderr[-2000:]


def _commit(repo: Path, message: str) -> str:
    (repo / "file").write_text(message)
    _git("add", "file", cwd=repo)
    _git("commit", "-q", "-m", message, cwd=repo)
    return Repo(repo).head.commit.hexsha


def _upstream(tmp_path: Path) -> Path:
    """A repository with a tag on ``main`` and a commit after it."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git("init", "-q", "-b", "main", cwd=upstream)
    _commit(upstream, "first")
    _git("tag", "v1.0", cwd=upstream)
    _commit(upstream, "second")
    return upstream


def test_an_existing_clone_fetches_a_revision_it_lacks(tmp_path: Path) -> None:
    """A clone asked for a tag, branch or commit made after it was cloned
    fetches it, upstream checks or not; one it has needs no remote."""
    upstream = _upstream(tmp_path)
    url = f"file://{upstream}"  # not a path, so the clone is shallow
    env = _project_env(tmp_path, "cli")
    env.overrides["UNFURL_SKIP_UPSTREAM_CHECK"] = True
    _, _, created = env.find_or_create_working_dir(url)
    assert created
    _commit(upstream, "tagged later")
    _git("tag", "v1.1", cwd=upstream)
    _git("checkout", "-q", "-b", "feature", cwd=upstream)
    _commit(upstream, "on a new branch")
    _git("checkout", "-q", "main", cwd=upstream)
    commit = _commit(upstream, "untagged")
    revisions = ["v1.1", "feature", commit, "v1.0"]
    expected = {
        revision: Repo(upstream).commit(revision).hexsha for revision in revisions
    }
    for revision in revisions:
        if revision == "v1.0":
            upstream.rename(tmp_path / "moved")
        repo, _, created = env.find_or_create_working_dir(url, revision)
        assert repo and not created
        assert repo.revision == expected[revision], revision


def test_checkout_fetches_a_branch_no_refspec_maps(tmp_path: Path) -> None:
    """A single-branch clone checks out a branch it has no remote-tracking
    ref for from what the fetch got, and says when the fetch fails."""
    from unfurl.util import UnfurlError

    upstream = _upstream(tmp_path)
    clone = tmp_path / "clone"
    _git(
        "clone", "-q", "--single-branch", f"file://{upstream}", str(clone), cwd=tmp_path
    )
    _git("checkout", "-q", "-b", "feature", cwd=upstream)
    expected = _commit(upstream, "on a new branch")
    repo = GitRepo(Repo(clone))
    repo.checkout("feature", fetch_first=True)
    assert (repo.active_branch, repo.revision) == ("feature", expected)
    with pytest.raises(UnfurlError, match='couldn\'t fetch "missing"'):
        repo.checkout("missing", fetch_first=True)


@pytest.mark.parametrize("skip_upstream_check", [True, False])
def test_switching_to_a_branch_pulls_it_with_upstream_checks(
    tmp_path: Path, skip_upstream_check: bool
) -> None:
    """A clone switched to a branch it has fast-forwards it, as a clone
    already on it does, unless upstream checks are skipped."""
    upstream = _upstream(tmp_path)
    url = f"file://{upstream}"
    env = _project_env(tmp_path, "cli")
    env.overrides["UNFURL_SKIP_UPSTREAM_CHECK"] = skip_upstream_check
    repo, _, _ = env.find_or_create_working_dir(url)
    assert repo
    cloned = repo.revision
    env.find_or_create_working_dir(url, "v1.0")
    latest = _commit(upstream, "later")
    repo, _, _ = env.find_or_create_working_dir(url, "main")
    assert isinstance(repo, GitRepo) and repo.active_branch == "main"
    assert repo.revision == (cloned if skip_upstream_check else latest)


def test_credentials_reach_no_command_line_or_config(
    auth_git_server, tmp_path, monkeypatch
):
    """A credentialed clone, fetch, push and ls-remote, and the server's read
    check and remote refs, give git the credentials in its environment alone:
    no command line it runs, its curl trace or the clone's config holds them."""
    import base64
    from unittest.mock import patch

    from unfurl.repo import Repo as UnfurlRepo
    from unfurl.server import cache as server_cache
    from unfurl.server.cloudmap import _readable
    from unfurl.server.serve import app

    trace, curl = tmp_path / "trace", tmp_path / "curl"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    monkeypatch.setenv("GIT_TRACE_CURL", str(curl))
    monkeypatch.setattr(server_cache, "get_cache", lambda: None)
    url = auth_git_server.url("repo")
    dest = tmp_path / "clone"
    repo = UnfurlRepo.create_working_dir(url, str(dest), username=USER, password=TOKEN)
    (dest / "new").write_text("x\n")
    _git("add", "-A", cwd=dest)
    _git("commit", "-q", "-m", "new", cwd=dest)
    with repo.with_credentials(url, USER, TOKEN):
        repo.repo.git.fetch()
        repo.repo.git.push("origin", "main")
    server = f"http://127.0.0.1:{auth_git_server.port}/"
    config = dict(UNFURL_CLOUD_SERVER=server, CACHE_DEFAULT_REMOTE_TAGS_TIMEOUT=0)
    with app.app_context(), patch.dict(app.config, config):
        assert _readable("repo", (USER, TOKEN))
        refs = server_cache.get_remote_refs_cached(
            url, "*", {"username": USER, "private_token": TOKEN}, True
        )
        assert refs.default_branch == "main"

    traced = trace.read_text()
    # the transport ran under the trace
    assert "remote-http" in traced
    basic = base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()
    for secret in (TOKEN, quote(TOKEN, safe=""), basic):
        assert secret not in traced
        assert secret not in curl.read_text()
        assert secret not in (dest / ".git" / "config").read_text()


@pytest.mark.parametrize("redirect", [False, True], ids=["direct", "redirected"])
@pytest.mark.parametrize("challenge", [True, False], ids=["challenges", "open"])
def test_another_host_gets_no_credentials(auth_git_server, challenge, redirect):
    """Credentials for one host reach no other: not one git's url names, nor
    one that host redirects git to."""
    import git as gitpython

    from unfurl.repo import credentials_env

    seen = []

    def other_host(handler):
        seen.append(handler.headers.get("Authorization"))
        if challenge and not handler.headers.get("Authorization"):
            _challenge(handler)
        else:
            _serve_git(handler, auth_git_server.root / "served")

    with contextlib.ExitStack() as stack:
        # localhost: a host other than the 127.0.0.1 the credentials are for
        other = f"http://localhost:{stack.enter_context(_http_server(other_host))}"
        if redirect:

            def redirector(handler):
                handler.send_response(302)
                handler.send_header("Location", other + handler.path)
                handler.send_header("Content-Length", "0")
                handler.end_headers()

            url = f"http://127.0.0.1:{stack.enter_context(_http_server(redirector))}"
            credentialed = url
        else:
            url = other
            credentialed = auth_git_server.url("repo")
        gitcmd = gitpython.Git()
        env = {**os.environ, **gitcmd.environment()}
        with gitcmd.custom_environment(
            **credentials_env(credentialed, USER, TOKEN, env)
        ):
            try:
                gitcmd.ls_remote(url + "/repo.git")
            except gitpython.GitCommandError:
                assert challenge  # without credentials of its own
    assert seen and not any(seen), seen


def test_given_credentials_outrank_a_configured_helper(
    auth_git_server, tmp_path, monkeypatch
):
    """A credential helper the machine's git configures doesn't answer
    instead of the credentials a command is given."""
    from unfurl.repo import Repo as UnfurlRepo

    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv(
        "GIT_CONFIG_VALUE_0", "!f() { echo username=decoy; echo password=wrong; }; f"
    )
    dest = tmp_path / "clone"
    UnfurlRepo.create_working_dir(
        auth_git_server.url("repo"), str(dest), username=USER, password=TOKEN
    )
    assert (dest / "README").exists()


def test_credentials_with_a_newline_are_refused():
    from unfurl.repo import credentials_env
    from unfurl.util import UnfurlError

    with pytest.raises(UnfurlError):
        credentials_env("https://example.com/repo.git", USER, "a\nb", {})
    assert credentials_env("/local/path", USER, "a\nb", {}) == {}


def _shared_directory(tmp_path, locate=None, shared=True):
    """The directory of a cloud map analyzing for a request to a shared server
    (``shared``), with an empty in-memory store."""
    from unfurl.cloudmap import CloudMap
    from unfurl.cloudmap.db import CloudMapDB

    db = CloudMapDB("", contents=CloudMapDB.make_empty_cloudmap())
    return CloudMap(
        None,
        "",
        localrepo_root=str(tmp_path / "analysis"),
        db=db,
        repo_locator=locate,
        backend="python",
        shared=shared,
    ).directory


def test_a_shared_analysis_clones_with_the_requests_credentials(
    auth_git_server, tmp_path
):
    """Analysis on a shared server clones with the request's credentials for
    the server's host, which the clone doesn't keep, and with none otherwise."""
    import git as gitpython

    from unfurl.repo import request_credentials
    from unfurl.tosca_plugins.cloudmap_defs import Repository

    directory = _shared_directory(tmp_path)
    url = auth_git_server.url("repo")
    with pytest.raises(gitpython.GitCommandError):
        directory.clone_repo(Repository(url=url, path="anonymous"), url)
    server = f"http://127.0.0.1:{auth_git_server.port}"
    token = request_credentials.set((server, USER, TOKEN))
    try:
        cloned = directory.clone_repo(Repository(url=url, path="repo"), url)
    finally:
        request_credentials.reset(token)
    assert (Path(cloned.working_dir) / "README").exists()
    config = (Path(cloned.working_dir) / ".git" / "config").read_text()
    assert quote(TOKEN, safe="") not in config and TOKEN not in config


@pytest.mark.parametrize("shared", [True, False])
def test_a_shared_analysis_checks_out_links_as_files(auth_git_server, tmp_path, shared):
    from unfurl.repo import request_credentials
    from unfurl.tosca_plugins.cloudmap_defs import Repository

    auth_git_server.commit("repo", {}, symlinks={"link": "README"})
    directory = _shared_directory(tmp_path, shared=shared)
    url = auth_git_server.url("repo")
    token = request_credentials.set(
        (f"http://127.0.0.1:{auth_git_server.port}", USER, TOKEN)
    )
    try:
        cloned = directory.clone_repo(Repository(url=url, path="repo"), url)
    finally:
        request_credentials.reset(token)
    assert (Path(cloned.working_dir) / "link").is_symlink() == (not shared)


@pytest.mark.parametrize("shared", [True, False])
def test_a_shared_analysis_leaves_a_checkout_it_didnt_make(
    auth_git_server, tmp_path, shared
):
    """A checkout analysis finds but didn't clone, such as one of the
    server's, gets no fetch and no checkout on a shared server."""
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.logs import getLogger
    from unfurl.repo import request_credentials
    from unfurl.tosca_plugins.cloudmap_defs import Repository

    url = auth_git_server.url("repo")
    found = tmp_path / "found"
    served = auth_git_server.root / "served" / "repo.git"
    _git("clone", "-q", str(served), str(found), cwd=tmp_path)
    _git("checkout", "-q", "-b", "other", cwd=found)
    _git("remote", "set-url", "origin", url, cwd=found)
    before = Repo(found).remotes.origin.refs["main"].commit
    # the repository moves on
    auth_git_server.commit("repo", {"new": "x\n"})
    directory = _shared_directory(
        tmp_path, locate=lambda u, branch, clone: str(found), shared=shared
    )
    host = RepositoryHost("", "", "", getLogger("unfurl"))
    repo_info = Repository(url=url, path="repo", default_branch="main")
    token = request_credentials.set(
        (f"http://127.0.0.1:{auth_git_server.port}", USER, TOKEN)
    )
    try:
        host._fetch_and_analyze_repo(repo_info, directory, None, url)
    finally:
        request_credentials.reset(token)
    repo = Repo(found)
    fetched = repo.remotes.origin.refs["main"].commit != before
    assert fetched == (not shared)
    assert (repo.active_branch.name == "other") == shared


@pytest.mark.parametrize("shared", [True, False])
def test_a_shared_analysis_refuses_a_checkout_with_credentials(tmp_path, shared):
    """Credentials in a found checkout's remote url mean someone else's clone."""
    located = tmp_path / "located"
    located.mkdir()
    _git("init", "-q", cwd=located)
    _git("remote", "add", "origin", "https://A:t0k@example.com/o/r.git", cwd=located)
    # as fetch_repo adds for a host with a canonical_url
    _git("remote", "add", "canonical", "https://example.com/o/r.git", cwd=located)
    directory = _shared_directory(
        tmp_path, locate=lambda u, branch, clone: str(located), shared=shared
    )
    found = directory.find_repo("git://example.com/o/r.git", "")
    assert (found is None) == shared


def test_a_shared_analysis_drops_host_credentials(tmp_path):
    """A host for a shared server's analysis has neither its configured
    credentials nor an analyzed url's; otherwise, as in GUI mode, it keeps them."""
    from unfurl.cloudmap import CloudMap
    from unfurl.localenv import LocalEnv

    project = Path(_project_env(tmp_path).project.projectRoot)
    (project / "unfurl.yaml").write_text(
        "apiVersion: unfurl/v1.0.0\nkind: Project\nenvironments:\n  defaults:\n"
        "    cloudmaps:\n      hosts:\n        enterprise:\n          type: github\n"
        "          url: https://github.example.com/\n          user: deploy\n"
        "          password: configured-t0k\n"
    )
    env = LocalEnv(str(project), homePath="", can_be_empty=True)
    for name, secret in (
        ("enterprise", "configured-t0k"),
        ("https://user:url-t0k@github.com/o/r", "url-t0k"),
    ):
        for credentials in (False, True):
            host = CloudMap.get_host(env, name, "", "", credentials=credentials)
            assert (getattr(host, "token", None) == secret) == credentials, name


def test_a_gitlab_host_logs_no_token(caplog, monkeypatch):
    import logging

    import gitlab

    from unfurl.cloudmap.gitlab import GitlabManager
    from unfurl.logs import getLogger
    from unfurl.tosca_plugins.cloudmap_defs import HostConfig

    monkeypatch.setattr(gitlab.Gitlab, "auth", lambda self: None)
    config = HostConfig(
        type="gitlab",
        url="https://gitlab.example.com/",
        user="deploy",
        password="dummy-t0k",
    )
    with caplog.at_level(logging.DEBUG):
        host = GitlabManager("lab", config, logger=getLogger("unfurl"))
    assert host.token == "dummy-t0k"
    assert "authenticating with user deploy" in caplog.text
    assert "dummy-t0k" not in caplog.text


def test_gitlab_clone_urls_have_credentials_only_with_a_token():
    import gitlab
    from gitlab.v4.objects import Project

    from unfurl.cloudmap.gitlab import GitlabManager

    client = gitlab.Gitlab("https://gitlab.example.com")
    project = Project(
        client.projects, {"http_url_to_repo": "https://gitlab.example.com/o/r.git"}
    )
    host = GitlabManager.__new__(GitlabManager)
    host.user, host.token = None, None
    assert host.git_url_with_auth(project) == "https://gitlab.example.com/o/r.git"
    host.user, host.token = "deploy", "t0k"
    assert (
        host.git_url_with_auth(project)
        == "https://deploy:t0k@gitlab.example.com/o/r.git"
    )


def test_a_shared_analysis_updates_its_own_clone(auth_git_server, tmp_path):
    """A checkout the analysis cloned itself is fetched and checked out again."""
    from unfurl.cloudmap.host import RepositoryHost
    from unfurl.logs import getLogger
    from unfurl.repo import request_credentials
    from unfurl.tosca_plugins.cloudmap_defs import Repository

    url = auth_git_server.url("repo")
    directory = _shared_directory(tmp_path)
    host = RepositoryHost("", "", "", getLogger("unfurl"))
    repo_info = Repository(url=url, path="repo", default_branch="main")
    token = request_credentials.set(
        (f"http://127.0.0.1:{auth_git_server.port}", USER, TOKEN)
    )
    try:
        host._fetch_and_analyze_repo(repo_info, directory, None, url)
        auth_git_server.commit("repo", {"new": "x\n"})
        host._fetch_and_analyze_repo(repo_info, directory, None, url)
    finally:
        request_credentials.reset(token)
    assert (tmp_path / "analysis" / "repo" / "new").exists()


def test_init_makes_secret_files_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mode(path: Path) -> int:
        return path.stat().st_mode & 0o777

    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    runner = CliRunner()
    old_umask = os.umask(0o022)
    try:
        args = ["--home", str(home), "init", "--mono", "project"]
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        for project in (home, tmp_path / "project"):
            assert mode(project / "local" / "unfurl.yaml") == 0o600
            assert mode(project / "secrets") == 0o700
            assert mode(project / "secrets" / "secrets.yaml") == 0o600

        # decrypting recreates them
        shutil.rmtree(tmp_path / "project" / "secrets")
        LocalEnv(str(tmp_path / "project"), homePath=str(home)).get_manifest()
        assert mode(tmp_path / "project" / "secrets") == 0o700
        assert mode(tmp_path / "project" / "secrets" / "secrets.yaml") == 0o600
    finally:
        os.umask(old_umask)


SECRET_FILES = {
    "rclone.conf": "[remote]\ntype = s3\nsecret_access_key = not-a-real-key\n",
    "creds.yaml": "user: admin\npassword: not-a-real-password\n",
    "token": "not-a-real-token\n",
}


def test_secret_files_decrypt_to_exact_copies():
    """Each file in .secrets decrypts to an exact copy in secrets, whatever its format."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        run_cmd(runner, ["--home", "", "init", "--mono"])
        secrets = Path("secrets")
        secrets.mkdir(exist_ok=True)
        for name, text in SECRET_FILES.items():
            (secrets / name).write_text(text)
        run_cmd(runner, ["--home", "", "commit", "--save-secrets-only", "--no-edit", "."])
        for name in SECRET_FILES:
            assert (Path(".secrets") / name).read_text().startswith("$ANSIBLE_VAULT;")
            (secrets / name).unlink()

        LocalEnv(".", homePath="").get_manifest()

        for name, text in SECRET_FILES.items():
            assert (secrets / name).read_text() == text, name


@pytest.mark.parametrize("via_url", [False, True], ids=["remote", "url"])
def test_a_rejected_push_pulls_and_pushes_again(tmp_path, via_url):
    """`GitRepo.push` merges a branch that moved since the clone and pushes
    again, whether it pushes to its remote or to a url."""
    upstream = str(tmp_path / "upstream.git")
    Repo.init(upstream, bare=True, initial_branch="main")
    first = Repo.clone_from(upstream, tmp_path / "first")
    (tmp_path / "first" / "a").write_text("a")
    first.index.add(["a"])
    first.index.commit("a")
    first.git.push("origin", "HEAD:main")
    second = Repo.clone_from(upstream, tmp_path / "second")
    (tmp_path / "first" / "b").write_text("b")
    first.index.add(["b"])
    first.index.commit("b")
    first.git.push()
    (tmp_path / "second" / "c").write_text("c")
    second.index.add(["c"])
    mine = second.index.commit("c")

    GitRepo(second).push(upstream if via_url else None, pull_on_rejected=True)

    pushed = Repo(upstream).commit("main")
    assert second.is_ancestor(mine, pushed)
    assert second.is_ancestor(first.head.commit, pushed)


def test_a_rejected_push_pulls_the_branch_it_pushes(tmp_path):
    """The retry merges the pushed branch's upstream, not the remote's default branch."""
    upstream = str(tmp_path / "upstream.git")
    Repo.init(upstream, bare=True, initial_branch="main")
    first = Repo.clone_from(upstream, tmp_path / "first")
    (tmp_path / "first" / "a").write_text("a")
    first.index.add(["a"])
    first.index.commit("a")
    first.git.push("origin", "HEAD:main")
    first.git.checkout("-b", "dev")
    first.git.push("origin", "dev")
    second = Repo.clone_from(upstream, tmp_path / "second", branch="dev")
    (tmp_path / "first" / "b").write_text("b")
    first.index.add(["b"])
    first.index.commit("b on dev")
    first.git.push("origin", "dev")
    first.git.checkout("main")
    (tmp_path / "first" / "m").write_text("m")
    first.index.add(["m"])
    main_only = first.index.commit("main only")
    first.git.push("origin", "main")
    (tmp_path / "second" / "c").write_text("c")
    second.index.add(["c"])
    mine = second.index.commit("c")

    GitRepo(second).push(pull_on_rejected=True, refspec="refs/heads/dev:refs/heads/dev")

    remote = Repo(upstream)
    pushed = remote.commit("dev")
    assert remote.is_ancestor(mine, pushed)
    assert not remote.is_ancestor(main_only, pushed)
