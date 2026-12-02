from io import StringIO
import os
import sys
from pathlib import Path
from typing import Dict
from click.testing import CliRunner, Result
import pytest

from unfurl.configurator import Status
from unfurl.localenv import LocalEnv
from .utils import DEFAULT_STEPS, isolated_lifecycle, lifecycle
from unfurl.yamlmanifest import YamlManifest, save_task
from unfurl.job import Runner, run_job, JobOptions
from tosca.python2yaml import PythonToYaml, python_src_to_yaml_obj
from unfurl.yamlloader import ImportResolver, load_yaml, yaml
from unfurl.util import API_VERSION

ensemble = f"""
apiVersion: {API_VERSION}
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/localhost.yaml

    topology_template:
      node_templates:
        localhost:
          type: unfurl.nodes.Localhost
"""


def test_localhost():
    runner = Runner(YamlManifest(ensemble))
    run1 = runner.run()
    assert not run1.unexpectedAbort, run1.unexpectedAbort.get_stack_trace()
    assert len(run1.workDone) == 1, run1.summary()
    assert run1.json_summary()["job"]["ok"] == 1, run1.summary()
    localhost = runner.manifest.get_root_resource().find_resource("localhost")
    assert localhost
    if localhost.attributes["os_type"] == "Darwin":
        assert localhost.attributes["package_manager"] == "homebrew", (
            localhost.attributes
        )
    else:  # assume running on a linus
        (
            localhost.attributes["package_manager"]
            in [
                "apt",
                "yum",
                "rpm",
            ],
            localhost.attributes["package_manager"],
        )
    assert localhost.attributes["architecture"]
    assert localhost.attributes["architecture"] == localhost.query(
        ".capabilities::architecture"
    )


def test_lifecycle():
    src_path = str(Path(__file__).parent / "examples" / "build_artifact-ensemble.yaml")
    # verify that the build artifact got installed as part of an external job
    env = dict(UNFURL_HOME="./unfurl_home")  # create a home project in the temporary
    for job in isolated_lifecycle(src_path, env=env):
        if job.step.step == 2:  # deploy
            summary = job.json_summary()
            # print("with home", job.json_summary(True))
            assert "unfurl_home" in summary["external_jobs"][0]["ensemble"]
            # check that the artifact were deployed as an external job
            assert summary["job"] == {
                "id": "A01120000000",
                "status": "ok",
                "total": 1,
                "ok": 1,
                "error": 0,
                "unknown": 0,
                "skipped": 0,
                "changed": 1,
            }
            assert summary["external_jobs"][0]["job"] == {
                "id": "A01120000000",
                "status": "ok",
                "total": 2,
                "ok": 2,
                "error": 0,
                "unknown": 0,
                "skipped": 0,
                "changed": 2,
            }
        else:
            assert "external_jobs" not in job.json_summary(), job.json_summary(True)


def test_lifecycle_no_home():
    env = dict(
        UNFURL_HOME=""
    )  # no home (not needed, this is the default for isolated_lifecycle)
    src_path = str(Path(__file__).parent / "examples" / "build_artifact-ensemble.yaml")
    for job in isolated_lifecycle(src_path, env=env):
        # verify that the build artifact got installed as part of an job request
        summary = job.json_summary()
        # assert "external_jobs" not in summary
        if job.step.step == 2:  # deploy
            # check that the artifacts were deployed in the same ensemble as this one
            assert summary["external_jobs"][0]["ensemble"] == job.manifest.path
            assert summary["external_jobs"][0]["job"] == {
                "id": "A01120000000",
                "status": "ok",
                "total": 2,
                "ok": 2,
                "error": 0,
                "unknown": 0,
                "skipped": 0,
                "changed": 2,
            }
        elif job.step.step == 5:  # undeploy
            # check that the artifacts weren't deleted
            assert summary["job"] == {
                "id": "A01150000000",
                "status": "ok",
                "total": 1,
                "ok": 1,
                "error": 0,
                "unknown": 0,
                "skipped": 0,
                "changed": 1,
            }


def test_target_and_intent():
    src_path = str(Path(__file__).parent / "examples" / "deploy_artifact.yaml")
    job = run_job(src_path, dict(skip_save=True))
    assert (
        job.get_outputs()["outputVar"].strip()
        == "Artifact: deploy_artifact intent deploy contents of deploy_artifact parent: configuration"
    )


collection_ensemble = (
    """
apiVersion: %s
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/artifacts.yaml

    topology_template:
      node_templates:
        test:
          type: unfurl.nodes.Generic
          artifacts:
            mdellweg.filters:
              type: artifact.AnsibleCollection
              file: mdellweg.filters
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: Template
                    dependencies:
                      - mdellweg.filters  # a small collection not currently installed
                  inputs:
                      run:  # just calls repr()
                        - "{{ 'test' | mdellweg.filters.repr }}"
                      done:
                        status: ok
changes: []
"""
    % API_VERSION
)


def test_collection_artifact():
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem(os.getenv("UNFURL_TEST_TMPDIR")) as tmp_path:
        os.environ["ANSIBLE_COLLECTIONS_PATH"] = tmp_path
        runner = Runner(YamlManifest(collection_ensemble))
        run1 = runner.run()
        assert not run1.unexpectedAbort, run1.unexpectedAbort.get_stack_trace()
        assert len(run1.workDone) == 1, run1.summary()
        # print ( run1.json_summary(True) )
        assert run1.json_summary()["external_jobs"][0]["job"]["ok"] == 4, run1.summary()

        coll_path = os.path.join(tmp_path, "ansible_collections")
        assert "mdellweg" in os.listdir(coll_path)

        runner = Runner(YamlManifest(collection_ensemble))
        run1 = runner.run()
        assert not run1.unexpectedAbort, run1.unexpectedAbort.get_stack_trace()
        assert len(run1.workDone) == 1, run1.summary()
        summary = run1.json_summary(add_rendered=True)
        # print ( run1.json_summary(True, add_rendered=True) )
        assert summary["external_jobs"][0]["job"]["ok"] == 2, summary["external_jobs"]
        if sys.version_info[1] > 8:
            # mdellweg.filter.repr result
            assert summary["tasks"][0]["output"]["run"] == ["'test'"], summary


def _to_yaml(python_src: str):
    namespace: dict = {}
    tosca_tpl = python_src_to_yaml_obj(python_src, namespace)
    yaml.dump(tosca_tpl, sys.stdout)
    return tosca_tpl


def _get_python_manifest(pyfile, yamlfile=None, command=None, action=None):
    basepath = os.path.join(os.path.dirname(__file__), "examples/")
    with open(os.path.join(basepath, pyfile)) as f:
        python_src = f.read()
        if command is not None:
            python_src = python_src % command
        manifest_tpl = get_manifest_tpl(python_src)
        yaml.dump(manifest_tpl, sys.stdout)
        if yamlfile:
            with open(os.path.join(basepath, yamlfile)) as f:
                yaml_src = f.read()
                if action is not None:
                    yaml_src = yaml_src % action
                yaml_tpl = yaml.load(yaml_src)
                assert yaml_tpl == manifest_tpl

    return manifest_tpl


def get_manifest_tpl(python_src):
    py_tpl = _to_yaml(python_src)
    print(py_tpl)
    manifest_tpl = dict(
        apiVersion=API_VERSION,
        kind="Ensemble",
        spec=dict(service_template=py_tpl),
    )
    return manifest_tpl


service_template = """
import unfurl
import tosca

class NodePool(tosca.DataEntity):
    name: str
    count: int = 1

class Cluster(tosca.nodes.Root):
    node_pool: NodePool

    def set_connection(self):
        outputs: dict = tosca.global_state_context().vars["outputs"]
        # check that default_connection was found as a connection for this node:
        assert tosca.global_state_context().vars["connections"]["default_connection"]
        assert isinstance(self, Cluster), self
        self.default_connection.node_pool_name = outputs["name"]

    default_connection: tosca.relationships.ConnectsTo = tosca.Requirement(factory=lambda: tosca.relationships.ConnectsTo(_default_for="SELF"))

    config: unfurl.artifacts.TemplateOperation = unfurl.artifacts.TemplateOperation(file="", resultTemplate = tosca.Eval(set_connection))

    def configure(self, **kw):
        # this can't be converted to declarative yaml (the node_pool.count assignment will throw an exception)
        # so this method will be invoked during task render time
        node_pool = self.node_pool
        node_pool.count = 3
        node_pool.name = node_pool.name + "-1"
        return self.config.execute(done=dict(outputs=node_pool.to_yaml()))

cluster = Cluster(node_pool=NodePool(name="node_pool"))
"""


def test_render_operation():
    # test non-declarative TOSCA operations that execute an artifact at render time
    manifest_tpl = get_manifest_tpl(service_template)
    manifest = YamlManifest(manifest_tpl)
    job = Runner(manifest)
    job = job.run(JobOptions(out=StringIO()))
    assert job
    assert len(job.workDone) == 1, len(job.workDone)
    task = list(job.workDone.values())[0]
    assert task.outputs["count"] == 3
    assert task.outputs["name"] == "node_pool-1"
    # make sure we serialized custom attribute on the default_connection:
    assert "node_pool_name: node_pool-1" in job.out.getvalue()


def test_artifact_dsl():
    manifest_tpl = _get_python_manifest("dsl_artifacts.py", "dsl_artifacts.yaml")
    manifest = YamlManifest(manifest_tpl)
    job = Runner(manifest)
    job = job.run(JobOptions(skip_save=True))
    assert job
    assert len(job.workDone) == 1, len(job.workDone)
    task = list(job.workDone.values())[0]
    assert task._arguments() == {
        "do_region": "nyc3",
        "doks_k8s_version": "1.30",
        "extra": "extra",
    }
    assert task.configSpec.outputs
    mycluster = manifest.rootResource.find_instance("mycluster")
    assert mycluster.attributes["do_id"] == "ABC"
    assert mycluster.artifacts["clusterconfig"].file == "my_custom_kubernetes_tf_module"


def test_artifact_syntax():
    manifest_tpl = _get_python_manifest("artifact1.py", "artifact1.yaml")
    manifest = YamlManifest(manifest_tpl)
    job = Runner(manifest)
    job = job.run(JobOptions(skip_save=True))
    assert job
    assert len(job.workDone) == 1, len(job.workDone)
    task = list(job.workDone.values())[0]
    assert save_task(task)["digestKeys"] == "main"
    assert (
        manifest.rootResource.find_instance("test").attributes["output_attribute"]
        == "test node hello:1"
    )

command1 = "self.command = command"
@pytest.mark.parametrize(
    "command,action",
    [
        (command1, "execute:parse"),
        ("self.set_inputs(command=command)", "execute:parse"),
        ("return self.run", "run:run"),
    ],
)  # self.prop2
def test_artifact_execute(command, action):
    manifest_tpl = _get_python_manifest(
        "artifact2.py", "artifact2.yaml", (command, "self.prop2"), action
    )
    manifest = YamlManifest(manifest_tpl)
    job = Runner(manifest)
    job = job.run(JobOptions(skip_save=True))
    assert job
    assert len(job.workDone) == 1, len(job.workDone)
    task = list(job.workDone.values())[0]
    assert task.outputs == {"a_output": "hello1"}
    assert job.status == Status.ok, job.status


@pytest.mark.parametrize(
    "command,arg2",
    [
        (command1, '"wrong type"'),
        ("return self.run", '"wrong type"'),
    ],
)
def test_artifact_validate_arguments(command, arg2):
    manifest_tpl = _get_python_manifest("artifact2.py", None, (command, arg2))
    manifest = YamlManifest(manifest_tpl)
    job = Runner(manifest)
    job = job.run(JobOptions(skip_save=True))
    assert job
    # print(job.json_summary())
    assert job.status == Status.error, job.status
    if command == command1:
        # render time validation failure, so the task never got executed
        assert len(job.workDone) == 0, len(job.workDone)
    else:
        # runtime validation failure
        assert len(job.workDone) == 1, len(job.workDone)
        task = list(job.workDone.values())[0]
        assert task.outputs == {"a_output": "hellowrong type"}


@pytest.mark.parametrize(
    "output,expected",
    [
        ("OpenTofu v1.13.1\non darwin_arm64", True),
        ("Client Version: v1.13.1\nKustomize Version: v5.0.4", True),
        ("v1.13.1+g3a1f5c2", True),
        ("Google Cloud SDK 1.13.1", True),
        ("OpenTofu v1.13.10", False),
        ("OpenTofu v11.13.1", False),
        ("OpenTofu v1.13", False),
        ("", False),
    ],
)
def test_asdf_tool_version_match(output, expected):
    from unfurl.configurators import _has_version

    assert _has_version(output, "1.13.1") == expected


asdf_tool_ensemble = (
    """
apiVersion: %s
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/artifacts.yaml

    topology_template:
      node_templates:
        test:
          type: unfurl.nodes.Generic
          artifacts:
            faketool-plugin:
              type: artifact.AsdfTool
              file: faketool-plugin
              properties:
                version: 1.2.3
                executable: faketool
                version_args: [version]
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: Template
                    dependencies:
                      - faketool-plugin
                  inputs:
                      done:
                        status: ok
changes: []
"""
    % API_VERSION
)


def test_asdf_tool_already_on_path(tmp_path, monkeypatch):
    # the tool at its version on the PATH, as in an image: asdf isn't needed
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "faketool"
    tool.write_text('#!/bin/sh\n[ "$1" = version ] && echo "faketool v1.2.3"\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    cli_runner = CliRunner()
    with cli_runner.isolated_filesystem(os.getenv("UNFURL_TEST_TMPDIR")):
        run = Runner(YamlManifest(asdf_tool_ensemble)).run()
        assert not run.unexpectedAbort, run.unexpectedAbort.get_stack_trace()
        summary = run.json_summary()
        install_tasks = summary["external_jobs"][0]["tasks"]
        # the check found it; the asdf install (the configure operation) never ran
        assert [(t["operation"], t["status"]) for t in install_tasks if "faketool" in t["target"]] == [
            ("check", "ok")
        ], install_tasks
        assert run.status == Status.ok, run.summary()


def test_asdf_tool_wrong_version_is_absent(tmp_path, monkeypatch):
    from unfurl.configurators import AsdfToolCheckConfigurator

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "faketool"
    tool.write_text('#!/bin/sh\necho "faketool v1.2.30"\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    class Target:
        file = "faketool-plugin"
        attributes = {"version": "1.2.3", "executable": "faketool", "version_args": ["--version"]}

    class Task:
        target = Target()
        logger = __import__("logging").getLogger("test")

        def done(self, success, status):
            return status

    assert list(AsdfToolCheckConfigurator().run(Task())) == [Status.absent]
    Target.attributes = {**Target.attributes, "executable": "missing-tool"}
    assert list(AsdfToolCheckConfigurator().run(Task())) == [Status.absent]
    Target.attributes = {**Target.attributes, "executable": "faketool", "version": "latest"}
    assert list(AsdfToolCheckConfigurator().run(Task())) == [Status.ok]


def test_asdf_tool_version_as_builtin_field(tmp_path, monkeypatch):
    # a Python template writes a tool's version as the artifact's built-in field; the
    # check must compare against it, not the type's "latest" default for the property
    ensemble = asdf_tool_ensemble.replace(
        """              file: faketool-plugin
              properties:
                version: 1.2.3
""",
        """              file: faketool-plugin
              version: 1.2.3
              properties:
""",
    )
    assert ensemble != asdf_tool_ensemble
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "faketool"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def check_status(printed):
        tool.write_text(f'#!/bin/sh\n[ "$1" = version ] && echo "faketool v{printed}"\n')
        tool.chmod(0o755)
        with CliRunner().isolated_filesystem(os.getenv("UNFURL_TEST_TMPDIR")):
            run = Runner(YamlManifest(ensemble)).run()
            tasks = run.json_summary()["external_jobs"][0]["tasks"]
            return [
                t["targetStatus"]
                for t in tasks
                if t["target"] == "install" and t["operation"] == "check"
            ]

    assert check_status("1.2.3") == ["ok"]
    # the wrong version: asdf would install 1.2.3 (which fails here, but the check said absent)
    assert check_status("9.9.9") == ["absent"]


ASDF_STUB = """#!/bin/sh
# records each call and installs a faketool that prints its version
echo "$@" >> "$ASDF_DATA_DIR/calls"
if [ "$1" = install ]; then
  bin="$ASDF_DATA_DIR/installs/$2/$3/bin"
  mkdir -p "$bin"
  printf '#!/bin/sh\\necho "faketool v%s"\\n' "$3" > "$bin/faketool"
  chmod +x "$bin/faketool"
elif [ "$1" = local ]; then
  echo "$2 $3" > .tool-versions
fi
"""

# "test" needs the tool at the given version, "other" doesn't declare it
asdf_conflict_ensemble = f"""
apiVersion: {API_VERSION}
kind: Ensemble
spec:
  service_template:
    imports:
      - repository: unfurl
        file: tosca_plugins/artifacts.yaml
    topology_template:
      node_templates:
        test:
          type: unfurl.nodes.Generic
          artifacts:
            faketool-plugin:
              type: artifact.AsdfTool
              file: faketool-plugin
              properties:
                version: VERSION
                executable: faketool
                version_args: [version]
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: Cmd
                    dependencies:
                      - faketool-plugin
                  inputs:
                    cmd: faketool
        other:
          type: unfurl.nodes.Generic
          requirements:
            - dependency: test
          interfaces:
            Standard:
              operations:
                configure:
                  implementation:
                    className: Cmd
                  inputs:
                    cmd: faketool
"""


def test_asdf_tool_version_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    data_dir = tmp_path / "asdf"
    project = tmp_path / "project"
    for path in (bin_dir, data_dir, project):
        path.mkdir()
    (bin_dir / "asdf").write_text(ASDF_STUB)
    (bin_dir / "asdf").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ASDF_DATA_DIR", str(data_dir))
    monkeypatch.setenv("UNFURL_HOME", "")
    monkeypatch.setenv("UNFURL_USE_CACHE", "noload,nosave")
    (project / "unfurl.yaml").write_text(
        f"apiVersion: {API_VERSION}\nkind: Project\nensembles:\n  - file: ensemble.yaml\n"
    )
    ensemble = project / "ensemble.yaml"
    ensemble.write_text(asdf_conflict_ensemble.replace("VERSION", "1.0.0"))

    def deploy(start: int, **options: object) -> Dict[str, str]:
        """What faketool printed for each target."""
        (data_dir / "calls").write_text("")
        manifest = LocalEnv(str(ensemble), homePath="").get_manifest()
        job = Runner(manifest).run(JobOptions(startTime=start, force=True, **options))
        assert job and not job.unexpectedAbort, job and job.unexpectedAbort
        assert job.status == Status.ok, job.summary()
        return {
            task.target.name: task.result.result["stdout"].strip()
            for task in job.workDone.values()
            if task.target.name in ("test", "other")
        }

    def calls() -> str:
        return (data_dir / "calls").read_text()

    assert deploy(1) == {"test": "faketool v1.0.0", "other": "faketool v1.0.0"}
    assert "local faketool-plugin 1.0.0" in calls()
    default = (project / ".tool-versions").read_text()

    # a later job needs another version: only the task that declares it uses it
    ensemble.write_text(ensemble.read_text().replace("version: 1.0.0", "version: 2.0.0", 1))
    assert deploy(2) == {"test": "faketool v2.0.0", "other": "faketool v1.0.0"}
    assert "install faketool-plugin 2.0.0" in calls()
    assert "local faketool-plugin 2.0.0" not in calls()
    assert (project / ".tool-versions").read_text() == default

    # "latest" accepts what's installed
    ensemble.write_text(ensemble.read_text().replace("version: 2.0.0", "version: latest", 1))
    assert deploy(3) == {"test": "faketool v1.0.0", "other": "faketool v1.0.0"}
    assert "faketool-plugin--2.0.0" in ensemble.read_text()
    assert "faketool-plugin--latest" not in ensemble.read_text()


def test_python_package_installs_with_the_virtualenvs_own_pipfile(tmp_path, monkeypatch):
    import unfurl
    from unfurl.eval import RefContext
    from unfurl.runtime import NodeInstance
    from unfurl.support import apply_template
    from unfurl.tosca_plugins import artifacts

    path = os.path.join(os.path.dirname(unfurl.__file__), "tosca_plugins", "artifacts.yaml")
    with open(path) as f:
        types = yaml.load(f)["artifact_types"]
    operations = types["artifact.PythonPackage"]["interfaces"]["Standard"]
    install = operations["create"]["inputs"]["cmd"]
    uninstall = operations["delete"]["inputs"]["cmd"]
    # artifacts.py mirrors artifacts.yaml by hand
    mirror = artifacts.artifact_PythonPackage("p", file="octodns")
    # an EvalData, or its plain string when an earlier test left another evaluation mode set
    for operation, expected in ((mirror.create, install), (mirror.delete, uninstall)):
        cmd = operation()._inputs["cmd"]
        assert getattr(cmd, "expr", cmd) == expected

    project = tmp_path / "a project"
    (project / ".venv").mkdir(parents=True)
    (project / "Pipfile").touch()
    # not a project's: the nearest Pipfile is in a parent directory
    (tmp_path / "Pipfile").touch()
    (tmp_path / "other" / "venv").mkdir(parents=True)
    package = NodeInstance("p", attributes=dict(file="octodns", version="==1.0"))

    def command(template: str) -> str:
        return apply_template(template, RefContext(package))

    pip = f"{sys.executable} -m pip"
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    assert command(install) == f"{pip} install 'octodns==1.0'"

    monkeypatch.setenv("VIRTUAL_ENV", str(project / ".venv"))
    pipenv = f"PIPENV_PIPFILE='{project / 'Pipfile'}' pipenv --bare"
    assert command(install) == f"{pipenv} install 'octodns==1.0'"
    assert command(uninstall) == f"{pipenv} uninstall 'octodns==1.0'"

    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "other" / "venv"))
    assert command(install) == f"{pip} install 'octodns==1.0'"
    assert command(uninstall) == f"{pip} uninstall -y 'octodns==1.0'"
